"""Process, environment and filesystem support for the seven-dimension E2E matrix.

Everything here exists so a test can:

* launch a *real* shipped entry point as a real operating-system process,
* point every writable location at an isolated ``tmp_path``,
* observe the real user home directory without touching it,
* snapshot and reap a real process tree.

No helper patches a production module inside the pytest process.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: Only these inherited variables may reach a child. Everything else in the
#: ambient environment (real keys, real state roots, real config paths) is
#: scrubbed so an offline run can never reach a real provider or home state.
_KEEP_ENV = frozenset(
    {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TMP", "TEMP", "TMPDIR", "USERPROFILE", "HOME"}
)


def base_env(state_root: Path, **extra: str) -> dict[str, str]:
    """A scrubbed child environment rooted at an isolated state directory."""
    env = {key: value for key, value in os.environ.items() if key.upper() in _KEEP_ENV or key in _KEEP_ENV}
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
        RESEARCH_FEEDBACK_STATE_ROOT=str(state_root),
    )
    env.pop("RESEARCH_FEEDBACK_OUT", None)
    env.pop("FMP_API_KEY", None)
    env.pop("FMP_API_KEY_FILE", None)
    env.update(extra)
    return env


def run(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: float = 120.0,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a real child process and capture its native streams."""
    return subprocess.run(
        [str(item) for item in argv],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        input=None if stdin_text is None else stdin_text,
        stdin=subprocess.DEVNULL if stdin_text is None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=NO_WINDOW,
    )


def spawn(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    stdin_text: str | None = None,
) -> subprocess.Popen[str]:
    """Start a real child process without waiting for it (kill scenarios)."""
    # POSIX: give the child its own session so the kill path can signal exactly
    # this tree. Without it the child shares pytest's process group and
    # ``killpg`` would SIGKILL the test runner itself.
    own_session = {} if sys.platform == "win32" else {"start_new_session": True}
    return subprocess.Popen(
        [str(item) for item in argv],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
        **own_session,
    )


# ---------------------------------------------------------------------------
# Isolated workspace
# ---------------------------------------------------------------------------


def write_workspace(base: Path, *, tickers: Sequence[str] = ("ACME",)) -> dict[str, Path]:
    """Build an isolated data root, company list and production-shaped config."""
    data = base / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "companies.txt").write_text(
        "".join(f"{ticker}|测试{ticker}|{ticker} Corp|nyse\n" for ticker in tickers),
        encoding="utf-8",
    )
    config = yaml.safe_load((REPO_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["paths"].update(
        base_dir=str(data),
        companies_file="companies.txt",
        transcripts_dir=str(data / "transcripts"),
        logs_dir=str(data / "logs"),
    )
    config["fool"]["sleep_between_downloads"] = 0
    config_path = base / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (data / "transcripts").mkdir(parents=True, exist_ok=True)
    return {"data": data, "config": config_path, "transcripts": data / "transcripts"}


# ---------------------------------------------------------------------------
# Real home directory observation
# ---------------------------------------------------------------------------


def home_state() -> tuple[tuple[str, int], ...]:
    """A cheap, deterministic fingerprint of the real user ET state directory."""
    root = Path.home() / ".earnings-transcripts"
    if not root.exists():
        return ()
    entries: list[tuple[str, int]] = []
    for path in sorted(root.rglob("*")):
        try:
            size = path.stat().st_size if path.is_file() else -1
        except OSError:
            size = -2
        entries.append((str(path.relative_to(root)), size))
    return tuple(entries)


def assert_home_untouched(before: tuple[tuple[str, int], ...]) -> None:
    """The real ``Path.home()`` tree must be byte-for-byte untouched."""
    after = home_state()
    assert after == before, (
        "the real user home ET state changed; "
        f"added={sorted(set(after) - set(before))[:5]} removed={sorted(set(before) - set(after))[:5]}"
    )


# ---------------------------------------------------------------------------
# Real process tree observation and reaping
# ---------------------------------------------------------------------------


def process_tree_pids(root_pid: int) -> set[int]:
    """Return ``root_pid`` plus every live descendant, via the OS process table."""
    if sys.platform == "win32":
        return _win32_process_tree(root_pid)
    return _posix_process_tree(root_pid)


def _win32_process_tree(root_pid: int) -> set[int]:
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return {root_pid}
    children: dict[int, set[int]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            children.setdefault(int(entry.th32ParentProcessID), set()).add(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    tree = {root_pid}
    frontier = [root_pid]
    while frontier:
        current = frontier.pop()
        for child in children.get(current, ()):
            if child not in tree:
                tree.add(child)
                frontier.append(child)
    return tree


def _posix_process_tree(root_pid: int) -> set[int]:
    children: dict[int, set[int]] = {}
    proc = Path("/proc")
    if not proc.is_dir():
        return {root_pid}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        close = stat.rfind(")")
        fields = stat[close + 2 :].split()
        if len(fields) < 2:
            continue
        try:
            parent = int(fields[1])
        except ValueError:
            continue
        children.setdefault(parent, set()).add(int(entry.name))
    tree = {root_pid}
    frontier = [root_pid]
    while frontier:
        current = frontier.pop()
        for child in children.get(current, ()):
            if child not in tree:
                tree.add(child)
                frontier.append(child)
    return tree


def pid_alive(pid: int) -> bool:
    """Return whether the OS still reports this PID as a live process."""
    if sys.platform == "win32":
        return _win32_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A child that exited but was not waited on lingers as a zombie, which
    # kill(pid, 0) still accepts. It holds no live resources, so it must not
    # count as a survivor once the tree has been terminated.
    return not _is_zombie(pid)


def _is_zombie(pid: int) -> bool:
    """Read the process state from procfs; treat reaped-pending tasks as dead."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    close = stat.rfind(")")
    fields = stat[close + 2 :].split() if close >= 0 else []
    return bool(fields) and fields[0] in {"Z", "X", "x"}


def _win32_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        # A live process we cannot open still exists; ACCESS_DENIED is WinError 5.
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return int(code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def kill_process_tree(pid: int) -> None:
    """Terminate a real process tree the way an operator or CI timeout would."""
    if sys.platform == "win32":
        # taskkill /T walks the real tree, so no extra per-PID signalling.
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            # taskkill localises its output; never let a decode fault in the
            # capture thread mask the kill itself.
            encoding="utf-8",
            errors="replace",
            check=False,
            creationflags=NO_WINDOW,
        )
        return
    # Snapshot the tree first: once the parent dies its children are reparented
    # and can no longer be discovered by walking the process table.
    tree = process_tree_pids(pid)
    try:
        group = os.getpgid(pid)
    except ProcessLookupError:
        group = None
    if group is not None and group != os.getpgrp():
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, 9)
    elif group is not None:
        # Belt and braces: never signal the test runner's own process group.
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)
    # A descendant that runs in its own session survives the group signal, so
    # signal every member observed above; none may outlive the tree.
    for member in sorted(tree, reverse=True):
        with contextlib.suppress(OSError):
            os.kill(member, 9)


def wait_for_dead(pids: Sequence[int], *, timeout: float = 20.0) -> list[int]:
    """Wait until every PID is gone; return the survivors."""
    deadline = time.monotonic() + timeout
    pending = list(pids)
    while time.monotonic() < deadline:
        survivors = [pid for pid in pending if pid_alive(pid)]
        if not survivors:
            return []
        pending = survivors
        time.sleep(0.05)
    return [pid for pid in pending if pid_alive(pid)]


# ---------------------------------------------------------------------------
# Real reader HTTP process
# ---------------------------------------------------------------------------


class ReaderProcess:
    """A really-running ``et-reader`` HTTP server bound to an ephemeral port."""

    def __init__(self, proc: subprocess.Popen[str], base_url: str):
        self.proc = proc
        self.base_url = base_url

    def stop(self, *, timeout: float = 20.0) -> tuple[str, str]:
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            out, err = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_process_tree(self.proc.pid)
            out, err = self.proc.communicate(timeout=timeout)
        return out or "", err or ""


@contextlib.contextmanager
def reader_process(
    env: dict[str, str],
    *,
    script: str = "reader.py",
    command: Sequence[str] | None = None,
    cwd: Path | None = None,
    timeout: float = 60.0,
) -> Iterator[ReaderProcess]:
    """Start a real reader subprocess on port 0 and yield once it is listening."""
    argv = (
        list(command)
        if command is not None
        else [sys.executable, "-B", str(REPO_ROOT / script), "--port", "0", "--no-browser"]
    )
    proc = spawn(argv, env=env, cwd=cwd)
    lines: queue.Queue[str] = queue.Queue()

    def _pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)

    threading.Thread(target=_pump, name="et-e2e-reader-stdout", daemon=True).start()
    base_url = ""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            line = lines.get(timeout=0.25)
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue
        if "http://" in line:
            base_url = line.split("http://", 1)[1].strip()
            base_url = "http://" + base_url
            break
    if not base_url:
        stderr = ""
        if proc.poll() is not None and proc.stderr is not None:
            stderr = proc.stderr.read()
        kill_process_tree(proc.pid)
        raise AssertionError(f"reader did not report a listening URL: {stderr}")
    reader = ReaderProcess(proc, base_url)
    try:
        yield reader
    finally:
        reader.stop()


def http_get(url: str, *, timeout: float = 30.0) -> tuple[int, bytes, str]:
    """Plain stdlib GET so the assertion never depends on the project's client."""
    from urllib.error import HTTPError
    from urllib.request import urlopen

    try:
        with urlopen(url, timeout=timeout) as response:  # noqa: S310 - loopback only
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except HTTPError as error:
        return error.code, error.read(), error.headers.get("Content-Type", "")


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def runtime_error_records(state_root: Path) -> list[dict[str, Any]]:
    """Cold-read every rotated segment of the owner's runtime error log."""
    return log_family_records(Path(state_root) / "logs")


def log_family_records(directory: Path) -> list[dict[str, Any]]:
    """Cold-read ``runtime_errors.log`` plus every rotated sibling in a directory."""
    logs = Path(directory)
    records: list[dict[str, Any]] = []
    if not logs.is_dir():
        return records
    for path in sorted(logs.glob("runtime_errors.log*")):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


def exception_types(record: dict[str, Any]) -> set[str]:
    facts = record.get("facts")
    trace = facts.get("exception_trace") if isinstance(facts, dict) else None
    types: set[str] = set()
    if isinstance(trace, list):
        for item in trace:
            if isinstance(item, dict) and isinstance(item.get("type"), str):
                types.add(item["type"])
    return types


def copy_tree(source: Path, target: Path) -> None:
    shutil.copytree(source, target)
