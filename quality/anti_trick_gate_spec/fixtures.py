"""Reusable B-01..B-04 behavior and physical test fixtures (spec v2.0.0)."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.abc
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace


# ---------------------------------------------------------------------------
# B-01 / B-02 / B-04(c) v1 helpers (preserved intact)
# ---------------------------------------------------------------------------

def _contains(prefix, module):
    return module == prefix or module.startswith(prefix + ".")


class _BlockedImports(importlib.abc.MetaPathFinder):
    def __init__(self, prefixes):
        self.prefixes = tuple(prefixes)

    def find_spec(self, fullname, path=None, target=None):
        if any(_contains(prefix, fullname) for prefix in self.prefixes):
            raise ImportError(f"B-01 blocked import: {fullname}")
        return None


@contextmanager
def block_imports(prefixes):
    """Put this around the lower layer's fresh-process import and execution."""
    blocker = _BlockedImports(prefixes)
    if any(_contains(prefix, name) for prefix in blocker.prefixes for name in sys.modules):
        raise AssertionError("B-01 import fence needs a fresh process before blocked imports")
    sys.meta_path.insert(0, blocker)
    try:
        yield
    finally:
        sys.meta_path.remove(blocker)


def protocol_double(**methods):
    """A minimal object with no hidden access to a real service."""
    if not methods or any(name.startswith("_") or not callable(fn) for name, fn in methods.items()):
        raise ValueError("B-02 requires only named public methods")
    return SimpleNamespace(**methods)


def check_recovery(before, after):
    """Compare observed upstream request/charge counts and the recovered identity."""
    if before["job_id"] != after["job_id"]:
        raise AssertionError("B-04 recovered a different job")
    for key in ("requests", "confirmed_cost_micros"):
        if before[key] != after[key]:
            raise AssertionError(f"B-04 recovery changed {key}")
    if before["cost_state"] == "unknown" and after["cost_state"] != "unknown":
        raise AssertionError("B-04 unknown cost changed without provider reconciliation")


# ---------------------------------------------------------------------------
# B-04 v2: Win32 zero visible console window monitor
# ---------------------------------------------------------------------------

def _win32_descendant_pids(root_pid: int) -> set[int]:
    """Return root_pid plus all currently alive descendant PIDs via Toolhelp32."""
    if sys.platform != "win32":
        return {root_pid}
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

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return {root_pid}

    children_by_parent: dict[int, set[int]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            children_by_parent.setdefault(int(entry.th32ParentProcessID), set()).add(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)

    tree: set[int] = {root_pid}
    frontier = [root_pid]
    while frontier:
        pid = frontier.pop()
        for child in children_by_parent.get(pid, ()):
            if child not in tree:
                tree.add(child)
                frontier.append(child)
    return tree


def _win32_visible_windows_for_pids(pids: set[int]) -> dict[int, dict[str, object]]:
    """Enumerate visible top-level windows owned by any PID in pids."""
    if sys.platform != "win32":
        return {}
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    found: dict[int, dict[str, object]] = {}

    @enum_proc_type
    def _callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        owner_pid = int(pid.value)
        if owner_pid not in pids:
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, title_buf, 256)
        found[int(hwnd)] = {
            "hwnd": int(hwnd),
            "pid": owner_pid,
            "class_name": cls_buf.value,
            "title": title_buf.value,
        }
        return True

    user32.EnumWindows(_callback, 0)
    return found


def assert_no_new_console_windows(run_fn: Callable[[], object], *, poll_interval_s: float = 0.02) -> dict[str, object]:
    """Assert run_fn spawns zero new visible windows in the current process tree (Windows)."""
    if sys.platform != "win32":
        result = run_fn()
        return {
            "platform": sys.platform,
            "checked": False,
            "new_visible_windows": 0,
            "result": result,
        }

    root_pid = os.getpid()
    baseline_pids = _win32_descendant_pids(root_pid)
    baseline_hwnds = set(_win32_visible_windows_for_pids(baseline_pids).keys())

    observed: dict[int, dict[str, object]] = {}
    lock = threading.Lock()
    stop_event = threading.Event()
    poll_count = 0

    def _sample() -> None:
        nonlocal poll_count
        pids = _win32_descendant_pids(root_pid)
        visible = _win32_visible_windows_for_pids(pids)
        with lock:
            poll_count += 1
            for hwnd, info in visible.items():
                if hwnd not in baseline_hwnds:
                    observed.setdefault(hwnd, info)

    def _poller() -> None:
        while not stop_event.is_set():
            _sample()
            stop_event.wait(max(0.005, float(poll_interval_s)))

    thread = threading.Thread(target=_poller, name="s6-win32-window-poller", daemon=True)
    thread.start()
    try:
        result = run_fn()
        _sample()
    finally:
        stop_event.set()
        thread.join(timeout=5.0)

    if observed:
        details = "; ".join(
            f"pid={info['pid']} class={info['class_name']!r} title={info['title']!r}"
            for info in observed.values()
        )
        raise AssertionError(f"B-04 visible console window spawned: {details}")

    return {
        "platform": "win32",
        "checked": True,
        "new_visible_windows": 0,
        "polls": poll_count,
        "result": result,
    }


# ---------------------------------------------------------------------------
# B-04 v2: Real multi-OS-process rotation race harness
# ---------------------------------------------------------------------------

class RotationRaceResult(list):
    """List of cold-read JSON records with physical race metadata."""

    def __init__(
        self,
        records: list[dict],
        *,
        worker_pids: tuple[int, ...],
        primary_files: tuple[str, ...],
        archive_files: tuple[str, ...],
        corrupt_lines: tuple[str, ...],
        orphan_pids: tuple[int, ...],
    ):
        super().__init__(records)
        self.worker_pids = worker_pids
        self.primary_files = primary_files
        self.archive_files = archive_files
        self.corrupt_lines = corrupt_lines
        self.orphan_pids = orphan_pids


def _is_primary_log_file(name: str) -> bool:
    if name.endswith(".lock"):
        return False
    return name.endswith((".jsonl", ".log"))


def _is_backup_log_file(name: str, primary_names: set[str] | tuple[str, ...] = ()) -> bool:
    if name.endswith(".lock"):
        return False
    if any(name.startswith(prefix + ".") for prefix in primary_names):
        return True
    if ".jsonl." in name or ".log." in name:
        return True
    parts = name.rsplit(".", 1)
    return len(parts) == 2 and parts[1].isdigit()


def run_multiprocess_rotation_race(
    worker_cmd_factory: Callable[[int, Path, int], list[str] | tuple[list[str], dict[str, str]]],
    log_dir: Path,
    *,
    workers: int = 2,
    events_per_worker: int = 200,
    timeout_s: float = 60.0,
) -> RotationRaceResult:
    """Spawn independent hidden-window OS worker processes racing on log rotation."""
    if workers < 2:
        raise ValueError("R04 multiprocess race requires workers >= 2")
    target_dir = Path(log_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    windowless = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    procs: list[subprocess.Popen[str]] = []
    worker_pids: list[int] = []
    try:
        for idx in range(workers):
            spec = worker_cmd_factory(idx, target_dir, events_per_worker)
            if isinstance(spec, tuple):
                cmd, env = spec
            else:
                cmd, env = spec, None
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=windowless,
            )
            procs.append(proc)
            worker_pids.append(proc.pid)

        deadline = time.monotonic() + float(timeout_s)
        failures: list[str] = []
        for idx, proc in enumerate(procs):
            remaining = max(0.1, deadline - time.monotonic())
            try:
                stdout, stderr = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                failures.append(f"worker[{idx}] pid={proc.pid} timed out after {timeout_s}s")
                continue
            if proc.returncode != 0:
                failures.append(
                    f"worker[{idx}] pid={proc.pid} exit={proc.returncode}: {(stderr or stdout).strip()[:300]}"
                )
        if failures:
            raise AssertionError("B-04 multiprocess rotation race worker failed: " + "; ".join(failures))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

    # Check for surviving orphan descendants on Windows
    orphan_pids: list[int] = []
    if sys.platform == "win32":
        for wpid in worker_pids:
            desc = _win32_descendant_pids(wpid) - {wpid}
            orphan_pids.extend(sorted(desc))
        if orphan_pids:
            raise AssertionError(f"B-04 multiprocess rotation race left orphan PIDs: {orphan_pids}")

    # Cold-read all primary + rotated archive files
    primary_files: list[str] = []
    archive_files: list[str] = []
    records: list[dict] = []
    corrupt_lines: list[str] = []

    dir_files = [p for p in sorted(target_dir.iterdir()) if p.is_file() and not p.name.endswith(".lock")]
    primary_names = {p.name for p in dir_files if _is_primary_log_file(p.name)}

    for path in dir_files:
        if path.name in primary_names:
            primary_files.append(path.name)
        elif _is_backup_log_file(path.name, primary_names):
            archive_files.append(path.name)
        else:
            continue
        raw_text = path.read_text(encoding="utf-8", errors="replace")
        for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt_lines.append(f"{path.name}:{line_no}")
                continue
            if isinstance(item, dict):
                records.append(item)
            else:
                corrupt_lines.append(f"{path.name}:{line_no}:non-dict")

    return RotationRaceResult(
        records,
        worker_pids=tuple(worker_pids),
        primary_files=tuple(sorted(primary_files)),
        archive_files=tuple(sorted(archive_files)),
        corrupt_lines=tuple(corrupt_lines),
        orphan_pids=tuple(orphan_pids),
    )


# ---------------------------------------------------------------------------
# B-04 v2: Dual-readonly fault subprocess harness (cross-platform)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DualReadonlyFaultResult:
    returncode: int
    stdout: str
    stderr: str
    blocked_paths: tuple[str, ...] = ()


def create_readonly_dir_blocker(path: Path) -> Path:
    """Create a read-only regular file at `path` so treating it as a log dir always fails."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        remove_readonly_dir_blocker(target)
    target.write_bytes(b"s6-readonly-dir-blocker\n")
    os.chmod(target, stat.S_IREAD)
    return target


def remove_readonly_dir_blocker(path: Path) -> None:
    """Restore write permission and remove a blocker file safely."""
    target = Path(path)
    if target.exists():
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        if target.is_file():
            target.unlink(missing_ok=True)


def run_dual_readonly_fault(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    readonly_paths: tuple[Path | str, ...] | list[Path | str] = (),
    primary_env_var: str | None = None,
    fallback_env_var: str | None = None,
    timeout_s: float = 30.0,
) -> DualReadonlyFaultResult:
    """Run cmd in a real subprocess with primary and fallback log paths blocked read-only."""
    child_env = dict(os.environ if env is None else env)
    created_blockers: list[Path] = []
    temp_dir: tempfile.TemporaryDirectory[str] | None = None

    try:
        for item in readonly_paths:
            blocker = create_readonly_dir_blocker(Path(item))
            created_blockers.append(blocker)

        if primary_env_var or fallback_env_var:
            temp_dir = tempfile.TemporaryDirectory(prefix="s6ro-")
            scratch = Path(temp_dir.name)
            if primary_env_var:
                primary_blocker = create_readonly_dir_blocker(scratch / "primary_blocked")
                created_blockers.append(primary_blocker)
                child_env[primary_env_var] = str(primary_blocker)
            if fallback_env_var:
                fallback_blocker = create_readonly_dir_blocker(scratch / "fallback_blocked")
                created_blockers.append(fallback_blocker)
                child_env[fallback_env_var] = str(fallback_blocker)

        proc = subprocess.run(
            list(cmd),
            env=child_env,
            cwd=None if cwd is None else str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return DualReadonlyFaultResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            blocked_paths=tuple(str(p) for p in created_blockers),
        )
    finally:
        for blocker in created_blockers:
            remove_readonly_dir_blocker(blocker)
        if temp_dir is not None:
            temp_dir.cleanup()


# ---------------------------------------------------------------------------
# B-04 v2: Local loopback 127.0.0.1:0 ThreadingHTTPServer stub
# ---------------------------------------------------------------------------

class _StubHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, stub: LocalLoopbackStub):
        self.stub = stub
        super().__init__(server_address, handler_cls)


class _DefaultStubHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def _drain_request_body(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return
        try:
            length = int(raw_len)
        except ValueError:
            return
        if length > 0:
            self.rfile.read(length)

    def _serve(self) -> None:
        if self.command in {"POST", "PUT", "PATCH"}:
            self._drain_request_body()
        stub: LocalLoopbackStub = self.server.stub  # type: ignore[attr-defined]
        if stub._handle_fault(self):
            return
        body = stub._response_body
        self.send_response(stub._status_code)
        self.send_header("Content-Type", stub._content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def do_PUT(self) -> None:
        self._serve()

    def do_PATCH(self) -> None:
        self._serve()

    def do_DELETE(self) -> None:
        self._serve()

    def do_HEAD(self) -> None:
        self._serve()


class LocalLoopbackStub:
    """Context manager running an isolated 127.0.0.1:0 HTTP stub with fault hooks."""

    def __init__(
        self,
        handler_cls: type[BaseHTTPRequestHandler] | None = None,
        *,
        fault_mode: str | None = None,
        response_body: bytes = b'{"status":"ok"}',
        status_code: int = 200,
        content_type: str = "application/json",
    ):
        self._base_handler_cls = handler_cls or _DefaultStubHandler
        self._fault_mode = fault_mode
        self._response_body = response_body
        self._status_code = status_code
        self._content_type = content_type
        self._lock = threading.Lock()
        self._request_count = 0
        self._requests: list[dict[str, object]] = []
        self._server: _StubHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("LocalLoopbackStub is not running")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def request_count(self) -> int:
        with self._lock:
            return self._request_count

    @property
    def requests(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._requests)

    def set_fault(self, fault_mode: str | None) -> None:
        """Configure fault hook: None, 'drop_after_headers', 'truncated_content_length', 'malformed_json'."""
        valid = {None, "drop_after_headers", "truncated_content_length", "malformed_json"}
        if fault_mode not in valid:
            raise ValueError(f"unsupported fault_mode: {fault_mode!r}")
        with self._lock:
            self._fault_mode = fault_mode

    def _record(self, handler: BaseHTTPRequestHandler) -> str | None:
        with self._lock:
            self._request_count += 1
            self._requests.append({
                "method": handler.command,
                "path": handler.path,
                "headers": {k.lower(): v for k, v in handler.headers.items()},
            })
            return self._fault_mode

    def _handle_fault(self, handler: BaseHTTPRequestHandler) -> bool:
        mode = self._record(handler)
        if mode is None:
            return False
        if mode == "drop_after_headers":
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "1024")
            handler.end_headers()
            handler.wfile.flush()
            handler.close_connection = True
            return True
        if mode == "truncated_content_length":
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "4096")
            handler.end_headers()
            handler.wfile.write(b'{"partial": true')
            handler.wfile.flush()
            handler.close_connection = True
            return True
        if mode == "malformed_json":
            payload = b'{"status": "ok", "truncated": '
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
            return True
        return False

    def __enter__(self) -> LocalLoopbackStub:
        parent_cls = self._base_handler_cls
        stub_ref = self

        class _InstrumentedHandler(parent_cls):  # type: ignore[valid-type, misc]
            def log_message(self, format: str, *args) -> None:
                return

            def handle_one_request(self) -> None:
                super().handle_one_request()

        if parent_cls is not _DefaultStubHandler:
            # Wrap standard HTTP methods on custom handler subclasses to count and apply fault hooks.
            for verb in ("do_GET", "do_POST", "do_PUT", "do_PATCH", "do_DELETE", "do_HEAD"):
                original = getattr(parent_cls, verb, None)
                if callable(original):
                    def _make_wrapper(fn):
                        def _wrapped(self_handler):
                            if stub_ref._handle_fault(self_handler):
                                return
                            return fn(self_handler)
                        return _wrapped
                    setattr(_InstrumentedHandler, verb, _make_wrapper(original))

        self._server = _StubHTTPServer(("127.0.0.1", 0), _InstrumentedHandler, self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="s6-loopback-stub",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
