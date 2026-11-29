"""Checkout compatibility for the public ET command."""
from __future__ import annotations

import sys
from src.earnings_transcripts.runtime.worker import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
