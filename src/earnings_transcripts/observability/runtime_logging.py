"""Credential-safe local diagnostics shared by ET's runtime entries."""

from __future__ import annotations

import argparse
import atexit
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
from time import monotonic, sleep
from typing import Any, Mapping, NoReturn

from ..storage.lock import SingleInstanceLock
from .retrieval_diagnostics import exception_trace
from .runtime_scope import (
    OWNER, redact_diagnostic_tree, redact_text, run_identity, safe_public_word,
    source_fingerprint, state_root, storage_path,
)

_ROTATION_BYTES = 2 * 1024 * 1024
# A sibling writer holds the lock through its fsync and rename, and a writer
# that gives up here drops the record. The wait therefore outlasts a loaded
# machine's transaction (the reviewed floor is two seconds) instead of timing
# out on it.
_LOCK_SECONDS = 10.0
FailureReporter = Callable[[str, BaseException], None]


@dataclass
class EntryDiagnostics:
    entry: str
    identity: tuple[str, str] = field(default_factory=run_identity)
    stage: str = "argument-parsing"
    entry_source_sha256: str | None = None
    machine_stderr: bool = False
    warnings: set[tuple[str, str]] = field(default_factory=set)
    published_warnings: set[tuple[str, str]] = field(default_factory=set)
    handlers: list[logging.Handler] = field(default_factory=list)

    def begin(self, stage: str, *, persist: bool = True) -> None:
        """Record actual work, leaving legitimate read-only modes alone."""
        self.stage = stage
        if persist:
            self.record("invocation_started", {"entry": self.entry, "stage": self.stage})

    def record(self, event: str, facts: Mapping[str, object]) -> dict[str, object]:
        annotated = dict(facts)
        if self.entry_source_sha256 is not None:
            annotated["entry_source_sha256"] = self.entry_source_sha256
        record_local_failure(event, annotated, identity=self.identity, report=self.write_failed)
        return annotated

    def write_failed(self, kind: str, error: BaseException) -> None:
        self.warnings.add((kind, type(error).__name__))

    def flush_warnings(self) -> None:
        for kind, exception_type in sorted(self.warnings - self.published_warnings):
            warn_optional_failure(kind, exception_type)
        self.published_warnings.update(self.warnings)


@contextmanager
def track_entry(entry: str, source: str) -> Iterator[EntryDiagnostics]:
    root = logging.getLogger()
    previous_level = root.level
    diagnostics = EntryDiagnostics(entry, entry_source_sha256=source_fingerprint(source))
    try:
        yield diagnostics
    finally:
        for handler in diagnostics.handlers:
            root.removeHandler(handler)
            handler.close()
        if diagnostics.handlers:
            root.setLevel(previous_level)


class DiagnosticArgumentParser(argparse.ArgumentParser):
    """Preserve native usage output without echoing credential-shaped tokens."""

    def error(self, message: str) -> NoReturn:
        super().error(redact_text(message))


def warn_optional_failure(kind: str, exception_type: str) -> None:
    """Warn on human stderr without exposing paths or exception text."""
    if sys.stderr is None:
        return
    try:
        sys.stderr.write(f"warning: {kind} ({exception_type})\n")
    except (OSError, ValueError):
        return


def _warn_on_stderr(kind: str, error: BaseException) -> None:
    warn_optional_failure(kind, type(error).__name__)


class SafeFormatter(logging.Formatter):
    """Keep ordinary messages and structural trace facts, omitting exception values."""

    def format(self, record: logging.LogRecord) -> str:
        safe = copy(record)
        safe.exc_text = None
        return redact_text(super().format(safe))

    def formatException(self, ei) -> str:
        return json.dumps(exception_trace(ei[1]), ensure_ascii=True) if ei[1] is not None else ""


@contextmanager
def _write_lock(path: Path) -> Iterator[None]:
    lock = SingleInstanceLock(path.with_suffix(".lock"))
    deadline = monotonic() + _LOCK_SECONDS
    try:
        while True:
            acquired, _ = lock.acquire()
            if acquired:
                break
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("ET diagnostic writer lock busy")
            sleep(min(0.02, remaining))
        yield
    finally:
        lock.release()
        atexit.unregister(lock.release)


def log_segments(active: Path) -> tuple[Path, Path, Path, Path]:
    """Read established archives and the recoverable segment of an interrupted rollover."""
    return (
        active.with_name(active.name + ".2"),
        active.with_name(active.name + ".rotate"),
        active.with_name(active.name + ".1"),
        active,
    )


# Windows sharing/access/lock violations and POSIX lock contention that may
# defer rollover temporarily without classifying the log store permanently broken.
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
_TRANSIENT_ERRNOS = frozenset(
    code
    for code in (
        errno.EAGAIN,
        errno.EACCES,
        errno.EBUSY,
        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
    )
)


def _is_transient_rollover_error(error: OSError) -> bool:
    """Distinguish transient lock contention from permanent storage faults (ENOSPC/EROFS)."""
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in _TRANSIENT_WINERRORS
    return error.errno in _TRANSIENT_ERRNOS


class _OwnerFileHandler(RotatingFileHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.failed: bool = False
        self.report: FailureReporter | None = None
        self._reported_kinds: set[str] = set()
        self._tail_checked: bool = False

    def _report_once(self, kind: str, error: BaseException) -> None:
        if self.report is None or kind in self._reported_kinds:
            return
        self._reported_kinds.add(kind)
        self.report(kind, error)

    def _report_rollover_error(self, error: OSError) -> None:
        kind = (
            "et_log_rotation_deferred"
            if _is_transient_rollover_error(error)
            else "et_log_rotation_failed"
        )
        self._report_once(kind, error)

    def _clear_rollover_warnings(self) -> None:
        self._reported_kinds.discard("et_log_rotation_deferred")
        self._reported_kinds.discard("et_log_rotation_failed")

    def doRollover(self) -> None:
        if self.stream is not None:
            self.stream.close()
            setattr(self, "stream", None)
        if self.backupCount <= 0:
            return
        if self.backupCount > 2:
            self._shift_archives()
            return
        oldest, pending, newest, active = log_segments(Path(self.baseFilename))
        try:
            # Recover a prior interruption before beginning another rollover.
            # An existing newest means the active file already moved into place.
            if pending.exists():
                os.replace(pending, oldest if newest.exists() else newest)
            if newest.exists():
                os.replace(newest, pending)
            try:
                os.replace(active, newest)
            except OSError:
                if pending.exists():
                    try:
                        os.replace(pending, newest)
                    except OSError as rollback_error:
                        self._report_rollover_error(rollback_error)
                raise
            # Prune the oldest archive only after the active file is safe.
            # A refused replace leaves both older segments readable.
            if pending.exists():
                os.replace(pending, oldest)
        except OSError as error:
            self._report_rollover_error(error)
            return
        self._clear_rollover_warnings()

    def _next_staging_path(self, active: Path) -> Path:
        index = 1
        while True:
            candidate = active.with_name(f"{active.name}.rotating.{index}")
            if not candidate.exists():
                return candidate
            index += 1

    def _shift_archives(self) -> None:
        """Retain every archive a long-running writer is configured to keep.

        Move the active file to a staging name FIRST. Only after that move
        succeeds are older archives (.backupCount-1 -> .backupCount ... .1 -> .2)
        shifted and staging promoted to .1. Under a shared read lock or storage
        fault on the active file, zero existing archives are deleted or shifted.
        """
        active = Path(self.baseFilename)
        if not active.exists():
            return
        staging = self._next_staging_path(active)
        try:
            os.replace(active, staging)
        except OSError as error:
            self._report_rollover_error(error)
            return
        try:
            for index in range(self.backupCount - 1, 0, -1):
                source = active.with_name(f"{active.name}.{index}")
                if source.exists():
                    os.replace(source, active.with_name(f"{active.name}.{index + 1}"))
            os.replace(staging, active.with_name(active.name + ".1"))
        except OSError as error:
            if staging.exists() and not active.exists():
                try:
                    os.replace(staging, active)
                except OSError as rollback_error:
                    self._report_rollover_error(rollback_error)
            self._report_rollover_error(error)
            return
        self._clear_rollover_warnings()

    def _open(self):
        """Never glue the next record onto an interrupted fragment."""
        if self._tail_checked:
            return super()._open()
        self._tail_checked = True
        base = Path(self.baseFilename)
        try:
            if base.is_file() and base.stat().st_size:
                with base.open("rb") as existing:
                    existing.seek(-1, os.SEEK_END)
                    unterminated = existing.read(1) != b"\n"
                if unterminated:
                    with base.open("ab") as repair:
                        repair.write(b"\n")
                        repair.flush()
                        os.fsync(repair.fileno())
        except OSError as error:
            self._report_once("et_log_recovery_failed", error)
        return super()._open()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with _write_lock(Path(self.baseFilename)):
                try:
                    super().emit(record)
                    self._sync()
                finally:
                    # An open stream would prevent a sibling Windows writer
                    # from renaming this file after taking the same lock.
                    self.close()
        except (OSError, RuntimeError, TypeError, ValueError):
            self.handleError(record)

    def _sync(self) -> None:
        """Make one record durable before the shared lock is released."""
        stream = self.stream
        if stream is None:
            return
        try:
            os.fsync(stream.fileno())
        except (OSError, ValueError) as error:
            self._report_once("et_log_sync_failed", error)

    def handleError(self, record: logging.LogRecord) -> None:
        error = sys.exc_info()[1]
        if error is not None and not self.failed:
            self._report_once("et_log_write_failed", error)
        self.failed = True


def rotating_file_handler(
    path: Path, *, report: FailureReporter | None, max_bytes: int = _ROTATION_BYTES,
    backup_count: int = 2,
) -> _OwnerFileHandler:
    path = storage_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = _OwnerFileHandler(
        path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8",
        delay=True, errors="backslashreplace",
    )
    handler.report = report
    return handler


def configure_run_logging(
    settings: Mapping[str, object], path: Path | None = None, *,
    runtime: EntryDiagnostics | None = None,
) -> logging.Logger:
    """Route ET modules through one scoped formatter and file transaction."""
    root = logging.getLogger()
    fmt = settings.get("format")
    formatter = SafeFormatter(fmt if isinstance(fmt, str) else "%(asctime)s [%(levelname)s] %(message)s")
    if (runtime is None and root.handlers) or (runtime is not None and runtime.handlers):
        return root
    root.setLevel(getattr(logging, str(settings.get("level", "INFO")).upper(), logging.INFO))
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    handlers: list[logging.Handler] = [stream]
    report = runtime.write_failed if runtime is not None else _warn_on_stderr
    if path is not None:
        try:
            file = rotating_file_handler(path, report=report)
            file.setFormatter(formatter)
            handlers.append(file)
        except (OSError, ValueError) as error:
            report("et_log_setup_failed", error)
    for handler in handlers:
        root.addHandler(handler)
    if runtime is not None:
        runtime.handlers.extend(handlers)
    return root


def append_failure(
    path: Path, payload: Mapping[str, object], *, report: FailureReporter | None = None,
) -> bool:
    """Persist one diagnostic using the same transaction as text log writers."""
    try:
        with closing(rotating_file_handler(path, report=report)) as handler:
            handler.handle(logging.makeLogRecord({
                "name": OWNER, "levelno": logging.ERROR, "levelname": "ERROR",
                "msg": json.dumps(redact_diagnostic_tree(dict(payload)), ensure_ascii=True),
            }))
            return not handler.failed
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        if report is not None:
            report("et_log_write_failed", error)
        return False


def record_local_failure(
    event: str, facts: Mapping[str, object], *, identity: tuple[str, str] | None = None,
    report: FailureReporter | None = None,
) -> bool:
    """Persist owner facts independently of F4 delivery."""
    root = state_root()
    if root is None:
        if report is not None:
            report("et_log_root_unavailable", OSError("no resolved ET state root"))
        return False
    run_id, attempt_id = identity or run_identity()
    return append_failure(root / "logs" / "runtime_errors.log", {
        "at": datetime.now(timezone.utc).isoformat(),
        "owner": OWNER,
        "run_id": safe_public_word(run_id, fallback="run"),
        "attempt_id": safe_public_word(attempt_id, fallback="attempt"),
        "event": event,
        "facts": dict(facts),
    }, report=report)
