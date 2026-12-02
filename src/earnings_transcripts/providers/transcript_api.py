"""Bounded, side-effect-free provider API for exact-period earnings transcripts.

The API extracts an untranslated text body from a public Motley Fool transcript
page. It never reads project config, writes files, translates, or caches.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable

import requests
from ..contracts.retrieval_budget import BatchBudgetExceeded
from ..observability.retrieval_diagnostics import log_provider_failure

from .transcript_candidate import fetch_transcript_candidate as fetch_transcript_candidate
from .transcript_discovery import (
    discover_transcripts as discover_transcripts,
    list_transcript_candidates as list_transcript_candidates,
)
from .transcript_extraction import SKIP_TEXT as SKIP_TEXT
from .transcript_fool import (
    check_transcript_url,
    extract_page,
    listing_candidate_selection,
    read_bounded,
    safe_effective_url,
)
from .transcript_fmp import fetch_fmp_transcript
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
from ..contracts.transcript_contracts import (
    ADAPTER_VERSION as ADAPTER_VERSION,
    ALLOWED_HOST as ALLOWED_HOST,
    CANDIDATE_FETCH_REQUEST_SCHEMA as CANDIDATE_FETCH_REQUEST_SCHEMA,
    DISCOVERY_RESULT_SCHEMA as DISCOVERY_RESULT_SCHEMA,
    EXTRACTION_VERSION as EXTRACTION_VERSION,
    EXTRACTION_VERSION_LEGACY as EXTRACTION_VERSION_LEGACY,
    FMP_ALLOWED_HOST as FMP_ALLOWED_HOST,
    MAX_BODY_BYTES as MAX_BODY_BYTES,
    MAX_FMP_RESPONSE_BYTES as MAX_FMP_RESPONSE_BYTES,
    MAX_LISTING_BYTES as MAX_LISTING_BYTES,
    MAX_SOURCE_PAYLOAD_RESULT_BYTES as MAX_SOURCE_PAYLOAD_RESULT_BYTES,
    MAX_TIMEOUT_SECONDS as MAX_TIMEOUT_SECONDS,
    MIN_CONTENT_CHARS as MIN_CONTENT_CHARS,
    REQUEST_SCHEMA as REQUEST_SCHEMA,
    RESULT_SCHEMA,
    RESULT_SCHEMA_WITH_SOURCE_PAYLOAD,
)
from ..contracts.transcript_provider_settings import (
    DEFAULT_PROVIDER_SETTINGS,
    EXCHANGES as EXCHANGES,
    ProviderSettings,
    provider_operation_capability as provider_operation_capability,
)
from ..contracts.transcript_preflight import (
    InvalidRequest,
    build_result,
    check_provider_request,
    is_valid_ticker as is_valid_ticker,
    preflight_transcript_fetch as preflight_transcript_fetch,
    validate_request,
)

_logger = logging.getLogger(__name__)


def _extract_body(page: bytes) -> tuple[str, str]:
    result = extract_page(page)
    return result.title, result.body


def fetch_transcript(
    request: Any,
    *,
    session_factory: Callable[[], requests.Session] = requests.Session,
    fmp_api_key: str | None = None,
    include_source_payload: bool = False,
    provider_settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
) -> dict[str, Any]:
    """Fetch one exact fiscal quarter or return a bounded structured status.

    The request's download_authorized field is the single network intent.
    Provider availability is separate runtime configuration. The function is
    hermetic in tests through session_factory and has no filesystem effects.
    """
    request_id = request.get("request_id") if isinstance(request, dict) else None
    if type(include_source_payload) is not bool:
        return build_result(
            request_id, "invalid_request", error_code="source_payload_flag"
        )
    result_schema = (
        RESULT_SCHEMA_WITH_SOURCE_PAYLOAD if include_source_payload else RESULT_SCHEMA
    )
    try:
        normalized = validate_request(request)
    except InvalidRequest:
        return build_result(
            request_id,
            "invalid_request",
            result_schema=result_schema,
            error_code="request_schema",
        )
    request_id = normalized["request_id"]
    if not normalized["download_authorized"]:
        return build_result(
            request_id,
            "not_authorized",
            provider=normalized["provider"],
            result_schema=result_schema,
        )
    provider = normalized["provider"]
    gate = check_provider_request(
        request_id,
        provider,
        operation="fetch",
        result_schema=result_schema,
        settings=provider_settings,
        exchange=normalized["exchange"],
        cost_limit=normalized["cost_limit"],
    )
    if gate is not None:
        return gate
    if provider == "fmp" and (
        not isinstance(fmp_api_key, str) or not fmp_api_key.strip()
    ):
        return build_result(
            request_id,
            "unavailable",
            provider="fmp",
            result_schema=result_schema,
            error_code="provider_credentials_missing",
        )

    deadline = time.monotonic() + normalized["timeout_seconds"]
    ticker = normalized["ticker"]
    session = None
    try:
        session = operation_session(session_factory(), normalized)
        session.headers.update(
            {
                "User-Agent": "company-wiki-transcript-adapter/1.0",
                "Accept": "application/json"
                if provider == "fmp"
                else "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        if provider == "fmp":
            return fetch_fmp_transcript(
                normalized,
                session,
                deadline,
                fmp_api_key.strip(),
                include_source_payload=include_source_payload,
                result_schema=result_schema,
            )
        eligible, excluded_after_as_of = listing_candidate_selection(
            session, ticker, normalized["exchange"], normalized["as_of"], deadline,
            fiscal_period=(normalized["fiscal_year"], normalized["fiscal_quarter"]),
            max_response_bytes=normalized.get("max_response_bytes"),
        )
        if not eligible:
            return build_result(
                request_id,
                "not_found",
                result_schema=result_schema,
                fiscal_period=f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
                candidate_count=0,
                **({"error_code": "publication_after_as_of"}
                   if excluded_after_as_of else {}),
            )
        if len(eligible) > 1:
            return build_result(
                request_id,
                "ambiguous",
                result_schema=result_schema,
                fiscal_period=f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
                candidate_count=len(eligible),
                candidate_ids=sorted(
                    item["provider_document_id"] for item in eligible.values()
                ),
            )
        candidate = next(iter(eligible.values()))
        page, final_url, mime_type = read_bounded(
            session, candidate["source_url"], deadline, body_response_cap(normalized, session)
        )
        check_transcript_url(final_url)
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
            "ticker": ticker,
            "exchange": normalized["exchange"],
            "fiscal_period": f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
            "as_of_date": normalized["as_of"].isoformat(),
            "title": title,
            "source_url": candidate["source_url"],
            "provider_document_id": candidate["provider_document_id"],
            "published_date": candidate["published_date"].isoformat(),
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
                    effective_url=safe_effective_url(final_url),
                )
            )
        else:
            result_fields["content_utf8"] = body
        return build_result(
            request_id,
            "fetched",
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
            error_code="provider_identity_or_host",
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
        log_provider_failure(_logger, "fetch_transcript", provider, request_id, exc)
        return build_result(
            request_id,
            "provider_error",
            provider=provider,
            result_schema=result_schema,
            error_code="unexpected_provider_failure",
        )
    finally:
        close_provider_session(session, "fetch_transcript", provider, request_id, logger=_logger)
