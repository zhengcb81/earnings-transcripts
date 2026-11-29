"""Exact-period FMP adapter and validation of its authenticated response."""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date
from typing import Any
from urllib.parse import parse_qsl, urlparse

import requests

from ..contracts.transcript_contracts import FMP_ALLOWED_HOST, MAX_FMP_RESPONSE_BYTES
from ..contracts.transcript_preflight import build_result
from .transcript_provider_transport import (
    _DeadlineExceeded,
    _PayloadTooLarge,
    _ProvenanceRejected,
    _ProviderFailure,
    _ProviderUnavailable,
    _RateLimited,
    mime_type,
    operation_read_cap,
    source_payload_fields,
)


def _check_fmp_effective_url(
    url: str, normalized: dict[str, Any], api_key: str
) -> None:
    """Check the actual response location without returning its secret query."""
    if not isinstance(url, str):
        raise _ProvenanceRejected()
    try:
        parsed = urlparse(url)
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname != FMP_ALLOWED_HOST
            or parsed.path != "/stable/earning-call-transcript"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.fragment
        ):
            raise _ProvenanceRejected()
        if parsed.query:
            pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
            expected = {
                "symbol": normalized["ticker"],
                "year": str(normalized["fiscal_year"]),
                "quarter": str(normalized["fiscal_quarter"]),
                "apikey": api_key,
            }
            if len(pairs) != len(expected) or dict(pairs) != expected:
                raise _ProvenanceRejected()
    except ValueError as exc:
        raise _ProvenanceRejected() from exc


def _read_fmp_payload(
    session: requests.Session,
    normalized: dict[str, Any],
    deadline: float,
    api_key: str,
) -> tuple[bytes, str]:
    url = f"https://{FMP_ALLOWED_HOST}/stable/earning-call-transcript"
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != FMP_ALLOWED_HOST:
        raise _ProvenanceRejected()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineExceeded()
    try:
        response = session.get(
            url,
            params={
                "symbol": normalized["ticker"],
                "year": normalized["fiscal_year"],
                "quarter": normalized["fiscal_quarter"],
                "apikey": api_key,
            },
            stream=True,
            allow_redirects=False,
            timeout=(min(5.0, remaining), max(0.1, remaining)),
        )
    except requests.Timeout as exc:
        raise _DeadlineExceeded() from exc
    except requests.RequestException as exc:
        raise _ProviderFailure() from exc
    try:
        _check_fmp_effective_url(response.url, normalized, api_key)
        if response.status_code in (301, 302, 303, 307, 308):
            raise _ProvenanceRejected()
        if response.status_code == 402:
            raise _ProviderUnavailable("provider_entitlement_required")
        if response.status_code == 401:
            raise _ProviderUnavailable("provider_credentials_rejected")
        if response.status_code == 403:
            raise _ProviderUnavailable("provider_entitlement_denied")
        if response.status_code == 429:
            raise _RateLimited()
        if response.status_code != 200:
            raise _ProviderFailure(f"provider_http_{response.status_code}")
        chunks: list[bytes] = []
        size = 0
        max_bytes = operation_read_cap(session, normalized.get("max_response_bytes"), MAX_FMP_RESPONSE_BYTES)
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if time.monotonic() > deadline:
                raise _DeadlineExceeded()
            if not chunk:
                continue
            size += len(chunk)
            if size > max_bytes:
                raise _PayloadTooLarge()
            chunks.append(chunk)
        if time.monotonic() > deadline:
            raise _DeadlineExceeded()
        return b"".join(chunks), mime_type(response)
    finally:
        response.close()


def _fmp_period(item: dict[str, Any]) -> tuple[int, int] | None:
    raw_year = item.get("year")
    if isinstance(raw_year, str) and raw_year.isdigit():
        year = int(raw_year)
    elif type(raw_year) is int:
        year = raw_year
    else:
        return None
    raw_quarter = item.get("period", item.get("quarter"))
    if type(raw_quarter) is int:
        quarter = raw_quarter
    elif isinstance(raw_quarter, str):
        match = re.fullmatch(r"Q?([1-4])", raw_quarter.strip(), re.IGNORECASE)
        if not match:
            return None
        quarter = int(match.group(1))
    else:
        return None
    if not 1990 <= year <= 2100 or not 1 <= quarter <= 4:
        return None
    return year, quarter


def _decoded_string_exposed(value: Any, credential: str) -> bool:
    """Objects have already been checked by the pairs hook; scan array leaves."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and credential in item:
            return True
        if isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def _credential_checked_json(payload: bytes, credential: str) -> Any:
    """Check every decoded key/value before duplicate object keys can disappear."""
    def checked_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        for name, value in pairs:
            if credential in name or _decoded_string_exposed(value, credential):
                raise _ProviderFailure("provider_credentials_leaked")
        return dict(pairs)
    decoded = json.loads(payload.decode("utf-8"), object_pairs_hook=checked_pairs)
    if _decoded_string_exposed(decoded, credential):
        raise _ProviderFailure("provider_credentials_leaked")
    return decoded


def fetch_fmp_transcript(
    normalized: dict[str, Any],
    session: requests.Session,
    deadline: float,
    api_key: str,
    *,
    include_source_payload: bool,
    result_schema: str,
) -> dict[str, Any]:
    request_id = normalized["request_id"]
    payload, mime_type = _read_fmp_payload(session, normalized, deadline, api_key)
    raw_key = api_key.encode("utf-8")
    escaped_key = json.dumps(api_key, ensure_ascii=True)[1:-1].encode("ascii")
    if raw_key in payload or escaped_key in payload:
        raise _ProviderFailure("provider_credentials_leaked")
    if include_source_payload and mime_type != "application/json":
        raise _ProvenanceRejected()
    try:
        data = _credential_checked_json(payload, api_key)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _ProviderFailure() from exc
    if not isinstance(data, list):
        raise _ProviderFailure()
    if not data:
        return build_result(
            request_id,
            "not_found",
            provider="fmp",
            result_schema=result_schema,
            fiscal_period=f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
            candidate_count=0,
        )

    matches: list[dict[str, Any]] = []
    expected_period = (normalized["fiscal_year"], normalized["fiscal_quarter"])
    for item in data:
        if not isinstance(item, dict):
            raise _ProvenanceRejected()
        symbol = item.get("symbol")
        period = _fmp_period(item)
        if (
            not isinstance(symbol, str)
            or symbol.strip().upper() != normalized["ticker"]
        ):
            raise _ProvenanceRejected()
        if period != expected_period:
            raise _ProvenanceRejected()
        raw_date = item.get("date")
        raw_content = item.get("content")
        if not isinstance(raw_date, str) or not isinstance(raw_content, str):
            raise _ProvenanceRejected()
        try:
            call_date = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise _ProvenanceRejected() from exc
        if call_date.isoformat() != raw_date:
            raise _ProvenanceRejected()
        content = raw_content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not content:
            raise _ProviderFailure()
        matches.append({"call_date": call_date, "content": content})

    if len(matches) > 1:
        return build_result(
            request_id,
            "ambiguous",
            provider="fmp",
            result_schema=result_schema,
            fiscal_period=f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
            candidate_count=len(matches),
        )
    match = matches[0]
    if match["call_date"] > normalized["as_of"]:
        return build_result(
            request_id,
            "not_found",
            provider="fmp",
            result_schema=result_schema,
            fiscal_period=f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
            candidate_count=0,
            error_code="call_after_as_of",
        )
    content_bytes = match["content"].encode("utf-8")
    if len(content_bytes) > normalized["max_body_bytes"]:
        raise _PayloadTooLarge()
    safe_source_url = (
        f"https://{FMP_ALLOWED_HOST}/stable/earning-call-transcript"
        f"?symbol={normalized['ticker']}&year={normalized['fiscal_year']}"
        f"&quarter={normalized['fiscal_quarter']}"
    )
    period_label = f"{normalized['ticker']} {normalized['fiscal_year']} Q{normalized['fiscal_quarter']}"
    result_fields: dict[str, Any] = {
        "ticker": normalized["ticker"],
        "exchange": normalized["exchange"],
        "fiscal_period": f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
        "as_of_date": normalized["as_of"].isoformat(),
        "title": f"{period_label} Earnings Call Transcript",
        "source_url": safe_source_url,
        "provider_document_id": (
            f"fmp:{normalized['ticker']}:{normalized['fiscal_year']}"
            f":Q{normalized['fiscal_quarter']}:{match['call_date'].isoformat()}"
        ),
        "call_date": match["call_date"].isoformat(),
        "publication_date": None,
        "as_of_cutoff_verified": False,
        "extraction_version": "fmp-api-content/1",
        "provider_payload_sha256": hashlib.sha256(payload).hexdigest(),
        "canonical_content_sha256": hashlib.sha256(content_bytes).hexdigest(),
        "content_bytes": len(content_bytes),
    }
    if include_source_payload:
        result_fields.update(
            source_payload_fields(
                payload,
                mime_type=mime_type,
                effective_url=safe_source_url,
            )
        )
    else:
        result_fields["content_utf8"] = match["content"]
    return build_result(
        request_id,
        "fetched",
        provider="fmp",
        result_schema=result_schema,
        **result_fields,
    )
