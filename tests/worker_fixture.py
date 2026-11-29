"""Test-only worker composition. Production request JSON is always inert data."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any

from src.earnings_transcripts.runtime.retrieval_process import WorkerCommand, WorkerLaunch
from src.earnings_transcripts.runtime.worker import run_worker

_ROOT = Path(__file__).resolve().parents[1]
_SPEC_NAME = "offline-fixture.json"


def fixture_worker(factory: str, spec: dict[str, Any]) -> WorkerLaunch:
    """Compose the real worker with an offline transport in an owned workspace."""
    def prepare(request: Path) -> WorkerCommand:
        (request.parent / _SPEC_NAME).write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        return WorkerCommand(
            (sys.executable, "-u", "-X", "faulthandler", "-m", "tests.worker_fixture", factory, str(request)),
            cwd=_ROOT,
        )
    return prepare


def main() -> int:
    reference, request = sys.argv[1:]
    module, _, name = reference.partition(":")

    def open_fixture(workdir: Path):
        factory = getattr(importlib.import_module(module), name)
        return factory(json.loads((workdir / _SPEC_NAME).read_bytes()), {"workdir": str(workdir)})

    return run_worker([request], open_session=open_fixture)


if __name__ == "__main__":
    raise SystemExit(main())
