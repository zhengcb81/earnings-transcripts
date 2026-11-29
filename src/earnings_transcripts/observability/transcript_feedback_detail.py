"""Transform measured run facts into the credential-free detail envelope."""

from __future__ import annotations

from datetime import datetime, timezone
from .runtime_scope import public_request as _redacted_request, safe_public_word
from .transcript_feedback_checks import (
    completion_state,
    content_reference_state,
    native_period,
    requested_period,
    source_availability_state,
)
from .transcript_feedback_contract import ADAPTER_VERSION, DETAIL_SCHEMA, is_text
from typing import Any, Mapping


def _redacted_result(result: Any) -> dict[str, Any]:
    """The native result facts, without the body, the original bytes or a path."""
    if not isinstance(result, Mapping):
        return {}
    keep = (
        "status",
        "error_code",
        "provider",
        "fiscal_period",
        "provider_document_id",
        "call_date",
        "publication_date",
        "as_of_date",
        "provider_payload_sha256",
        "canonical_content_sha256",
        "content_bytes",
        "http_status",
        "candidate_count",
    )
    return {name: result[name] for name in keep if name in result}


def _redact_receipt_request_id(receipt: Any) -> Any:
    """One embedded usage receipt copy with a publication-safe request id.

    The receipt on stderr is the business contract and stays raw; the copy in
    the published detail replaces an unsafe request id with the same stable
    digest word the request facts use.
    """
    if not isinstance(receipt, Mapping):
        return receipt
    redacted = dict(receipt)
    value = redacted.get("request_id")
    if isinstance(value, str):
        safe = safe_public_word(value, fallback="redacted")
        if safe is not None:
            redacted["request_id"] = safe
    return redacted


def build_details(
    *,
    request: Any,
    result: Any,
    operation: str,
    native_receipt: Any,
    published_receipt: Any,
    phase: str = "finished",
    branch: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    attempted: bool | None = None,
    worker: Any = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One credential-free detail record holding this run's native facts.

    The record is this repository's own step log: it keeps the public
    operation, the time, the native request id, the result, the branch the
    run took, whether the run was retried or reused, the stable error type
    and the reason chain. ``completion`` and ``source_availability`` record
    whether the operation actually completed and whether the requested source
    material is available, separate from the status word and from usage.
    ``worker`` carries the supervisor's sanitized child-process diagnostics
    (exit code, phase, exception type chain) merged once by the process that
    owns the details. The ``started`` phase is written before the action can
    end, so an interrupted run leaves a started record with no result.
    """
    error_code = result.get("error_code") if isinstance(result, Mapping) else None
    record: dict[str, Any] = {
        "schema_version": DETAIL_SCHEMA,
        "phase": phase,
        "operation": operation,
        "started_at": started_at,
        "finished_at": finished_at,
        "branch": branch,
        "retried": False,
        "reused": False,
        "request": _redacted_request(request),
        "result": _redacted_result(result),
        "requested_period": requested_period(request),
        "native_period": native_period(result),
        "content_reference": content_reference_state(result),
        "error_type": error_code if is_text(error_code) else None,
        "reason_chain": [error_code] if is_text(error_code) else [],
        "projection_version": ADAPTER_VERSION,
        "usage": {
            "native_receipt": _redact_receipt_request_id(native_receipt),
            "published_receipt": _redact_receipt_request_id(published_receipt),
        },
    }
    record["completion"] = completion_state(result, attempted=attempted)
    availability = source_availability_state(result)
    if availability is not None:
        record["source_availability"] = availability
    if worker is not None:
        record["worker"] = worker
    if extra:
        record.update(extra)
    return record


def now() -> str:
    """The UTC time stamp of this run, second resolution."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
