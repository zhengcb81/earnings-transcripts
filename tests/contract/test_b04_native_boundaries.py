"""B-04 native regressions: hostile paths and hidden Windows processes.

These cases bind the real writer in a real operating-system process.  A path
carrying ``#`` and ``%`` and longer than the legacy 260-character limit proves
the long-path normalizer end to end, and the Windows case proves the entry
creates no visible console window while it works.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.observability.runtime_scope import storage_path  # noqa: E402

_CREATE_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_WRITER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from src.earnings_transcripts.observability.runtime_logging import append_failure
    written = append_failure(Path(sys.argv[2]), {"event": "b04-long-path", "marker": sys.argv[3]})
    print("written" if written else "failed")
    """
)


def _run_writer(target: Path, marker: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-c", _WRITER, str(ROOT), str(target), marker],
        capture_output=True, text=True, timeout=180, check=False,
        stdin=subprocess.DEVNULL, creationflags=_CREATE_HIDDEN, cwd=str(ROOT),
    )


def _hostile_long_path(root: Path) -> Path:
    """A path past the legacy limit that also carries ``#`` and ``%``."""
    segment = "b04-%#-" + "d" * 48
    path = Path(root)
    while len(str(path)) < 300:
        path = path / segment
    return path / "runtime_errors.log"


def test_b04_long_path_with_fragment_characters_survives_a_real_process(tmp_path):
    target = _hostile_long_path(tmp_path)
    assert len(str(target)) > 260
    assert "#" in str(target) and "%" in str(target)

    completed = _run_writer(target, "b04-marker")
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip().splitlines()[-1] == "written"

    written = storage_path(target)
    assert written.is_file()
    assert "b04-marker" in written.read_text(encoding="utf-8")


def _visible_windows(pid: int) -> list[str]:
    """Visible top-level windows owned by one process, as ``class:title``."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    found: list[str] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, 256)
            window_class = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, window_class, 256)
            found.append(f"{window_class.value}:{title.value}")
        return True

    user32.EnumWindows(callback_type(visit), 0)
    return found


def test_b04_entry_creates_no_visible_console_window(tmp_path):
    if sys.platform != "win32":
        # The native enumeration is Windows-only; the pass records the platform.
        return
    target = tmp_path / "logs" / "runtime_errors.log"
    target.parent.mkdir(parents=True)

    observed: list[str] = []
    stop = threading.Event()

    def watch(pid: int) -> None:
        while not stop.wait(0.02):
            observed.extend(_visible_windows(pid))

    child = subprocess.Popen(
        [sys.executable, "-B", "-c", _WRITER, str(ROOT), str(target), "b04-window"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, creationflags=_CREATE_HIDDEN, cwd=str(ROOT),
    )
    watcher = threading.Thread(target=watch, args=(child.pid,), daemon=True)
    watcher.start()
    try:
        _, errors = child.communicate(timeout=180)
    finally:
        stop.set()
        watcher.join(timeout=5)
    assert child.returncode == 0, errors
    assert observed == [], f"B-04 visible console window spawned: {observed}"
    assert target.is_file()
