"""Public ET contract for selecting a record within one preserved response."""

import base64
import hashlib
import json

import pytest

from tests.test_transcript_api import (
    FAKE_FMP_CUTOFF_KEY_VALUE,
    FMP_URL,
    FakeResponse,
    FakeSession,
    fetch_transcript,
    fmp_payload,
    make_request,
)


def _call(rows, *, selector=None, as_of="2026-07-21"):
    raw = json.dumps(rows, ensure_ascii=False).encode()
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, raw, content_type="application/json")})
    request = make_request(
        ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp", as_of_date=as_of,
    )
    if selector is not None:
        request["fmp_record_selection"] = selector
    result = fetch_transcript(
        request, session_factory=lambda: session, fmp_api_key=FAKE_FMP_CUTOFF_KEY_VALUE,
        include_source_payload=True,
    )
    assert len(session.calls) == 1
    assert FAKE_FMP_CUTOFF_KEY_VALUE not in json.dumps(result)
    return raw, result


def _row(call_time, *, label):
    row = json.loads(fmp_payload())[0]
    row.update(date=call_time, content=f"{label}\r\n{row['content']}")
    return row


def _expected_digest(row):
    return hashlib.sha256(row["content"].replace("\r\n", "\n").strip().encode()).hexdigest()


def _assert_capture(raw, result):
    assert base64.b64decode(result["provider_payload_base64"], validate=True) == raw
    assert result["provider_payload_sha256"] == hashlib.sha256(raw).hexdigest()
    assert "content_utf8" not in result


def test_exact_period_timestamp_and_record_key_bound_to_unmodified_response():
    past = _row("2026-07-20 17:00:00", label="Selected earlier call")
    later = _row("2026-07-22T00:15:00+08:00", label="Later local call day")
    selectors = []
    for index, rows in ((1, (later, past)), (0, (past, later))):
        raw, result = _call(rows, selector={})
        assert result["status"] == "fetched"
        assert result["call_date"] == "2026-07-20"
        assert result["publication_date"] is None and result["as_of_cutoff_verified"] is False
        assert result["canonical_content_sha256"] == _expected_digest(past)
        _assert_capture(raw, result)
        binding = result["selected_record"]
        assert binding["index"] == index and binding["pointer"] == f"/{index}/content"
        assert result["provider_document_id"] == "fmp:MSFT:2026:Q3:2026-07-20"
        selectors.append(binding["key"])
    assert selectors[0] == selectors[1]


def test_ambiguous_versions_have_reusable_capture_and_explicit_identity():
    early = _row("2026-07-20T17:00:00-04:00", label="Early edition")
    revised = _row("2026-07-20T17:00:00-04:00", label="Revised edition")
    raw, result = _call([early, revised], selector={})
    assert result["status"] == "ambiguous" and result["candidate_count"] == 2
    assert "selected_record" not in result and "publication_date" not in result
    _assert_capture(raw, result)
    descriptors = result["candidate_records"]
    early_binding, = [item for item in descriptors if item["index"] == 0]
    assert early_binding["pointer"] == "/0/content"
    assert len({item["key"] for item in descriptors}) == 2
    reverse_raw, selected = _call([revised, early], selector={"key": early_binding["key"]})
    assert selected["status"] == "fetched"
    assert selected["selected_record"] == {**early_binding, "index": 1, "pointer": "/1/content"}
    assert selected["canonical_content_sha256"] == _expected_digest(early)
    _assert_capture(reverse_raw, selected)


def test_equivalent_rows_preserve_one_logical_candidate_and_legacy_wire():
    row = _row("2026-07-20", label="Matching content")
    raw, result = _call([row, dict(row)], selector={})
    assert result["status"] == "fetched"
    assert result["selected_record"]["pointer"] == "/0/content"
    _assert_capture(raw, result)
    _, legacy_single = _call([row])
    assert legacy_single["status"] == "fetched" and "selected_record" not in legacy_single
    # ET-G04: two equivalent editions are one logical record, not an ambiguity.
    _, legacy_duplicate = _call([row, dict(row)])
    assert legacy_duplicate["status"] == "fetched"
    selection = legacy_duplicate["version_selection"]
    assert selection["reason"] == "equivalent_duplicate"
    assert selection["selected_index"] == 0
    assert selection["candidate_count"] == 2
    assert legacy_duplicate["canonical_content_sha256"] == _expected_digest(row)
    assert "selected_record" not in legacy_duplicate


@pytest.mark.parametrize("foreign", (
    {"symbol": "OTHER"}, {"period": "Q2"}, {"year": 2025},
))
def test_proved_unrelated_row_never_displaces_the_exact_record(foreign):
    row = _row("2026-07-20", label="Exact call")
    raw, result = _call([{**row, **foreign}, row], selector={})
    assert result["status"] == "fetched"
    assert result["selected_record"]["pointer"] == "/1/content"
    _assert_capture(raw, result)
    _, legacy = _call([{**row, **foreign}, row])
    assert legacy["status"] == "provenance_rejected"
    _, no_exact = _call([{**row, **foreign}], selector={})
    assert no_exact["status"] == "not_found" and no_exact["candidate_count"] == 0


@pytest.mark.parametrize("invalid", (
    {"quarter": "Q2"}, {"date": "2026-7-2"}, {"symbol": "/unknown"},
    {"symbol": "OTHER", "year": ""},
))
def test_unproved_record_scope_never_enters_a_selected_capture(invalid):
    row = _row("2026-07-20", label="Exact call")
    _, result = _call([row, {**row, **invalid}], selector={})
    assert result["status"] == "provenance_rejected"
    assert "provider_payload_base64" not in result and "selected_record" not in result


def test_malformed_exact_content_does_not_borrow_another_rows_body():
    row = _row("2026-07-20", label="Exact call")
    _, result = _call([row, {**row, "content": "  "}], selector={})
    assert result["status"] == "provider_error"
    assert "provider_payload_base64" not in result and "selected_record" not in result


def test_credentials_in_nonselected_row_do_not_escape():
    row = _row("2026-07-20", label="Exact call")
    later = _row("2026-07-22", label="Future call")
    later["meta"] = {"observation": [FAKE_FMP_CUTOFF_KEY_VALUE]}
    _, result = _call([row, later], selector={})
    assert result["error_code"] == "provider_credentials_leaked"
    assert "provider_payload_base64" not in result and "selected_record" not in result


def test_record_pin_is_never_substituted_with_another_valid_row():
    row = _row("2026-07-20", label="Exact period, different record")
    _, result = _call([row], selector={"key": "fmp-record/1:" + "0" * 64})
    assert result["status"] == "not_found" and result["error_code"] == "selected_record_not_found"
    assert "provider_payload_base64" not in result and "selected_record" not in result
