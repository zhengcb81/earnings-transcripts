"""Rotation and persistence durability contracts R01-R05.

Binds ET's production ``runtime_logging.rotating_file_handler`` and real ET CLI
subprocesses directly to the canonical ``compliance_rollover.assert_rollover_durability``
suite (real Win32 ``CreateFileW`` shared read locks, transient vs permanent fault
separation, ``os.fsync`` + torn-JSONL recovery, multi-OS-process rotation race,
and dual-readonly subprocess resilience), plus dedicated regressions for archive
preservation under read locks and ``ENOSPC`` warning deduplication.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

from quality.anti_trick_gate_spec.compliance_rollover import (
    _shared_read_lock,
    assert_rollover_durability,
)
from src.earnings_transcripts.observability import runtime_logging as rl

ROOT = Path(__file__).resolve().parents[2]

_R04_WORKER = textwrap.dedent(
    """
    import json, logging, os, sys
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    from src.earnings_transcripts.observability.runtime_logging import rotating_file_handler

    target = Path(sys.argv[2])
    events = int(sys.argv[3])
    max_bytes = int(sys.argv[4])
    backup_count = int(sys.argv[5])
    handler = rotating_file_handler(
        target, report=None, max_bytes=max_bytes, backup_count=backup_count,
    )
    try:
        pid = os.getpid()
        for seq in range(events):
            payload = json.dumps({"pid": pid, "seq": seq, "pad": "r" * 48}, ensure_ascii=True)
            record = logging.makeLogRecord(
                {"name": "et-r04", "levelno": logging.INFO, "levelname": "INFO", "msg": payload}
            )
            handler.handle(record)
    finally:
        handler.close()
    """
)


def _prepare_audit_corpus(base: Path) -> tuple[Path, Path]:
    """Create two real ET transcript dirs: one valid (rc=0) and one corrupt (rc=1)."""
    valid_dir = base / "audit_valid" / "ACME"
    valid_dir.mkdir(parents=True)
    header = (
        "=" * 70 + "\n"
        "Earnings Call Transcript\n"
        "Ticker: ACME\n"
        "Quarter: Q1 2026\n"
        "Source: motley_fool\n"
        "URL: https://www.fool.com/earnings/call-transcripts/2026/04/01/acme-q1-2026/\n"
        + "=" * 70 + "\n\n"
        "Prepared remarks from the quarterly call.\n"
    )
    (valid_dir / "ACME_Q1_2026_earnings_call.txt").write_text(header, encoding="utf-8")

    corrupt_dir = base / "audit_corrupt" / "ACME"
    corrupt_dir.mkdir(parents=True)
    # Invalid UTF-8 bytes trigger a real named `corrupt` audit failure (rc=1).
    (corrupt_dir / "ACME_Q1_2026_earnings_call.txt").write_bytes(b"\xff\xfe corrupt original")
    return valid_dir.parent, corrupt_dir.parent


def test_canonical_r01_through_r05_rollover_durability(tmp_path: Path) -> None:
    opened_handlers: list[logging.Handler] = []

    def writer_factory(log_path: Path, max_bytes: int):
        handler = rl.rotating_file_handler(
            log_path,
            report=rl._warn_on_stderr,
            max_bytes=max_bytes,
            backup_count=2,
        )
        opened_handlers.append(handler)

        def write(payload: dict) -> bool:
            record = logging.makeLogRecord(
                {
                    "name": "et-durability",
                    "levelno": logging.ERROR,
                    "levelname": "ERROR",
                    "msg": json.dumps(payload, ensure_ascii=True),
                }
            )
            handler.handle(record)
            return not handler.failed

        return write

    def worker_cmd_factory(_worker_idx: int, log_dir: Path, events_per_worker: int) -> list[str]:
        return [
            sys.executable,
            "-B",
            "-c",
            _R04_WORKER,
            str(ROOT),
            str(log_dir / "runtime.jsonl"),
            str(events_per_worker),
            "2048",
            "32",
        ]

    valid_root, corrupt_root = _prepare_audit_corpus(tmp_path)
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"RESEARCH_FEEDBACK_OUT", "RESEARCH_FEEDBACK_DISABLED"}
    }
    base_env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        RESEARCH_FEEDBACK_RUN_ID="r05-durability-run",
        RESEARCH_FEEDBACK_ATTEMPT_ID="r05-durability-attempt",
    )

    try:
        report = assert_rollover_durability(
            writer_factory=writer_factory,
            worker_cmd_factory=worker_cmd_factory,
            r05_success_cmd=[
                sys.executable, "-B", str(ROOT / "transcript_audit.py"), "--root", str(valid_root),
            ],
            r05_failure_cmd=[
                sys.executable, "-B", str(ROOT / "transcript_audit.py"), "--root", str(corrupt_root),
            ],
            r05_primary_env_var="RESEARCH_FEEDBACK_STATE_ROOT",
            r05_fallback_env_var="RESEARCH_FEEDBACK_DIR",
            r05_base_env=base_env,
            r05_cwd=ROOT,
            r05_stderr_mode="human",
            work_dir=tmp_path / "suite",
            max_bytes=2048,
            workers=2,
            events_per_worker=200,
            min_rotations=5,
        )
    finally:
        for handler in opened_handlers:
            handler.close()

    assert report["passed"] is True
    scenarios = report["scenarios"]
    assert isinstance(scenarios, dict)
    assert scenarios["R05"]["success_exit_code"] == 0
    assert scenarios["R05"]["failure_exit_code"] == 1


def test_shift_archives_preserves_all_archives_under_shared_read_lock(tmp_path: Path) -> None:
    """When backupCount > 2 and active is read-locked, zero archives may be shifted or deleted."""
    log = tmp_path / "logs" / "runtime.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"seed": "a" * 300}) + "\n", encoding="utf-8")

    expected_archives: dict[Path, str] = {}
    for index in range(1, 5):
        archive = log.with_name(f"{log.name}.{index}")
        content = json.dumps({"archive": index}) + "\n"
        archive.write_text(content, encoding="utf-8")
        expected_archives[archive] = content

    reports: list[tuple[str, str]] = []
    handler = rl.rotating_file_handler(
        log,
        report=lambda kind, err: reports.append((kind, type(err).__name__)),
        max_bytes=256,
        backup_count=4,
    )
    try:
        with _shared_read_lock(log):
            for seq in range(3):
                record = logging.makeLogRecord(
                    {
                        "name": "et-archive-lock",
                        "levelno": logging.ERROR,
                        "levelname": "ERROR",
                        "msg": json.dumps({"event": f"locked-{seq}", "pad": "x" * 120}),
                    }
                )
                handler.handle(record)
        if sys.platform == "win32":
            for archive, content in expected_archives.items():
                assert archive.is_file(), f"archive deleted under read lock: {archive.name}"
                assert archive.read_text(encoding="utf-8") == content, (
                    f"archive shifted/corrupted under read lock: {archive.name}"
                )
            assert reports == [("et_log_rotation_deferred", "PermissionError")]
        # Verify all 3 locked events survived in active or rotated files.
        all_text = "".join(
            p.read_text(encoding="utf-8")
            for p in sorted(log.parent.iterdir())
            if p.is_file() and not p.name.endswith(".lock")
        )
        for seq in range(3):
            assert all_text.count(f"locked-{seq}") == 1
    finally:
        handler.close()


def test_permanent_enospc_rollover_fault_deduplicates_warnings_and_preserves_archives(
    tmp_path: Path,
) -> None:
    """5 writes crossing maxBytes under ENOSPC emit at most 1 permanent warning and touch 0 archives."""
    log = tmp_path / "logs" / "runtime.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"seed": "b" * 300}) + "\n", encoding="utf-8")

    expected_archives: dict[Path, str] = {}
    for index in range(1, 5):
        archive = log.with_name(f"{log.name}.{index}")
        content = json.dumps({"archive": index}) + "\n"
        archive.write_text(content, encoding="utf-8")
        expected_archives[archive] = content

    reports: list[tuple[str, str]] = []
    handler = rl.rotating_file_handler(
        log,
        report=lambda kind, err: reports.append((kind, type(err).__name__)),
        max_bytes=256,
        backup_count=4,
    )
    try:
        with patch("os.replace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            for seq in range(5):
                record = logging.makeLogRecord(
                    {
                        "name": "et-enospc",
                        "levelno": logging.ERROR,
                        "levelname": "ERROR",
                        "msg": json.dumps({"event": f"enospc-{seq}", "pad": "z" * 120}),
                    }
                )
                handler.handle(record)
    finally:
        handler.close()

    assert len(reports) == 1
    assert reports[0] == ("et_log_rotation_failed", "OSError")
    for archive, content in expected_archives.items():
        assert archive.is_file()
        assert archive.read_text(encoding="utf-8") == content
