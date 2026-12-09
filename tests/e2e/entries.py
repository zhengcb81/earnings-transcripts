"""Composition root for retrieval E2E runs: shipped CLI code, loopback provider.

Invoked as a real subprocess, for example::

    python -B -m tests.e2e.entries scraper <spec.json> --periods 2026Q1 --output <dir>

The module calls the *production* command function (``scraper_cli.run_scraper`` /
``tool_cli.run_tool``) in this process with the same application composition
seam the package already exposes for a composed application, and replaces only
the retrieval worker's transport target with the loopback provider. No
production module is patched, and stdout/stderr are the child's real streams.

Using the composition root is unavoidable: the shipped CLI resolves the public
provider host from a constant and offers no base-URL setting, so an offline run
must compose the worker itself. Everything else about the run — argument
parsing, config loading, budgets, provider settings, original rendering,
receipts, manifests, diagnostics and exit codes — is the shipped code.
"""

from __future__ import annotations

import json
import sys
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.cli import scraper_cli, tool_cli  # noqa: E402
from src.earnings_transcripts.runtime import retrieval_runtime  # noqa: E402
from tests.worker_fixture import fixture_worker  # noqa: E402

LAUNCH = "tests.e2e.loopback:build_loopback_session"


def _spec(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _scraper(spec: dict, argv: list[str]) -> int:
    app = scraper_cli.BatchApplication(
        scraper_cli.load_config,
        scraper_cli.load_companies,
        launch_worker=fixture_worker(LAUNCH, spec),
        worker_root=Path(spec["worker_root"]),
    )
    return scraper_cli.run_scraper(argv, app)


def _tool(spec: dict, argv: list[str]) -> int:
    def retrieve(request):
        supervisor = partial(
            retrieval_runtime.run_retrieval,
            launch_worker=fixture_worker(LAUNCH, spec),
            temp_root=Path(spec["worker_root"]),
        )
        return tool_cli.supervised_retrieval(request, supervisor)

    app = tool_cli.TranscriptTool(provider_settings=None, retrieve=retrieve)
    return tool_cli.run_tool(argv, app)


_COMMANDS = {"scraper": _scraper, "tool": _tool}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        sys.stderr.write("usage: -m tests.e2e.entries <scraper|tool> <spec.json> [args...]\n")
        return 2
    command, spec_path, rest = args[0], args[1], args[2:]
    handler = _COMMANDS.get(command)
    if handler is None:
        sys.stderr.write(f"unknown command: {command}\n")
        return 2
    if rest and rest[0] == "--":
        rest = rest[1:]
    return handler(_spec(Path(spec_path)), rest)


if __name__ == "__main__":
    raise SystemExit(main())
