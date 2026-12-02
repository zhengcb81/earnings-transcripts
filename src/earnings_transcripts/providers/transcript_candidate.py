"""Retrieve an already-discovered, exact provider document."""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable

import requests

from ..contracts.retrieval_budget import BatchBudgetExceeded
from ..observability.retrieval_diagnostics import log_provider_failure
from ..contracts.transcript_contracts import RESULT_SCHEMA, RESULT_SCHEMA_WITH_SOURCE_PAYLOAD
from .transcript_fool import extract_page, read_bounded, safe_effective_url, validate_candidate_fetch_request
from ..contracts.transcript_preflight import InvalidRequest, build_result, check_provider_request
from ..contracts.transcript_provider_settings import DEFAULT_PROVIDER_SETTINGS, ProviderSettings
from .transcript_provider_transport import (
    _DeadlineExceeded,
    _PayloadTooLarge,
    _ProvenanceRejected,
    _ProviderFailure,
    _ProviderUnavailable,
    _RateLimited,
    body_response_cap,
    close_provider_session,
    operation_session,
    quota_failure,
    source_payload_fields,
)

_logger = logging.getLogger(__name__)


def fetch_transcript_candidate(
    request: Any,
    *,
    session_factory: Callable[[], requests.Session] = requests.Session,
    include_source_payload: bool = False,
    provider_settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
) -> dict[str, Any]:
    """Fetch one already-discovered Motley Fool candidate; never discovers here."""
    request_id = request.get("request_id") if isinstance(request, dict) else None
    if type(include_source_payload) is not bool:
        return build_result(
            request_id, "invalid_request", error_code="source_payload_flag"
        )
    result_schema = (
        RESULT_SCHEMA_WITH_SOURCE_PAYLOAD if include_source_payload else RESULT_SCHEMA
    )
    try:
        normalized, candidate = validate_candidate_fetch_request(request)
    except InvalidRequest:
        return build_result(
            request_id,
            "invalid_request",
            result_schema=result_schema,
            error_code="candidate_request_schema_or_identity",
        )
    request_id = normalized["request_id"]
    provider = normalized["provider"]
    if not normalized["download_authorized"]:
        return build_result(
            request_id,
            "not_authorized",
            provider=provider,
            result_schema=result_schema,
        )
    gate = check_provider_request(
        request_id,
        provider,
        operation="fetch-candidate",
        result_schema=result_schema,
        settings=provider_settings,
        exchange=normalized["exchange"],
    )
    if gate is not None:
        return gate

    deadline = time.monotonic() + normalized["timeout_seconds"]
    session = None
    try:
        session = operation_session(session_factory(), normalized)
        session.headers.update(
            {
                "User-Agent": "company-wiki-transcript-adapter/1.0",
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        page, final_url, mime_type = read_bounded(
            session,
            candidate["source_url"],
            deadline,
            body_response_cap(normalized, session),
        )
        admitted_source_url = safe_effective_url(final_url)
        if admitted_source_url != candidate["source_url"]:
            raise _ProvenanceRejected()
        if include_source_payload and mime_type not in (
            "text/html",
            "application/xhtml+xml",
        ):
            raise _ProvenanceRejected()
        extraction = extract_page(page)
        title, body = extraction.title, extraction.body
        body_bytes = body.encode("utf-8")
        if len(body_bytes) > normalized["max_body_bytes"]:
            raise _PayloadTooLarge()
        result_fields: dict[str, Any] = {
            "ticker": normalized["ticker"],
            "exchange": normalized["exchange"],
            "fiscal_period": f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
            "as_of_date": normalized["as_of"].isoformat(),
            "title": title,
            "source_url": candidate["source_url"],
            "provider_document_id": candidate["provider_document_id"],
            "published_date": candidate["published_date"],
            "extraction_version": extraction.extraction_version,
            "provider_payload_sha256": hashlib.sha256(page).hexdigest(),
            "canonical_content_sha256": hashlib.sha256(body_bytes).hexdigest(),
            "content_bytes": len(body_bytes),
        }
        if extraction.diagnostics:
            # ET-G05: short-but-valid originals return with their named
            # diagnostics on the same public result.
            result_fields["extraction_diagnostics"] = list(extraction.diagnostics)
        if include_source_payload:
            result_fields.update(
                source_payload_fields(
                    page,
                    mime_type=mime_type,
                    effective_url=admitted_source_url,
                )
            )
        else:
            result_fields["content_utf8"] = body
        return build_result(
            request_id,
            "fetched",
            provider=provider,
            result_schema=result_schema,
            **result_fields,
        )
    except _DeadlineExceeded:
        return build_result(
            request_id,
            "deadline_exceeded",
            provider=provider,
            result_schema=result_schema,
            error_code="provider_deadline",
        )
    except BatchBudgetExceeded as exc:
        status, error_code = quota_failure(exc)
        return build_result(
            request_id,
            status,
            provider=provider,
            result_schema=result_schema,
            error_code=error_code,
        )
    except _PayloadTooLarge:
        return build_result(
            request_id,
            "content_too_large",
            provider=provider,
            result_schema=result_schema,
            error_code="byte_limit",
        )
    except _ProvenanceRejected:
        return build_result(
            request_id,
            "provenance_rejected",
            provider=provider,
            result_schema=result_schema,
            error_code="candidate_effective_url_or_mime",
        )
    except _ProviderUnavailable as exc:
        return build_result(
            request_id,
            "unavailable",
            provider=provider,
            result_schema=result_schema,
            error_code=exc.error_code,
        )
    except _RateLimited:
        return build_result(
            request_id,
            "rate_limited",
            provider=provider,
            result_schema=result_schema,
            error_code="provider_http_429",
        )
    except _ProviderFailure as exc:
        return build_result(
            request_id,
            "provider_error",
            provider=provider,
            result_schema=result_schema,
            error_code=exc.error_code,
        )
    except requests.Timeout:
        return build_result(
            request_id,
            "deadline_exceeded",
            provider=provider,
            result_schema=result_schema,
            error_code="provider_deadline",
        )
    except Exception as exc:
        log_provider_failure(_logger, "fetch_transcript_candidate", provider, request_id, exc)
        return build_result(
            request_id,
            "provider_error",
            provider=provider,
            result_schema=result_schema,
            error_code="unexpected_provider_failure",
        )
    finally:
        close_provider_session(session, "fetch_transcript_candidate", provider, request_id, logger=_logger)
