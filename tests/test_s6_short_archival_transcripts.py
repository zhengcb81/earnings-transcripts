"""S6-ET-G05 short transcripts and archival quarters (1999Q4).

Freezes the three reproducible old-behavior rejections separately (never
chained into one failure), then pins the relaxed public contract:

1. a short but non-empty original (< ``MIN_CONTENT_CHARS``) extracts and
   returns with a named ``short_transcript_warning`` diagnostic;
2. content wrapped in ``<article>`` — or any readable body region — is
   extracted when ``<main>`` is absent (main → article → largest readable
   block fallback chain), while navigation/login shells, corrupted HTML and
   pages without reliable body text never become transcripts;
3. archival periods accept ``19xx`` years and the compact ``1999Q4`` form
   end to end: ``--periods 1999Q4`` through the batch entry, the stored
   header ``Quarter: Q4 1999``, the sidecar receipt ``1999-Q4``, reuse
   without re-fetching, and period-conflict evidence kept byte-identical.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.providers import transcript_extraction  # noqa: E402
from src.earnings_transcripts.providers.transcript_api import (  # noqa: E402
    _ProviderFailure,
    _extract_body,
)
from src.earnings_transcripts.runtime.transcript_batch_policy import (  # noqa: E402
    parse_periods,
)
from src.earnings_transcripts.storage.transcript_artifact import (  # noqa: E402
    OUTCOME_PERIOD_MISMATCH,
    OUTCOME_VERIFIED,
    parse_quarter_label,
    verify_stored_original,
)

from tests.test_transcript_api import (  # noqa: E402
    QUOTE_URL,
    FakeResponse,
    FakeSession,
    make_candidate_request,
)
from tests.application_fixtures import run_tool_with_fixtures  # noqa: E402
from tests.batch_app_fixture import run_batch_with_fixtures  # noqa: E402
from tests.test_retrieval_runtime import LAUNCHER, fake_spec, get_urls  # noqa: E402
from tests.worker_fixture import fixture_worker  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "du7_extraction"
ACME = {"ticker": "ACME", "name_en": "Acme", "name_cn": "亚克力", "exchange": "nyse"}
Q4_1999_URL = (
    "https://www.fool.com/earnings/call-transcripts/1999/11/15/"
    "acme-q4-1999-earnings-transcript/"
)
SENTINEL = b"sentinel-keep-bytes\x00\xff"

# The card regression input: an exactly 150-char original-language body
# (short but non-empty, < MIN_CONTENT_CHARS) for the archival 1999Q4 period.
SHORT_BODY_TEXT = (
    "Operator: Good afternoon. Acme closed fiscal 1999 with record fourth "
    "quarter revenue, and management previewed the year 2000 rollout plan "
    "to analysts."
)
assert len(SHORT_BODY_TEXT) == 150

SHORT_ARTICLE_PAGE = (
    "<html><head><meta charset='utf-8'></head><body>"
    "<h1>ACME Q4 1999 Earnings Call</h1>"
    f"<article><p>{SHORT_BODY_TEXT}</p></article>"
    "</body></html>"
).encode("utf-8")

SHORT_MAIN_PAGE = (
    "<html><head><meta charset='utf-8'></head><body>"
    "<h1>ACME Q4 1999 Earnings Call</h1>"
    f"<main><p>{SHORT_BODY_TEXT}</p></main>"
    "</body></html>"
).encode("utf-8")

NAV_SHELL_PAGE = (
    "<html><head><meta charset='utf-8'></head><body>"
    "<h1>Sign in to continue</h1>"
    "<nav><ul><li>Markets</li><li>Personal Finance</li><li>Contact</li></ul></nav>"
    "<form><input name='user'><input name='password'><button>Log in</button></form>"
    "<footer>Copyright example</footer>"
    "</body></html>"
).encode("utf-8")

TRUNCATED_PAGE = (
    b"<html><body><h1>ACME Q4 1999 Earnings Call</h1><main>"
    b"<p>Operator: Good afternoon. Acme closed fiscal 1999 with record "
    b"fourth quarter revenue, and management previewed the year 2000 plan.</p>"
    b"<p class='o"
)


def _settings():
    from src.earnings_transcripts.providers.transcript_api import ProviderSettings

    return ProviderSettings(motley_fool_enabled=True)


def _page(name: str) -> bytes:
    return (FIXTURES / f"{name}.html").read_bytes()


def _seal(tree: Path) -> dict[str, str]:
    return {
        str(p.relative_to(tree)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(tree.rglob("*"))
        if p.is_file()
    }


def _assert_sealed(tree: Path, before: dict[str, str]) -> None:
    after = _seal(tree)
    assert after == before


# ── 1. short but non-empty bodies ────────────────────────────────────


def test_short_nonempty_main_body_extracts_with_warning():
    result = transcript_extraction.extract(SHORT_MAIN_PAGE)
    assert 0 < len(result.body) < transcript_extraction.MIN_CONTENT_CHARS
    assert result.body == SHORT_BODY_TEXT
    assert "short_transcript_warning" in result.diagnostics
    # the frozen legacy projection fails below MIN_CONTENT_CHARS, so the
    # honest new version must be reported, never the legacy one
    assert result.extraction_version == transcript_extraction.EXTRACTION_VERSION


def test_article_wrapped_1999q4_page_extracts():
    """The ledger regression: an <article>-wrapped 150-char '1999Q4' page."""
    result = transcript_extraction.extract(SHORT_ARTICLE_PAGE)
    assert result.title == "ACME Q4 1999 Earnings Call"
    assert result.body == SHORT_BODY_TEXT
    assert "short_transcript_warning" in result.diagnostics
    assert "extraction_fallback_article" in result.diagnostics


def test_readable_region_fallback_preserves_sibling_blocks():
    """The DU7 missing_main fixture has two sibling <p> blocks directly in
    body: the largest-readable-region fallback must keep both, not just the
    biggest single block."""
    result = transcript_extraction.extract(_page("missing_main"))
    assert "Operator: Good afternoon" in result.body
    assert "Management described the commercial rollout" in result.body
    assert "extraction_fallback_largest_block" in result.diagnostics


def test_unreliable_pages_never_become_transcripts():
    # empty main: nothing readable
    with pytest.raises(transcript_extraction.ExtractionError) as empty:
        transcript_extraction.extract(_page("empty_body"))
    assert empty.value.reason == "empty_body"
    # navigation/login shell: every text run lives in dropped containers
    with pytest.raises(transcript_extraction.ExtractionError) as shell:
        transcript_extraction.extract(NAV_SHELL_PAGE)
    assert shell.value.reason == "empty_body"
    # corrupted (truncated mid-tag) HTML fails closed
    with pytest.raises(transcript_extraction.ExtractionError) as truncated:
        transcript_extraction.extract(TRUNCATED_PAGE)
    assert truncated.value.reason == "truncated_markup"


# ── 2. archival periods ──────────────────────────────────────────────


def test_parse_periods_accepts_archival_years():
    assert parse_periods("1999Q4") == [(1999, 4)]
    assert parse_periods("1999Q4,2026Q1") == [(1999, 4), (2026, 1)]
    assert parse_periods("2025Q3") == [(2025, 3)]
    for bad in ("199Q4", "19999Q4", "1999-Q4", "Q4 1999", "2026Q5", "1999q0"):
        with pytest.raises(ValueError):
            parse_periods(bad)


def test_parse_quarter_label_accepts_archival_and_compact_forms():
    assert parse_quarter_label("Q4 1999") == (1999, 4)
    assert parse_quarter_label("1999Q4") == (1999, 4)
    assert parse_quarter_label("2026Q3") == (2026, 3)
    assert parse_quarter_label("q2 1905") == (1905, 2)
    # non-period garbage stays unparseable, exactly as before
    for bad in ("2026-Q3", "Q3/2026", "", None, "Q5 2026", "19999Q4", "1999-Q4"):
        assert parse_quarter_label(bad) is None


def _archival_text(header: dict) -> str:
    sep = "=" * 70
    lines = "".join(f"{key}: {value}\n" for key, value in header.items())
    return (
        f"{sep}\nEarnings Call Transcript\n{lines}{sep}\n\n"
        + SHORT_BODY_TEXT
    )


def _receipt_bytes(txt_path: Path, year: int, quarter: int, *, body: str) -> bytes:
    from src.earnings_transcripts.storage.transcript_artifact import (
        build_download_receipt,
        receipt_json_bytes,
    )

    payload = txt_path.read_bytes()
    receipt = build_download_receipt(
        ticker="ACME",
        fiscal_year=year,
        fiscal_quarter=quarter,
        source="motley_fool",
        url=Q4_1999_URL,
        obtained_at="2026-12-02T00:00:00",
        text=body,
        payload=payload,
    )
    return receipt_json_bytes(receipt)


def test_archival_original_with_receipt_verifies_and_stays_readonly(tmp_path):
    from src.earnings_transcripts.storage.transcript_artifact import (
        receipt_path,
        write_atomic,
    )

    text = _archival_text({
        "Company": "Acme (亚克力)",
        "Ticker": "ACME",
        "Quarter": "Q4 1999",
        "Source": "motley_fool",
        "URL": Q4_1999_URL,
        "Characters": str(len(SHORT_BODY_TEXT)),
    })
    txt = tmp_path / "ACME" / "ACME_Q4_1999_earnings_call.txt"
    txt.parent.mkdir(parents=True)
    txt.write_text(text, encoding="utf-8")
    write_atomic(receipt_path(txt), _receipt_bytes(txt, 1999, 4, body=text))

    before = _seal(tmp_path)
    verdict = verify_stored_original(txt, ticker="ACME", quarter="Q4 1999")
    assert verdict.outcome == OUTCOME_VERIFIED
    assert (verdict.fiscal_year, verdict.fiscal_quarter) == (1999, 4)
    _assert_sealed(tmp_path, before)


def test_period_conflict_evidence_is_kept_byte_identical(tmp_path):
    from src.earnings_transcripts.storage.transcript_artifact import (
        receipt_path,
        write_atomic,
    )

    # header claims a different quarter than the requested archival one
    text = _archival_text({
        "Company": "Acme (亚克力)",
        "Ticker": "ACME",
        "Quarter": "Q3 2026",
        "Source": "motley_fool",
        "URL": Q4_1999_URL,
        "Characters": str(len(SHORT_BODY_TEXT)),
    })
    txt = tmp_path / "ACME" / "ACME_Q4_1999_earnings_call.txt"
    txt.parent.mkdir(parents=True)
    txt.write_text(text, encoding="utf-8")
    before = _seal(tmp_path)
    verdict = verify_stored_original(txt, ticker="ACME", quarter="Q4 1999")
    assert verdict.outcome == OUTCOME_PERIOD_MISMATCH
    assert verdict.error_code == "period_mismatch"
    _assert_sealed(tmp_path, before)

    # receipt side: an otherwise consistent receipt bound to another period
    text2 = _archival_text({
        "Company": "Acme (亚克力)",
        "Ticker": "ACME",
        "Quarter": "Q4 1999",
        "Source": "motley_fool",
        "URL": Q4_1999_URL,
        "Characters": str(len(SHORT_BODY_TEXT)),
    })
    txt2 = tmp_path / "ACME" / "ACME_Q4_1999_conflict_earnings_call.txt"
    txt2.write_text(text2, encoding="utf-8")
    write_atomic(receipt_path(txt2), _receipt_bytes(txt2, 2026, 3, body=text2))
    before2 = _seal(tmp_path)
    verdict2 = verify_stored_original(txt2, ticker="ACME", quarter="Q4 1999")
    assert verdict2.outcome == OUTCOME_PERIOD_MISMATCH
    _assert_sealed(tmp_path, before2)


# ── 3. public entries ────────────────────────────────────────────────


def _run_tool(monkeypatch: pytest.MonkeyPatch, session: FakeSession,
              request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    import io

    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.setenv("RESEARCH_FEEDBACK_DISABLED", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    rc = run_tool_with_fixtures(
        ["--request-stdin", "--operation", "fetch-candidate"],
        _provider_settings=_settings(),
        _session_factory=lambda: session,
    )
    line = json.loads(stdout.getvalue().strip().splitlines()[-1])
    return rc, line


def _archival_candidate_request(**updates: Any) -> dict[str, Any]:
    request = make_candidate_request(
        fiscal_year=1999, fiscal_quarter=4, as_of_date="2026-09-30"
    )
    request["candidate"] = {
        "provider_document_id": Q4_1999_URL.split("www.fool.com", 1)[1].rstrip("/"),
        "source_url": Q4_1999_URL,
        "published_date": "1999-11-15",
    }
    request.update(updates)
    return request


def test_tool_entry_reads_back_company_period_body_and_short_diagnostic(
    monkeypatch,
):
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, SHORT_ARTICLE_PAGE)})
    rc, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert rc == 0
    assert result["status"] == "fetched"
    # company, archival period, complete original-language body
    assert result["ticker"] == "ACME"
    assert result["fiscal_period"] == "1999-Q4"
    assert result["content_utf8"] == SHORT_BODY_TEXT
    # the short-body diagnostic rides the same public result
    assert "short_transcript_warning" in result["extraction_diagnostics"]
    assert result["extraction_version"] == transcript_extraction.EXTRACTION_VERSION


def test_tool_entry_unreliable_pages_stay_provider_errors(monkeypatch):
    for bad_page in (NAV_SHELL_PAGE, TRUNCATED_PAGE, _page("empty_body")):
        session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, bad_page)})
        rc, result = _run_tool(monkeypatch, session, _archival_candidate_request())
        # the public entry reports the failure as a structured provider error;
        # no transcript content, no fabricated fiscal-period result
        assert result["status"] == "provider_error"
        assert result["provider"] == "motley_fool"
        assert "content_utf8" not in result


@pytest.mark.parametrize("chrome", [
    "<main><h1>ACME Q4 1999 Earnings Call</h1><nav><a>Login</a></nav></main>",
    "<article><h1>ACME Q4 1999 Earnings Call</h1><form><input type=password></form></article>",
    "<div><p>Sign in to continue reading.</p><form><input type=password></form></div>",
    "<main><div><h1>Sign in</h1><p>Visit your account.</p><form><input type=password></form></div></main>",
    "<article><p id=desc>Private account portal.</p>"
    "<form aria-describedby=desc><input type=password></form></article>",
], ids=["main-title-only", "article-title-only", "credential-panel", "nested-credential-panel", "linked-credential-copy"])
def test_candidate_explicit_chrome_never_becomes_archival_transcript(monkeypatch, chrome):
    page = f"<html><body><h1>ACME Q4 1999 Earnings Call</h1>{chrome}</body></html>".encode()
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, page)})
    _, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert result["status"] == "provider_error"
    assert "content_utf8" not in result


@pytest.mark.parametrize("preceding", [
    "<article hidden><p>Hidden promotion</p></article>",
    "<nav><h1>Promotional heading</h1><article><p>News and markets</p></article></nav>",
    "<article><p>Unrelated visible promotion</p></article>",
    "<h1>Corporate home</h1><main><h1>Corporate home</h1></main>",
], ids=["hidden-article", "navigation-ancestor", "title-associated-article", "empty-prior-main"])
def test_candidate_uses_exposed_article_bound_to_title(monkeypatch, preceding):
    title = "ACME Q4 1999 Earnings Call"
    markup = f"<article><h1>{title}</h1><p>{SHORT_BODY_TEXT}</p></article>"
    page = f"<html><body>{preceding}{markup}</body></html>".encode()
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, page)})
    _, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert result["status"] == "fetched"
    assert result["title"] == title
    assert result["content_utf8"] == SHORT_BODY_TEXT
    assert "short_transcript_warning" in result["extraction_diagnostics"]


@pytest.mark.parametrize("container", ["loose-body", "same-wrapper"])
def test_candidate_keeps_legitimate_short_body_next_to_credential_panel(monkeypatch, container):
    body = "Management: Customers sign in to monitor enterprise subscriptions."
    login = "<p>Sign in to continue reading.</p><form><input type=password></form>"
    if container == "same-wrapper":
        content = f"<main><section><p>{body}</p>{login}</section></main>"
    else:
        content = f"<section><p>{body}</p></section><div>{login}</div>"
    page = f"<html><body><h1>ACME Q4 1999 Earnings Call</h1>{content}</body></html>".encode()
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, page)})
    _, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert result["status"] == "fetched"
    assert result["content_utf8"] == body
    assert "short_transcript_warning" in result["extraction_diagnostics"]


def test_candidate_hidden_login_never_excludes_normal_copy(monkeypatch):
    title = "ACME Q4 1999 Earnings Call"
    body = "Sign-in is now optional and subscriber churn fell."
    page = (
        f"<main><h1>{title}</h1><p>{body}</p>"
        "<form hidden><input type=password></form></main>"
    ).encode()
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, page)})
    _, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert result["status"] == "fetched"
    assert result["content_utf8"] == body


def test_candidate_owned_main_title_precedes_body_and_ignores_page_header(monkeypatch):
    title = "ACME Q4 1999 Earnings Call"
    body = "We opened three stores."
    page = (
        f"<header><h1>Business news</h1></header><main><h1>{title}</h1>"
        f"<p>{body}</p></main>"
    ).encode()
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, page)})
    _, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert result["status"] == "fetched"
    assert result["title"] == title
    assert result["content_utf8"] == body


def test_candidate_external_title_keeps_distinct_speaker_heading(monkeypatch):
    title = "ACME Q4 1999 Earnings Call"
    body = "We opened three stores."
    page = f"<h1>{title}</h1><main><h1>Operator</h1><p>{body}</p></main>".encode()
    session = FakeSession({Q4_1999_URL: FakeResponse(Q4_1999_URL, page)})
    _, result = _run_tool(monkeypatch, session, _archival_candidate_request())
    assert result["status"] == "fetched"
    assert result["title"] == title
    assert result["content_utf8"] == f"Operator\n\n{body}"


def test_batch_entry_downloads_1999q4_and_reruns_without_refetch(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("RESEARCH_FEEDBACK_DISABLED", "1")
    out = tmp_path / "out"
    sentinel = tmp_path / "sentinel.bin"
    sentinel.write_bytes(SENTINEL)

    calls_file = tmp_path / "calls.jsonl"
    spec = fake_spec(
        {
            "https://www.fool.com/quote/nyse/acme/": FakeResponse(
                "https://www.fool.com/quote/nyse/acme/",
                b"<html><body><a href='" + Q4_1999_URL.encode()
                + b"'>transcript</a></body></html>",
            ),
            Q4_1999_URL: FakeResponse(Q4_1999_URL, SHORT_ARTICLE_PAGE),
        },
        calls_file=calls_file,
    )
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    common = dict(
        _provider_settings=_settings(),
        _companies=[ACME],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    rc = run_batch_with_fixtures(
        ["--periods", "1999Q4", "--output", str(out)], **common
    )
    assert rc == 0

    original = out / "ACME" / "ACME_Q4_1999_earnings_call.txt"
    assert original.exists()
    text = original.read_text(encoding="utf-8")
    # company, archival quarter and untouched original-language body
    assert "Company: Acme (亚克力)" in text
    assert "Quarter: Q4 1999" in text
    assert "Ticker: ACME" in text
    assert SHORT_BODY_TEXT in text

    receipt_file = original.parent / "ACME_Q4_1999_earnings_call.receipt.json"
    assert receipt_file.exists()
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["fiscal_year"] == 1999
    assert receipt["fiscal_quarter"] == 4
    assert receipt["fiscal_period"] == "1999-Q4"
    assert receipt["file_sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()

    original_bytes = original.read_bytes()
    receipt_bytes = receipt_file.read_bytes()

    # rerun: the archived original is reused, the body URL is not re-fetched
    rc2 = run_batch_with_fixtures(
        ["--periods", "1999Q4", "--output", str(out)], **common
    )
    assert rc2 == 0
    urls = get_urls(calls_file)
    # run 1: listing + one body fetch; run 2: listing only, body never re-fetched
    assert urls == [QUOTE_URL, Q4_1999_URL, QUOTE_URL]
    assert original.read_bytes() == original_bytes
    assert receipt_file.read_bytes() == receipt_bytes
    assert sentinel.read_bytes() == SENTINEL


def test_batch_entry_preserves_conflicting_archival_original(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("RESEARCH_FEEDBACK_DISABLED", "1")
    out = tmp_path / "out"
    original = out / "ACME" / "ACME_Q4_1999_earnings_call.txt"
    original.parent.mkdir(parents=True)
    original.write_text(
        _archival_text({
            "Company": "Acme (亚克力)",
            "Ticker": "ACME",
            "Quarter": "Q3 2026",
            "Source": "motley_fool",
            "URL": Q4_1999_URL,
            "Characters": str(len(SHORT_BODY_TEXT)),
        }),
        encoding="utf-8",
    )
    original_bytes = original.read_bytes()

    calls_file = tmp_path / "calls.jsonl"
    spec = fake_spec(
        {
            "https://www.fool.com/quote/nyse/acme/": FakeResponse(
                "https://www.fool.com/quote/nyse/acme/",
                b"<html><body><a href='" + Q4_1999_URL.encode()
                + b"'>transcript</a></body></html>",
            ),
            Q4_1999_URL: FakeResponse(Q4_1999_URL, SHORT_ARTICLE_PAGE),
        },
        calls_file=calls_file,
    )
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    rc = run_batch_with_fixtures(
        ["--periods", "1999Q4", "--output", str(out)],
        _provider_settings=_settings(),
        _companies=[ACME],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    assert rc != 0
    # the conflict is a named failure and the original evidence is untouched:
    # the stored bytes are identical and no receipt was ever attached
    assert get_urls(calls_file) == [QUOTE_URL]
    assert original.read_bytes() == original_bytes
    assert not (original.parent / "ACME_Q4_1999_earnings_call.receipt.json").exists()


def test_extraction_failure_maps_to_old_provider_error_contract():
    """The typed error contract of the extraction owner is unchanged."""
    with pytest.raises(_ProviderFailure):
        _extract_body(_page("empty_body"))
    with pytest.raises(_ProviderFailure):
        _extract_body(NAV_SHELL_PAGE)
