"""Provider-independent response budgets, failure classes and raw-byte projection."""
from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from typing import Any

import requests

from ..contracts.retrieval_budget import BatchBudgetExceeded, BudgetSession, UsageCounter
from ..observability.retrieval_diagnostics import log_provider_failure
from ..contracts.transcript_contracts import ADAPTER_VERSION


class _DeadlineExceeded(Exception):
    pass


class _PayloadTooLarge(Exception):
    pass


class _ProvenanceRejected(Exception):
    pass


class _ProviderFailure(Exception):
    def __init__(self, error_code: str = "provider_response"):
        super().__init__(error_code)
        self.error_code = error_code


class _ProviderUnavailable(Exception):
    def __init__(self, error_code: str):
        super().__init__(error_code)
        self.error_code = error_code


class _RateLimited(Exception):
    pass


def quota_failure(exc: BatchBudgetExceeded) -> tuple[str, str]:
    if exc.reason == "response_bytes":
        return "content_too_large", "byte_limit"
    if exc.reason == "batch_deadline":
        return "deadline_exceeded", "provider_deadline"
    # Keep the old generic request/output-quota classification. The named
    # exhausted reason remains in the separate measured usage receipt.
    return "provider_error", "unexpected_provider_failure"


def operation_session(session: Any, normalized: dict[str, Any]) -> Any:
    """Reuse one operation meter for all HTTP calls, including test injection."""
    limit = normalized.get("max_response_bytes")
    if limit is None:
        return session
    if not isinstance(session, BudgetSession):
        session = BudgetSession(session, UsageCounter())
    session.constrain_response(limit)
    return session


def operation_read_cap(session: Any, declared: int | None, default: int) -> int:
    """Use one caller account; defaults apply only when no budget exists."""
    remaining = session.remaining_response_bytes if isinstance(session, BudgetSession) else None
    limits = [value for value in (declared, remaining) if type(value) is int and value >= 0]
    return min(limits) if limits else default


def body_response_cap(normalized: dict[str, Any], session: Any = None) -> int:
    return operation_read_cap(session, normalized.get("max_response_bytes"), normalized["max_body_bytes"])


def mime_type(response: requests.Response) -> str:
    content_type = response.headers.get("Content-Type", "")
    if not isinstance(content_type, str):
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def source_payload_fields(
    payload: bytes,
    *,
    mime_type: str,
    effective_url: str,
) -> dict[str, Any]:
    """Encode exact bytes already admitted by the operation read account."""
    if not payload:
        raise _PayloadTooLarge()
    encoded = base64.b64encode(payload).decode("ascii")
    return {
        "provider_payload_encoding": "base64",
        "provider_payload_base64": encoded,
        "provider_payload_mime_type": mime_type,
        "effective_url": effective_url,
        "http_status": 200,
        "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "adapter_name": "earnings-transcripts-transcript-tool",
        "adapter_version": ADAPTER_VERSION,
    }


def close_provider_session(session: requests.Session | None, operation: str, provider: str, request_id: str, *, logger: logging.Logger) -> None:
    if session is not None:
        try:
            session.close()
        except Exception as error:
            log_provider_failure(logger, operation, provider, request_id, error, cleanup=True)
