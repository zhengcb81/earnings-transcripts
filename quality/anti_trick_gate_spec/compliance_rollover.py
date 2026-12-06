"""Unified physical rollover & persistence durability compliance suite R01..R05 (spec v2.0.0)."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager, redirect_stderr
import ctypes
import errno
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from .fixtures import (
    DualReadonlyFaultResult,
    create_readonly_dir_blocker,
    remove_readonly_dir_blocker,
    run_dual_readonly_fault,
    run_multiprocess_rotation_race,
)

SCHEMA = "s6-rollover-durability/1"


@contextmanager
def _shared_read_lock(path: Path):
    """Hold a real Windows shared-read handle (no FILE_SHARE_DELETE) or POSIX read fd."""
    target = Path(path).resolve()
    if sys.platform == "win32":
        from ctypes import wintypes

        GENERIC_READ = 0x80000000
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x00000080
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateFileW(
            str(target),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not handle or handle == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(f"CreateFileW failed for shared read lock on {target}: WinError {err}")
        try:
            yield handle
        finally:
            kernel32.CloseHandle(handle)
    else:
        with target.open("rb") as stream:
            yield stream


def _cold_read_log_family(log_path: Path) -> tuple[list[dict], list[str], list[str]]:
    """Cold-read primary log_path and all rotated archive siblings (excluding .lock)."""
    parent = log_path.parent
    prefix = log_path.name
    records: list[dict] = []
    archives: list[str] = []
    corrupt: list[str] = []

    if not parent.is_dir():
        return records, archives, corrupt

    candidates = []
    for entry in sorted(parent.iterdir()):
        if not entry.is_file() or entry.name.endswith(".lock"):
            continue
        if entry.name == prefix:
            candidates.append(entry)
        elif entry.name.startswith(prefix + "."):
            archives.append(entry.name)
            candidates.append(entry)

    for file in candidates:
        text = file.read_text(encoding="utf-8", errors="replace")
        for line_no, raw in enumerate(text.splitlines(), 1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt.append(f"{file.name}:{line_no}")
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records, sorted(archives), corrupt


def _count_sentinel(records: list[dict], sentinel: str) -> int:
    count = 0
    for rec in records:
        if sentinel in json.dumps(rec, ensure_ascii=True):
            count += 1
    return count


def check_r01_windows_shared_read_lock(
    writer_factory: Callable[[Path, int], Callable[[dict], object]],
    work_dir: Path,
    *,
    max_bytes: int = 2048,
    sentinel: str = "sentinel_under_read_lock",
) -> dict[str, object]:
    """R01: Under a real Windows shared read lock, rollover never drops the current event."""
    r01_dir = Path(work_dir).resolve() / "r01"
    r01_dir.mkdir(parents=True, exist_ok=True)
    log_path = r01_dir / "runtime.jsonl"
    writer = writer_factory(log_path, max_bytes)

    # Warm up until the next write crosses max_bytes
    seq = 0
    while not log_path.exists() or log_path.stat().st_size < max(64, max_bytes - 220):
        seq += 1
        writer({"event": "warmup", "seq": seq, "pad": "w" * 180})
        if seq > 200:
            raise AssertionError("R01 failed to grow log file near max_bytes during warmup")

    try:
        with _shared_read_lock(log_path):
            writer({"event": sentinel, "seq": "r01-sentinel", "pad": "s" * 300})
    except PermissionError as exc:
        raise AssertionError(f"R01 raised uncaught PermissionError under shared read lock: {exc}") from exc

    records, _, _ = _cold_read_log_family(log_path)
    sentinel_count = _count_sentinel(records, sentinel)
    if sentinel_count != 1:
        raise AssertionError(
            f"R01 expected {sentinel!r} to exist exactly once after read-lock write, found {sentinel_count}"
        )

    # After unlocking, a subsequent crossing write must complete delayed rotation
    after_sentinel = "sentinel_after_unlock"
    writer({"event": after_sentinel, "seq": "r01-after", "pad": "a" * max(300, max_bytes // 2)})
    records_after, archives_after, _ = _cold_read_log_family(log_path)
    if _count_sentinel(records_after, sentinel) != 1:
        raise AssertionError("R01 lost original sentinel during delayed rotation after unlock")
    if _count_sentinel(records_after, after_sentinel) != 1:
        raise AssertionError("R01 lost post-unlock event during delayed rotation")
    if not archives_after:
        raise AssertionError("R01 delayed rotation did not produce a rotated archive file after unlock")

    return {
        "scenario": "R01",
        "passed": True,
        "sentinel_count": 1,
        "archive_files": archives_after,
    }


def check_r02_transient_vs_permanent_error(
    writer_factory: Callable[[Path, int], Callable[[dict], object]],
    work_dir: Path,
    *,
    max_bytes: int = 2048,
) -> dict[str, object]:
    """R02: Defer transient lock errors, but emit deduplicated diagnostics on permanent dir errors."""
    r02_dir = Path(work_dir).resolve() / "r02"
    r02_dir.mkdir(parents=True, exist_ok=True)

    # Part A: Transient sharing violation on os.replace -> must defer and keep event
    transient_log = r02_dir / "transient.jsonl"
    transient_writer = writer_factory(transient_log, max_bytes)
    seq = 0
    while not transient_log.exists() or transient_log.stat().st_size < max(64, max_bytes - 220):
        seq += 1
        transient_writer({"event": "warmup", "seq": seq, "pad": "t" * 180})
        if seq > 200:
            raise AssertionError("R02 transient warmup failed to approach max_bytes")

    injected = 0

    def _transient_replace(src, dst):
        nonlocal injected
        injected += 1
        if sys.platform == "win32":
            err = PermissionError(errno.EACCES, "sharing violation", str(src), 32)
            raise err
        raise PermissionError(errno.EAGAIN, "transient lock contention", str(src))

    with patch("os.replace", side_effect=_transient_replace), patch("os.rename", side_effect=_transient_replace):
        transient_writer({"event": "r02_transient_sentinel", "pad": "x" * 300})

    if injected < 1:
        raise AssertionError("R02 transient lock fault was never triggered during rollover")

    records, _, _ = _cold_read_log_family(transient_log)
    if _count_sentinel(records, "r02_transient_sentinel") != 1:
        raise AssertionError("R02 lost event during transient rollover lock error")

    # Part B: Permanent directory fault (file-placeholder blocking directory creation)
    blocker = create_readonly_dir_blocker(r02_dir / "permanent_blocked_dir")
    try:
        broken_log = blocker / "runtime.jsonl"
        captured_stderr = io.StringIO()
        warning_counts: list[int] = []
        with redirect_stderr(captured_stderr):
            try:
                perm_writer = writer_factory(broken_log, max_bytes)
            except OSError:
                captured_stderr.write("permanent-init-oserror\n")
                perm_writer = None
            for idx in range(5):
                if perm_writer is not None:
                    try:
                        perm_writer({"event": "r02_permanent_fault", "seq": idx})
                    except OSError:
                        captured_stderr.write(f"permanent-oserror:{idx}\n")
                lines = [ln for ln in captured_stderr.getvalue().splitlines() if ln.strip()]
                warning_counts.append(len(lines))

        total_warnings = warning_counts[-1]
        if total_warnings < 1:
            raise AssertionError("R02 permanent directory error was silently swallowed with 0 diagnostic warnings")
        if total_warnings >= 5:
            raise AssertionError(
                f"R02 permanent directory error flooded stderr without deduplication ({total_warnings} warnings for 5 calls)"
            )
    finally:
        remove_readonly_dir_blocker(blocker)

    return {
        "scenario": "R02",
        "passed": True,
        "transient_preserved": True,
        "transient_injections": injected,
        "permanent_warning_lines": total_warnings,
    }


def check_r03_fsync_and_partial_jsonl_recovery(
    writer_factory: Callable[[Path, int], Callable[[dict], object]],
    work_dir: Path,
    *,
    max_bytes: int = 65536,
) -> dict[str, object]:
    """R03: Preserve unterminated prior JSONL bytes, start new record on new line, and call os.fsync."""
    r03_dir = Path(work_dir).resolve() / "r03"
    r03_dir.mkdir(parents=True, exist_ok=True)
    log_path = r03_dir / "partial.jsonl"
    partial_prefix = b'{"event":"interrupted_prior","partial":true'
    log_path.write_bytes(partial_prefix)

    real_fsync = os.fsync
    fsync_calls = 0

    def _spy_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(fd)

    writer = writer_factory(log_path, max_bytes)
    with patch("os.fsync", side_effect=_spy_fsync):
        writer({"event": "r03_recovered_event", "seq": 1})

    if fsync_calls < 1:
        raise AssertionError("R03 write path did not invoke os.fsync() after flush")

    raw_bytes = log_path.read_bytes()
    if not raw_bytes.startswith(partial_prefix):
        raise AssertionError("R03 modified or truncated prior partial JSONL bytes")

    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    if len(lines) < 2 or lines[0] != partial_prefix.decode("utf-8"):
        raise AssertionError(
            "R03 failed to separate new JSONL record onto a fresh line after unterminated prior line"
        )

    parsed_new = None
    for candidate in lines[1:]:
        if not candidate.strip():
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"R03 new JSONL line is not valid JSON: {exc}") from exc
        if isinstance(obj, dict) and obj.get("event") == "r03_recovered_event":
            parsed_new = obj
            break
    if parsed_new is None:
        raise AssertionError("R03 cold read did not find valid r03_recovered_event record")

    return {
        "scenario": "R03",
        "passed": True,
        "fsync_calls": fsync_calls,
        "lines": len(lines),
    }


def check_r04_multiprocess_rotation_race(
    worker_cmd_factory: Callable[[int, Path, int], list[str] | tuple[list[str], dict[str, str]]],
    work_dir: Path,
    *,
    workers: int = 2,
    events_per_worker: int = 200,
    min_rotations: int = 5,
    timeout_s: float = 60.0,
) -> dict[str, object]:
    """R04: Real multi-OS-process concurrent rotation race with 0 loss, 0 duplicates, 0 corruption."""
    r04_dir = Path(work_dir).resolve() / "r04"
    r04_dir.mkdir(parents=True, exist_ok=True)
    result = run_multiprocess_rotation_race(
        worker_cmd_factory,
        r04_dir,
        workers=workers,
        events_per_worker=events_per_worker,
        timeout_s=timeout_s,
    )
    if result.corrupt_lines:
        raise AssertionError(f"R04 observed corrupt JSONL lines: {result.corrupt_lines[:5]}")

    expected_total = workers * events_per_worker
    keys: list[tuple[int, int]] = []
    seen_pids: set[int] = set()
    for record in result:
        pid = record.get("pid")
        seq = record.get("seq")
        if type(pid) is not int or type(seq) is not int:
            raise AssertionError(f"R04 record missing integer (pid, seq): {record!r}")
        seen_pids.add(pid)
        keys.append((pid, seq))

    if len(seen_pids) < workers:
        raise AssertionError(
            f"R04 requires {workers} distinct OS worker PIDs, observed only {len(seen_pids)}"
        )
    if len(keys) != expected_total:
        raise AssertionError(f"R04 expected {expected_total} records, observed {len(keys)}")
    unique_keys = set(keys)
    if len(unique_keys) != expected_total:
        raise AssertionError(
            f"R04 observed duplicate (pid, seq) entries: {expected_total - len(unique_keys)} duplicates"
        )
    if len(result.archive_files) < min_rotations:
        raise AssertionError(
            f"R04 expected >= {min_rotations} rotated archive files, observed {len(result.archive_files)}"
        )

    return {
        "scenario": "R04",
        "passed": True,
        "records": len(keys),
        "distinct_pids": len(seen_pids),
        "archive_files": len(result.archive_files),
    }


def _default_stdout_validator(stdout: str) -> None:
    stripped = stdout.strip()
    if stripped:
        json.loads(stripped)


def check_r05_dual_readonly_fault(
    success_cmd: list[str],
    failure_cmd: list[str],
    work_dir: Path,
    *,
    primary_env_var: str,
    fallback_env_var: str,
    base_env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    stdout_validator: Callable[[str], None] | None = None,
    stderr_mode: str = "human",
    timeout_s: float = 30.0,
) -> dict[str, object]:
    """R05: Real subprocess dual-readonly log dirs preserve exit codes and protocol stdout."""
    if stderr_mode not in {"human", "json"}:
        raise ValueError(f"unsupported stderr_mode: {stderr_mode!r}")

    validator = stdout_validator or _default_stdout_validator
    r05_dir = Path(work_dir).resolve() / "r05"
    writable_primary = r05_dir / "writable_primary"
    writable_fallback = r05_dir / "writable_fallback"
    writable_primary.mkdir(parents=True, exist_ok=True)
    writable_fallback.mkdir(parents=True, exist_ok=True)

    env_writable = dict(os.environ if base_env is None else base_env)
    env_writable[primary_env_var] = str(writable_primary)
    env_writable[fallback_env_var] = str(writable_fallback)

    base_ok = run_dual_readonly_fault(success_cmd, env=env_writable, cwd=cwd, timeout_s=timeout_s)
    base_fail = run_dual_readonly_fault(failure_cmd, env=env_writable, cwd=cwd, timeout_s=timeout_s)

    ro_ok: DualReadonlyFaultResult = run_dual_readonly_fault(
        success_cmd,
        env=base_env,
        cwd=cwd,
        primary_env_var=primary_env_var,
        fallback_env_var=fallback_env_var,
        timeout_s=timeout_s,
    )
    ro_fail: DualReadonlyFaultResult = run_dual_readonly_fault(
        failure_cmd,
        env=base_env,
        cwd=cwd,
        primary_env_var=primary_env_var,
        fallback_env_var=fallback_env_var,
        timeout_s=timeout_s,
    )

    if ro_ok.returncode != base_ok.returncode:
        raise AssertionError(
            f"R05 success command exit code changed under dual readonly: {base_ok.returncode} -> {ro_ok.returncode}"
        )
    if ro_fail.returncode != base_fail.returncode:
        raise AssertionError(
            f"R05 failure command exit code changed under dual readonly: {base_fail.returncode} -> {ro_fail.returncode}"
        )

    for label, res in (("success", ro_ok), ("failure", ro_fail)):
        try:
            validator(res.stdout)
        except Exception as exc:
            raise AssertionError(f"R05 {label} stdout protocol invalid/contaminated: {exc}") from exc

    if stderr_mode == "human":
        if not ro_fail.stderr.strip() and not ro_ok.stderr.strip():
            raise AssertionError("R05 human stderr mode emitted no log-failure warning under dual readonly")
    else:
        for label, res in (("success", ro_ok), ("failure", ro_fail)):
            if res.stderr.strip():
                try:
                    json.loads(res.stderr)
                except json.JSONDecodeError as exc:
                    raise AssertionError(f"R05 {label} JSON stderr was corrupted: {exc}") from exc

    return {
        "scenario": "R05",
        "passed": True,
        "success_exit_code": ro_ok.returncode,
        "failure_exit_code": ro_fail.returncode,
        "stderr_mode": stderr_mode,
    }


def assert_rollover_durability(
    *,
    writer_factory: Callable[[Path, int], Callable[[dict], object]],
    worker_cmd_factory: Callable[[int, Path, int], list[str] | tuple[list[str], dict[str, str]]],
    r05_success_cmd: list[str],
    r05_failure_cmd: list[str],
    r05_primary_env_var: str,
    r05_fallback_env_var: str,
    r05_base_env: dict[str, str] | None = None,
    r05_cwd: Path | str | None = None,
    r05_stdout_validator: Callable[[str], None] | None = None,
    r05_stderr_mode: str = "human",
    work_dir: Path | None = None,
    max_bytes: int = 2048,
    workers: int = 2,
    events_per_worker: int = 200,
    min_rotations: int = 5,
) -> dict[str, object]:
    """Execute all 5 physical rollover durability scenarios R01..R05."""
    temp_holder: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        temp_holder = tempfile.TemporaryDirectory(prefix="s6rollover-")
        root = Path(temp_holder.name)
    else:
        root = Path(work_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)

    try:
        r01 = check_r01_windows_shared_read_lock(writer_factory, root, max_bytes=max_bytes)
        r02 = check_r02_transient_vs_permanent_error(writer_factory, root, max_bytes=max_bytes)
        r03 = check_r03_fsync_and_partial_jsonl_recovery(writer_factory, root)
        r04 = check_r04_multiprocess_rotation_race(
            worker_cmd_factory,
            root,
            workers=workers,
            events_per_worker=events_per_worker,
            min_rotations=min_rotations,
        )
        r05 = check_r05_dual_readonly_fault(
            r05_success_cmd,
            r05_failure_cmd,
            root,
            primary_env_var=r05_primary_env_var,
            fallback_env_var=r05_fallback_env_var,
            base_env=r05_base_env,
            cwd=r05_cwd,
            stdout_validator=r05_stdout_validator,
            stderr_mode=r05_stderr_mode,
        )
        return {
            "schema": SCHEMA,
            "passed": True,
            "scenarios": {"R01": r01, "R02": r02, "R03": r03, "R04": r04, "R05": r05},
        }
    finally:
        if temp_holder is not None:
            temp_holder.cleanup()
