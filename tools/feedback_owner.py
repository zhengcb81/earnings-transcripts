"""Compatibility entry point for the published ET feedback owner command."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    entry = Path(__file__).resolve().parents[1] / "feedback_control.py"
    return subprocess.run(
        [sys.executable, "-B", str(entry), *sys.argv[1:]],
        stdin=sys.stdin,
        stdout=sys.stdout,
        stderr=sys.stderr,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
