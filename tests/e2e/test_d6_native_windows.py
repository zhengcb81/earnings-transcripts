"""D6 — native Windows semantics, exercised through real processes.

1. **Zero visible console windows** for the real CLI / worker / reader process
   trees (Win32 ``EnumWindows`` + descendant PID walk; the helper degrades to
   ``checked=False`` on POSIX so the same case still runs there).
2. **Hostile paths**: a directory containing ``#`` and ``%`` and exceeding the
   legacy 260-character limit still stores and re-reads a real original.
3. **Two real OS processes rotating the same diagnostic channel** concurrently:
   zero losses, zero duplicates, zero corrupt lines, zero orphan PIDs.
4. **Native error semantics** of the storage owner: a ``WinError 5`` target that
   is an existing *directory* is refused immediately through a symlink-safe
   ``lstat`` check, and a ``WinError 32`` sharing violation is retried boundedly
   before the same atomic replace succeeds.
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

from quality.anti_trick_gate_spec.compliance_rollover import (
    check_r04_multiprocess_rotation_race,
)
from quality.anti_trick_gate_spec.fixtures import assert_no_new_console_windows
from src.earnings_transcripts.storage.atomic_io import (
    replace_with_windows_retry,
)
from tests.e2e import support
from tests.e2e.world import World

TICKER = "ACME"
YEAR, QUARTER = 2026, 1


def _win32_error(errno_value: int, message: str, filename: str, winerror: int) -> OSError:
    """Build an ``OSError`` that explicitly carries a Win32 ``winerror``.

    CPython only auto-populates ``winerror`` on Windows, but the storage owner's
    retry contract keys on the attribute itself. Setting it explicitly lets the
    same bounded-retry semantics be asserted on every platform instead of
    silently degrading to "never retried" off Windows.
    """
    error = PermissionError(errno_value, message, filename)
    setattr(error, "winerror", winerror)
    return error

_ROTATION_WORKER = textwrap.dedent(
    """
    import json, logging, os, sys
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    from src.earnings_transcripts.observability.runtime_logging import rotating_file_handler

    target = Path(sys.argv[2])
    events = int(sys.argv[3])
    handler = rotating_file_handler(target, report=None, max_bytes=2048, backup_count=32)
    try:
        pid = os.getpid()
        for seq in range(events):
            payload = json.dumps({"pid": pid, "seq": seq, "pad": "d6" * 24}, ensure_ascii=True)
            handler.handle(logging.makeLogRecord({
                "name": "et-d6", "levelno": logging.INFO, "levelname": "INFO", "msg": payload,
            }))
    finally:
        handler.close()
    """
)


def test_d6_real_process_tree_creates_no_visible_console_window(world: World) -> None:
    world.serve_transcripts(TICKER, [(YEAR, QUARTER)])

    def _run_real_tree() -> list[tuple[str, int]]:
        outcomes: list[tuple[str, int]] = []
        batch = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}")
        outcomes.append(("scraper", batch.returncode))
        assert batch.returncode == 0, batch.stdout + batch.stderr

        audit = world.plain("transcript_audit.py", "--root", str(world.transcripts))
        outcomes.append(("transcript_audit", audit.returncode))
        assert audit.returncode == 0, audit.stdout + audit.stderr

        with support.reader_process(world.env) as reader:
            status, _body, _ctype = support.http_get(reader.base_url + "/")
            assert status == 200
        outcomes.append(("reader", 0))
        return outcomes

    report = assert_no_new_console_windows(_run_real_tree)
    assert report["new_visible_windows"] == 0
    assert report["result"] == [("scraper", 0), ("transcript_audit", 0), ("reader", 0)]
    if sys.platform == "win32":
        assert report["checked"] is True
        assert report["polls"] > 0


def test_d6_hostile_long_path_with_fragment_characters_stores_the_original(
    tmp_path: Path,
) -> None:
    """A ``#``/``%`` directory past the 260-character limit still stores an original."""
    import yaml

    from src.earnings_transcripts.observability.runtime_scope import storage_path

    deep = tmp_path
    segment = "d6-%#-" + "x" * 44
    while len(str(deep)) < 290:
        deep = deep / segment
    assert len(str(deep)) > 260
    assert "#" in str(deep) and "%" in str(deep)
    storage_path(deep).mkdir(parents=True, exist_ok=True)

    hostile = World(tmp_path / "workspace")
    try:
        config = yaml.safe_load(hostile.config_path.read_text(encoding="utf-8"))
        config["paths"]["transcripts_dir"] = str(deep)
        hostile.config_path.write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        hostile.serve_transcripts(TICKER, [(YEAR, QUARTER)])
        result = hostile.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}")
        assert result.returncode == 0, result.stdout + result.stderr

        stored = storage_path(deep / TICKER / f"{TICKER}_Q{QUARTER}_{YEAR}_earnings_call.txt")
        assert stored.is_file(), (
            f"no original under the hostile path: {result.stdout}\n{result.stderr}"
        )
        assert len(str(stored)) > 260
        assert "Chief Executive Officer" in stored.read_text(encoding="utf-8")
        assert storage_path(
            deep / TICKER / f"{TICKER}_Q{QUARTER}_{YEAR}_earnings_call.receipt.json"
        ).is_file()
        assert storage_path(deep / "run_manifest.json").is_file()

        # A real second run against the same hostile path must never duplicate
        # or rewrite the stored original and its receipt.
        before = stored.read_bytes()
        before_receipt = storage_path(
            deep / TICKER / f"{TICKER}_Q{QUARTER}_{YEAR}_earnings_call.receipt.json"
        ).read_bytes()
        again = hostile.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}")
        assert again.returncode == 0, again.stdout + again.stderr
        assert stored.read_bytes() == before
        assert storage_path(
            deep / TICKER / f"{TICKER}_Q{QUARTER}_{YEAR}_earnings_call.receipt.json"
        ).read_bytes() == before_receipt
        assert len(list(storage_path(deep / TICKER).glob("*_earnings_call.txt"))) == 1
    finally:
        hostile.close()


def test_d6_dual_os_process_rotation_of_the_diagnostic_channel_loses_nothing(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    def _worker(_idx: int, target_dir: Path, events: int) -> list[str]:
        return [
            sys.executable,
            "-B",
            "-c",
            _ROTATION_WORKER,
            str(support.REPO_ROOT),
            str(target_dir / "runtime_errors.log"),
            str(events),
        ]

    report = check_r04_multiprocess_rotation_race(
        _worker,
        log_dir,
        workers=2,
        events_per_worker=160,
        min_rotations=5,
        timeout_s=180,
    )
    assert report["passed"] is True
    assert report["records"] == 320
    assert report["distinct_pids"] == 2
    assert report["archive_files"] >= 5

    # The production cold-read path recovers every event from the whole family.
    records = support.log_family_records(log_dir / "r04")
    assert len(records) == 320
    keys = {(record["pid"], record["seq"]) for record in records}
    assert len(keys) == 320, "concurrent rotation duplicated or dropped events"
    assert len({record["pid"] for record in records}) == 2


def test_d6_directory_target_is_refused_through_a_symlink_safe_lstat_check(
    tmp_path: Path,
) -> None:
    """A ``WinError 5`` target that is a real directory is refused immediately."""
    directory = tmp_path / "target-is-a-directory"
    directory.mkdir()
    source = tmp_path / "staged.tmp"
    source.write_bytes(b"payload")

    attempts: list[int] = []
    sleeps: list[float] = []

    def _denied(_src, _dst):
        attempts.append(1)
        raise _win32_error(13, "Access is denied", str(_dst), 5)

    with pytest.raises(OSError):
        replace_with_windows_retry(
            source,
            directory,
            replace_fn=_denied,
            sleep_fn=sleeps.append,
        )
    assert len(attempts) == 1, "a directory target must not be retried"
    assert sleeps == [], "a directory target must not consume retry backoff"
    assert directory.is_dir()


def test_d6_sharing_violation_is_retried_until_the_replace_succeeds(tmp_path: Path) -> None:
    """A bounded ``WinError 32`` retry publishes the payload exactly once."""
    target = tmp_path / "original.txt"
    target.write_bytes(b"old")
    source = tmp_path / "staged.tmp"
    source.write_bytes(b"new")

    calls: list[int] = []
    sleeps: list[float] = []

    def _contended(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise _win32_error(13, "sharing violation", str(dst), 32)
        os.replace(src, dst)

    replace_with_windows_retry(
        source,
        target,
        replace_fn=_contended,
        sleep_fn=sleeps.append,
        max_attempts=8,
    )
    assert len(calls) == 3
    assert sleeps == [0.01, 0.02]
    assert target.read_bytes() == b"new"
    assert not source.exists()


def test_d6_unbounded_conflict_stops_at_the_attempt_ceiling(tmp_path: Path) -> None:
    """A permanently contended target fails after the bounded ceiling, never loops."""
    target = tmp_path / "original.txt"
    target.write_bytes(b"old")
    source = tmp_path / "staged.tmp"
    source.write_bytes(b"new")
    calls: list[int] = []

    def _always_contended(_src, dst):
        calls.append(1)
        raise _win32_error(13, "sharing violation", str(dst), 32)

    with pytest.raises(OSError):
        replace_with_windows_retry(
            source, target, replace_fn=_always_contended, sleep_fn=lambda _s: None, max_attempts=4
        )
    assert len(calls) == 4
    assert target.read_bytes() == b"old"
    assert source.read_bytes() == b"new"
