import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))
from src.earnings_transcripts.providers.transcript_api import ProviderSettings, discover_transcripts, fetch_transcript, fetch_transcript_candidate
from tests.application_fixtures import run_tool_with_fixtures  # noqa: E402


QUOTE_URL = "https://www.fool.com/quote/nyse/acme/"
Q1_URL = "https://www.fool.com/earnings/call-transcripts/2026/05/01/acme-q1-2026-earnings-transcript/"
Q2_URL = "https://www.fool.com/earnings/call-transcripts/2026/09/01/acme-q2-2026-earnings-transcript/"

# Fake provider credentials for the in-process fake HTTP sessions below. They
# are placeholders, never real keys; the tests assert that these exact values
# never reach a result, a log or any output.
FAKE_FMP_KEY_VALUE = "fake-key"
FAKE_FMP_SECRET_VALUE = "fake-secret-for-test"
FAKE_FMP_CUTOFF_KEY_VALUE = "fake-cutoff-key"


def make_request(**updates):
    request = {
        "schema_version": "earnings-transcript-request/1",
        "request_id": "test-request-001",
        "ticker": "ACME",
        "exchange": "nyse",
        "fiscal_year": 2026,
        "fiscal_quarter": 2,
        "as_of_date": "2026-09-30",
        "provider": "motley_fool",
        "timeout_seconds": 10,
        "max_body_bytes": 1_000_000,
    }
    request.update(updates)
    return request


def make_legacy_request(**updates):
    """A pre-ET-G01 request: the removed download field, true or false.

    ET-G01 accepts the legacy field and ignores its value, so a caller that
    still sends it keeps working.
    """
    legacy = {k: v for k, v in updates.items() if k != "download_authorized"}
    request = make_request(**legacy)
    request["download_authorized"] = updates.get("download_authorized", True)
    return request


def make_candidate_request(**updates):
    request = make_request()
    request.pop("schema_version")
    request["schema_version"] = "earnings-transcript-candidate-fetch-request/1"
    request["candidate"] = {
        "provider_document_id": Q2_URL.split("www.fool.com", 1)[1].rstrip("/"),
        "source_url": Q2_URL,
        "published_date": "2026-09-01",
    }
    request.update(updates)
    return request


def quote_html(*urls):
    links = "".join(f'<a href="{url}">transcript</a>' for url in urls)
    return f"<html><body>{links}</body></html>".encode("utf-8")


def transcript_html(title="ACME Q2 2026 Earnings Call"):
    paragraph = (
        "Management described the commercial rollout, customer qualification, "
        "capacity expansion and overseas launch schedule in detail. "
    ) * 4
    return (
        f"<html><body><h1>{title}</h1><main>"
        f"<p>Operator: Welcome to the call.</p><p>{paragraph}</p>"
        "</main></body></html>"
    ).encode("utf-8")


class FakeResponse:
    def __init__(self, url, payload, status_code=200, final_url=None, content_type="text/html; charset=utf-8"):
        self.url = final_url or url
        self.status_code = status_code
        self._payload = payload
        self.closed = False
        self.headers = {"Content-Type": content_type}

    def iter_content(self, chunk_size):
        for i in range(0, len(self._payload), chunk_size):
            yield self._payload[i:i + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        pass


def test_fetch_returns_exact_period_body_and_both_hashes():
    quote = quote_html(Q1_URL, Q2_URL)
    page = transcript_html()
    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote),
        Q2_URL: FakeResponse(Q2_URL, page),
    })

    result = fetch_transcript(make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))

    assert result["status"] == "fetched"
    assert result["source_url"] == Q2_URL
    assert result["fiscal_period"] == "2026-Q2"
    assert result["content_utf8"].startswith("Operator: Welcome to the call.")
    assert "Management described the commercial rollout" in result["content_utf8"]
    assert result["canonical_content_sha256"] == hashlib.sha256(
        result["content_utf8"].encode("utf-8")
    ).hexdigest()
    assert result["provider_payload_sha256"] == hashlib.sha256(page).hexdigest()
    assert len(session.calls) == 2
    assert all(call[1]["allow_redirects"] is False for call in session.calls)


def test_as_of_date_excludes_later_publication_without_fetching_body():
    session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))})
    result = fetch_transcript(
        make_request(as_of_date="2026-08-31"), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True)
    )
    assert result["status"] == "not_found"
    assert result["error_code"] == "publication_after_as_of"
    assert len(session.calls) == 1


def test_discovery_returns_exact_candidate_metadata_without_fetching_transcript_body():
    session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))})
    result = discover_transcripts(make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))
    assert result["schema_version"] == "earnings-transcript-discovery-result/1"
    assert result["status"] == "discovered"
    assert result["candidate_count"] == 1
    assert result["candidates"] == [{
        "provider": "motley_fool",
        "ticker": "ACME",
        "exchange": "nyse",
        "fiscal_period": "2026-Q2",
        "provider_document_id": "/earnings/call-transcripts/2026/09/01/acme-q2-2026-earnings-transcript",
        "source_url": Q2_URL,
        "published_date": "2026-09-01",
    }]
    assert [call[0] for call in session.calls] == [QUOTE_URL]


def test_discovery_ambiguous_candidates_are_listed_without_body_fetch():
    second = "https://www.fool.com/earnings/call-transcripts/2026/09/02/acme-q2-2026-special-transcript/"
    session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL, second))})
    result = discover_transcripts(make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))
    assert result["status"] == "ambiguous"
    assert result["candidate_count"] == 2
    assert len(result["candidates"]) == 2
    assert [call[0] for call in session.calls] == [QUOTE_URL]


def test_candidate_fetch_requests_only_the_bound_candidate_and_returns_raw_bytes():
    page = transcript_html()
    session = FakeSession({Q2_URL: FakeResponse(Q2_URL, page)})
    result = fetch_transcript_candidate(
        make_candidate_request(),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        include_source_payload=True,
    )
    assert result["status"] == "fetched"
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert base64.b64decode(result["provider_payload_base64"]) == page
    assert result["source_url"] == Q2_URL
    assert result["effective_url"] == Q2_URL
    assert "content_utf8" not in result
    assert [call[0] for call in session.calls] == [Q2_URL]


def test_candidate_fetch_rejects_wrong_period_or_cross_host_before_network():
    session = FakeSession({})
    wrong_period = make_candidate_request(
        fiscal_quarter=1,
        candidate={
            "provider_document_id": "/earnings/call-transcripts/2026/09/01/acme-q2-2026-earnings-transcript",
            "source_url": Q2_URL,
            "published_date": "2026-09-01",
        },
    )
    result = fetch_transcript_candidate(wrong_period, session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))
    assert result["status"] == "invalid_request"
    evil_host = make_candidate_request(candidate={
        "provider_document_id": "evil",
        "source_url": "https://example.com/acme-q2-2026.html",
        "published_date": "2026-09-01",
    })
    result = fetch_transcript_candidate(evil_host, session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))
    assert result["status"] == "invalid_request"
    assert session.calls == []


def test_legacy_false_download_field_is_ignored_and_the_candidate_is_fetched():
    """ET-G01: the removed field is legacy input, never a gate."""
    session = FakeSession({Q2_URL: FakeResponse(Q2_URL, transcript_html())})
    request = make_candidate_request()
    request["download_authorized"] = False
    result = fetch_transcript_candidate(
        request,
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        include_source_payload=True,
    )
    assert result["status"] == "fetched"
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert len(session.calls) == 1


def test_two_exact_period_candidates_are_ambiguous_and_neither_is_fetched():
    second = "https://www.fool.com/earnings/call-transcripts/2026/09/02/acme-q2-2026-earnings-transcript/"
    session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL, second))})
    result = fetch_transcript(make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))
    assert result["status"] == "ambiguous"
    assert result["candidate_count"] == 2
    assert len(session.calls) == 1


def test_unknown_provider_fails_closed_without_network():
    session = FakeSession({})
    result = fetch_transcript(
        make_request(provider="unknown"), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True)
    )
    assert result["status"] == "unsupported"
    assert session.calls == []


def test_legacy_false_download_field_does_not_refuse_the_fetch():
    """ET-G01: an old caller that still sends the field keeps working."""
    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
        Q2_URL: FakeResponse(Q2_URL, transcript_html()),
    })
    result = fetch_transcript(
        make_legacy_request(download_authorized=False),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True)
    )
    assert result["status"] == "fetched"
    assert len(session.calls) == 2


def test_request_without_the_removed_field_passes_the_preflight_gate():
    """ET-G01: the gate is the provider, not a per-request boolean."""
    from src.earnings_transcripts.contracts.transcript_preflight import (
        preflight_transcript_fetch,
    )
    from src.earnings_transcripts.contracts.transcript_contracts import RESULT_SCHEMA

    assert preflight_transcript_fetch(
        make_request(), result_schema=RESULT_SCHEMA, settings=ProviderSettings()
    ) is None


def test_legacy_true_download_field_is_also_ignored():
    """ET-G01: both historical values are accepted and mean nothing."""
    from src.earnings_transcripts.contracts.transcript_preflight import (
        preflight_transcript_fetch,
    )
    from src.earnings_transcripts.contracts.transcript_contracts import RESULT_SCHEMA

    for legacy_value in (True, False):
        assert preflight_transcript_fetch(
            make_legacy_request(download_authorized=legacy_value),
            result_schema=RESULT_SCHEMA,
            settings=ProviderSettings(),
        ) is None


def test_non_fool_redirect_is_rejected_before_follow_up_request():
    redirected = FakeResponse(QUOTE_URL, b"", status_code=302)
    redirected.headers["Location"] = "https://example.com/steal"
    session = FakeSession({QUOTE_URL: redirected})
    result = fetch_transcript(make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True))
    assert result["status"] == "provenance_rejected"
    assert len(session.calls) == 1


def test_body_size_limit_is_enforced():
    quote = quote_html(Q2_URL)
    page = transcript_html()
    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote),
        Q2_URL: FakeResponse(Q2_URL, page),
    })
    result = fetch_transcript(
        make_request(max_body_bytes=128), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True)
    )
    assert result["status"] == "content_too_large"


def test_request_extension_fields_are_tolerated():
    """ET-G03: a caller may add extension keys; the required subset still decides."""
    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
        Q2_URL: FakeResponse(Q2_URL, transcript_html()),
    })
    result = fetch_transcript(
        make_request(unreviewed_option=True, caller_trace={"step": 1}),
        session_factory=lambda: session,
        provider_settings=ProviderSettings(motley_fool_enabled=True),
    )
    assert result["status"] == "fetched"
    assert len(session.calls) == 2


def test_cli_legacy_download_field_is_not_a_gate_and_the_command_decides():
    """ET-G01: the command's own switch decides; the legacy field means nothing."""
    tool = Path(__file__).parent.parent / "transcript_tool.py"
    payload = make_legacy_request(download_authorized=False)
    completed = subprocess.run(
        [sys.executable, str(tool), "--request-stdin", "--no-motley-fool"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert completed.returncode == 0
    assert completed.stderr == ""
    result = json.loads(completed.stdout)
    assert result["status"] == "unavailable"
    assert result["error_code"] == "provider_disabled"


def test_cli_legacy_flag_cannot_override_the_command_switch():
    tool = Path(__file__).parent.parent / "transcript_tool.py"
    completed = subprocess.run(
        [sys.executable, str(tool), "--request-stdin", "--allow-download", "--no-motley-fool", "--include-source-payload"],
        input=json.dumps(make_legacy_request(download_authorized=False)),
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert completed.returncode == 0
    result = json.loads(completed.stdout)
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert result["status"] == "unavailable"
    assert result["error_code"] == "provider_disabled"
    assert completed.stderr == ""


def test_cli_candidate_fetch_legacy_field_is_not_a_gate():
    tool = Path(__file__).parent.parent / "transcript_tool.py"
    request = make_candidate_request()
    request["download_authorized"] = False
    completed = subprocess.run(
        [sys.executable, str(tool), "--request-stdin", "--operation", "fetch-candidate", "--allow-download", "--no-motley-fool", "--include-source-payload"],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert completed.returncode == 0
    result = json.loads(completed.stdout)
    assert result["status"] == "unavailable"
    assert result["error_code"] == "provider_disabled"
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert completed.stderr == ""

def test_auto_exchange_checks_both_pages_before_declaring_unique():
    second = "https://www.fool.com/earnings/call-transcripts/2026/09/02/acme-q2-2026-special-transcript/"
    nasdaq_url = "https://www.fool.com/quote/nasdaq/acme/"
    session = FakeSession({
        nasdaq_url: FakeResponse(nasdaq_url, quote_html(Q2_URL)),
        QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(second)),
    })
    result = fetch_transcript(
        make_request(exchange="auto"), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True)
    )
    assert result["status"] == "ambiguous"
    assert result["candidate_count"] == 2
    assert [call[0] for call in session.calls] == [nasdaq_url, QUOTE_URL]

FMP_URL = "https://financialmodelingprep.com/stable/earning-call-transcript"


def fmp_payload(*, symbol="MSFT", period="Q3", year=2026, date="2026-07-22"):
    content = (
        "Management discussed customer demand, product launches, commercial execution, "
        "international expansion, data-center capacity, margins, and operating risks. "
    ) * 5
    return json.dumps([{
        "symbol": symbol,
        "period": period,
        "year": year,
        "date": date,
        "content": content,
    }]).encode("utf-8")


def test_fmp_fetches_exact_period_and_keeps_credentials_out_of_provenance():
    page = fmp_payload()
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, page)})
    result = fetch_transcript(
        make_request(ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp"),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        fmp_api_key=FAKE_FMP_SECRET_VALUE,
    )
    assert result["status"] == "fetched"
    assert result["provider"] == "fmp"
    assert result["fiscal_period"] == "2026-Q3"
    assert result["call_date"] == "2026-07-22"
    assert result["publication_date"] is None
    assert result["as_of_cutoff_verified"] is False
    assert result["provider_document_id"] == "fmp:MSFT:2026:Q3:2026-07-22"
    assert "apikey" not in result["source_url"].lower()
    assert "fake-secret-for-test" not in json.dumps(result)
    assert result["provider_payload_sha256"] == hashlib.sha256(page).hexdigest()
    assert result["canonical_content_sha256"] == hashlib.sha256(
        result["content_utf8"].encode("utf-8")
    ).hexdigest()
    assert session.calls[0][1]["params"] == {
        "symbol": "MSFT", "year": 2026, "quarter": 3, "apikey": "fake-secret-for-test"
    }


def test_motley_fool_opt_in_returns_exact_bounded_original_bytes_and_effective_url():
    redirected_url = Q2_URL + "?session-secret=must-not-leak#fragment"
    redirect = FakeResponse(Q2_URL, b"", status_code=302)
    redirect.headers["Location"] = "?session-secret=must-not-leak#fragment"
    page = transcript_html()
    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
        Q2_URL: redirect,
        redirected_url: FakeResponse(redirected_url, page),
    })

    result = fetch_transcript(
        make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True), include_source_payload=True
    )

    assert result["status"] == "fetched"
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert result["provider_payload_encoding"] == "base64"
    assert base64.b64decode(result["provider_payload_base64"]) == page
    assert result["provider_payload_mime_type"] == "text/html"
    assert result["effective_url"] == Q2_URL
    assert result["http_status"] == 200
    assert result["adapter_name"] == "earnings-transcripts-transcript-tool"
    assert result["adapter_version"] == "1.0.0"
    assert result["retrieved_at"].endswith("Z")
    assert result["provider_payload_sha256"] == hashlib.sha256(page).hexdigest()
    assert "content_utf8" not in result
    assert "session-secret" not in json.dumps(result)


def test_motley_fool_opt_in_rejects_non_html_payload_mime():
    page = transcript_html()
    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
        Q2_URL: FakeResponse(Q2_URL, page, content_type="application/octet-stream"),
    })
    result = fetch_transcript(
        make_request(), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True), include_source_payload=True
    )
    assert result["status"] == "provenance_rejected"
    assert result["schema_version"] == "earnings-transcript-result/2"


def test_fmp_opt_in_returns_exact_json_bytes_without_credentials_or_duplicate_text():
    page = fmp_payload()
    session = FakeSession({
        FMP_URL: FakeResponse(
            FMP_URL, page, content_type="application/json; charset=utf-8"
        )
    })
    result = fetch_transcript(
        make_request(ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp"),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        fmp_api_key=FAKE_FMP_SECRET_VALUE,
        include_source_payload=True,
    )
    assert result["status"] == "fetched"
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert base64.b64decode(result["provider_payload_base64"]) == page
    assert result["provider_payload_mime_type"] == "application/json"
    assert result["effective_url"] == (
        f"{FMP_URL}?symbol=MSFT&year=2026&quarter=3"
    )
    assert "content_utf8" not in result
    assert "fake-secret-for-test" not in json.dumps(result)
    assert "apikey" not in result["effective_url"].lower()
    assert result["http_status"] == 200
    assert result["adapter_version"] == "1.0.0"
    assert result["retrieved_at"].endswith("Z")


def test_fmp_opt_in_rejects_non_json_payload_mime():
    session = FakeSession({
        FMP_URL: FakeResponse(FMP_URL, fmp_payload(), content_type="text/plain")
    })
    result = fetch_transcript(
        make_request(ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp"),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        fmp_api_key=FAKE_FMP_KEY_VALUE,
        include_source_payload=True,
    )
    assert result["status"] == "provenance_rejected"


def test_fmp_without_key_is_unavailable_and_makes_no_request():
    session = FakeSession({})
    result = fetch_transcript(
        make_request(provider="fmp"), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True), fmp_api_key=None
    )
    assert result["status"] == "unavailable"
    assert result["error_code"] == "provider_credentials_missing"
    assert session.calls == []


def test_fmp_rejects_response_for_wrong_quarter():
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, fmp_payload(period="Q2"))})
    result = fetch_transcript(
        make_request(ticker="MSFT", exchange="nasdaq", provider="fmp", fiscal_quarter=3),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        fmp_api_key=FAKE_FMP_KEY_VALUE,
    )
    assert result["status"] == "provenance_rejected"


def test_fmp_excludes_call_after_requested_as_of_date():
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, fmp_payload())})
    result = fetch_transcript(
        make_request(
            ticker="MSFT", exchange="nasdaq", fiscal_quarter=3,
            provider="fmp", as_of_date="2026-07-21",
        ),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        fmp_api_key=FAKE_FMP_KEY_VALUE,
    )
    assert result["status"] == "not_found"
    assert result["error_code"] == "call_after_as_of"


def test_fmp_rejects_redirects():
    redirected = FakeResponse(FMP_URL, b"", status_code=302)
    redirected.headers["Location"] = "https://example.com/leak"
    session = FakeSession({FMP_URL: redirected})
    result = fetch_transcript(
        make_request(provider="fmp"), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True), fmp_api_key="fake-key"
    )
    assert result["status"] == "provenance_rejected"
    assert len(session.calls) == 1


def test_fmp_http_error_exposes_only_status_code_not_response_body():
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, b"sensitive provider error", status_code=403)})
    result = fetch_transcript(
        make_request(provider="fmp"), session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True), fmp_api_key="fake-secret"
    )
    assert result["status"] == "unavailable"
    assert result["error_code"] == "provider_entitlement_denied"
    assert "sensitive provider error" not in json.dumps(result)
    assert "fake-secret" not in json.dumps(result)


def test_fmp_enforces_canonical_content_byte_limit():
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, fmp_payload())})
    result = fetch_transcript(
        make_request(provider="fmp", ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, max_body_bytes=128),
        session_factory=lambda: session, provider_settings=ProviderSettings(motley_fool_enabled=True),
        fmp_api_key=FAKE_FMP_KEY_VALUE,
    )
    assert result["status"] == "content_too_large"


def test_cli_single_request_intent_runs_real_fmp_chain(monkeypatch, tmp_path):
    """One explicit request is enough; the CLI must use the real API and fake HTTP."""
    import io
    from src.earnings_transcripts.providers import translator

    def no_translation(*args, **kwargs):
        raise AssertionError("transcript tool must not initialize translation")

    monkeypatch.setattr(translator.TranslatorFactory, "create", no_translation)
    monkeypatch.chdir(tmp_path)

    page = fmp_payload()
    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, page, content_type="application/json")})
    request = make_request(
        ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp"
    )
    output = io.StringIO()
    monkeypatch.setenv("FMP_API_KEY", "fake-key-for-test")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    monkeypatch.setattr(sys, "stdout", output)

    exit_code = run_tool_with_fixtures(
        ["--request-stdin", "--include-source-payload"],
        _session_factory=lambda: session,
    )

    result = json.loads(output.getvalue())
    assert exit_code == 0
    assert result["status"] == "fetched"
    assert result["schema_version"] == "earnings-transcript-result/2"
    assert base64.b64decode(result["provider_payload_base64"]) == page
    assert result["provider_payload_sha256"] == hashlib.sha256(page).hexdigest()
    assert len(session.calls) == 1
    assert "content_utf8" not in result
    assert "fake-key-for-test" not in output.getvalue()
    assert list(tmp_path.iterdir()) == []


def test_explicitly_disabled_motley_fool_is_refused_at_all_three_api_entries():
    """ET-G02: turning the free source off is explicit and stays zero-HTTP."""
    from src.earnings_transcripts.providers import transcript_api

    disabled = ProviderSettings(motley_fool_enabled=False)
    cases = (
        (transcript_api.fetch_transcript, make_request()),
        (transcript_api.discover_transcripts, make_request()),
        (transcript_api.fetch_transcript_candidate, make_candidate_request()),
    )
    for function, request in cases:
        session = FakeSession({})
        result = function(
            request, session_factory=lambda: session, provider_settings=disabled
        )
        assert result["status"] == "unavailable"
        assert result["error_code"] == "provider_disabled"
        assert session.calls == []


def test_motley_fool_is_available_in_the_default_settings_at_all_three_entries():
    """ET-G02: the free public source needs no switch to be reachable."""
    from src.earnings_transcripts.providers import transcript_api
    from src.earnings_transcripts.contracts.transcript_provider_settings import (
        DEFAULT_PROVIDER_SETTINGS,
    )

    assert DEFAULT_PROVIDER_SETTINGS.motley_fool_enabled is True
    page = transcript_html()
    cases = (
        (
            transcript_api.fetch_transcript,
            make_request(),
            {QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
             Q2_URL: FakeResponse(Q2_URL, page)},
            "fetched",
        ),
        (
            transcript_api.discover_transcripts,
            make_request(),
            {QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))},
            "discovered",
        ),
        (
            transcript_api.fetch_transcript_candidate,
            make_candidate_request(),
            {Q2_URL: FakeResponse(Q2_URL, page)},
            "fetched",
        ),
    )
    for function, request, responses, expected in cases:
        session = FakeSession(responses)
        result = function(request, session_factory=lambda: session)
        assert result["status"] == expected
        assert session.calls


def test_fmp_missing_credentials_and_402_have_named_unavailable_results():
    from src.earnings_transcripts.providers import transcript_api

    request = make_request(provider="fmp")
    session = FakeSession({})
    missing = transcript_api.fetch_transcript(
        request, session_factory=lambda: session, fmp_api_key=None
    )
    assert missing["status"] == "unavailable"
    assert missing["error_code"] == "provider_credentials_missing"
    assert session.calls == []

    no_intent_session = FakeSession({FMP_URL: FakeResponse(FMP_URL, b"", status_code=402)})
    no_intent = transcript_api.fetch_transcript(
        make_legacy_request(provider="fmp", download_authorized=False),
        session_factory=lambda: no_intent_session,
        fmp_api_key=FAKE_FMP_KEY_VALUE,
    )
    # ET-G01: the legacy field is ignored; the paid source is reached and its
    # own refusal is reported.
    assert no_intent["status"] == "unavailable"
    assert no_intent["error_code"] == "provider_entitlement_required"
    assert no_intent["provider"] == "fmp"
    assert len(no_intent_session.calls) == 1

    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, b"", status_code=402)})
    denied = transcript_api.fetch_transcript(
        request, session_factory=lambda: session, fmp_api_key=FAKE_FMP_KEY_VALUE
    )
    assert denied["status"] == "unavailable"
    assert denied["error_code"] == "provider_entitlement_required"
    assert len(session.calls) == 1


def test_fmp_rate_limit_is_distinct_from_bad_provider_response():
    from src.earnings_transcripts.providers import transcript_api

    session = FakeSession({FMP_URL: FakeResponse(FMP_URL, b"", status_code=429)})
    result = transcript_api.fetch_transcript(
        make_request(provider="fmp"),
        session_factory=lambda: session,
        fmp_api_key=FAKE_FMP_KEY_VALUE,
    )
    assert result["status"] == "rate_limited"
    assert result["error_code"] == "provider_http_429"
    assert len(session.calls) == 1


def test_fy_only_request_makes_zero_http_calls():
    from src.earnings_transcripts.providers import transcript_api

    request = make_request(provider="fmp")
    request.pop("fiscal_quarter")
    session = FakeSession({})
    result = transcript_api.fetch_transcript(
        request, session_factory=lambda: session, fmp_api_key=FAKE_FMP_KEY_VALUE
    )
    assert result["status"] == "invalid_request"
    assert result["error_code"] == "request_schema"
    assert session.calls == []


def test_fmp_rejects_bad_effective_host_before_parsing_payload():
    from src.earnings_transcripts.providers import transcript_api

    session = FakeSession({
        FMP_URL: FakeResponse(
            FMP_URL, fmp_payload(), final_url="https://other.example/transcript",
            content_type="application/json",
        )
    })
    result = transcript_api.fetch_transcript(
        make_request(ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp"),
        session_factory=lambda: session,
        fmp_api_key=FAKE_FMP_KEY_VALUE,
        include_source_payload=True,
    )
    assert result["status"] == "provenance_rejected"
    assert len(session.calls) == 1


def test_fmp_timeout_and_raw_response_limit_are_named_failures():
    import requests
    from src.earnings_transcripts.providers import transcript_api

    request = make_request(provider="fmp", ticker="MSFT", exchange="nasdaq", fiscal_quarter=3)
    timed_out = FakeSession({FMP_URL: requests.Timeout()})
    timeout_result = transcript_api.fetch_transcript(
        request, session_factory=lambda: timed_out, fmp_api_key=FAKE_FMP_KEY_VALUE
    )
    assert timeout_result["status"] == "deadline_exceeded"
    assert timeout_result["error_code"] == "provider_deadline"
    assert len(timed_out.calls) == 1

    oversized = FakeSession({
        FMP_URL: FakeResponse(
            FMP_URL, b"x" * (transcript_api.MAX_FMP_RESPONSE_BYTES + 1),
            content_type="application/json",
        )
    })
    size_result = transcript_api.fetch_transcript(
        request, session_factory=lambda: oversized, fmp_api_key=FAKE_FMP_KEY_VALUE,
        include_source_payload=True,
    )
    assert size_result["status"] == "content_too_large"
    assert size_result["error_code"] == "byte_limit"
    assert len(oversized.calls) == 1


def test_same_exact_fmp_request_has_stable_content_identity():
    from src.earnings_transcripts.providers import transcript_api

    request = make_request(provider="fmp", ticker="MSFT", exchange="nasdaq", fiscal_quarter=3)
    payload = fmp_payload()
    results = []
    for _ in range(2):
        session = FakeSession({
            FMP_URL: FakeResponse(FMP_URL, payload, content_type="application/json")
        })
        result = transcript_api.fetch_transcript(
            request, session_factory=lambda: session, fmp_api_key=FAKE_FMP_KEY_VALUE,
            include_source_payload=True,
        )
        assert result["status"] == "fetched"
        assert len(session.calls) == 1
        results.append({k: v for k, v in result.items() if k != "retrieved_at"})
    assert results[0] == results[1]


def test_real_cli_v2_golden_files_match_current_serializer():
    from tests.generate_transcript_goldens import GOLDEN_DIR, build_goldens

    generated = build_goldens()
    assert generated
    for name, content in generated.items():
        assert (GOLDEN_DIR / name).read_bytes() == content


def test_cli_invalid_json_and_usage_have_stable_exit_codes_without_network():
    tool = Path(__file__).parent.parent / "transcript_tool.py"
    malformed = subprocess.run(
        [sys.executable, str(tool), "--request-stdin", "--include-source-payload"],
        input="{bad",
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert malformed.returncode == 0
    assert malformed.stderr == ""
    assert json.loads(malformed.stdout) == {
        "schema_version": "earnings-transcript-result/2",
        "request_id": None,
        "status": "invalid_request",
        "error_code": "invalid_json",
        "provider": "motley_fool",
    }

    misuse = subprocess.run(
        [sys.executable, str(tool), "--request-stdin", "--operation", "wrong"],
        input="",
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert misuse.returncode == 2
    assert misuse.stdout == ""


# W06: exclusion is an observed acquisition outcome, not provider unavailability.
def _fmp_cutoff_result(payload, *, as_of="2026-07-21", include_payload=False):
    session = FakeSession({
        FMP_URL: FakeResponse(FMP_URL, payload, content_type="application/json")
    })
    result = fetch_transcript(
        make_request(
            ticker="MSFT", exchange="nasdaq", fiscal_quarter=3,
            provider="fmp", as_of_date=as_of,
        ),
        session_factory=lambda: session, fmp_api_key=FAKE_FMP_CUTOFF_KEY_VALUE,
        include_source_payload=include_payload,
    )
    assert len(session.calls) == 1
    return result


def test_w06_fmp_cutoff_cause_survives_both_result_versions():
    for include_payload in (False, True):
        result = _fmp_cutoff_result(fmp_payload(), include_payload=include_payload)
        assert result["schema_version"] == (
            "earnings-transcript-result/2" if include_payload
            else "earnings-transcript-result/1"
        )
        assert result["status"] == "not_found"
        assert result["fiscal_period"] == "2026-Q3"
        assert result["candidate_count"] == 0
        assert result["error_code"] == "call_after_as_of"
        assert not set(result) & {
            "reason", "content_utf8", "provider_payload_base64",
            "as_of_cutoff_verified", "publication_date",
        }


def test_w06_fmp_empty_response_is_missing_without_cutoff_inference():
    for include_payload in (False, True):
        result = _fmp_cutoff_result(b"[]", include_payload=include_payload)
        assert result["status"] == "not_found"
        assert result["candidate_count"] == 0
        assert "error_code" not in result


def test_w06_fmp_cutoff_day_is_allowed_but_publication_stays_unknown():
    result = _fmp_cutoff_result(fmp_payload(), as_of="2026-07-22")
    assert result["status"] == "fetched"
    assert "error_code" not in result
    assert result["call_date"] == "2026-07-22"
    assert result["publication_date"] is None
    assert result["as_of_cutoff_verified"] is False


def test_w06_fmp_wrong_scope_cannot_be_reclassified_as_cutoff():
    for payload in (
        fmp_payload(symbol="OTHER"), fmp_payload(period="Q2"),
        fmp_payload(year=2025), fmp_payload(date="2026-7-22"),
    ):
        result = _fmp_cutoff_result(payload)
        assert result["status"] == "provenance_rejected"
        assert result.get("error_code") != "call_after_as_of"


def test_w06_fmp_multiple_candidates_pick_the_newest_eligible_edition():
    """ET-G04: same-subject versions are ordered, the as-of cutoff still decides."""
    current = json.loads(fmp_payload(date="2026-07-20"))[0]
    future = json.loads(fmp_payload(date="2026-07-22"))[0]
    result = _fmp_cutoff_result(json.dumps([current, future]).encode("utf-8"))
    assert result["status"] == "fetched"
    assert result["call_date"] == "2026-07-20"
    assert "version_selection" not in result  # one eligible edition, nothing to choose
    missing = _fmp_cutoff_result(json.dumps([future, dict(future)]).encode("utf-8"))
    assert missing["status"] == "not_found"
    assert missing["error_code"] == "call_after_as_of"
    assert missing["candidate_count"] == 0


def test_w06_motley_fetch_and_discover_preserve_target_publication_cutoff():
    for operation in (fetch_transcript, discover_transcripts):
        session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))})
        result = operation(
            make_request(as_of_date="2026-08-31"),
            session_factory=lambda: session,
            provider_settings=ProviderSettings(motley_fool_enabled=True),
        )
        assert result["status"] == "not_found"
        assert result["candidate_count"] == 0
        assert result["error_code"] == "publication_after_as_of"
        assert len(session.calls) == 1
        assert "content_utf8" not in result


def test_w06_motley_other_period_future_record_is_plain_missing():
    for operation in (fetch_transcript, discover_transcripts):
        session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q1_URL))})
        result = operation(
            make_request(as_of_date="2026-04-30"),
            session_factory=lambda: session,
            provider_settings=ProviderSettings(motley_fool_enabled=True),
        )
        assert result["status"] == "not_found"
        assert result["candidate_count"] == 0
        assert "error_code" not in result
        assert len(session.calls) == 1


def test_w06_motley_cutoff_day_and_mixed_dates_select_eligible_candidate():
    future = Q2_URL.replace("/09/01/", "/09/02/")
    for operation in (fetch_transcript, discover_transcripts):
        session = FakeSession({
            QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL, future)),
            Q2_URL: FakeResponse(Q2_URL, transcript_html()),
        })
        result = operation(
            make_request(as_of_date="2026-09-01"),
            session_factory=lambda: session,
            provider_settings=ProviderSettings(motley_fool_enabled=True),
        )
        assert result["status"] == (
            "fetched" if operation is fetch_transcript else "discovered"
        )
        assert "error_code" not in result
        assert len(session.calls) == (2 if operation is fetch_transcript else 1)
        if operation is discover_transcripts:
            assert result["candidate_count"] == 1
            assert result["candidates"][0]["source_url"] == Q2_URL
