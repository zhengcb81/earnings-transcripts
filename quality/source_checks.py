"""Run the S6 source-inventory check over the ET owner boundary."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

_STORAGE_OWNER = "src/earnings_transcripts/cli/feedback_cli.py"
_MACHINE_ENTRY_POINTS = (
    "transcript_tool.py",
    "src/earnings_transcripts/cli/tool_cli.py",
    "feedback_control.py",
    "src/earnings_transcripts/cli/feedback_cli.py",
    "tools/feedback_owner.py",
)
# Owner diagnostic primitives and the reviewed logging-only ContextVar, so the
# v2 ruleset can tell a reported failure from a swallowed one.
_LOG_CONTEXT = "src/earnings_transcripts/observability/retrieval_diagnostics.py:_capture"
_LOG_SINKS = (
    "record_local_failure", "warn_optional_failure", "report_entry_failure",
    "_report_http_log_failure", "_report_request_failure", "note_failure",
    "log_provider_failure", "log_exception_trace", "_map_listing_failure",
    "_write_error_diagnostic", "note_pipe_failure", "note_release_failure",
    "note_cleanup_failure",
)
_LOG_WRITER_BOOL = "append_failure"
# AT-14 stays out until the three remaining entrypoints are really wrapped:
# the worker owns a machine stderr protocol, and both tools are standalone
# stdlib scripts. Recorded as the single open v2 gate item, not waived.
_ZERO_RULES = ("AT-11", "AT-13")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--record-baseline", action="store_true")
    settings = parser.parse_args()
    root = settings.root.resolve(strict=True)
    mode = "baseline" if settings.record_baseline else "scan"
    command = [
        sys.executable, "-B", "-m", "quality.anti_trick_gate_spec", mode,
        "--root", str(root), "--pyproject", "pyproject.toml",
        "--log-context", _LOG_CONTEXT, "--log-writer-bool", _LOG_WRITER_BOOL,
    ]
    for sink in _LOG_SINKS:
        command.extend(("--log-sink", sink))
    for source in sorted(root.glob("*.py")):
        command.extend(("--source", source.name))
    command.extend(("--source", "src", "--source", "tools", "--storage", _STORAGE_OWNER))
    for source in _MACHINE_ENTRY_POINTS:
        command.extend(("--machine-entry", source))
    if not settings.record_baseline:
        command.extend(("--strict", "--no-slack", "--baseline",
                        str(root / "quality" / "ratchet_baseline.json")))
        for rule in _ZERO_RULES:
            command.extend(("--zero-rule", rule))
    result = subprocess.run(
        command, check=False, stdin=subprocess.DEVNULL, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
