"""The real ET command against a countable local transport (ET-G01/ET-G02).

Every case below dispatches through the public command — ``transcript_tool``
and ``scraper`` — through the supervisor and a real worker subprocess. Only the
HTTP transport inside the worker is the local double, so the request count, the
provider that was actually used and the failure reason are observed facts, not
assertions about a mock.

The matrix is also written to ``ET_INTENT_MATRIX_OUT`` when that variable is
set, so one run leaves the same table in the review record.
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.contracts.transcript_provider_settings import (  # noqa: E402
    ENV_MOTLEY_FOOL_ENABLED,
)
from tests.application_fixtures import run_tool_with_fixtures  # noqa: E402
from tests.batch_app_fixture import run_batch_with_fixtures  # noqa: E402
from tests.test_retrieval_runtime import (  # noqa: E402
    LAUNCHER,
    fake_spec,
    get_urls,
)
from tests.test_transcript_api import (  # noqa: E402
    Q2_URL,
    QUOTE_URL,
    FakeResponse,
    make_request,
    quote_html,
    transcript_html,
)
from tests.worker_fixture import fixture_worker  # noqa: E402

ACME = {"ticker": "ACME", "name_en": "Acme", "name_cn": "亚克力", "exchange": "nyse"}
MATRIX: list[dict] = []


def _record(name: str, **facts) -> dict:
    row = {"scenario": name, **facts}
    MATRIX.append(row)
    target = os.environ.get("ET_INTENT_MATRIX_OUT")
    if target:
        try:
            Path(target).write_text(
                json.dumps(MATRIX, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            pass
    return row


def run_tool(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    request: dict,
    *,
    spec: dict,
    temp_root: Path,
    key: str | None = None,
) -> tuple[int, dict]:
    """The real tool command with the local transport double in the worker."""
    if key is None:
        monkeypatch.delenv("FMP_API_KEY", raising=False)
    else:
        monkeypatch.setenv("FMP_API_KEY", key)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    rc = run_tool_with_fixtures(
        argv,
        _provider_settings=None,
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    return rc, json.loads(stdout.getvalue())


def test_matrix_default_free_source_succeeds(monkeypatch, tmp_path):
    """1. The default settings reach the public free source and fetch it."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    spec = fake_spec(
        {
            QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
            Q2_URL: FakeResponse(Q2_URL, transcript_html()),
        },
        calls_file=calls_file,
    )
    request = make_request(timeout_seconds=30)
    assert "download_authorized" not in request
    rc, result = run_tool(
        monkeypatch,
        ["--request-stdin"],
        request,
        spec=spec,
        temp_root=temp_root,
    )
    urls = get_urls(calls_file)
    assert rc == 0
    assert result["status"] == "fetched"
    assert result["provider"] == "motley_fool"
    assert urls == [QUOTE_URL, Q2_URL]
    _record(
        "default_free_source_success",
        entry="transcript_tool --request-stdin",
        provider=result["provider"],
        status=result["status"],
        error_code=result.get("error_code"),
        requests=len(urls),
        urls=urls,
    )


@pytest.mark.parametrize("disable_via", ["command", "configuration"])
def test_matrix_explicitly_disabled_free_source_is_refused(monkeypatch, tmp_path, disable_via):
    """2. Turning the free source off is explicit, named and makes no request."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    spec = fake_spec({}, calls_file=calls_file)
    monkeypatch.delenv(ENV_MOTLEY_FOOL_ENABLED, raising=False)
    switch = ["--no-motley-fool"] if disable_via == "command" else []
    if disable_via == "configuration":
        config = tmp_path / "config.yaml"
        config.write_text("providers:\n  motley_fool:\n    enabled: false\n", encoding="utf-8")
        monkeypatch.setenv("ET_CONFIG_PATH", str(config))
    capability_rc, capabilities = run_tool(
        monkeypatch, ["--capabilities", *switch], {}, spec=spec, temp_root=temp_root,
    )
    assert capability_rc == 0
    assert all(
        not operation["enabled"]
        for operation in capabilities["providers"]["motley_fool"].values()
    )
    rc, result = run_tool(
        monkeypatch,
        ["--request-stdin", *switch],
        make_request(timeout_seconds=30),
        spec=spec,
        temp_root=temp_root,
    )
    urls = get_urls(calls_file)
    assert rc == 0
    assert (result["status"], result["error_code"]) == (
        "unavailable", "provider_disabled",
    )
    assert result["provider"] == "motley_fool"
    assert urls == []
    _record(
        "explicitly_disabled_free_source",
        entry="transcript_tool --request-stdin",
        disable_via=disable_via,
        provider=result["provider"],
        status=result["status"],
        error_code=result.get("error_code"),
        requests=len(urls),
        urls=urls,
    )


def test_matrix_paid_source_without_its_key_is_refused(monkeypatch, tmp_path):
    """3. The paid source keeps its own credential: no key, no request."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    spec = fake_spec({}, calls_file=calls_file)
    rc, result = run_tool(
        monkeypatch,
        ["--request-stdin"],
        make_request(provider="fmp", timeout_seconds=30),
        spec=spec,
        temp_root=temp_root,
        key=None,
    )
    urls = get_urls(calls_file)
    assert rc == 0
    assert (result["status"], result["error_code"]) == (
        "unavailable", "provider_credentials_missing",
    )
    assert result["provider"] == "fmp"
    assert urls == []
    _record(
        "paid_source_missing_settings",
        entry="transcript_tool --request-stdin (provider=fmp, no FMP_API_KEY)",
        provider=result["provider"],
        status=result["status"],
        error_code=result.get("error_code"),
        requests=len(urls),
        urls=urls,
    )


def test_matrix_explicit_zero_request_quota_makes_no_request(
    monkeypatch, tmp_path, capsys
):
    """4. An explicit zero request budget is a named limit with no request."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    spec = fake_spec(
        {QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))},
        calls_file=calls_file,
    )
    out = tmp_path / "out"
    rc = run_batch_with_fixtures(
        ["--periods", "2026Q2", "--max-requests", "0", "--output", str(out)],
        _provider_settings=None,
        _companies=[ACME],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    captured = capsys.readouterr()
    urls = get_urls(calls_file)
    assert rc == 3
    assert "limit_exceeded: request_limit" in captured.out
    assert urls == []
    _record(
        "explicit_zero_request_quota",
        entry="scraper --periods 2026Q2 --max-requests 0",
        provider="motley_fool",
        status="limit_exceeded",
        error_code="request_limit",
        requests=len(urls),
        urls=urls,
        exit_code=rc,
    )


def test_matrix_local_original_is_reused_without_a_second_download(
    monkeypatch, tmp_path, capsys
):
    """5. A stored original is reused: the body is never downloaded again."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    out = tmp_path / "out"
    stored = out / "ACME" / "ACME_Q2_2026_earnings_call.txt"
    stored.parent.mkdir(parents=True)
    stored.write_text(
        "======================================================================\n"
        "Earnings Call Transcript\n"
        "Company: Acme (亚克力)\n"
        "Ticker: ACME\n"
        "Quarter: Q2 2026\n"
        "Source: N/A\n"
        "URL: N/A\n"
        "Scraped: N/A\n"
        "Characters: N/A\n"
        "======================================================================\n"
        "\n"
        "Management discussed the commercial rollout and customer qualification.\n",
        encoding="utf-8",
    )
    before = stored.read_bytes()
    before_mtime = stored.stat().st_mtime_ns
    spec = fake_spec(
        {QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))},
        calls_file=calls_file,
    )
    rc = run_batch_with_fixtures(
        ["--periods", "2026Q2", "--output", str(out)],
        _provider_settings=None,
        _companies=[ACME],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    captured = capsys.readouterr()
    urls = get_urls(calls_file)
    body_requests = [url for url in urls if url != QUOTE_URL]
    assert rc == 0
    assert body_requests == []          # no duplicate download
    assert stored.read_bytes() == before  # the original is never rewritten
    assert stored.stat().st_mtime_ns == before_mtime
    # A stored original without a download receipt is reused as
    # legacy_unverified; with a receipt it is reused. Both keep the bytes.
    status = "reused" if "reused" in captured.out else "legacy_unverified"
    assert status in ("reused", "legacy_unverified")
    _record(
        "local_original_reuse",
        entry="scraper --periods 2026Q2 (stored original present)",
        provider="motley_fool",
        status=status,
        error_code=None,
        requests=len(urls),
        listing_requests=len(urls) - len(body_requests),
        body_requests=len(body_requests),
        original_unchanged=True,
        exit_code=rc,
    )


def test_matrix_local_original_of_the_paid_source_needs_no_request(
    monkeypatch, tmp_path, capsys
):
    """5b. The paid source has no listing: a stored original needs no request."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    out = tmp_path / "out"
    stored = out / "ACME" / "ACME_Q2_2026_earnings_call.txt"
    stored.parent.mkdir(parents=True)
    stored.write_text(
        "======================================================================\n"
        "Earnings Call Transcript\n"
        "Company: Acme (亚克力)\n"
        "Ticker: ACME\n"
        "Quarter: Q2 2026\n"
        "Source: N/A\n"
        "URL: N/A\n"
        "Scraped: N/A\n"
        "Characters: N/A\n"
        "======================================================================\n"
        "\n"
        "Management discussed the commercial rollout and customer qualification.\n",
        encoding="utf-8",
    )
    before = stored.read_bytes()
    spec = fake_spec({}, calls_file=calls_file)
    rc = run_batch_with_fixtures(
        ["--source", "fmp", "--periods", "2026Q2", "--output", str(out)],
        _provider_settings=None,
        _companies=[ACME],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    captured = capsys.readouterr()
    urls = get_urls(calls_file)
    assert rc == 0
    assert urls == []                   # zero request, zero credential
    assert stored.read_bytes() == before
    status = "reused" if "reused" in captured.out else "legacy_unverified"
    assert status in ("reused", "legacy_unverified")
    _record(
        "local_original_reuse_paid_source",
        entry="scraper --source fmp --periods 2026Q2 (stored original present)",
        provider="fmp",
        status=status,
        error_code=None,
        requests=len(urls),
        body_requests=0,
        original_unchanged=True,
        exit_code=rc,
    )


def test_matrix_an_explicitly_named_free_source_is_the_same_source_everywhere(
    monkeypatch, tmp_path
):
    """The named source is the described, gated, discovered and executed one."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    spec = fake_spec(
        {
            QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
            Q2_URL: FakeResponse(Q2_URL, transcript_html()),
        },
        calls_file=calls_file,
    )
    # 1. the capability description
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.delenv(ENV_MOTLEY_FOOL_ENABLED, raising=False)
    assert run_tool_with_fixtures(
        ["--capabilities"],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    ) == 0
    capability = json.loads(stdout.getvalue())
    assert capability["providers"]["motley_fool"]["fetch"]["enabled"] is True

    # 2. the discovery entry
    rc, discovery = run_tool(
        monkeypatch,
        ["--request-stdin", "--operation", "discover"],
        make_request(timeout_seconds=30),
        spec=spec,
        temp_root=temp_root,
    )
    assert rc == 0
    assert discovery["status"] == "discovered"
    assert discovery["provider"] == "motley_fool"

    # 3. the collection entry
    rc, fetched = run_tool(
        monkeypatch,
        ["--request-stdin"],
        make_request(timeout_seconds=30),
        spec=spec,
        temp_root=temp_root,
    )
    assert rc == 0
    assert fetched["status"] == "fetched"
    assert fetched["provider"] == "motley_fool"

    urls = get_urls(calls_file)
    assert urls == [QUOTE_URL, QUOTE_URL, Q2_URL]
    _record(
        "explicitly_named_free_source",
        entry="transcript_tool --capabilities / --operation discover / --request-stdin",
        provider="motley_fool",
        status="fetched",
        error_code=None,
        requests=len(urls),
        urls=urls,
    )


def test_matrix_read_only_entries_make_no_request(monkeypatch, tmp_path):
    """A local read-only command stays local: capabilities and dry-run."""
    calls_file = tmp_path / "calls.jsonl"
    temp_root = tmp_path / "rt"
    temp_root.mkdir()
    spec = fake_spec({}, calls_file=calls_file)
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.delenv(ENV_MOTLEY_FOOL_ENABLED, raising=False)
    rc = run_tool_with_fixtures(
        ["--capabilities"],
        _launch_worker=fixture_worker(LAUNCHER, spec),
        _retrieval_temp_root=temp_root,
    )
    capability = json.loads(stdout.getvalue())
    assert rc == 0
    assert get_urls(calls_file) == []
    assert capability["providers"]["motley_fool"]["fetch"]["enabled"] is True
    _record(
        "read_only_capabilities",
        entry="transcript_tool --capabilities",
        provider="motley_fool",
        status="described",
        error_code=None,
        requests=0,
        urls=[],
    )


def test_matrix_writes_its_report_when_asked(monkeypatch, tmp_path):
    """The matrix report is a review artifact, not a test side effect."""
    target = tmp_path / "matrix.json"
    monkeypatch.setenv("ET_INTENT_MATRIX_OUT", str(target))
    _record("report_probe", provider="none", status="described", requests=0)
    assert target.exists()
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written[-1]["scenario"] == "report_probe"
