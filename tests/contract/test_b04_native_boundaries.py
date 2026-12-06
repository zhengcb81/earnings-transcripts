"""B-04 native regressions: hostile paths and hidden Windows CLI/worker processes.

Binds ET's real storage normalizer and real CLI/worker subprocesses:
1. A path carrying ``#`` and ``%`` and exceeding the legacy 260-character limit
   proves ``storage_path`` and ``append_failure`` end-to-end in a real OS process.
2. ``quality.anti_trick_gate_spec.fixtures.assert_no_new_console_windows``
   monitors real ET CLI and worker subprocess trees on Windows to prove
   ``new_visible_windows == 0``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from quality.anti_trick_gate_spec.fixtures import assert_no_new_console_windows
from src.earnings_transcripts.observability.runtime_scope import storage_path

ROOT = Path(__file__).resolve().parents[2]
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


def _run_writer(target: Path, marker: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", _WRITER, str(ROOT), str(target), marker],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        stdin=subprocess.DEVNULL,
        creationflags=_CREATE_HIDDEN,
        cwd=str(ROOT),
    )


def _hostile_long_path(root: Path) -> Path:
    """A path past the legacy 260-char limit that also carries ``#`` and ``%``."""
    segment = "b04-%#-" + "d" * 48
    path = Path(root)
    while len(str(path)) < 300:
        path = path / segment
    return path / "runtime_errors.log"


def test_b04_long_path_with_fragment_characters_survives_a_real_process(tmp_path: Path) -> None:
    target = _hostile_long_path(tmp_path)
    assert len(str(target)) > 260
    assert "#" in str(target) and "%" in str(target)

    completed = _run_writer(target, "b04-marker")
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip().splitlines()[-1] == "written"

    written = storage_path(target)
    assert written.is_file()
    assert "b04-marker" in written.read_text(encoding="utf-8")


def test_b04_real_cli_and_worker_subprocesses_create_no_visible_console_window(
    tmp_path: Path,
) -> None:
    audit_root = tmp_path / "transcripts"
    audit_root.mkdir()
    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "RESEARCH_FEEDBACK_STATE_ROOT": str(tmp_path / "state"),
        "RESEARCH_FEEDBACK_OUT": "",
    }

    def _run_real_et_subprocesses() -> list[tuple[str, int]]:
        outcomes: list[tuple[str, int]] = []
        commands: list[tuple[str, list[str], int]] = [
            (
                "transcript_tool",
                [sys.executable, "-B", str(ROOT / "transcript_tool.py"), "--capabilities"],
                0,
            ),
            (
                "transcript_audit",
                [
                    sys.executable, "-B", str(ROOT / "transcript_audit.py"),
                    "--root", str(audit_root),
                ],
                0,
            ),
            (
                "feedback_owner",
                [
                    sys.executable, "-B", str(ROOT / "tools" / "feedback_owner.py"),
                    "runtime-history", "--run-id", "b04-run", "--attempt-id", "b04-attempt",
                ],
                0,
            ),
            (
                "retrieval_worker",
                [sys.executable, "-B", str(ROOT / "retrieval_worker.py")],
                2,
            ),
        ]
        for name, cmd, expected_rc in commands:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                creationflags=_CREATE_HIDDEN,
                cwd=str(ROOT),
                env=env,
                timeout=60,
                check=False,
            )
            assert completed.returncode == expected_rc, (
                f"{name} exit={completed.returncode} stderr={completed.stderr}"
            )
            if name in {"transcript_tool", "transcript_audit", "feedback_owner"}:
                json.loads(completed.stdout)
            outcomes.append((name, completed.returncode))
        return outcomes

    report = assert_no_new_console_windows(_run_real_et_subprocesses)
    assert report["new_visible_windows"] == 0
    if sys.platform == "win32":
        assert report["checked"] is True
    assert report["result"] == [
        ("transcript_tool", 0),
        ("transcript_audit", 0),
        ("feedback_owner", 0),
        ("retrieval_worker", 2),
    ]
