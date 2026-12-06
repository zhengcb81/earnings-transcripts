"""Plan exact periods and map native retrieval results to batch choices."""

from __future__ import annotations

import re
import uuid

from datetime import date
from ..contracts.retrieval_budget import BatchBudget
from ..contracts.retrieval_protocol import RetrievalOutcome
from ..contracts.transcript_contracts import MAX_BODY_BYTES, REQUEST_SCHEMA
from typing import Any


EXIT_OK = 0


EXIT_FAILURE = 1


EXIT_USAGE = 2


EXIT_PARTIAL = 3


DEFAULT_MAX_REQUESTS = 64


DEFAULT_MAX_SECONDS = 600.0


DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


DEFAULT_MAX_OUTPUT_BYTES = 32 * 1024 * 1024


DEFAULT_REQUEST_TIMEOUT = 30


# ET-G05: ``--periods`` accepts archival 19xx years beside 20xx; the fiscal
# label grammar mirrors the receipt ``<year>-Q<quarter>`` binding.
_PERIOD_TOKEN_RE = re.compile(r"^((?:19|20)\d{2})Q([1-4])$", re.IGNORECASE)


_FISCAL_LABEL_RE = re.compile(r"^((?:19|20)\d{2})-Q([1-4])$")


#: The statuses that mean the source scope itself failed, so the batch stops.
#: ET-G01 removed the per-request download gate, so a live result can no
#: longer be the removed ``not_authorized`` status.
PROVIDER_SCOPE_STATUSES = frozenset(
    {"unavailable", "rate_limited", "unsupported"}
)


ERROR_STATUSES = frozenset({
    "unavailable", "rate_limited", "unsupported",
    "provider_error", "deadline_exceeded", "content_too_large",
    "provenance_rejected", "invalid_request", "period_unresolved",
    "output_conflict", "output_limit",
})


def new_request_id() -> str:
    return f"et-s3-{uuid.uuid4().hex}"


def quarter_label(year: int, quarter: int) -> str:
    return f"Q{quarter} {year}"


def fiscal_label(year: int, quarter: int) -> str:
    return f"{year}-Q{quarter}"


def parse_periods(raw: str) -> list[tuple[int, int]]:
    """Parse ``2025Q4,2026Q1`` into exact (FY, Q) pairs; raise ValueError otherwise."""
    periods: list[tuple[int, int]] = []
    for token in raw.split(","):
        token = token.strip()
        match = _PERIOD_TOKEN_RE.match(token)
        if not match:
            raise ValueError(token)
        pair = (int(match.group(1)), int(match.group(2)))
        if pair not in periods:
            periods.append(pair)
    if not periods:
        raise ValueError(raw)
    return periods


def expand_recent(
    candidates: list[dict[str, Any]], limit: int
) -> tuple[list[tuple[int, int]], int]:
    """Expand recent-N from metadata periods only; never guess a quarter."""
    resolvable: dict[tuple[int, int], str] = {}
    unresolved = 0
    for candidate in candidates:
        fiscal_period = candidate.get("fiscal_period")
        match = _FISCAL_LABEL_RE.fullmatch(fiscal_period or "")
        if not match:
            unresolved += 1
            continue
        key = (int(match.group(1)), int(match.group(2)))
        published = candidate.get("published_date") or ""
        if key not in resolvable or published > resolvable[key]:
            resolvable[key] = published
    ordered = sorted(resolvable, reverse=True)
    return ordered[:limit], unresolved


def request_timeout(budget: BatchBudget) -> int:
    return max(1, min(DEFAULT_REQUEST_TIMEOUT, int(budget.remaining_seconds())))


def base_request(
    budget: BatchBudget,
    *,
    ticker: str,
    exchange: str,
    year: int,
    quarter: int,
    provider: str,
) -> dict[str, Any]:
    """One exact-period request whose per-request caps are bounded by the batch.

    ET-G01: the batch command is the collection intent; the request itself
    carries no download gate.
    """
    body_cap = (
        MAX_BODY_BYTES
        if budget.response_bytes_left is None
        else min(MAX_BODY_BYTES, budget.response_bytes_left)
    )
    return {
        "schema_version": REQUEST_SCHEMA,
        "request_id": new_request_id(),
        "ticker": ticker,
        "exchange": exchange,
        "fiscal_year": year,
        "fiscal_quarter": quarter,
        "as_of_date": date.today().isoformat(),
        "provider": provider,
        "timeout_seconds": request_timeout(budget),
        "max_body_bytes": max(1, body_cap),
    }


_PARSE_STAGE_REASONS = frozenset(
    {
        "provider_response",
        "provider_identity_or_host",
        "candidate_effective_url_or_mime",
        "provider_credentials_leaked",
    }
)


def item_request(
    request_id: str, company: dict, fiscal_period: str | None
) -> dict[str, Any]:
    """The native request facts of one item, for the feedback detail.

    Only the stable identity fields: no path, no credential, no raw argv.
    """
    request: dict[str, Any] = {
        "request_id": request_id,
        "ticker": company["ticker"],
        "exchange": company.get("exchange") or "auto",
    }
    if fiscal_period:
        year, _, quarter = fiscal_period.partition("-Q")
        if year.isdigit() and quarter.isdigit():
            request["fiscal_year"] = int(year)
            request["fiscal_quarter"] = int(quarter)
    return request


def stage_for(status: str, error_code: str | None) -> str:
    """这一项结束在哪个真实阶段：抓取、解析还是 TXT 保存。"""
    if status in ("fetched", "reused", "legacy_unverified", "output_conflict", "unknown"):
        return "save"
    if error_code in _PARSE_STAGE_REASONS:
        return "parse"
    return "fetch"


def could_have_dispatched(diagnostics: dict[str, Any] | None) -> bool:
    return (diagnostics or {}).get("provider_activity") != "not_started"


def interrupted_result(outcome: RetrievalOutcome) -> dict[str, Any]:
    """The named outcome of an attempt that was dispatched but never finished.

    The batch stopped on a limit while this attempt was in flight: the
    provider may already have been asked, and the usage of that attempt is
    unknown unless the worker reported it.
    """
    if outcome.reason == "deadline":
        return {"status": "deadline_exceeded", "error_code": "provider_deadline"}
    result = outcome.result
    if isinstance(result, dict) and result.get("status"):
        return {
            "status": result["status"],
            "error_code": result.get("error_code"),
        }
    return {"status": "provider_error", "error_code": "retrieval_worker_failure"}
