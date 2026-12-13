"""Application composition for the exact-period JSON machine command.

The installed CLI supervises one ET-owned worker for every admitted request.
Preflight refusals, native metering, machine output and feedback share one
invocation. Provider code lives in the worker, outside this application.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..runtime import retrieval_runtime
from ..observability import transcript_feedback
from ..runtime.retrieval_lifecycle import RetrievalTrace
from ..observability.runtime_logging import EntryDiagnostics
from ..observability.runtime_scope import public_request, safe_public_word, step_id
from ..storage.config import load_config
from ..contracts.transcript_contracts import (
    ADAPTER_VERSION,
    DISCOVERY_RESULT_SCHEMA,
    MAX_TIMEOUT_SECONDS,
    RESULT_SCHEMA,
    RESULT_SCHEMA_WITH_SOURCE_PAYLOAD,
)
from ..contracts.transcript_preflight import preflight_transcript_fetch
from ..contracts.transcript_provider_settings import (
    ProviderSettings,
    provider_operation_capability,
    provider_settings_from_sources,
)

#: The version of the product that a run observed. The observation names this
#: version; the projection that wrote the observation names its own version in
#: the detail record.
PRODUCT_VERSION = f"earnings-transcripts-transcript-tool/{ADAPTER_VERSION}"


def _wire_failure(
    schema_version: str,
    request_id: Any,
    status: str,
    error_code: str,
    provider: str,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "request_id": request_id,
        "status": status,
        "error_code": error_code,
        "provider": provider,
    }


def _operation_deadline(request: Any) -> float:
    """Remaining float seconds for one formal retrieval operation."""
    if isinstance(request, dict):
        value = request.get("timeout_seconds")
        if type(value) is int and value >= 1:
            return float(value)
    return float(MAX_TIMEOUT_SECONDS)


@dataclass(frozen=True)
class RetrievalRequest:
    payload: Any
    operation: str
    result_schema: str
    provider_settings: ProviderSettings
    include_source_payload: bool
    report_usage: bool
    fmp_api_key: str | None = field(repr=False)
    diagnostic_identity: tuple[str, str]
    inprocess: bool = False


@dataclass(frozen=True)
class RetrievalCompletion:
    result: dict[str, Any]
    receipt: dict[str, Any] | None
    diagnostics: dict[str, Any] | None = None


def supervised_retrieval(
    request: RetrievalRequest,
    supervisor: Callable[..., retrieval_runtime.RetrievalOutcome] | None = None,
) -> RetrievalCompletion:
    """Execute one request through the configured process supervisor."""
    payload = request.payload
    supervisor = supervisor if supervisor is not None else retrieval_runtime.run_retrieval
    supervisor_kwargs: dict[str, Any] = {
        "remaining_seconds": _operation_deadline(payload),
        "requests_left": None,
        "response_bytes_left": (
            payload.get("max_response_bytes")
            if isinstance(payload, dict)
            and type(payload.get("max_response_bytes")) is int
            and payload["max_response_bytes"] > 0
            else None
        ),
        "include_source_payload": request.include_source_payload,
        "provider_settings": request.provider_settings,
        "fmp_api_key": request.fmp_api_key,
        # Machine callers decode stderr as the usage receipt. F4 and the
        # ET-owned local log still receive the supervised diagnostics.
        "log_worker_diagnostics": not request.report_usage,
        "diagnostic_identity": request.diagnostic_identity,
    }
    if request.inprocess:
        supervisor_kwargs["inprocess"] = True
    outcome = supervisor(request.operation, payload, **supervisor_kwargs)
    # Keep acquisition diagnostics out of the immutable content schema.
    receipt = {
        "schema_version": "earnings-retrieval-usage/1",
        "request_id": payload.get("request_id") if isinstance(payload, dict) else None,
        "usage_complete": outcome.usage is not None and (
            (outcome.result is not None and outcome.reason is None)
            or outcome.reason == "worker_not_started"
        ),
        "usage": outcome.usage,
    }
    if outcome.result is not None and outcome.reason is None:
        return RetrievalCompletion(outcome.result, receipt, getattr(outcome, "diagnostics", None))
    request_id = payload.get("request_id") if isinstance(payload, dict) else None
    provider = "motley_fool"
    if isinstance(payload, dict) and isinstance(payload.get("provider"), str):
        if payload["provider"]:
            provider = payload["provider"]
    if outcome.reason == "deadline":
        status, error_code = "deadline_exceeded", "provider_deadline"
    else:
        status, error_code = "provider_error", "retrieval_worker_failure"
    return RetrievalCompletion(
        _wire_failure(request.result_schema, request_id, status, error_code, provider),
        receipt,
        getattr(outcome, "diagnostics", None),
    )


def _configured_fmp_key() -> tuple[str | None, str | None]:
    """Read one explicit source; never scan files or put key/path in a result."""
    configured = os.environ.get("FMP_API_KEY_FILE")
    if configured is None:
        value = os.environ.get("FMP_API_KEY")
        return value if isinstance(value, str) and value.strip() else None, None
    if not configured.strip():
        return None, "provider_credentials_file_unavailable"
    try:
        with Path(configured).open("rb") as stream:
            raw = stream.read(4097)
    except OSError:
        return None, "provider_credentials_file_unavailable"
    if len(raw) > 4096:
        return None, "provider_credentials_file_invalid"
    try:
        value = raw.decode("utf-8-sig").strip()
    except UnicodeError:
        return None, "provider_credentials_file_invalid"
    if not value:
        return None, "provider_credentials_file_empty"
    if any(not 33 <= ord(char) <= 126 for char in value):
        return None, "provider_credentials_file_invalid"
    return value, None


def _zero_usage_receipt(request: Any) -> dict[str, Any]:
    """The native usage receipt of a run that made no provider request."""
    return {
        "schema_version": "earnings-retrieval-usage/1",
        "request_id": request.get("request_id") if isinstance(request, dict) else None,
        "usage_complete": True,
        "usage": {"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
    }


def write_usage_receipt(
    receipt: dict[str, Any], report_usage: bool
) -> dict[str, Any] | None:
    """Write the native final usage receipt to stderr; return it when published."""
    if not report_usage:
        return None
    sys.stderr.write(json.dumps(receipt, separators=(",", ":")) + "\n")
    return receipt


@dataclass(frozen=True)
class TranscriptTool:
    """Capabilities supplied once for this application instance.

    ``provider_settings`` left unset means "resolve from the environment,
    this configuration file and this command's own switch" — the one place
    that decides which sources are available. An explicit instance value pins
    the availability and the configuration file does not override it.
    """

    provider_settings: ProviderSettings | None = None
    retrieve: Callable[[RetrievalRequest], RetrievalCompletion] = supervised_retrieval
    create_recorder: Callable[..., transcript_feedback.FeedbackRecorder | None] = transcript_feedback.recorder_from_env
    publish_usage: Callable[[dict[str, Any], bool], dict[str, Any] | None] = write_usage_receipt
    evidence_ref: str | None = None


@transcript_feedback.observed_entry("transcript_tool")
def run_tool(argv: list[str] | None, app: TranscriptTool, *, runtime: EntryDiagnostics) -> int:
    """Run the machine command with the given app instance."""
    def initialize_recorder():
        recorder = app.create_recorder(identity=runtime.identity)
        if recorder is not None:
            runtime.identity = (recorder.run_id, recorder.attempt_id)
            recorder.version = PRODUCT_VERSION
            transcript_feedback.set_active_recorder(recorder)
        return recorder

    parser = transcript_feedback.RefusalCapturingParser(
        description="Fetch one exact-period untranslated earnings transcript."
    )
    entry = parser.add_mutually_exclusive_group(required=True)
    entry.add_argument("--request-stdin", action="store_true")
    entry.add_argument(
        "--capabilities",
        action="store_true",
        help="Local operation/pricing metadata; no provider requests.",
    )
    entry.add_argument(
        "--flush-observations", action="store_true",
        help="Republish saved observations for the configured run/attempt; no provider requests.",
    )
    parser.add_argument(
        "--report-usage",
        action="store_true",
        help="Emit the final supervisor usage receipt on stderr; content schema is unchanged.",
    )
    parser.add_argument(
        "--operation",
        choices=("fetch", "discover", "fetch-candidate"),
        default="fetch",
        help="Use discovery-only, candidate-bound fetch, or the legacy combined fetch.",
    )
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="Legacy compatibility flag; accepted and ignored. The command itself is the collection intent.",
    )
    parser.add_argument(
        "--no-motley-fool", "--disable-motley-fool", dest="no_motley_fool",
        action="store_true",
        help="Turn the public free source off for this run; requests naming it fail as provider_disabled.",
    )
    parser.add_argument(
        "--include-source-payload",
        action="store_true",
        help="Opt in to a bounded base64 original provider response; never writes files.",
    )
    parser.add_argument(
        "--inprocess",
        action="store_true",
        help="Run provider retrieval in-process without spawning a worker subprocess (caller-supervised mode).",
    )
    try:
        args = parser.parse_args(argv)
    except transcript_feedback.InvocationRefusal as refusal:
        recorder = initialize_recorder()
        code = transcript_feedback.refuse_invocation(
            parser,
            refusal,
            recorder,
            entry="transcript_tool",
            stage="argument-parsing",
            refusal_code="invalid_cli_arguments",
            location="transcript_tool.py#parse_args",
            runtime=runtime,
        )
        identity = (recorder.run_id, recorder.attempt_id) if recorder is not None else runtime.identity
        RetrievalTrace.create("transcript-tool", None, identity).emit(
            "invocation_refused", exit_code=code, reason="invalid_cli_arguments",
            usage={"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
        )
        transcript_feedback.finalize_delivery(recorder)
        return code
    runtime.machine_stderr = args.report_usage and not (args.capabilities or args.flush_observations)
    if args.flush_observations:
        recorder = (
            transcript_feedback.recorder_from_env(identity=runtime.identity, on_error=True)
            if app.create_recorder is transcript_feedback.recorder_from_env
            else initialize_recorder()
        )
        if recorder is not None:
            runtime.identity = (recorder.run_id, recorder.attempt_id)
            recorder.version = PRODUCT_VERSION
            transcript_feedback.set_active_recorder(recorder)
        transcript_feedback.finalize_delivery(recorder)
        return 0
    runtime.stage = "provider-settings"
    provider_settings = provider_settings_from_sources(
        config=load_config(optional=True) if app.provider_settings is None else None,
        disable_motley_fool=args.no_motley_fool,
        base=app.provider_settings,
    )
    if args.capabilities:
        result = {
            "schema_version": "earnings-provider-capabilities/1",
            "providers": {
                provider: {
                    operation: provider_operation_capability(
                        provider, operation, settings=provider_settings
                    )
                    for operation in ("fetch", "discover", "fetch-candidate")
                }
                for provider in ("fmp", "motley_fool")
            },
        }
        sys.stdout.write(
            json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        return 0
    recorder = initialize_recorder()
    identity = (recorder.run_id, recorder.attempt_id) if recorder is not None else runtime.identity
    invocation = RetrievalTrace.create("transcript-tool", None, identity)
    invocation.emit("invocation_started", requested_operation=args.operation, usage=None)
    publish_usage = app.publish_usage
    result_schema = (
        DISCOVERY_RESULT_SCHEMA
        if args.operation == "discover"
        else RESULT_SCHEMA_WITH_SOURCE_PAYLOAD
        if args.include_source_payload
        else RESULT_SCHEMA
    )
    request: Any = None
    native_receipt: dict[str, Any] | None = None
    published_receipt: dict[str, Any] | None = None
    worker_diagnostics: dict[str, Any] | None = None
    branch = "invalid-request"
    started_at: str | None = None
    runtime.begin("input-decode")
    try:
        raw = sys.stdin.read(128 * 1024 + 1)
        if len(raw.encode("utf-8")) > 128 * 1024:
            result = _wire_failure(
                result_schema,
                None,
                "invalid_request",
                "request_too_large",
                "motley_fool",
            )
            native_receipt = _zero_usage_receipt(None)
            published_receipt = publish_usage(native_receipt, args.report_usage)
        else:
            request = json.loads(raw)
            runtime.stage = "request-validation"
            invocation.emit("input_parsed", request=public_request(request),
                            retrieval_step_id=step_id(request, args.operation))
            started_detail = transcript_feedback.begin_step(
                recorder,
                request=request,
                operation=args.operation,
                evidence_ref=app.evidence_ref,
            )
            started_at = started_detail.get("started_at") if started_detail else None
            # Provider implementation is imported only on the paths that need
            # it; validation/gating is pure and stays in the parent.
            preflight = None
            if args.operation == "fetch":
                preflight = preflight_transcript_fetch(
                    request,
                    result_schema=result_schema,
                    settings=provider_settings,
                )
            runtime.stage = "provider-credentials"
            fmp_api_key, credential_error = (None, None)
            if preflight is None and args.operation == "fetch" and isinstance(request, dict) and request.get("provider") == "fmp":
                fmp_api_key, credential_error = _configured_fmp_key()
            if preflight is not None:
                result = preflight
                branch = "preflight"
                native_receipt = _zero_usage_receipt(request)
                published_receipt = publish_usage(native_receipt, args.report_usage)
            elif credential_error is not None:
                result = _wire_failure(result_schema, request.get("request_id"), "unavailable", credential_error, "fmp")
                branch = "credential"
                native_receipt = _zero_usage_receipt(request)
                published_receipt = publish_usage(native_receipt, args.report_usage)
            elif args.operation == "discover" and args.include_source_payload:
                provider = "motley_fool"
                request_id = None
                if isinstance(request, dict):
                    request_id = request.get("request_id")
                    raw_provider = request.get("provider")
                    if isinstance(raw_provider, str) and raw_provider:
                        provider = raw_provider
                result = _wire_failure(
                    DISCOVERY_RESULT_SCHEMA,
                    request_id,
                    "invalid_request",
                    "source_payload_not_valid_for_discovery",
                    provider,
                )
                branch = "discovery-source-payload"
                native_receipt = _zero_usage_receipt(request)
                published_receipt = publish_usage(native_receipt, args.report_usage)
            else:
                runtime.stage = "provider-dispatch"
                completion = app.retrieve(RetrievalRequest(
                    request, args.operation, result_schema, provider_settings,
                    args.include_source_payload, args.report_usage, fmp_api_key, identity,
                    inprocess=bool(args.inprocess),
                ))
                result = completion.result
                native_receipt = completion.receipt
                worker_diagnostics = completion.diagnostics
                branch = (
                    "worker-startup" if (worker_diagnostics or {}).get("provider_activity") == "not_started"
                    else "provider"
                )
                if native_receipt is not None:
                    published_receipt = publish_usage(native_receipt, args.report_usage)
    except (json.JSONDecodeError, UnicodeError) as exc:
        transcript_feedback.report_entry_failure("transcript_tool", "input-decode", exc, expected=True, publish=False, runtime=runtime)
        result = _wire_failure(
            result_schema, None, "invalid_request", "invalid_json", "motley_fool"
        )
        native_receipt = _zero_usage_receipt(None)
        published_receipt = publish_usage(native_receipt, args.report_usage)
    invocation.emit(
        "invocation_finished", exit_code=0, branch=branch,
        result_status=safe_public_word(result.get("status"), fallback="status"),
        reason=safe_public_word(result.get("error_code"), fallback="reason"),
        usage=native_receipt.get("usage") if native_receipt else None,
        usage_complete=bool(native_receipt and native_receipt.get("usage_complete")),
    )
    if recorder is None and app.create_recorder is transcript_feedback.recorder_from_env:
        has_error = (
            worker_diagnostics is not None
            or (
                isinstance(result, dict)
                and result.get("status") in {"provider_error", "deadline_exceeded"}
            )
            or any(
                check["disposition"] == "deviation"
                for check in (
                    transcript_feedback.evaluate_outcome_naming(result),
                    transcript_feedback.evaluate_period_ownership(request, result),
                    transcript_feedback.evaluate_content_reference(result),
                    transcript_feedback.evaluate_usage(
                        native_receipt,
                        published_receipt,
                        receipt_required=bool(args.report_usage),
                    ),
                )
            )
        )
        if has_error:
            recorder = transcript_feedback.recorder_from_env(identity=identity, on_error=True)
            if recorder is not None:
                runtime.identity = (recorder.run_id, recorder.attempt_id)
                recorder.version = PRODUCT_VERSION
                transcript_feedback.set_active_recorder(recorder)
    transcript_feedback.emit_observations(
        recorder,
        request=request,
        result=result,
        operation=args.operation,
        native_receipt=native_receipt,
        published_receipt=published_receipt,
        receipt_required=bool(args.report_usage),
        evidence_ref=app.evidence_ref,
        branch=branch,
        started_at=started_at,
        finished_at=transcript_feedback.now(),
        worker_diagnostics=worker_diagnostics,
    )
    sys.stdout.write(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    transcript_feedback.finalize_delivery(recorder)
    return 0


def main(argv: list[str] | None = None) -> int:
    return run_tool(argv, TranscriptTool())


if __name__ == "__main__":
    raise SystemExit(main())
