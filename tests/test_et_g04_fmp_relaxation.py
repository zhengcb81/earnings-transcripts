"""ET-G04：FMP 带时间的调用日期、同域重定向、同季多版本确定性择优。

旧版把 FMP 自己写的 ``"2025-05-01 17:00:00"`` 当成不可解析、把同域 301 与
参数重排当成伪冒、把「初版 + 更正版」两份同季记录直接判 ambiguous。这里固定
新版行为：日期只取前 10 位并保留原串；重定向只校 SSRF 域名白名单；未显式指定
record key 时按最新/最完整确定性择优并附备选清单。发布过的
``fmp_record_selection`` 显式选定、ET-G07 白名单与密钥扫描、as_of 截止照旧。
"""

from __future__ import annotations

import base64
import hashlib
import json

from src.earnings_transcripts.providers.transcript_api import fetch_transcript
from tests.test_transcript_api import (
    FMP_URL,
    FakeResponse,
    FakeSession,
    fmp_payload,
    make_request,
)

KEY = "et-g04-offline-key"
NORMALIZED_URL = (
    "https://financialmodelingprep.com/stable/earning-call-transcript"
    f"?apikey={KEY}&quarter=3&symbol=MSFT&year=2026&format=json"
)


def _fetch(rows, *, session=None, updates=None, include_payload=True):
    raw = rows if isinstance(rows, bytes) else json.dumps(rows, ensure_ascii=False).encode("utf-8")
    if session is None:
        session = FakeSession({
            FMP_URL: FakeResponse(FMP_URL, raw, content_type="application/json"),
        })
    request = make_request(
        provider="fmp", ticker="MSFT", exchange="nasdaq",
        fiscal_quarter=3, as_of_date="2026-09-30",
    )
    request.update(updates or {})
    result = fetch_transcript(
        request,
        session_factory=lambda: session,
        fmp_api_key=KEY,
        include_source_payload=include_payload,
    )
    assert KEY not in json.dumps(result)
    return result, session, raw


def _edition(label: str) -> dict:
    row = json.loads(fmp_payload())[0]
    row["content"] = f"{label}\n" + row["content"]
    return row


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


def test_call_date_with_a_time_is_accepted_and_kept_as_observed():
    rows = [json.loads(fmp_payload(year=2025, date="2025-05-01 17:00:00"))[0]]
    result, session, raw = _fetch(rows, updates={"fiscal_year": 2025})
    assert result["status"] == "fetched"
    assert result["call_date"] == "2025-05-01"
    assert result["provider_document_id"] == "fmp:MSFT:2025:Q3:2025-05-01"
    assert "version_selection" not in result
    assert base64.b64decode(result["provider_payload_base64"], validate=True) == raw
    assert [call[0] for call in session.calls] == [FMP_URL]


def test_same_host_redirect_with_reordered_parameters_is_followed():
    redirect = FakeResponse(FMP_URL, b"", status_code=301)
    redirect.headers["Location"] = NORMALIZED_URL
    page = fmp_payload()
    session = FakeSession({
        FMP_URL: redirect,
        NORMALIZED_URL: FakeResponse(NORMALIZED_URL, page, content_type="application/json"),
    })
    result, session, raw = _fetch(page, session=session)
    assert result["status"] == "fetched"
    assert [call[0] for call in session.calls] == [FMP_URL, NORMALIZED_URL]
    # The location already carries its query, so the hop does not re-apply it.
    assert session.calls[1][1]["params"] is None
    assert base64.b64decode(result["provider_payload_base64"], validate=True) == page


def test_cross_host_redirect_keeps_the_ssrf_whitelist():
    redirect = FakeResponse(FMP_URL, b"", status_code=302)
    redirect.headers["Location"] = "https://example.com/steal"
    session = FakeSession({FMP_URL: redirect})
    result, session, _ = _fetch(b"", session=session)
    assert result["status"] == "provenance_rejected"
    assert len(session.calls) == 1
    assert "provider_payload_base64" not in result and "content_utf8" not in result


def test_a_redirect_loop_is_bounded():
    redirect = FakeResponse(FMP_URL, b"", status_code=307)
    redirect.headers["Location"] = FMP_URL
    session = FakeSession({FMP_URL: redirect})
    result, session, _ = _fetch(b"", session=session)
    assert result["status"] == "provenance_rejected"
    assert len(session.calls) == 4


def test_credential_scan_still_covers_a_redirected_payload():
    redirect = FakeResponse(FMP_URL, b"", status_code=308)
    redirect.headers["Location"] = NORMALIZED_URL
    page = fmp_payload().replace(b"Management", KEY.encode())
    session = FakeSession({
        FMP_URL: redirect,
        NORMALIZED_URL: FakeResponse(NORMALIZED_URL, page, content_type="application/json"),
    })
    result, _, _ = _fetch(page, session=session)
    assert result["status"] == "provider_error"
    assert result["error_code"] == "provider_credentials_leaked"
    assert "provider_payload_base64" not in result


def test_initial_and_corrected_edition_return_the_latest_edition():
    initial = _edition("Initial edition released after the call.")
    corrected = _edition(
        "Corrected edition: the operator's introduction and the prepared "
        "remarks were restored in full."
    )
    result, _, raw = _fetch([initial, corrected])
    assert result["status"] == "fetched"
    selection = result["version_selection"]
    assert selection["candidate_count"] == 2
    assert selection["selected_index"] == 1
    assert selection["reason"] == "latest_revision"
    assert [item["index"] for item in selection["alternatives"]] == [0]
    assert selection["alternatives"][0]["canonical_content_sha256"] != selection["selected_content_sha256"]
    assert result["canonical_content_sha256"] == _digest(corrected["content"])
    # The provider array is still captured once, unchanged.
    assert base64.b64decode(result["provider_payload_base64"], validate=True) == raw
    assert "content_utf8" not in result


def test_the_same_versions_are_chosen_from_either_array_order():
    initial = _edition("Initial edition released after the call.")
    corrected = _edition(
        "Corrected edition: the operator's introduction and the prepared "
        "remarks were restored in full."
    )
    forward, _, _ = _fetch([initial, corrected])
    backward, _, _ = _fetch([corrected, initial])
    assert forward["status"] == "fetched" and backward["status"] == "fetched"
    assert forward["canonical_content_sha256"] == backward["canonical_content_sha256"]
    assert backward["version_selection"]["selected_index"] == 0
    assert [item["index"] for item in backward["version_selection"]["alternatives"]] == [1]


def test_equivalent_editions_are_one_logical_record():
    row = _edition("Matching content")
    result, _, _ = _fetch([row, dict(row)])
    assert result["status"] == "fetched"
    assert result["version_selection"]["reason"] == "equivalent_duplicate"
    assert result["version_selection"]["selected_index"] == 0


def test_explicit_record_key_still_wins_over_the_latest_edition():
    """A published explicit selection is never overridden by the relaxing order."""
    initial = _edition("Initial edition released after the call.")
    corrected = _edition(
        "Corrected edition: the operator's introduction and the prepared "
        "remarks were restored in full."
    )
    ambiguous, _, _ = _fetch([initial, corrected], updates={"fmp_record_selection": {}})
    assert ambiguous["status"] == "ambiguous" and ambiguous["candidate_count"] == 2
    older = next(item for item in ambiguous["candidate_records"] if item["index"] == 0)
    selected, _, _ = _fetch(
        [initial, corrected], updates={"fmp_record_selection": {"key": older["key"]}}
    )
    assert selected["status"] == "fetched"
    assert selected["selected_record"]["index"] == 0
    assert selected["canonical_content_sha256"] == _digest(initial["content"])
    assert "version_selection" not in selected


def test_a_foreign_security_row_is_still_refused():
    """Real ambiguity across subjects keeps its provenance refusal."""
    row = json.loads(fmp_payload())[0]
    result, _, _ = _fetch([{**row, "symbol": "OTHER"}, row])
    assert result["status"] == "provenance_rejected"
    assert "provider_payload_base64" not in result
