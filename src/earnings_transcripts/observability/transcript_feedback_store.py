"""Single-writer storage for observations, occurrence details and pending state."""

from __future__ import annotations

import json
import os
import time

from pathlib import Path
from .runtime_logging import record_local_failure
from .runtime_scope import (
    OWNER,
    protected_reference,
    redact_diagnostic_tree,
    storage_path,
)
from .transcript_feedback_contract import (
    ADAPTER_VERSION,
    CHECK_INVOCATION_REFUSAL,
    DISPOSITIONS,
    OBSERVATION_SCHEMA,
    REFUSAL_STEP_ID,
    details_id,
    is_text,
    observation_id,
    refusal_step,
)
from .transcript_feedback_io import read_jsonl_records
from typing import Any, Mapping


IDENTITY_LOCK_ATTEMPTS = 12
IDENTITY_LOCK_SLEEP_SECONDS = 0.02
IDENTITY_LOCK_STALE_SECONDS = 60


class FeedbackRecorder:
    """A single-writer, append-only JSONL sink for one run's observations."""

    def __init__(
        self,
        out_path: str | os.PathLike[str],
        *,
        run_id: str,
        attempt_id: str,
        version: str = ADAPTER_VERSION,
        owner: str = OWNER,
        details_path: str | os.PathLike[str] | None = None,
        sink: Any = None,
        details_sink: Any = None,
        pending_path: str | os.PathLike[str] | None = None,
        identity_lock_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.out_path = storage_path(out_path)
        self.details_path = (
            storage_path(details_path)
            if details_path is not None
            else self.out_path.with_name(self.out_path.name + ".details.jsonl")
        )
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.version = version
        self.owner = owner
        # An injected sink replaces the file for one target. It exists so an
        # unwritable destination can be exercised without depending on the
        # host's permission model.
        self._sink = sink
        self._details_sink = details_sink
        # The owner's own durable pending store: when the intended sink cannot
        # take a record, the record is saved here first and redelivered by a
        # later process running under the same identity.
        self.pending_path = storage_path(pending_path) if pending_path is not None else None
        # Cross-process serialization point for same-identity writers: every
        # check-then-append of one occurrence identity happens under this lock
        # so two concurrent producers can never both believe they are first.
        self.identity_lock_path = (
            storage_path(identity_lock_path) if identity_lock_path is not None else None
        )
        self.diagnostics_path = self.out_path.with_name(
            self.out_path.name + ".diagnostics.jsonl"
        )
        self.write_failures = 0
        self.diagnostics: list[str] = []
        self.written_ids: set[str] = set()
        self._details_ids: set[str] = set()
        # Records this process already saved durably after a refused sink;
        # they are not re-stashed, and the drain delivers each exactly once.
        self._stashed_ids: set[str] = set()
        self._scan_existing()
        if self.pending_path is not None:
            self._drain_pending()

    def note_failure(self, kind: str) -> None:
        """Record an incomplete diagnostic for the owning job to report.

        The diagnostic is kept in memory for a job that drives this process
        and, best effort, in a sibling file for a job that reads the run
        directory afterwards. It never reaches stdout or stderr: the business
        contract of the run stays exactly as it was.
        """
        self.write_failures += 1
        self.diagnostics.append(kind)
        try:
            self.diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
            with self.diagnostics_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(
                    json.dumps(
                        {
                            "run_id": self.run_id,
                            "attempt_id": self.attempt_id,
                            "diagnostic": kind,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        except OSError as exc:
            record_local_failure(
                "feedback_sidecar_failure",
                {"kind": kind, "exception_type": type(exc).__name__},
                identity=(self.run_id, self.attempt_id),
            )

    # ── reading what a previous attempt already wrote ──────────────
    def _scan_existing(self) -> None:
        legacy_refusals: set[str] = set()
        for path, sink in (
            (self.out_path, self.written_ids),
            (self.details_path, self._details_ids),
        ):
            for record in read_jsonl_records(path):
                if not isinstance(record, Mapping):
                    continue
                if "schema_version" not in record and "check_id" not in record:
                    continue
                if "check_id" in record:
                    sink.add(
                        observation_id(
                            owner=str(record.get("owner", self.owner)),
                            run_id=str(record.get("run_id", self.run_id)),
                            attempt_id=str(record.get("attempt_id", self.attempt_id)),
                            step_id=str(record.get("step_id", "")),
                            check_id=str(record.get("check_id", "")),
                        )
                    )
                    if (
                        record.get("step_id") == REFUSAL_STEP_ID
                        and record.get("check_id") == CHECK_INVOCATION_REFUSAL
                        and record.get("owner") == self.owner
                        and record.get("run_id") == self.run_id
                        and record.get("attempt_id") == self.attempt_id
                        and isinstance(record.get("details_ref"), str)
                    ):
                        legacy_refusals.add(record["details_ref"])
                else:
                    detail_ref = str(record.get("details_id", ""))
                    sink.add(detail_ref)
                    if detail_ref in legacy_refusals:
                        # Index an old generic key as the exact public refusal
                        # site it describes, without modifying its saved bytes.
                        self.written_ids.add(
                            observation_id(
                                owner=self.owner,
                                run_id=self.run_id,
                                attempt_id=self.attempt_id,
                                step_id=refusal_step(record),
                                check_id=CHECK_INVOCATION_REFUSAL,
                            )
                        )

    # ── the owner's own durable pending store ──────────────────────
    @property
    def _pending_details_path(self) -> Path:
        assert self.pending_path is not None
        return self.pending_path.with_name(self.pending_path.name + ".details.jsonl")

    def _acquire_identity_lock(self):
        """Take the same-identity writer lock; ``None`` means best-effort mode.

        Every check-then-append of one occurrence identity, every drain and
        every publish happens under this lock, so two concurrent processes
        running under the same owner/run/attempt can never both believe they
        are registering an occurrence first. Acquisition retries briefly,
        reaps a lock left behind by a killed process, and then proceeds
        unlocked — never deadlocks, never crashes. A lock that stays busy
        defers the delivery of the next attempt instead of losing it.
        """
        path = self.identity_lock_path
        if path is None:
            return None
        for _ in range(IDENTITY_LOCK_ATTEMPTS):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.mkdir()
                return path
            except FileExistsError:
                self._reap_stale_identity_lock(path)
                time.sleep(IDENTITY_LOCK_SLEEP_SECONDS)
            except OSError:
                return None
        return None

    @staticmethod
    def _reap_stale_identity_lock(path: Path) -> None:
        """A lock left behind by a killed process must not block recovery forever."""
        try:
            if time.time() - path.stat().st_mtime > IDENTITY_LOCK_STALE_SECONDS:
                path.rmdir()
        except OSError as error:
            record_local_failure("identity_lock_reap_failed", {
                "failure": type(error).__name__,
            })

    @staticmethod
    def _release_identity_lock(lock: Path | None) -> None:
        if lock is None:
            return
        try:
            lock.rmdir()
        except OSError as error:
            record_local_failure("identity_lock_release_failed", {
                "failure": type(error).__name__,
            })

    def _drain_pending(self) -> None:
        """Redeliver saved records into the intended sink, read-only reconcile.

        A process that died between saving and confirming leaves its records
        here; a later process running under the same identity re-appends every
        record the sink is still missing and only then removes the pending
        files. The same occurrence is registered exactly once: records already
        present in the sink are skipped by identity, and a detail is delivered
        only when a saved observation references it, so re-runs under the same
        identity never leave orphan detail rows behind.
        """
        if self.pending_path is None:
            return
        saved_observations = read_jsonl_records(self.pending_path)
        saved_details = read_jsonl_records(self._pending_details_path)
        if not saved_observations and not saved_details:
            return
        lock = self._acquire_identity_lock()
        if lock is None and self.identity_lock_path is not None:
            return  # another same-identity process is mid-delivery; it will finish
        try:
            pending_observations = [
                record
                for record in saved_observations
                if isinstance(record, Mapping) and "check_id" in record
            ]
            pending_details = [
                record
                for record in saved_details
                if isinstance(record, Mapping) and is_text(record.get("details_id"))
            ]
            self._scan_existing()
            referenced_details = {
                record["details_ref"]
                for record in (*pending_observations, *read_jsonl_records(self.out_path))
                if record.get("owner") == self.owner
                and record.get("run_id") == self.run_id
                and record.get("attempt_id") == self.attempt_id
                and is_text(record.get("details_ref"))
            }
            missing_observations = []
            seen_observations: set[str] = set()
            for record in pending_observations:
                identifier = observation_id(
                    owner=str(record.get("owner", self.owner)),
                    run_id=str(record.get("run_id", self.run_id)),
                    attempt_id=str(record.get("attempt_id", self.attempt_id)),
                    step_id=str(record.get("step_id", "")),
                    check_id=str(record.get("check_id", "")),
                )
                if identifier in self.written_ids or identifier in seen_observations:
                    continue
                seen_observations.add(identifier)
                missing_observations.append((identifier, record))
            missing_details = []
            seen_details: set[str] = set()
            for record in pending_details:
                identifier = str(record["details_id"])
                if identifier not in referenced_details:
                    continue  # an orphan detail no observation will reference
                if identifier in self._details_ids or identifier in seen_details:
                    continue
                seen_details.add(identifier)
                missing_details.append(record)
            delivered = 0
            for identifier, record in missing_observations:
                if self._append_jsonl(self.out_path, record):
                    self.written_ids.add(identifier)
                    delivered += 1
            for record in missing_details:
                if self._append_jsonl(self.details_path, record):
                    self._details_ids.add(str(record["details_id"]))
                    delivered += 1
            unbound = any(row["details_id"] not in referenced_details for row in pending_details)
            if not unbound and delivered == len(missing_observations) + len(missing_details):
                # Every deliverable saved record reached the sink; the pending
                # copy is done.
                for path in (self.pending_path, self._pending_details_path):
                    try:
                        path.unlink()
                    except OSError as error:
                        record_local_failure("pending_cleanup_failed", {
                            "failure": type(error).__name__,
                        })
        finally:
            self._release_identity_lock(lock)

    def _stash_pending(self, record: Mapping[str, Any]) -> None:
        """Save one record the sink refused, best effort, before giving up."""
        if self.pending_path is None:
            return
        path = (
            self._pending_details_path
            if "details_id" in record and "check_id" not in record
            else self.pending_path
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(
                    json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                    + "\n"
                )
        except OSError as exc:
            self.note_failure(f"feedback_save_failed:{type(exc).__name__}")

    # ── writing ────────────────────────────────────────────────────
    def record(
        self,
        *,
        step_id: str,
        check_id: str,
        expected: str,
        actual: str,
        disposition: str | None = None,
        issue_key: str | None = None,
        evidence_ref: str | None = None,
        details: Mapping[str, Any] | None = None,
        parent_step_id: str | None = None,
        origin_owner: str | None = None,
        terminal_check_id: str | None = None,
    ) -> bool:
        """Append one observation. Returns True when a new line was written.

        The method never raises: an unwritable sidecar is reported through
        ``write_failures`` and ``diagnostics`` so the caller keeps its own
        business contract.
        """
        try:
            return self._record(
                step_id=step_id,
                check_id=check_id,
                expected=expected,
                actual=actual,
                disposition=disposition,
                issue_key=issue_key,
                evidence_ref=evidence_ref,
                details=details,
                parent_step_id=parent_step_id,
                origin_owner=origin_owner,
                terminal_check_id=terminal_check_id,
            )
        except Exception as exc:  # pragma: no cover - defensive, never a crash
            self.note_failure(f"feedback_write_failed:{type(exc).__name__}")
            return False

    def _record(
        self,
        *,
        step_id: str,
        check_id: str,
        expected: str,
        actual: str,
        disposition: str | None,
        issue_key: str | None,
        evidence_ref: str | None,
        details: Mapping[str, Any] | None,
        parent_step_id: str | None,
        origin_owner: str | None,
        terminal_check_id: str | None = None,
    ) -> bool:
        if not all(is_text(value) for value in (step_id, check_id, expected, actual)):
            self.note_failure("feedback_write_failed:invalid_observation")
            return False
        if disposition is None:
            disposition = "expected" if expected == actual else "deviation"
        if disposition not in DISPOSITIONS:
            self.note_failure("feedback_write_failed:invalid_disposition")
            return False
        step_id = protected_reference(step_id, kind="step")
        if parent_step_id is not None:
            parent_step_id = protected_reference(parent_step_id, kind="step")
        identifier = observation_id(
            owner=self.owner,
            run_id=self.run_id,
            attempt_id=self.attempt_id,
            step_id=step_id,
            check_id=check_id,
        )
        # One occurrence identity is registered at most once per sink, across
        # processes: the check-then-append runs under the same-identity lock
        # with a fresh scan of what is already on disk.
        lock = self._acquire_identity_lock()
        try:
            self._scan_existing()
            if identifier in self.written_ids:
                # A replayed event keeps its original identity and adds no line.
                return False
            reference = evidence_ref
            detail_reference: str | None = None
            if details is not None:
                detail_record = redact_diagnostic_tree(dict(details))
                detail_identifier = details_id(detail_record)
                detail_record["details_id"] = detail_identifier
                if detail_identifier not in self._details_ids:
                    if self._append_jsonl(
                        self.details_path, detail_record, sink=self._details_sink
                    ):
                        self._details_ids.add(detail_identifier)
                    elif detail_identifier not in self._stashed_ids:
                        # Save first: the detail stays deliverable even though
                        # this sink refused it.
                        self._stash_pending(detail_record)
                        self._stashed_ids.add(detail_identifier)
                detail_reference = detail_identifier
            observation: dict[str, Any] = {
                "schema_version": OBSERVATION_SCHEMA,
                "owner": self.owner,
            }
            if origin_owner and origin_owner != self.owner:
                observation["origin_owner"] = origin_owner
            observation.update(
                {
                    "run_id": self.run_id,
                    "attempt_id": self.attempt_id,
                    "step_id": step_id,
                    "check_id": check_id,
                    "expected": expected,
                    "actual": actual,
                    "disposition": disposition,
                }
            )
            if issue_key:
                observation["issue_key"] = issue_key
            if reference:
                observation["evidence_ref"] = reference
            observation["version"] = self.version
            if detail_reference:
                observation["details_ref"] = detail_reference
            if parent_step_id:
                observation["parent_step_id"] = parent_step_id
            if terminal_check_id:
                observation["terminal_check_id"] = terminal_check_id
            observation = redact_diagnostic_tree(observation)
            if not self._append_jsonl(self.out_path, observation, sink=self._sink):
                # The observation did not reach the sidecar; it keeps no identity
                # here, so a later attempt may still deliver it. Save it under the
                # owner's own durable store first.
                if identifier not in self._stashed_ids:
                    self._stash_pending(observation)
                    self._stashed_ids.add(identifier)
                return False
            self.written_ids.add(identifier)
            return True
        finally:
            self._release_identity_lock(lock)

    def _append_jsonl(
        self,
        path: Path,
        record: Mapping[str, Any],
        *,
        sink: Any = None,
    ) -> bool:
        """Append one JSON line. False means the line did not reach the file."""
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        if sink is not None:
            try:
                sink(line)
            except Exception as exc:  # the injected destination refused the write
                self.note_failure(f"feedback_write_failed:{type(exc).__name__}")
                return False
            return True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
        except OSError as exc:
            self.note_failure(f"feedback_write_failed:{type(exc).__name__}")
            return False
        return True
