"""Publish complete observation bundles and recover the same owner run."""

from __future__ import annotations

import hashlib
import json
import os

from pathlib import Path
from .runtime_logging import warn_optional_failure
from .runtime_scope import (
    FEEDBACK_ATTEMPT_ID_ENV,
    FEEDBACK_DIR_ENV,
    FEEDBACK_DISABLED_ENV,
    FEEDBACK_ENABLE_ENV,
    FEEDBACK_OUT_ENV,
    FEEDBACK_RUN_ID_ENV,
    FEEDBACK_STATE_ROOT_ENV,
    run_identity,
    state_root,
    storage_path,
)
from .transcript_feedback_contract import (
    BATCH_ITEM_FAILURE_STATUSES,
    OBSERVATION_SCHEMA,
    is_text,
    observation_id,
)
from .transcript_feedback_io import (
    encode_records,
    identity_lock_path,
    inbox_path,
    matches_published_bytes,
    pending_paths,
    read_jsonl_records,
    write_atomic,
)
from .transcript_feedback_store import FeedbackRecorder
from typing import Any, Mapping


class DeliveryRecorder(FeedbackRecorder):
    """Direct-start recorder: save under the owner's store, publish to the inbox.

    The recorder's own out/details pair lives under the durable ``pending/``
    store, so every record is saved before it is confirmed. ``publish`` writes
    one atomically named public bundle ``feedback-<32 lowercase hex>.jsonl``
    with its sanitized details sibling and, only after both are in place, the
    same-basename ``.ready`` mark. The delivery hex is derived from the
    identity, so a redelivery under the same owner/run/attempt converges on
    the same bundle name. A later distinct occurrence has its own stable
    delivery, so an ACK never exhausts a still-running attempt. ROOT owns
    the ``.ack`` confirmation mark.

    Construction recovers private journals. Only the owner completion or an
    explicit recovery command publishes an immutable view of those journals.
    """

    def __init__(
        self,
        out_path: str | os.PathLike[str],
        *,
        run_id: str,
        attempt_id: str,
        inbox_dir: str | os.PathLike[str],
        **kwargs: Any,
    ) -> None:
        super().__init__(out_path, run_id=run_id, attempt_id=attempt_id, **kwargs)
        self.inbox_dir = storage_path(inbox_dir)
        raw = "|".join((self.owner, self.run_id, self.attempt_id))
        self.delivery_hex = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    @property
    def bundle_path(self) -> Path:
        return self.inbox_dir / f"feedback-{self.delivery_hex}.jsonl"

    @property
    def bundle_details_path(self) -> Path:
        return self.inbox_dir / f"feedback-{self.delivery_hex}.jsonl.details.jsonl"

    @property
    def ready_path(self) -> Path:
        return self.inbox_dir / f"feedback-{self.delivery_hex}.ready"

    @property
    def ack_path(self) -> Path:
        return self.inbox_dir / f"feedback-{self.delivery_hex}.ack"

    def _base_members(self, rows: Mapping[str, Mapping[str, Any]]) -> set[str]:
        """Freeze the first delivery once, even when its public files are taken."""
        index = self.out_path.with_name(self.out_path.name + ".delivery.json")
        try:
            saved = json.loads(index.read_bytes())
        except (FileNotFoundError, ValueError):
            saved = None
        if isinstance(saved, dict):
            occurrences = saved.get("occurrences")
            if isinstance(occurrences, list) and all(isinstance(key, str) for key in occurrences):
                return set(occurrences)

        base = self.bundle_path
        ready = self.ready_path
        ack = self.ack_path
        if not ready.is_file() and not ack.is_file():
            members = set(rows)
        else:
            # An earlier ET version had no local membership file. Bind its
            # surviving public bytes, or its original marker if the host took them.
            members = {
                self._occurrence(record)
                for record in read_jsonl_records(base)
                if self._own_observation(record)
            }
            if not members:
                try:
                    mark = json.loads((ack if ack.is_file() else ready).read_bytes())
                except (FileNotFoundError, ValueError):
                    mark = {}
                if isinstance(mark, dict):
                    steps = mark.get("step_ids")
                    if isinstance(steps, list):
                        candidates = {key for key, row in rows.items() if row["step_id"] in steps}
                        if len(candidates) == mark.get("observations"):
                            members = candidates
                if not members:
                    # Without old bytes or identifying receipt, keep native facts
                    # available under deterministic occurrence IDs for host dedup.
                    self.note_failure("legacy_delivery_membership_unknown")
        write_atomic(index, json.dumps({"occurrences": sorted(members)}).encode("utf8"))
        return members

    def _own_observation(self, record: Mapping[str, Any]) -> bool:
        return (
            record.get("schema_version") == OBSERVATION_SCHEMA
            and record.get("owner") == self.owner
            and record.get("run_id") == self.run_id
            and record.get("attempt_id") == self.attempt_id
        )

    def _occurrence(self, record: Mapping[str, Any]) -> str:
        return observation_id(
            owner=self.owner, run_id=self.run_id, attempt_id=self.attempt_id,
            step_id=str(record.get("step_id", "")), check_id=str(record.get("check_id", "")),
        )

    def _publish_group(
        self,
        delivery: str,
        rows: list[Mapping[str, Any]],
        details: Mapping[str, Mapping[str, Any]],
    ) -> bool:
        bundle = self.inbox_dir / f"feedback-{delivery}.jsonl"
        if bundle.with_suffix(".ack").is_file():
            return True
        references = dict.fromkeys(
            row["details_ref"] for row in rows if is_text(row.get("details_ref"))
        )
        if any(reference not in details for reference in references):
            self.note_failure("feedback_delivery_incomplete:missing_details")
            return False
        data = encode_records(rows)
        evidence = encode_records([details[reference] for reference in references])
        sidecar = bundle.with_name(bundle.name + ".details.jsonl")
        ready = bundle.with_suffix(".ready")
        if ready.is_file():
            try:
                if matches_published_bytes(bundle, data) and matches_published_bytes(sidecar, evidence):
                    return True
            except FileNotFoundError:
                pass  # restore the same immutable group from its native journal
        # A consumer can atomically rename ready to ack between the two
        # lookups. Recheck before reconstructing its already-taken files.
        if bundle.with_suffix(".ack").is_file():
            return True
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(bundle, data)
        write_atomic(sidecar, evidence)
        mark = {
            "schema_version": "feedback-delivery-ready/1",
            "owner": self.owner,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "step_ids": sorted({row["step_id"] for row in rows}),
            "observations": len(rows),
            "details": len(references),
            "observations_sha256": hashlib.sha256(data).hexdigest(),
            "details_sha256": hashlib.sha256(evidence).hexdigest(),
        }
        if not bundle.with_suffix(".ack").is_file():
            write_atomic(ready, encode_records([mark]))
        return True

    def publish(self, *, only_on_deviation: bool = False) -> bool:
        """Deliver unseen occurrences without reopening a previously taken bundle."""
        lock = self._acquire_identity_lock()
        try:
            if lock is None and self.identity_lock_path is not None:
                return True
            rows: dict[str, Mapping[str, Any]] = {}
            for row in read_jsonl_records(self.out_path):
                if self._own_observation(row):
                    rows.setdefault(self._occurrence(row), row)
            if not rows:
                return True
            details = {
                row["details_id"]: row for row in read_jsonl_records(self.details_path)
                if is_text(row.get("details_id"))
            }
            if only_on_deviation and not _has_publishable_signal(rows, details):
                return True
            base = self._base_members(rows)
            original = [row for identifier, row in rows.items() if identifier in base]
            delivered = self._publish_group(self.delivery_hex, original, details) if original else True
            for identifier, item in rows.items():
                if identifier not in base:
                    # One deterministic successor per late occurrence. Its ACK
                    # covers exactly that key, even if the host consumes the data.
                    seed = f"{self.delivery_hex}/{identifier}".encode("ascii")
                    successor = hashlib.sha256(seed).hexdigest()[:32]
                    if not self._publish_group(successor, [item], details):
                        delivered = False
            return delivered
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.note_failure(f"feedback_delivery_failed:{type(exc).__name__}")
            return False
        finally:
            self._release_identity_lock(lock)


def finalize_delivery(recorder: FeedbackRecorder | None) -> None:
    """Confirm this run's delivery at its normal end; never touch the business return."""
    if recorder is None:
        return
    publish = getattr(recorder, "publish", None)
    if not callable(publish):
        return
    try:
        publish()
    except Exception as exc:  # pragma: no cover - defensive, never a crash
        recorder.note_failure(f"feedback_delivery_failed:{type(exc).__name__}")


_FAILURE_RESULT_STATUSES = frozenset(
    {
        "provider_error",
        "deadline_exceeded",
        "rate_limited",
        "content_too_large",
        "provenance_rejected",
        "not_authorized",
        "unavailable",
        "invalid_request",
    }
)
_AUDIT_FAILURE_OUTCOMES = frozenset(
    {
        "corrupt",
        "unreadable",
        "missing_header",
        "empty_body",
        "hash_mismatch",
        "unexpected_error",
    }
)


def _detail_has_failure_signal(detail: Mapping[str, Any] | None) -> bool:
    if not isinstance(detail, Mapping):
        return False
    if detail.get("worker") is not None:
        return True
    if detail.get("phase") == "failed":
        return True
    result = detail.get("result")
    if isinstance(result, Mapping) and result.get("status") in _FAILURE_RESULT_STATUSES:
        return True
    batch_item = detail.get("batch_item")
    if isinstance(batch_item, Mapping) and batch_item.get("status") in BATCH_ITEM_FAILURE_STATUSES:
        return True
    batch = detail.get("batch")
    if isinstance(batch, Mapping):
        exit_code = batch.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            return True
        if batch.get("publication_failure") is not None or batch.get("execution_failure") is not None:
            return True
    outcome = detail.get("outcome")
    if isinstance(outcome, str) and outcome in _AUDIT_FAILURE_OUTCOMES:
        return True
    return False


def _has_publishable_signal(
    rows: Mapping[str, Mapping[str, Any]],
    details: Mapping[str, Mapping[str, Any]],
) -> bool:
    for row in rows.values():
        if row.get("disposition") in {"deviation", "unknown"}:
            return True
        ref = row.get("details_ref")
        if is_text(ref) and _detail_has_failure_signal(details.get(ref)):
            return True
    return False


_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})


def _feedback_explicitly_enabled(env: Mapping[str, str]) -> bool:
    """Return True when the caller explicitly configured feedback env vars."""
    for name in (
        FEEDBACK_DIR_ENV,
        FEEDBACK_STATE_ROOT_ENV,
        FEEDBACK_RUN_ID_ENV,
        FEEDBACK_ATTEMPT_ID_ENV,
    ):
        value = env.get(name)
        if is_text(value) and value.strip():
            return True
    flag = env.get(FEEDBACK_ENABLE_ENV)
    return isinstance(flag, str) and flag.strip().lower() in _TRUTHY_FLAGS


def recorder_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    identity: tuple[str, str] | None = None,
    on_error: bool = False,
) -> FeedbackRecorder | None:
    """Build the recorder of this run, or ``None`` when feedback is off.

    A non-empty ``RESEARCH_FEEDBACK_OUT`` keeps the host-assigned single-run
    file and its existing detail format, and wins over ``RESEARCH_FEEDBACK_DIR``.
    An explicitly present-but-empty OUT is the historical off-switch.
    Direct-start 4-file inbox delivery is opt-in on normal healthy runs: it is
    created when any ``RESEARCH_FEEDBACK_*`` location/identity variable or
    ``ET_ENABLE_FEEDBACK=1`` is set, or when ``on_error=True`` captures a real
    error/deviation. ``RESEARCH_FEEDBACK_DISABLED`` turns everything off; the
    supervisor sets it for worker children so exactly one process ever writes.
    """
    env = os.environ if environ is None else environ
    disabled = env.get(FEEDBACK_DISABLED_ENV)
    if is_text(disabled) and disabled.strip():
        return None
    raw = env.get(FEEDBACK_OUT_ENV)
    run_id, attempt_id = identity or run_identity(env)
    root = state_root(env)
    if isinstance(raw, str) and raw.strip():
        pending_observations, _pending_details = (
            pending_paths(root, run_id, attempt_id) if root is not None else (None, None)
        )
        recorder: FeedbackRecorder = FeedbackRecorder(
            raw.strip(),
            run_id=run_id,
            attempt_id=attempt_id,
            pending_path=pending_observations,
            identity_lock_path=identity_lock_path(pending_observations),
        )
    elif FEEDBACK_OUT_ENV in env:
        # Explicitly disabled by the host: a blank OUT stays an off-switch.
        return None
    elif not on_error and not _feedback_explicitly_enabled(env):
        # Opt-in feedback inbox: skip heavy 4-file bundle on normal healthy runs.
        return None
    elif root is None:
        # No resolvable durable root: publish nothing, keep the business
        # return exactly as it was.
        return None
    else:
        pending_observations, _pending_details = pending_paths(
            root, run_id, attempt_id
        )
        recorder = DeliveryRecorder(
            pending_observations,
            run_id=run_id,
            attempt_id=attempt_id,
            inbox_dir=inbox_path(env),
            pending_path=root / "recovery" / pending_observations.name,
            identity_lock_path=identity_lock_path(pending_observations),
        )
    set_active_recorder(recorder)
    return recorder


_ACTIVE_RECORDER: FeedbackRecorder | None = None


def set_active_recorder(recorder: FeedbackRecorder | None) -> None:
    """Remember this process's recorder so a job can read its diagnostics."""
    global _ACTIVE_RECORDER
    _ACTIVE_RECORDER = recorder


def active_diagnostics() -> list[str]:
    """The incomplete diagnostics of this process's recorder, if any."""
    return list(_ACTIVE_RECORDER.diagnostics) if _ACTIVE_RECORDER is not None else []


def warn_incomplete_feedback(recorder: FeedbackRecorder | None) -> None:
    """Expose an incomplete sidecar on human CLI stderr only."""
    if recorder is not None and recorder.diagnostics:
        kind = recorder.diagnostics[-1].split(":")[-1]
        warn_optional_failure("et_feedback_incomplete", kind)


def active_recorder() -> FeedbackRecorder | None:
    return _ACTIVE_RECORDER
