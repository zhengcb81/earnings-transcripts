"""Exact-period FMP adapter and validation of its authenticated response."""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qsl, urlparse

import requests

from ..contracts.transcript_contracts import FMP_ALLOWED_HOST, FMP_RECORD_KEY_PREFIX, MAX_FMP_RESPONSE_BYTES
from ..contracts.transcript_preflight import build_result, is_valid_ticker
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


def _fmp_quarter(value: Any) -> int | None:
    if type(value) is int and 1 <= value <= 4:
        return value
    if isinstance(value, str) and (match := re.fullmatch(r"Q?([1-4])", value.strip(), re.IGNORECASE)):
        return int(match.group(1))
    return None


def _fmp_period(item: dict[str, Any]) -> tuple[int, int] | None:
    raw_year = item.get("year")
    if isinstance(raw_year, str) and re.fullmatch(r"[0-9]{4}", raw_year):
        year = int(raw_year)
    elif type(raw_year) is int:
        year = raw_year
    else:
        return None
    quarters = {_fmp_quarter(item[key]) for key in ("period", "quarter") if key in item}
    if not 1990 <= year <= 2100 or len(quarters) != 1 or None in quarters:
        return None
    quarter = next(iter(quarters))
    assert quarter is not None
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
        record = {}
        for name, value in pairs:
            if credential in name or _decoded_string_exposed(value, credential):
                raise _ProviderFailure("provider_credentials_leaked")
            if name in record:
                raise ValueError("duplicate FMP response field")
            record[name] = value
        return record

    def reject_constant(value: str) -> None:
        raise ValueError("invalid FMP JSON constant")

    decoded = json.loads(payload.decode("utf-8"), object_pairs_hook=checked_pairs,
                         parse_constant=reject_constant)
    if _decoded_string_exposed(decoded, credential):
        raise _ProviderFailure("provider_credentials_leaked")
    return decoded


@dataclass(frozen=True)
class _FMPRecord:
    index: int
    call_date: date
    observed_time: str
    content: str
    content_sha256: str
    content_bytes: int

    def binding(self, *, ticker: str, period: tuple[int, int]) -> dict[str, Any]:
        # The provider does not supply an immutable record/version ID. Bind
        # logical identity to the fiscal scope, observed time and actual text.
        # The position carries only within the separately hashed raw response.
        fields = (ticker, *period, self.observed_time, self.content_sha256)
        key = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {
            "key": FMP_RECORD_KEY_PREFIX + key,
            "index": self.index,
            "pointer": f"/{self.index}/content",
            "call_date": self.call_date.isoformat(),
            "observed_time": self.observed_time,
            "canonical_content_sha256": self.content_sha256,
            "content_bytes": self.content_bytes,
        }


def _call_time(value: str) -> tuple[date, str]:
    try:
        day = date.fromisoformat(value[:10])
        if day.isoformat() != value[:10]:
            raise ValueError("FMP call date is not ISO formatted")
        if len(value) == 10:
            return day, value
        if value[10] not in (" ", "T"):
            raise ValueError("invalid FMP call time separator")
        parsed = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        return day, parsed.isoformat()
    except ValueError as exc:
        raise _ProvenanceRejected() from exc


def _fmp_records(
    data: list[Any],
    *,
    ticker: str,
    period: tuple[int, int],
    deadline: float,
    select_by_scope: bool,
) -> list[_FMPRecord]:
    records = []
    for index, item in enumerate(data):
        if time.monotonic() > deadline:
            raise _DeadlineExceeded()
        if not isinstance(item, dict):
            raise _ProvenanceRejected()
        raw_symbol = item.get("symbol")
        symbol = raw_symbol.strip().upper() if isinstance(raw_symbol, str) else ""
        observed_period = _fmp_period(item)
        observed_date = item.get("date")
        raw_content = item.get("content")
        if (not is_valid_ticker(symbol) or observed_period is None
                or not isinstance(observed_date, str) or not isinstance(raw_content, str)):
            raise _ProvenanceRejected()
        unrelated = symbol != ticker or observed_period != period
        if unrelated and not select_by_scope:
            raise _ProvenanceRejected()
        call_date, observed_time = _call_time(observed_date)
        content = raw_content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not content:
            raise _ProviderFailure()
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _ProviderFailure() from exc
        # Only an independently parsed complete row can be an unrelated
        # sibling. Its position stays part of the unchanged carrier.
        if not unrelated:
            records.append(_FMPRecord(index, call_date, observed_time, content,
                                      hashlib.sha256(encoded).hexdigest(), len(encoded)))
    return records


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
    except (ValueError, RecursionError) as exc:
        raise _ProviderFailure() from exc
    if not isinstance(data, list):
        raise _ProviderFailure()
    ticker = normalized["ticker"]
    expected_period = (normalized["fiscal_year"], normalized["fiscal_quarter"])
    selection = normalized.get("fmp_record_selection")
    fiscal_period = f"{expected_period[0]}-Q{expected_period[1]}"
    envelope = {"provider": "fmp", "result_schema": result_schema, "fiscal_period": fiscal_period}
    matches = _fmp_records(data, ticker=ticker, period=expected_period, deadline=deadline,
                           select_by_scope=selection is not None)
    if not matches:
        return build_result(request_id, "not_found", candidate_count=0, **envelope)
    if selection is None and len(matches) > 1:
        return build_result(
            request_id, "ambiguous", candidate_count=len(matches), **envelope,
        )
    eligible = [record for record in matches if record.call_date <= normalized["as_of"]]
    if not eligible:
        return build_result(
            request_id, "not_found", candidate_count=0, error_code="call_after_as_of", **envelope,
        )
    safe_source_url = (
        f"https://{FMP_ALLOWED_HOST}/stable/earning-call-transcript"
        f"?symbol={normalized['ticker']}&year={normalized['fiscal_year']}"
        f"&quarter={normalized['fiscal_quarter']}"
    )
    as_of = normalized["as_of"].isoformat()
    payload_sha = hashlib.sha256(payload).hexdigest()
    selected_record = None
    if selection is not None:
        candidates = {}
        for record in eligible:
            binding = record.binding(ticker=ticker, period=expected_period)
            candidates.setdefault(binding["key"], (record, binding))
        key = selection.get("key")
        if key is not None and key not in candidates:
            return build_result(request_id, "not_found", candidate_count=0,
                                error_code="selected_record_not_found", **envelope)
        if key is None and len(candidates) > 1:
            captured = source_payload_fields(payload, mime_type=mime_type, effective_url=safe_source_url) \
                if include_source_payload else {}
            return build_result(
                request_id, "ambiguous", candidate_count=len(candidates),
                candidate_records=[binding for _, binding in candidates.values()],
                ticker=ticker, exchange=normalized["exchange"], as_of_date=as_of,
                source_url=safe_source_url, provider_payload_sha256=payload_sha, **captured, **envelope,
            )
        match, selected_record = candidates[key] if key is not None else next(iter(candidates.values()))
    else:
        match = eligible[0]
    if match.content_bytes > normalized["max_body_bytes"]:
        raise _PayloadTooLarge()
    period_label = f"{normalized['ticker']} {normalized['fiscal_year']} Q{normalized['fiscal_quarter']}"
    call_date = match.call_date.isoformat()
    result_fields: dict[str, Any] = {
        "ticker": normalized["ticker"],
        "exchange": normalized["exchange"],
        "fiscal_period": f"{normalized['fiscal_year']}-Q{normalized['fiscal_quarter']}",
        "as_of_date": as_of,
        "title": f"{period_label} Earnings Call Transcript",
        "source_url": safe_source_url,
        "provider_document_id": (
            f"fmp:{normalized['ticker']}:{normalized['fiscal_year']}"
            f":Q{normalized['fiscal_quarter']}:{call_date}"
        ),
        "call_date": call_date,
        "publication_date": None,
        "as_of_cutoff_verified": False,
        "extraction_version": "fmp-api-content/1",
        "provider_payload_sha256": payload_sha,
        "canonical_content_sha256": match.content_sha256,
        "content_bytes": match.content_bytes,
    }
    if selected_record is not None:
        result_fields["selected_record"] = selected_record
    if include_source_payload:
        result_fields.update(
            source_payload_fields(
                payload,
                mime_type=mime_type,
                effective_url=safe_source_url,
            )
        )
    else:
        result_fields["content_utf8"] = match.content
    return build_result(
        request_id,
        "fetched",
        provider="fmp",
        result_schema=result_schema,
        **result_fields,
    )
