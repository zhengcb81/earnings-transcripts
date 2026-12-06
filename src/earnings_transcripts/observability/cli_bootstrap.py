"""Shared pre-import and entrypoint bootstrap for ET CLI and worker commands.

This module sits strictly inside the stdlib-only observability layer (zero
provider, HTTP, or translation imports) so every entrypoint can bind startup,
import, argument, and runtime failures into redacted local diagnostics without
polluting machine stdout or leaking raw tracebacks or credentials.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
import subprocess
import sys

from .retrieval_diagnostics import exception_trace
from .runtime_logging import (
    DiagnosticArgumentParser,
    record_local_failure,
    track_entry,
)
from .runtime_scope import source_fingerprint
from .transcript_feedback import observed_entry as observed_entry, report_entry_failure


def diagnostic_argument_parser(*, description: str) -> argparse.ArgumentParser:
    """Return a credential-redacting ArgumentParser for CLI entrypoints."""
    return DiagnosticArgumentParser(description=description)


def bootstrap_entry(
    entry: str,
    runner: Callable[[], int],
    *,
    owner: bool = False,
    source_file: str | None = None,
) -> int:
    """Execute one CLI entrypoint body under ET's credential-safe diagnostics."""
    raw_source = source_file or getattr(getattr(runner, "__code__", None), "co_filename", __file__)
    source = raw_source if isinstance(raw_source, str) else __file__
    with track_entry(entry, source) as diagnostics:
        try:
            return runner()
        except SystemExit as error:
            if error.code:
                report_entry_failure(
                    entry,
                    diagnostics.stage,
                    error,
                    expected=error.code == 2,
                    publish=not owner,
                    runtime=diagnostics,
                )
            raise
        except KeyboardInterrupt as error:
            report_entry_failure(
                entry,
                diagnostics.stage,
                error,
                publish=not owner,
                runtime=diagnostics,
            )
            raise
        except Exception as error:
            report_entry_failure(
                entry,
                diagnostics.stage,
                error,
                publish=not owner,
                runtime=diagnostics,
            )
            if not diagnostics.machine_stderr and sys.stderr is not None:
                sys.stderr.write(f"error: {entry}: {type(error).__name__} ({diagnostics.stage})\n")
            return 1
        finally:
            if not diagnostics.machine_stderr:
                diagnostics.flush_warnings()


def run_delegated_entry(entry: str, script_path: Path, argv: list[str]) -> int:
    """Launch a compatibility checkout wrapper under guarded error reporting.

    The delegated target owns its own ``observed_entry`` diagnostics on normal
    execution; this wrapper only captures launch-stage exceptions before the
    child starts so failure records are never duplicated.
    """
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
        report_entry_failure(entry, "launch", error, publish=False)
        if sys.stderr is not None:
            sys.stderr.write(f"error: {entry}: {type(error).__name__} (launch)\n")
        return 1


def run_worker_entry(
    argv: list[str],
    runner: Callable[[list[str]], int],
    *,
    source_file: str,
) -> int:
    """Wrap the internal retrieval worker entrypoint without altering its private pipe."""
    try:
        return runner(argv)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as error:
        record_local_failure(
            "worker_bootstrap_failure",
            {
                "entry": "retrieval_worker",
                "stage": "bootstrap",
                "entry_source_sha256": source_fingerprint(source_file),
                "exception_trace": exception_trace(error),
            },
        )
        return 1
