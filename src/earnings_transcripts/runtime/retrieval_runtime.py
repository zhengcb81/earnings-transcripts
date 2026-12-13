"""Parent-side supervisor that makes provider retrieval a hard deadline.

One retrieval operation is executed by one internal worker subprocess
(``retrieval_worker.py``) or, when caller-supervised in-process execution is
requested (``ET_INPROCESS=1`` / ``inprocess=True``), directly under one
``BatchBudget``. The parent starts a monotonic deadline when the formal
operation starts, waits with exactly that remaining float budget, stops the
worker tree of an expired operation inside a fixed cleanup grace, and reads
the bounded atomic result file. A valid, complete result file already written
by a cleanly exited worker is accepted even if the monotonic clock ticks past
deadline during read; a worker that dies without a trustworthy usage report is
recorded as unknown consumption.

The child records structural failure details in its private workdir. The
parent drains stderr and retains only known exception categories as a fallback
when those details are unavailable. Raw stderr is never stored or forwarded.
Only the owner merges diagnostics into the local log and feedback record.

The worker envelope is internal: it never appears on the public tool stdout,
never carries credentials (the FMP key travels only through the controlled
process environment), and never changes any request/response schema.
"""

from __future__ import annotations

from importlib import import_module
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Literal, TypedDict

from ..contracts.retrieval_budget import BatchBudget, BudgetSession
from ..observability.retrieval_diagnostics import (
    WorkerStderr,
    capture_provider_failure,
    exception_trace,
    log_exception_trace,
    read_exception_trace,
    safe_exception_types,
)
from .retrieval_lifecycle import TRACE_ENV, RetrievalTrace
from .retrieval_process import WorkerCommand, WorkerLaunch, kill_worker_group, worker_launch_options
from ..contracts.retrieval_protocol import (
    RetrievalOutcome as RetrievalOutcome,
    REQUEST_FILENAME,
    RESULT_FILENAME,
    WORKER_ERROR_FILENAME,  # re-exported: the parent reads what the child wrote
    WORKER_ERROR_SCHEMA,
    WORKER_PROTOCOL,  # noqa: F401  re-exported: existing callers/tests read it here
    build_request_envelope,
    encode_envelope,
    encode_result_envelope,
    expected_request_id,
    expected_schemas,
    parse_result_envelope,
    result_transfer_limit,
    result_within_limit,
)
from ..observability.runtime_logging import record_local_failure
from ..observability.runtime_scope import (
    FEEDBACK_ATTEMPT_ID_ENV,
    FEEDBACK_DIR_ENV,
    FEEDBACK_DISABLED_ENV,
    FEEDBACK_OUT_ENV,
    FEEDBACK_RUN_ID_ENV,
    public_request,
    run_identity,
    safe_public_word,
)
from ..contracts.transcript_provider_settings import DEFAULT_PROVIDER_SETTINGS, ProviderSettings

_logger = logging.getLogger(__name__)
_WORKER_PHASES = {"envelope", "budget", "bootstrap", "launcher", "dispatch", "encode", "write", "process_scope"}
_WORKER_REFUSALS = {
    "invalid_request_envelope", "invalid_provider_settings", "invalid_budget",
    "invalid_budget_seconds", "invalid_budget_quota", "result_transfer_limit",
}

# Reaping a stopped worker shares one fixed cleanup window.
CLEANUP_GRACE_SECONDS = 1.0
INPROCESS_ENV = "ET_INPROCESS"
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})


def _inprocess_requested(
    inprocess: bool | None,
    launch_worker: WorkerLaunch,
    session_factory: Callable[[], Any] | None,
) -> bool:
    if inprocess is not None:
        return bool(inprocess)
    if session_factory is not None:
        return True
    if launch_worker is not default_worker_launch:
        return False
    raw = os.environ.get(INPROCESS_ENV)
    return isinstance(raw, str) and raw.strip().lower() in _TRUTHY_FLAGS


def _valid_remaining_seconds(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _valid_optional_quota(value: Any) -> bool:
    return value is None or (type(value) is int and value >= 0)


def _budget_refusal(
    *,
    failure_code: str,
    trace: RetrievalTrace,
    history_written: bool,
    diagnostic_identity: tuple[str, str],
) -> RetrievalOutcome:
    usage = {"requests_used": 0, "response_bytes_used": 0, "exhausted": None}
    diagnostics: dict[str, Any] = {
        "supervisor_stage": "budget",
        "supervisor_detail": failure_code,
        "provider_activity": "not_started",
        "worker_exit_code": 1,
        "worker_pid": None,
        "worker_phase": "budget",
        "worker_failure_code": failure_code,
        "worker_exceptions": None,
        "worker_stderr_type": None,
        "load_failure": None,
    }
    recorded = trace.emit(
        "supervisor_finished",
        result_status=None,
        outcome="worker_failure",
        usage=usage,
        worker_exit_code=1,
        provider_activity="not_started",
        diagnostics=diagnostics,
    )
    if not (recorded and history_written):
        diagnostics = {**diagnostics, "lifecycle_log_unavailable": True}
    record_local_failure("retrieval_worker", diagnostics, identity=diagnostic_identity)
    return RetrievalOutcome(None, usage, "worker_failure", 1, diagnostics)


def _clamped_inprocess_payload(payload: Any, budget: BatchBudget) -> Any:
    """Return a shallow copy with timeout_seconds clamped to remaining budget."""
    if not isinstance(payload, dict):
        return payload
    timeout = payload.get("timeout_seconds")
    if type(timeout) is not int or timeout < 1:
        return payload
    clamped = max(1, min(timeout, math.ceil(max(0.0, budget.remaining_seconds()))))
    if clamped == timeout:
        return payload
    updated = dict(payload)
    updated["timeout_seconds"] = clamped
    return updated


def _run_inprocess(
    operation: str,
    payload: dict[str, Any],
    *,
    remaining_seconds: float,
    requests_left: int | None,
    response_bytes_left: int | None,
    include_source_payload: bool,
    provider_settings: ProviderSettings,
    fmp_api_key: str | None,
    session_factory: Callable[[], Any] | None,
    log_worker_diagnostics: bool,
    diagnostic_identity: tuple[str, str],
    trace: RetrievalTrace,
    history_written: bool,
) -> RetrievalOutcome:
    """Execute one retrieval in-process for caller-supervised invocations.

    Provider and HTTP modules are imported lazily here so importing
    ``retrieval_runtime`` keeps its zero-provider-dependency isolation.
    """
    if not _valid_remaining_seconds(remaining_seconds):
        return _budget_refusal(
            failure_code="invalid_budget_seconds",
            trace=trace,
            history_written=history_written,
            diagnostic_identity=diagnostic_identity,
        )
    if float(remaining_seconds) <= 0:
        outcome = RetrievalOutcome(
            result=None,
            usage={"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
            reason="deadline",
            exit_code=None,
            diagnostics={
                "supervisor_stage": "deadline",
                "supervisor_detail": "budget_already_spent",
                "worker_exit_code": None,
                "worker_pid": None,
                "worker_phase": None,
                "worker_exceptions": None,
                "worker_stderr_type": None,
                "load_failure": None,
            },
        )
        trace.emit(
            "supervisor_finished",
            result_status="deadline_exceeded",
            provider_activity="not_started",
            usage=outcome.usage,
        )
        return outcome
    if not _valid_optional_quota(requests_left) or not _valid_optional_quota(response_bytes_left):
        return _budget_refusal(
            failure_code="invalid_budget_quota",
            trace=trace,
            history_written=history_written,
            diagnostic_identity=diagnostic_identity,
        )

    budget = BatchBudget(requests_left, float(remaining_seconds), response_bytes_left, 0)
    effective_payload = _clamped_inprocess_payload(payload, budget)

    phase = "bootstrap"
    usage: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    reason: str | None = None
    diagnostics: dict[str, Any] | None = None
    exit_code: int = 0
    provider_activity = "not_started"

    try:
        provider_api = import_module("..providers.transcript_api", __package__)
        if session_factory is None:
            from requests import Session

            def open_session() -> Any:
                return BudgetSession(Session(), budget)
        else:
            def open_session() -> Any:
                return BudgetSession(session_factory(), budget)

        phase = "dispatch"
        provider_activity = "possibly_dispatched"
        trace.emit("provider_phase_entered", provider_activity=provider_activity, usage=None)
        resolved_key = fmp_api_key if fmp_api_key is not None else os.environ.get("FMP_API_KEY")
        with capture_provider_failure() as provider_trace:
            if operation == "fetch":
                raw_result = provider_api.fetch_transcript(
                    effective_payload,
                    session_factory=open_session,
                    fmp_api_key=resolved_key,
                    include_source_payload=include_source_payload,
                    provider_settings=provider_settings,
                )
            elif operation == "discover":
                raw_result = provider_api.discover_transcripts(
                    effective_payload,
                    session_factory=open_session,
                    provider_settings=provider_settings,
                )
            elif operation == "fetch-candidate":
                raw_result = provider_api.fetch_transcript_candidate(
                    effective_payload,
                    session_factory=open_session,
                    include_source_payload=include_source_payload,
                    provider_settings=provider_settings,
                )
            elif operation == "list":
                if not isinstance(effective_payload, dict):
                    raise ValueError("list payload must be an object")
                raw_result = provider_api.list_transcript_candidates(
                    **effective_payload,
                    session_factory=open_session,
                    provider_settings=provider_settings,
                )
            else:
                raise ValueError(f"unknown operation: {operation!r}")

        phase = "encode"
        usage = budget.usage_snapshot()
        trace.emit("provider_returned", provider_activity=provider_activity, usage=usage)
        encoded = encode_result_envelope(usage=usage, result=raw_result)
        if not result_within_limit(encoded, payload, response_bytes_left):
            exit_code = 2
            reason = "worker_failure"
            diagnostics = {
                "supervisor_stage": "result_load",
                "supervisor_detail": "inprocess",
                "worker_exit_code": 2,
                "worker_pid": None,
                "worker_phase": phase,
                "worker_failure_code": "result_transfer_limit",
                "worker_exceptions": None,
                "worker_stderr_type": None,
                "load_failure": "result_too_large",
            }
        else:
            envelope = json.loads(encoded)
            result, usage, reason = parse_result_envelope(
                envelope,
                expected_request_id=expected_request_id(operation, payload),
                expected_schemas=expected_schemas(operation, include_source_payload),
            )
            if reason is not None:
                exit_code = 1
                diagnostics = {
                    "supervisor_stage": "result_load",
                    "supervisor_detail": "inprocess",
                    "worker_exit_code": 1,
                    "worker_pid": None,
                    "worker_phase": phase,
                    "worker_exceptions": None,
                    "worker_stderr_type": None,
                    "load_failure": "result_rejected",
                }
            elif provider_trace or (
                result is not None and result.get("error_code") == "unexpected_provider_failure"
            ):
                exceptions = [fact["type"] for fact in provider_trace] if provider_trace else []
                diagnostics = {
                    "supervisor_stage": "provider_error",
                    "supervisor_detail": "inprocess",
                    "worker_exit_code": 0,
                    "worker_pid": None,
                    "worker_phase": "dispatch",
                    "worker_exceptions": exceptions or None,
                    "worker_stderr_type": exceptions[0] if exceptions else None,
                    "load_failure": None,
                }
                if provider_trace:
                    diagnostics["worker_exception_trace"] = provider_trace
    except Exception as exc:
        exit_code = 1
        usage = budget.usage_snapshot()
        reason = "worker_failure"
        trace_facts = exception_trace(exc)
        exceptions = [fact["type"] for fact in trace_facts]
        diagnostics = {
            "supervisor_stage": "inprocess_error",
            "supervisor_detail": None,
            "worker_exit_code": 1,
            "worker_pid": None,
            "worker_phase": phase,
            "worker_exceptions": exceptions,
            "worker_exception_trace": trace_facts,
            "worker_stderr_type": exceptions[0] if exceptions else type(exc).__name__,
            "load_failure": None,
        }
        if log_worker_diagnostics:
            log_exception_trace(_logger, logging.ERROR, "inprocess retrieval failure phase=%s", exc, phase)

    recorded = trace.emit(
        "supervisor_finished",
        result_status=safe_public_word(result.get("status"), fallback="status") if result else None,
        outcome=reason or "completed",
        usage=usage,
        worker_exit_code=exit_code,
        provider_activity=provider_activity,
        diagnostics=diagnostics,
    )
    if not (recorded and history_written):
        diagnostics = {**(diagnostics or {}), "lifecycle_log_unavailable": True}
    if diagnostics is not None:
        record_local_failure("retrieval_worker", diagnostics, identity=diagnostic_identity)
    return RetrievalOutcome(result, usage, reason, exit_code, diagnostics)


class _CleanupFailure(TypedDict):
    stage: Literal["remove_workdir", "exit_unconfirmed", "stop_descendants"]
    exception_type: str | None
    errno: int | None


def _read_worker_error(workdir: Path) -> dict[str, Any]:
    """The child's own sanitized diagnostic; unreadable stays unknown."""
    try:
        payload = json.loads((workdir / WORKER_ERROR_FILENAME).read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != WORKER_ERROR_SCHEMA:
        return {}
    phase = payload.get("phase")
    trace = read_exception_trace(payload.get("exception_trace"))
    exceptions = [fact["type"] for fact in trace] or safe_exception_types(payload.get("exception_types"))
    result: dict[str, Any] = {
        "worker_phase": phase if isinstance(phase, str) and phase in _WORKER_PHASES else None,
        "worker_exceptions": exceptions,
    }
    reason = payload.get("failure_code")
    if isinstance(reason, str) and reason in _WORKER_REFUSALS:
        result["worker_failure_code"] = reason
    if trace:
        result["worker_exception_trace"] = trace
    return result


def _child_diagnostics(
    *,
    workdir: Path,
    exit_code: int | None,
    stage: str,
    detail: str | None = None,
    log_to_console: bool = True,
    stderr: WorkerStderr,
) -> dict[str, Any]:
    """One sanitized diagnostic dict for this supervised retrieval."""
    child = _read_worker_error(workdir)
    if exit_code is not None:
        stderr.finish()
    if not child.get("worker_exception_trace") and stderr.exception_trace:
        child["worker_exception_trace"] = stderr.exception_trace
        child["worker_exceptions"] = [fact["type"] for fact in stderr.exception_trace]
    exceptions = child.get("worker_exceptions") or []
    stderr_type = exceptions[0] if exceptions else stderr.type_hint
    if log_to_console and (exceptions or exit_code not in (None, 0)):
        _logger.error(
            "retrieval worker failure stage=%s detail=%s exit_code=%s worker_phase=%s "
            "stderr_type=%s exception_trace=%s",
            stage,
            detail,
            exit_code,
            child.get("worker_phase"),
            stderr_type,
            child.get("worker_exception_trace", exceptions),
        )
    diagnostics = {
        "supervisor_stage": stage,
        "supervisor_detail": detail,
        "worker_exit_code": exit_code,
        "worker_pid": None,
        "worker_phase": None,
        "worker_exceptions": None,
        **child,
        "worker_stderr_type": stderr_type,
        "load_failure": None,
    }
    if stderr.diagnostic_write_error is not None:
        diagnostics["worker_diagnostic_write_error"] = stderr.diagnostic_write_error
    if stderr.pipe_failure is not None:
        diagnostics["worker_pipe_failure"] = stderr.pipe_failure
    return diagnostics


def default_worker_launch(request_path: Path) -> WorkerCommand:
    """Choose ET’s own installed or checkout worker without consulting the request."""
    target: tuple[str, ...]
    if __package__.startswith("src."):
        checkout = Path(__file__).resolve().parents[3]
        target = (str(checkout / "retrieval_worker.py"),)
    else:
        target = ("-I", "-m", __package__ + ".worker")
    return WorkerCommand((sys.executable, "-u", "-X", "faulthandler", *target, str(request_path)))


def run_retrieval(
    operation: str,
    payload: dict[str, Any],
    *,
    remaining_seconds: float,
    requests_left: int | None,
    response_bytes_left: int | None,
    include_source_payload: bool = False,
    provider_settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
    fmp_api_key: str | None = None,
    launch_worker: WorkerLaunch = default_worker_launch,
    temp_root: Path | None = None,
    log_worker_diagnostics: bool = True,
    diagnostic_identity: tuple[str, str] | None = None,
    inprocess: bool | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> RetrievalOutcome:
    """Run one provider retrieval in a worker under one absolute deadline.

    ``remaining_seconds`` is the caller's remaining float budget (a batch
    passes its shared remaining time, never a fresh full budget per file).
    ``requests_left`` / ``response_bytes_left`` are the batch quotas the worker
    must enforce mid-flight independently; each ``None`` omits only that quota.
    A response-only operation must not silently become unlimited.
    """
    diagnostic_identity = diagnostic_identity or run_identity()
    trace = RetrievalTrace.create(operation, payload, diagnostic_identity)
    history_written = trace.emit("started", request=public_request(payload), usage=None)
    if not _valid_remaining_seconds(remaining_seconds):
        return _budget_refusal(
            failure_code="invalid_budget_seconds",
            trace=trace,
            history_written=history_written,
            diagnostic_identity=diagnostic_identity,
        )
    deadline = time.monotonic() + max(0.0, float(remaining_seconds))
    if remaining_seconds <= 0:
        outcome = RetrievalOutcome(
            result=None,
            usage={
                "requests_used": 0,
                "response_bytes_used": 0,
                "exhausted": None,
            },
            reason="deadline",
            exit_code=None,
            diagnostics={
                "supervisor_stage": "deadline",
                "supervisor_detail": "budget_already_spent",
                "worker_exit_code": None,
                "worker_pid": None,
                "worker_phase": None,
                "worker_exceptions": None,
                "worker_stderr_type": None,
                "load_failure": None,
            },
        )
        trace.emit("supervisor_finished", result_status="deadline_exceeded",
                   provider_activity="not_started", usage=outcome.usage)
        return outcome

    if _inprocess_requested(inprocess, launch_worker, session_factory):
        return _run_inprocess(
            operation,
            payload,
            remaining_seconds=remaining_seconds,
            requests_left=requests_left,
            response_bytes_left=response_bytes_left,
            include_source_payload=include_source_payload,
            provider_settings=provider_settings,
            fmp_api_key=fmp_api_key,
            session_factory=session_factory,
            log_worker_diagnostics=log_worker_diagnostics,
            diagnostic_identity=diagnostic_identity,
            trace=trace,
            history_written=history_written,
        )

    workdir: Path | None = None
    process: subprocess.Popen[bytes] | None = None
    stderr: WorkerStderr | None = None

    def child_diagnostics(stage: str, detail: str | None = None) -> dict[str, Any]:
        assert workdir is not None and process is not None and stderr is not None
        return _child_diagnostics(
            workdir=workdir,
            exit_code=process.returncode,
            stage=stage,
            detail=detail,
            log_to_console=log_worker_diagnostics,
            stderr=stderr,
        ) | {"worker_pid": process.pid}

    def finish(
        result: dict[str, Any] | None,
        usage: dict[str, Any] | None,
        reason: str | None,
        diagnostics: dict[str, Any] | None,
        *,
        exit_confirmed: bool = True,
    ) -> RetrievalOutcome:
        if process is not None and process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        cleanup = None
        if process is not None and exit_confirmed:
            try:
                kill_worker_group(process.pid)
            except OSError as error:
                cleanup = _CleanupFailure(
                    stage="stop_descendants", exception_type=type(error).__name__, errno=error.errno
                )
        if workdir is not None and cleanup is None:
            cleanup = (
                _remove_workdir(workdir) if exit_confirmed
                else _CleanupFailure(stage="exit_unconfirmed", exception_type=None, errno=None)
            )
        if cleanup is not None:
            if diagnostics is None:
                diagnostics = child_diagnostics("cleanup")
            diagnostics["cleanup_failure"] = cleanup
            if log_worker_diagnostics:
                print(
                    "error: retrieval_cleanup_failed: "
                    f"stage={cleanup['stage']} exception_type={cleanup['exception_type']} "
                    f"errno={cleanup['errno']}",
                    file=sys.stderr,
                )
        if stderr is not None and diagnostics is None and exit_confirmed:
            stderr.finish()
        recorded = trace.emit(
            "supervisor_finished",
            result_status=safe_public_word(result.get("status"), fallback="status") if result else None,
            outcome=reason or "completed",
            usage=usage,
            worker_exit_code=process.returncode if process else None,
            provider_activity=("not_started" if process is None else "possibly_dispatched"),
            diagnostics=diagnostics,
        )
        if not (recorded and history_written):
            diagnostics = {**(diagnostics or {}), "lifecycle_log_unavailable": True}
        if diagnostics is not None:
            record_local_failure("retrieval_worker", diagnostics, identity=diagnostic_identity)
        return RetrievalOutcome(result, usage, reason, process.returncode if process else None, diagnostics)

    # Prepare, stage the envelope and launch within the same attempt as the
    # worker result. No provider activity is possible until Popen succeeds.
    stage = "prepare_workdir"
    try:
        if temp_root is not None:
            temp_root = Path(temp_root)
            temp_root.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(
            prefix="et-retrieval-", dir=str(temp_root) if temp_root is not None else None,
        ))
        stage = "write_request"
        request_path = workdir / REQUEST_FILENAME
        result_path = workdir / RESULT_FILENAME
        envelope = build_request_envelope(
            operation,
            payload,
            include_source_payload=include_source_payload,
            provider_settings=provider_settings,
            budget={
                "seconds_remaining": remaining_seconds,
                "requests_left": requests_left,
                "response_bytes_left": response_bytes_left,
            },
        )
        request_path.write_bytes(encode_envelope(envelope))

        stage = "start_worker"
        env = os.environ.copy()
        if fmp_api_key:
            env["FMP_API_KEY"] = fmp_api_key
        # Only the owning parent can publish feedback artifacts.
        for name in (FEEDBACK_OUT_ENV, FEEDBACK_RUN_ID_ENV, FEEDBACK_ATTEMPT_ID_ENV, FEEDBACK_DIR_ENV):
            env.pop(name, None)
        env[FEEDBACK_DISABLED_ENV] = "1"
        env[TRACE_ENV] = trace.environment()
        history_written = trace.emit("worker_start_requested", usage=None) and history_written
        command = launch_worker(request_path)
        process = subprocess.Popen(
            command.arguments,
            cwd=command.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            **worker_launch_options(),
        )
    except (OSError, TypeError, ValueError) as error:
        exception_facts = exception_trace(error)
        diagnostics: dict[str, Any] | None = {
            "supervisor_stage": stage,
            "supervisor_exception_trace": exception_facts,
            "provider_activity": "not_started",
            "worker_exit_code": None,
            "worker_pid": None,
        }
        if log_worker_diagnostics:
            log_exception_trace(_logger, logging.ERROR, "retrieval worker did not start stage=%s", error, stage)
        return finish(
            None, {"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
            "worker_not_started", diagnostics,
        )
    assert process.stderr is not None
    stderr = WorkerStderr(process.stderr)

    if not _wait_until(process, deadline):
        stopped = _stop_process(process)
        # If the worker already wrote a valid complete result.json and exited 0
        # right as the monotonic clock ticked past deadline, accept it cleanly.
        if stopped and process.returncode == 0 and result_path.is_file():
            result, usage, reason = _load_result_file(
                result_path,
                expected_request_id=expected_request_id(operation, payload),
                expected_schemas=expected_schemas(operation, include_source_payload),
                deadline=deadline,
                max_bytes=result_transfer_limit(payload, response_bytes_left),
            )
            if reason is None and result is not None:
                diagnostics = (
                    child_diagnostics("provider_error")
                    if result.get("error_code") == "unexpected_provider_failure"
                    else None
                )
                return finish(result, usage, None, diagnostics)
        diagnostics = child_diagnostics(
            "deadline", None if stopped else "exit_unconfirmed"
        )
        return finish(None, None, "deadline", diagnostics, exit_confirmed=stopped)

    if process.returncode != 0:
        return finish(None, None, "worker_failure", child_diagnostics("worker_exit"))

    result, usage, reason = _load_result_file(
        result_path,
        expected_request_id=expected_request_id(operation, payload),
        expected_schemas=expected_schemas(operation, include_source_payload),
        deadline=deadline,
        max_bytes=result_transfer_limit(payload, response_bytes_left),
    )
    if reason is not None:
        diagnostics = child_diagnostics("result_load")
        diagnostics["load_failure"] = _result_load_cause(
            result_path, max_bytes=result_transfer_limit(payload, response_bytes_left)
        )
        return finish(result, usage, reason, diagnostics)
    diagnostics = (
        child_diagnostics("provider_error")
        if result is not None and result.get("error_code") == "unexpected_provider_failure"
        else None
    )
    return finish(result, usage, None, diagnostics)


def _wait_until(process: subprocess.Popen, deadline: float) -> bool:
    """Wait for exit with exactly the remaining deadline; never round it."""
    try:
        process.wait(timeout=max(0.0, deadline - time.monotonic()))
        return True
    except subprocess.TimeoutExpired:
        return process.poll() is not None


def _stop_process(process: subprocess.Popen) -> bool:
    """Hard-stop the owned tree and give the OS one bounded interval to reap it."""
    grace_deadline = time.monotonic() + CLEANUP_GRACE_SECONDS
    with suppress(OSError):
        kill_worker_group(process.pid)
    # On Windows, the worker's own job handle closes when this process exits.
    # On POSIX this also covers a failed group signal to the direct child.
    with suppress(OSError):
        process.kill()
    return _wait_until(process, grace_deadline)


def _remove_workdir(workdir: Path) -> _CleanupFailure | None:
    """Reclaim this operation's temp results, retaining only structural failure facts."""
    try:
        shutil.rmtree(workdir)
    except FileNotFoundError:
        return None
    except OSError as exc:
        types = safe_exception_types([type(exc).__name__])
        return _CleanupFailure(
            stage="remove_workdir",
            exception_type=types[0] if types else "OSError",
            errno=exc.errno if type(exc.errno) is int else None,
        )
    return None


def _result_load_cause(path: Path, *, max_bytes: int) -> str:
    """The sanitized parent-side load-failure word for the diagnostics.

    Kept out of ``_load_result_file`` so the loader's 3-tuple contract —
    frozen by the runtime contract isolation test — stays unchanged; the
    classification re-derives the same bounded conditions on failure paths
    only.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return "result_unreadable"
    if size > max_bytes:
        return "result_too_large"
    try:
        json.loads(path.read_bytes())
    except (OSError, ValueError):
        return "result_unparseable"
    return "result_rejected"


def _load_result_file(
    path: Path,
    *,
    expected_request_id: str | None,
    expected_schemas: set[str] | None,
    deadline: float,
    max_bytes: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Bounded read + protocol validation for an already-written worker result.

    The protocol module owns envelope identity/shape/usage rules; this function
    enforces the file-size bound and accepts a valid, complete result even if
    the monotonic clock ticked past ``deadline`` during read.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None, None, "worker_failure"
    if size > max_bytes:
        return None, None, "worker_failure"
    try:
        envelope = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None, None, "worker_failure"
    result, usage, reason = parse_result_envelope(
        envelope,
        expected_request_id=expected_request_id,
        expected_schemas=expected_schemas,
    )
    if reason is not None:
        return result, usage, reason
    # A complete, valid, size-bounded result.json written by the worker is
    # accepted even if the monotonic clock ticked past deadline during read.
    return result, usage, None
