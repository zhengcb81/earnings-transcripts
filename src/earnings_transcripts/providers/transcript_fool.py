"""Motley Fool original transport, exact-period listing and candidate admission."""
from __future__ import annotations

import html
import re
import time
from datetime import date
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import transcript_extraction
from ..contracts.transcript_contracts import ALLOWED_HOST, CANDIDATE_FETCH_REQUEST_SCHEMA, MAX_LISTING_BYTES, REQUEST_SCHEMA
from ..contracts.transcript_preflight import InvalidRequest, validate_request
from ..contracts.transcript_provider_settings import EXCHANGES
from .transcript_provider_transport import (
    _DeadlineExceeded,
    _PayloadTooLarge,
    _ProvenanceRejected,
    _ProviderFailure,
    _RateLimited,
    mime_type,
    operation_read_cap,
)


# ET-G05: archival 19xx quarters resolve from slugs too, so an archived
# ``acme-q4-1999`` candidate matches the exact period instead of ``None``.
_PERIOD_PATTERNS = (
    re.compile(r"(?:^|[-/])q([1-4])[-_]((?:19|20)\d{2})(?:[-/]|$)", re.IGNORECASE),
    re.compile(r"(?:^|[-/])((?:19|20)\d{2})[-_]q([1-4])(?:[-/]|$)", re.IGNORECASE),
)
_TRANSCRIPT_PATH_RE = re.compile(
    r"/earnings/call-transcripts/(\d{4})/(\d{2})/(\d{2})/([a-z0-9-]+)/?",
    re.IGNORECASE,
)


def safe_effective_url(url: str) -> str:
    """Return an origin/path URL without query values or fragments."""
    check_transcript_url(url)
    parsed = urlparse(url)
    return f"https://{parsed.hostname}{parsed.path}"


def check_transcript_url(url: str) -> None:
    parsed = urlparse(url)
    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname is None
        or parsed.hostname.lower() != ALLOWED_HOST
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise _ProvenanceRejected()


def read_bounded(
    session: requests.Session,
    initial_url: str,
    deadline: float,
    max_bytes: int,
) -> tuple[bytes, str, str]:
    url = initial_url
    for redirect_count in range(4):
        check_transcript_url(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExceeded()
        try:
            response = session.get(
                url,
                stream=True,
                allow_redirects=False,
                timeout=(min(5.0, remaining), max(0.1, remaining)),
            )
        except requests.Timeout as exc:
            raise _DeadlineExceeded() from exc
        except requests.RequestException as exc:
            raise _ProviderFailure() from exc
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location or redirect_count == 3:
                    raise _ProvenanceRejected()
                next_url = urljoin(url, location)
                check_transcript_url(next_url)
                url = next_url
                continue
            if response.status_code == 429:
                raise _RateLimited()
            if response.status_code != 200:
                raise _ProviderFailure(f"provider_http_{response.status_code}")
            chunks: list[bytes] = []
            size = 0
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
            return b"".join(chunks), url, mime_type(response)
        finally:
            response.close()
    raise _ProvenanceRejected()


def _period_from_slug(slug: str) -> tuple[int, int] | None:
    for pattern in _PERIOD_PATTERNS:
        match = pattern.search(slug)
        if match:
            first, second = int(match.group(1)), int(match.group(2))
            quarter, year = (first, second) if first <= 4 else (second, first)
            if 1 <= quarter <= 4 and 1990 <= year <= 2100:
                return year, quarter
    return None


def _candidate_urls(
    listing_html: bytes, ticker: str, base_url: str
) -> list[dict[str, Any]]:
    text = listing_html.decode("utf-8", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    raw_urls: set[str] = {
        html.unescape(urljoin(base_url, href))
        for anchor in soup.find_all("a", href=True)
        if isinstance(href := anchor.get("href"), str)
    }
    raw_urls.update(
        html.unescape(match.group(0))
        for match in re.finditer(
            r"https?://www\.fool\.com/earnings/call-transcripts/\d{4}/\d{2}/\d{2}/[a-z0-9-]+/?",
            text,
            re.IGNORECASE,
        )
    )
    ticker_slug = ticker.lower().replace(".", "-")
    candidates: dict[str, dict[str, Any]] = {}
    for raw_url in raw_urls:
        try:
            check_transcript_url(raw_url)
        except _ProvenanceRejected:
            continue
        parsed = urlparse(raw_url)
        match = _TRANSCRIPT_PATH_RE.fullmatch(parsed.path)
        if not match:
            continue
        year, month, day, slug = match.groups()
        if not re.search(rf"(?:^|-){re.escape(ticker_slug)}(?:-|$)", slug.lower()):
            continue
        try:
            published = date(int(year), int(month), int(day))
        except ValueError:
            continue
        period = _period_from_slug(slug)
        canonical_url = f"https://{ALLOWED_HOST}{parsed.path.rstrip('/')}/"
        candidates[canonical_url] = {
            "source_url": canonical_url,
            "provider_document_id": parsed.path.rstrip("/"),
            "published_date": published,
            "period": period,
        }
    return list(candidates.values())


def extract_page(page: bytes) -> "transcript_extraction.ExtractionResult":
    """One DOM observation via the shared extraction owner; old error contract."""
    try:
        return transcript_extraction.extract(page)
    except transcript_extraction.ExtractionError as exc:
        raise _ProviderFailure() from exc


def listing_candidate_selection(
    session: requests.Session,
    ticker: str,
    exchange: str,
    as_of: date,
    deadline: float,
    *,
    fiscal_period: tuple[int, int] | None = None,
    max_response_bytes: int | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Select validated metadata and retain why a target scope was excluded.

    Identity is owned by _candidate_urls. Filter the requested period before
    recording cutoff exclusion, so another quarter cannot explain this gap.
    All configured exchanges are observed before uniqueness is decided.
    """
    exchanges = EXCHANGES if exchange == "auto" else (exchange,)
    eligible: dict[str, dict[str, Any]] = {}
    excluded_after_as_of = False
    for ex in exchanges:
        quote_url = f"https://{ALLOWED_HOST}/quote/{ex}/{ticker.lower()}/"
        listing, _, _ = read_bounded(session, quote_url, deadline,
            operation_read_cap(session, max_response_bytes, MAX_LISTING_BYTES))
        for candidate in _candidate_urls(listing, ticker, quote_url):
            if fiscal_period is not None and candidate["period"] != fiscal_period:
                continue
            if candidate["published_date"] <= as_of:
                eligible[candidate["source_url"]] = candidate
            else:
                excluded_after_as_of = True
    return eligible, excluded_after_as_of


def listing_candidates(
    session: requests.Session,
    ticker: str,
    exchange: str,
    as_of: date,
    deadline: float,
) -> dict[str, dict[str, Any]]:
    """Preserve the in-process batch listing interface; no body fetch."""
    eligible, _ = listing_candidate_selection(
        session, ticker, exchange, as_of, deadline,
    )
    return eligible


def candidate_entries(
    eligible: dict[str, dict[str, Any]],
    *,
    ticker: str,
    exchange: str,
) -> list[dict[str, Any]]:
    return [
        {
            "provider": "motley_fool",
            "ticker": ticker,
            "exchange": exchange,
            "fiscal_period": (
                f"{item['period'][0]}-Q{item['period'][1]}"
                if item["period"] is not None
                else None
            ),
            "provider_document_id": item["provider_document_id"],
            "source_url": item["source_url"],
            "published_date": item["published_date"].isoformat(),
        }
        for item in sorted(eligible.values(), key=lambda value: value["source_url"])
    ]


def validate_candidate_fetch_request(
    value: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate one bound-candidate request as a tolerant reader.

    ET-G03: the fields this decision reads must be present; a caller may add
    extension fields at the top level and inside the candidate without being
    refused. The identity checks on the candidate's URL and period still decide.
    """
    top_level_fields = {
        "schema_version",
        "request_id",
        "ticker",
        "exchange",
        "fiscal_year",
        "fiscal_quarter",
        "as_of_date",
        "provider",
        "timeout_seconds",
        "max_body_bytes",
        "candidate",
    }
    candidate_fields = {"provider_document_id", "source_url", "published_date"}
    if not isinstance(value, dict) or not top_level_fields.issubset(value):
        raise InvalidRequest()
    if value["schema_version"] != CANDIDATE_FETCH_REQUEST_SCHEMA:
        raise InvalidRequest()
    candidate = value["candidate"]
    if not isinstance(candidate, dict) or not candidate_fields.issubset(candidate):
        raise InvalidRequest()
    base_request = {
        key: value[key]
        for key in top_level_fields
        if key not in {"schema_version", "candidate"}
    }
    if "max_response_bytes" in value:
        base_request["max_response_bytes"] = value["max_response_bytes"]
    base_request["schema_version"] = REQUEST_SCHEMA
    normalized = validate_request(base_request)
    for key in candidate_fields:
        if not isinstance(candidate[key], str) or not candidate[key].strip():
            raise InvalidRequest()
    if normalized["provider"] != "motley_fool":
        return normalized, candidate
    source_url = candidate["source_url"]
    try:
        check_transcript_url(source_url)
    except _ProvenanceRejected as exc:
        raise InvalidRequest() from exc
    parsed = urlparse(source_url)
    if parsed.query or parsed.fragment:
        raise InvalidRequest()
    match = _TRANSCRIPT_PATH_RE.fullmatch(parsed.path)
    if not match:
        raise InvalidRequest()
    year_text, month_text, day_text, slug = match.groups()
    try:
        published = date(int(year_text), int(month_text), int(day_text))
        supplied_date = date.fromisoformat(candidate["published_date"])
    except ValueError as exc:
        raise InvalidRequest() from exc
    expected_period = (normalized["fiscal_year"], normalized["fiscal_quarter"])
    ticker_slug = normalized["ticker"].lower().replace(".", "-")
    if (
        supplied_date.isoformat() != candidate["published_date"]
        or supplied_date != published
        or published > normalized["as_of"]
        or _period_from_slug(slug) != expected_period
        or not re.search(rf"(?:^|-){re.escape(ticker_slug)}(?:-|$)", slug.lower())
        or candidate["provider_document_id"] != parsed.path.rstrip("/")
        or source_url != f"https://{ALLOWED_HOST}{parsed.path.rstrip('/')}/"
    ):
        raise InvalidRequest()
    return normalized, candidate
