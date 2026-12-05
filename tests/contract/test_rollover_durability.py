"""Rotation and persistence durability contracts R01-R05.

The suite binds this repository's own diagnostic writer, not a stand-in: every
case writes through ``runtime_logging.rotating_file_handler`` and cold-reads the
bytes that survive on disk.  Offline only; no provider is contacted.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.observability import runtime_logging as rl  # noqa: E402


def _open_log(path: Path, *, max_bytes: int, backup_count: int = 2) -> tuple[logging.Logger, object, list[str]]:
    reports: list[str] = []
    handler = rl.rotating_file_handler(
        Path(path),
        report=lambda kind, error: reports.append(kind),
        max_bytes=max_bytes,
        backup_count=backup_count,
    )
    logger = logging.getLogger(f"et-durability-{abs(hash(str(path)))}-{max_bytes}-{backup_count}")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return logger, handler, reports


def _close(logger: logging.Logger, handler) -> None:
    logger.removeHandler(handler)
    handler.close()


def _segments(path: Path) -> list[Path]:
    """The active file plus every cold-readable segment beside it."""
    path = Path(path)
    beside = sorted(path.parent.glob(path.name + ".*"))
    return [path, *[item for item in beside if not item.name.endswith(".lock")]]


def _cold_text(path: Path) -> str:
    return "".join(item.read_text(encoding="utf-8") for item in _segments(path) if item.is_file())


def _rotate(logger: logging.Logger, count: int, prefix: str) -> None:
    for index in range(count):
        logger.error("%s-%03d", prefix, index)


def test_r01_shared_read_lock_never_loses_the_current_event(tmp_path):
    log = tmp_path / "logs" / "runtime_errors.log"
    log.parent.mkdir(parents=True)
    log.write_text("x" * 900 + "\n", encoding="utf-8")

    logger, handler, reports = _open_log(log, max_bytes=1000)
    try:
        with log.open("rb") as reader:
            logger.error("sentinel_under_read_lock")
            assert not reader.closed
        # Releasing the reader must let the deferred rollover finish.
        logger.error("after_release")
    finally:
        _close(logger, handler)

    text = _cold_text(log)
    assert text.count("sentinel_under_read_lock") == 1
    assert text.count("after_release") == 1
    # A held reader may defer the rotation, but never lose or fail the write.
    assert "et_log_write_failed" not in reports


def test_r02_permanent_failure_is_reported_once_not_per_write(tmp_path):
    occupied = tmp_path / "runtime_errors.log"
    occupied.mkdir()  # a directory where the log file must be: permanently unwritable

    logger, handler, reports = _open_log(occupied, max_bytes=1024)
    try:
        _rotate(logger, 5, "doomed")
    finally:
        _close(logger, handler)

    assert reports.count("et_log_write_failed") == 1
    assert arranged_once(reports)


def arranged_once(reports: list[str]) -> bool:
    """A transient or permanent fault warns once per kind rather than per write."""
    return len(reports) == len(set(reports))


def test_r03_sync_durability_and_unterminated_line_recovery(tmp_path, monkeypatch):
    log = tmp_path / "logs" / "runtime_errors.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"half":"line"')  # interrupted writer, no newline

    synced: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(rl.os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])

    logger, handler, reports = _open_log(log, max_bytes=1 << 20)
    try:
        logger.error(json.dumps({"event": "complete_event"}))
    finally:
        _close(logger, handler)

    raw = log.read_bytes()
    assert raw.startswith(b'{"half":"line"')
    tail = raw[len(b'{"half":"line"'):]
    assert tail.startswith(b"\n"), "the fragment must be closed, never overwritten"
    newest = [line for line in tail.splitlines() if line.strip()][-1]
    assert json.loads(newest.decode("utf-8")) == {"event": "complete_event"}
    assert synced, "every flush must reach os.fsync"
    assert "et_log_sync_failed" not in reports


_WORKER = textwrap.dedent(
    """
    import json, logging, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from src.earnings_transcripts.observability.runtime_logging import rotating_file_handler
    target, label = Path(sys.argv[2]), sys.argv[3]
    events, max_bytes, backup_count = int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6])
    handler = rotating_file_handler(target, report=None, max_bytes=max_bytes, backup_count=backup_count)
    logger = logging.getLogger("et-r04-" + label)
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    for seq in range(events):
        logger.info(json.dumps({"label": label, "seq": seq}))
    handler.close()
    """
)


def test_r04_two_real_os_processes_rotate_without_loss_or_duplication(tmp_path):
    log = tmp_path / "logs" / "runtime_errors.log"
    log.parent.mkdir(parents=True)
    cross_platform = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    workers = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", _WORKER, str(ROOT), str(log), label, "200", "2048", "8"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, creationflags=cross_platform,
        )
        for label in ("alpha", "beta")
    ]
    try:
        finished = [worker.communicate(timeout=180) for worker in workers]
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
    for worker, (_, errors) in zip(workers, finished):
        assert worker.returncode == 0, errors

    records = [
        json.loads(line)
        for item in _segments(log)
        if item.is_file()
        for line in item.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    keys = [(record["label"], record["seq"]) for record in records]
    assert len(keys) == 400, "no event may be lost across a concurrent rollover"
    assert len(set(keys)) == 400, "no event may be duplicated or torn"
    archives = [item for item in _segments(log)[1:] if item.name.rsplit(".", 1)[-1].isdigit()]
    assert len(archives) >= 5, "the race must actually cross several rotations"


def test_r05_unwritable_diagnostic_directories_keep_the_machine_contract(tmp_path):
    occupied = tmp_path / "state-tree"
    occupied.write_bytes(b"occupied")  # a file where the state directory must be
    entry = str(ROOT / "tools" / "feedback_owner.py")
    arguments = ["runtime-history", "--run-id", "r05-run", "--attempt-id", "r05-attempt"]

    def invoke(state_root: Path) -> subprocess.CompletedProcess:
        environment = dict(os.environ, RESEARCH_FEEDBACK_STATE_ROOT=str(state_root))
        return subprocess.run(
            [sys.executable, "-B", entry, *arguments],
            capture_output=True, text=True, timeout=180, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=environment, cwd=str(ROOT),
        )

    healthy = invoke(tmp_path / "healthy-state")
    blocked = invoke(occupied / "state")

    # R05: the exit code is unchanged and stdout stays a parseable machine
    # protocol even when both diagnostic directories are unwritable. The status
    # itself may legitimately differ (an unreachable store is reported as such,
    # not as an absent one), so parity is asserted on the contract.
    assert blocked.returncode == healthy.returncode
    assert json.loads(blocked.stdout)["events"] == json.loads(healthy.stdout)["events"]
    assert json.loads(blocked.stdout)["status"] in {"absent", "unavailable"}
    assert "Traceback" not in blocked.stderr
    assert "Traceback" not in healthy.stderr
