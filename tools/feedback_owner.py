"""Compatibility entry point for the published ET feedback owner command."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from earnings_transcripts.observability.cli_bootstrap import run_delegated_entry
else:
    try:
        from earnings_transcripts.observability.cli_bootstrap import run_delegated_entry
    except ModuleNotFoundError:
        _repo_root = str(Path(__file__).resolve().parents[1])
        if _repo_root not in sys.path:
            sys.path.append(_repo_root)
        from src.earnings_transcripts.observability.cli_bootstrap import run_delegated_entry

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    entry = ROOT / "feedback_control.py"
    return run_delegated_entry("feedback_owner", entry, sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
