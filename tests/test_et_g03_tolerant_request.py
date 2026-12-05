"""ET-G03：请求校验改为宽容读（必需子集），exchange 只作免费源提示。

旧版把「请求必须恰好是这 10 个键」「request_id ≤ 128」「费用正则最多 2 位小数」
「as_of_date 必须是裸日期」「exchange ∈ {auto, nasdaq, nyse}」都当门禁，于是
FMP 上的 ``0700.HK``/``hkex``/``0.005``/长 request_id/扩展字段全部被拒。这里
逐个固定新版行为，同时保留仍应拒绝的真实不可用输入，以及 ET-G07/G11 的
as_of 截止与免费源自身市场范围。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from src.earnings_transcripts.contracts.transcript_contracts import RESULT_SCHEMA
from src.earnings_transcripts.contracts.transcript_preflight import (
    InvalidRequest,
    preflight_transcript_fetch,
    validate_request,
)
from src.earnings_transcripts.contracts.transcript_provider_settings import (
    ProviderSettings,
)
from src.earnings_transcripts.providers.transcript_api import ProviderSettings as ApiSettings
from src.earnings_transcripts.providers.transcript_api import fetch_transcript
from src.earnings_transcripts.providers.transcript_fool import (
    validate_candidate_fetch_request,
)
from tests.test_transcript_api import (
    QUOTE_URL,
    Q2_URL,
    FakeResponse,
    FakeSession,
    make_candidate_request,
    make_request,
    quote_html,
)

def fmp_global_request(**updates):
    """A real FMP request for a global listing, with every old refusal trigger."""
    return make_request(
        ticker="0700.HK",
        exchange="hkex",
        provider="fmp",
        fiscal_year=2025,
        fiscal_quarter=3,
        max_cost_usd="0.005",
        request_id="r" * 200,
        caller_trace={"source": "dashboard", "step": 2},
        **updates,
    )


def test_fmp_global_listing_passes_the_public_preflight():
    request = fmp_global_request()
    assert preflight_transcript_fetch(
        request, result_schema=RESULT_SCHEMA, settings=ProviderSettings()
    ) is None
    normalized = validate_request(request)
    assert normalized["ticker"] == "0700.HK"
    assert normalized["exchange"] == "hkex"
    assert normalized["cost_limit"] == Decimal("0.005")
    assert len(normalized["request_id"]) == 200


@pytest.mark.parametrize(
    "value",
    [
        "2026-07-21",
        "20260721",
        "2026-07-21T23:30:00+08:00",
        "2026-07-21 09:30:00",
    ],
)
def test_as_of_accepts_the_leading_date_of_a_real_spelling(value):
    assert validate_request(make_request(as_of_date=value))["as_of"] == date(2026, 7, 21)


def test_explicit_as_of_still_excludes_a_later_publication():
    """ET-G11 stays: the cutoff is still decided by the caller's explicit date."""
    session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))})
    result = fetch_transcript(
        make_request(as_of_date="2026-08-31T23:00:00+08:00"),
        session_factory=lambda: session,
        provider_settings=ApiSettings(motley_fool_enabled=True),
    )
    assert result["status"] == "not_found"
    assert result["error_code"] == "publication_after_as_of"
    assert len(session.calls) == 1


@pytest.mark.parametrize(
    "spelling,expected",
    [
        ("0.005", Decimal("0.005")),
        ("0.000001", Decimal("0.000001")),
        ("0", Decimal("0")),
        (" 3 ", Decimal("3")),
        ("1e-3", Decimal("0.001")),
    ],
)
def test_cost_ceiling_is_a_decimal_not_a_two_decimal_string(spelling, expected):
    normalized = validate_request(make_request(max_cost_usd=spelling))
    assert normalized["cost_limit"] == expected


@pytest.mark.parametrize(
    "updates",
    [
        {"max_cost_usd": "not-a-number"},
        {"max_cost_usd": "-1"},
        {"max_cost_usd": "NaN"},
        {"max_cost_usd": 5},
        {"as_of_date": "not-a-date"},
        {"as_of_date": "2026-13-40"},
        {"as_of_date": 20260721},
        {"request_id": ""},
        {"request_id": 7},
        {"ticker": "/bad"},
        {"ticker": "TOO-LONG-TICKER-SYMBOL"},
        {"max_body_bytes": 0},
        {"timeout_seconds": 0},
        {"schema_version": "earnings-transcript-request/0"},
    ],
)
def test_unusable_required_values_are_still_refused(updates):
    with pytest.raises(InvalidRequest):
        validate_request(make_request(**updates))


def test_a_missing_required_field_is_still_refused():
    request = make_request()
    request.pop("exchange")
    with pytest.raises(InvalidRequest):
        validate_request(request)


@pytest.mark.parametrize(
    "exchange,error_code",
    [("hkex", "unsupported_market"), ("tokyo", "unsupported_exchange")],
)
def test_the_free_source_keeps_its_own_market_scope(exchange, error_code):
    """The hint still describes Motley Fool's own pages; FMP is not affected."""
    result = fetch_transcript(
        make_request(exchange=exchange),
        session_factory=lambda: FakeSession({}),
        provider_settings=ApiSettings(motley_fool_enabled=True),
    )
    assert result["status"] == "unsupported"
    assert result["error_code"] == error_code


def test_candidate_request_extension_fields_are_tolerated():
    request = make_candidate_request(caller_trace="dashboard")
    request["candidate"]["note"] = "kept but never a decision"
    normalized, candidate = validate_candidate_fetch_request(request)
    assert normalized["ticker"] == "ACME"
    assert candidate["note"] == "kept but never a decision"


def test_candidate_identity_is_still_the_decision():
    request = make_candidate_request(fiscal_quarter=1)
    with pytest.raises(InvalidRequest):
        validate_candidate_fetch_request(request)
