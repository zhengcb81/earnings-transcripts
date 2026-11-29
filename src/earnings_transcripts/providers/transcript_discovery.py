"""Discovery use cases backed by the provider's bounded listing operations."""
from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any, Callable

import requests

from ..contracts.retrieval_budget import BatchBudgetExceeded
from ..observability.retrieval_diagnostics import log_provider_failure
from ..contracts.transcript_contracts import DISCOVERY_RESULT_SCHEMA
from .transcript_fool import candidate_entries, listing_candidate_selection, listing_candidates
from ..contracts.transcript_preflight import InvalidRequest, build_result, check_provider_request, is_valid_ticker, validate_request
from ..contracts.transcript_provider_settings import DEFAULT_PROVIDER_SETTINGS, EXCHANGES, ProviderSettings
from .transcript_provider_transport import (
    _DeadlineExceeded,
    _PayloadTooLarge,
    _ProvenanceRejected,
    _ProviderFailure,
    _ProviderUnavailable,
    _RateLimited,
    close_provider_session,
    operation_session,
    quota_failure,
)

_logger = logging.getLogger(__name__)


def _map_listing_failure(request_id: str, exc: Exception) -> dict[str, Any]:
    if isinstance(exc, BatchBudgetExceeded):
        status, error_code = quota_failure(exc)
    elif isinstance(exc, _DeadlineExceeded):
        status, error_code = "deadline_exceeded", "provider_deadline"
    elif isinstance(exc, _PayloadTooLarge):
        status, error_code = "content_too_large", "byte_limit"
    elif isinstance(exc, _ProvenanceRejected):
        status, error_code = "provenance_rejected", "provider_identity_or_host"
    elif isinstance(exc, _ProviderUnavailable):
        status, error_code = "unavailable", exc.error_code
    elif isinstance(exc, _RateLimited):
        status, error_code = "rate_limited", "provider_http_429"
    elif isinstance(exc, _ProviderFailure):
        status, error_code = "provider_error", exc.error_code
    elif isinstance(exc, requests.Timeout):
        status, error_code = "deadline_exceeded", "provider_deadline"
    else:
        status, error_code = "provider_error", "unexpected_provider_failure"
        log_provider_failure(_logger, "list_transcript_candidates", "motley_fool", request_id, exc)
    return {
        "status": status,
        "request_id": request_id,
        "error_code": error_code,
        "candidates": [],
    }


def list_transcript_candidates(
    *,
    ticker: str,
    exchange: str = "auto",
    as_of_date: str,
    request_id: str,
    timeout_seconds: int = 30,
    download_authorized: bool = True,
    session_factory: Callable[[], requests.Session] = requests.Session,
    provider_settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
) -> dict[str, Any]:
    """List every candidate (with explicit FY/Q when the slug carries one) for
    one ticker from the Motley Fool quote listings, without any body fetch.

    In-process batch helper for scraper.py's metadata phase. It is not exposed
    on the transcript_tool wire and does not change any `/2` protocol result.
    """
    result: dict[str, Any] = {"request_id": request_id, "candidates": []}
    if (
        not isinstance(ticker, str)
        or not is_valid_ticker(ticker.strip().upper())
        or exchange not in ("auto", *EXCHANGES)
        or not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 128
        or type(timeout_seconds) is not int
        or timeout_seconds < 1
        or type(download_authorized) is not bool
    ):
        result.update(status="invalid_request", error_code="request_schema")
        return result
    ticker = ticker.strip().upper()
    try:
        as_of = date.fromisoformat(as_of_date)
        if as_of.isoformat() != as_of_date:
            raise ValueError(as_of_date)
    except (TypeError, ValueError):
        result.update(status="invalid_request", error_code="request_schema")
        return result
    if not download_authorized:
        result["status"] = "not_authorized"
        return result
    if not provider_settings.motley_fool_enabled:
        result.update(status="unavailable", error_code="provider_disabled")
        return result

    deadline = time.monotonic() + timeout_seconds
    session = None
    try:
        session = session_factory()
        session.headers.update(
            {
                "User-Agent": "company-wiki-transcript-adapter/1.0",
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        eligible = listing_candidates(session, ticker, exchange, as_of, deadline)
        entries = candidate_entries(eligible, ticker=ticker, exchange=exchange)
        entries.sort(
            key=lambda item: (item["published_date"], item["source_url"]), reverse=True
        )
        result["status"] = "discovered" if entries else "not_found"
        result["candidates"] = entries
        return result
    except Exception as exc:
        return _map_listing_failure(request_id, exc)
    finally:
        close_provider_session(session, "list_transcript_candidates", "motley_fool", request_id, logger=_logger)


def discover_transcripts(
    request: Any,
    *,
    session_factory: Callable[[], requests.Session] = requests.Session,
    provider_settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
) -> dict[str, Any]:
    """Discover exact-period Motley Fool candidates without fetching transcript pages.

    This is the safe first phase for an orchestrator that must authorize the
    selected candidate before requesting its body. Listing-page access still
    requires the caller's discovery rights decision and both download gates.
    """
    request_id = request.get("request_id") if isinstance(request, dict) else None
    try:
        normalized = validate_request(request)
    except InvalidRequest:
        return build_result(
            request_id,
            "invalid_request",
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="request_schema",
        )
    request_id = normalized["request_id"]
    provider = normalized["provider"]
    if not normalized["download_authorized"]:
        return build_result(
            request_id,
            "not_authorized",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
        )
    gate = check_provider_request(
        request_id,
        provider,
        operation="discover",
        result_schema=DISCOVERY_RESULT_SCHEMA,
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
        eligible, excluded_after_as_of = listing_candidate_selection(
            session,
            normalized["ticker"],
            normalized["exchange"],
            normalized["as_of"],
            deadline,
            fiscal_period=(normalized["fiscal_year"], normalized["fiscal_quarter"]),
            max_response_bytes=normalized.get("max_response_bytes"),
        )
        candidates = candidate_entries(
            eligible, ticker=normalized["ticker"], exchange=normalized["exchange"]
        )
        if not candidates:
            status = "not_found"
        elif len(candidates) > 1:
            status = "ambiguous"
        else:
            status = "discovered"
        return build_result(
            request_id,
            status,
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            ticker=normalized["ticker"],
            fiscal_period=f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
            as_of_date=normalized["as_of"].isoformat(),
            candidate_count=len(candidates),
            candidates=candidates,
            **({"error_code": "publication_after_as_of"}
               if not candidates and excluded_after_as_of else {}),
        )
    except _DeadlineExceeded:
        return build_result(
            request_id,
            "deadline_exceeded",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="provider_deadline",
        )
    except BatchBudgetExceeded as exc:
        status, error_code = quota_failure(exc)
        return build_result(
            request_id,
            status,
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code=error_code,
        )
    except _PayloadTooLarge:
        return build_result(
            request_id,
            "content_too_large",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="byte_limit",
        )
    except _ProvenanceRejected:
        return build_result(
            request_id,
            "provenance_rejected",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="provider_identity_or_host",
        )
    except _ProviderUnavailable as exc:
        return build_result(
            request_id,
            "unavailable",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code=exc.error_code,
        )
    except _RateLimited:
        return build_result(
            request_id,
            "rate_limited",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="provider_http_429",
        )
    except _ProviderFailure as exc:
        return build_result(
            request_id,
            "provider_error",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code=exc.error_code,
        )
    except requests.Timeout:
        return build_result(
            request_id,
            "deadline_exceeded",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="provider_deadline",
        )
    except Exception as exc:
        log_provider_failure(_logger, "discover_transcripts", provider, request_id, exc)
        return build_result(
            request_id,
            "provider_error",
            provider=provider,
            result_schema=DISCOVERY_RESULT_SCHEMA,
            error_code="unexpected_provider_failure",
        )
    finally:
        close_provider_session(session, "discover_transcripts", provider, request_id, logger=_logger)
