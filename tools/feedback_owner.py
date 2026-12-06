"""Compatibility entry point for the published ET feedback owner command."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from earnings_transcripts.observability.cli_bootstrap import run_delegated_entry
else:
    try:
        from earnings_transcripts.observability.cli_bootstrap import run_delegated_entry
    except ModuleNotFoundError:
        try:
            from src.earnings_transcripts.observability.cli_bootstrap import run_delegated_entry
        except ModuleNotFoundError:
            def run_delegated_entry(entry: str, script_path: Path, argv: list[str]) -> int:
                try:
                    return subprocess.run(
                        [sys.executable, "-B", str(script_path), *argv],
                        stdin=sys.stdin,
                        stdout=sys.stdout,
                        stderr=sys.stderr,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    ).returncode
                except KeyboardInterrupt:
                    raise
                except Exception as error:
                    if sys.stderr is not None:
                        sys.stderr.write(f"error: {entry}: {type(error).__name__} (launch)\n")
                    return 1


def main() -> int:
    entry = Path(__file__).resolve().parents[1] / "feedback_control.py"
    return run_delegated_entry("feedback_owner", entry, sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
