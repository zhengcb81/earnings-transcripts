"""Wave D3 tests: valid result.json acceptance, in-process execution, opt-in feedback."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.cli import audit_cli, scraper_cli, tool_cli  # noqa: E402
from src.earnings_transcripts.contracts import retrieval_protocol, transcript_preflight  # noqa: E402
from src.earnings_transcripts.contracts.transcript_provider_settings import ProviderSettings  # noqa: E402
from src.earnings_transcripts.observability import (  # noqa: E402
    transcript_feedback,
    transcript_feedback_delivery,
)
from src.earnings_transcripts.runtime import retrieval_runtime  # noqa: E402
from src.earnings_transcripts.storage import transcript_artifact  # noqa: E402
from tests.test_transcript_api import (  # noqa: E402
    FMP_URL,
    Q2_URL,
    FakeResponse,
    FakeSession,
    fmp_payload,
    make_candidate_request,
    make_request,
    transcript_html,
)


def _clear_feedback_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "RESEARCH_FEEDBACK_OUT",
        "RESEARCH_FEEDBACK_DIR",
        "RESEARCH_FEEDBACK_STATE_ROOT",
        "RESEARCH_FEEDBACK_RUN_ID",
        "RESEARCH_FEEDBACK_ATTEMPT_ID",
        "RESEARCH_FEEDBACK_DISABLED",
        "ET_ENABLE_FEEDBACK",
    ):
        monkeypatch.delenv(name, raising=False)


def test_load_result_file_accepts_already_written_valid_result_past_deadline(tmp_path: Path) -> None:
    path = tmp_path / "result.json"
    usage = {"requests_used": 1, "response_bytes_used": 128, "exhausted": None}
    expected_result = {
        "schema_version": "earnings-transcript-result/1",
        "request_id": "d3-late-valid-001",
        "status": "not_found",
    }
    path.write_bytes(
        retrieval_protocol.encode_result_envelope(usage=usage, result=expected_result)
    )
    loaded, seen_usage, reason = retrieval_runtime._load_result_file(
        path,
        expected_request_id="d3-late-valid-001",
        expected_schemas={"earnings-transcript-result/1"},
        deadline=time.monotonic() - 5.0,
        max_bytes=retrieval_protocol.result_transfer_limit({}, None),
    )
    assert reason is None
    assert loaded == expected_result
    assert seen_usage == usage


def test_inprocess_retrieval_spawns_no_worker_and_preserves_usage_and_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_feedback_env(monkeypatch)
    monkeypatch.setenv("RESEARCH_FEEDBACK_STATE_ROOT", str(tmp_path / "state"))

    def forbid_popen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("inprocess retrieval must not spawn a worker subprocess")

    monkeypatch.setattr(subprocess, "Popen", forbid_popen)
    secret_key = "d3-inprocess-secret-key-never-leak"
    page = fmp_payload()
    request = make_request(
        ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp",
        request_id="d3-inproc-001",
    )
    outcome = retrieval_runtime.run_retrieval(
        "fetch",
        request,
        remaining_seconds=10.0,
        requests_left=4,
        response_bytes_left=2 * 1024 * 1024,
        include_source_payload=True,
        provider_settings=ProviderSettings(),
        fmp_api_key=secret_key,
        inprocess=True,
        session_factory=lambda: FakeSession(
            {FMP_URL: FakeResponse(FMP_URL, page, content_type="application/json")}
        ),
    )
    assert outcome.reason is None
    assert outcome.exit_code == 0
    assert outcome.result is not None
    assert outcome.result["status"] == "fetched"
    assert outcome.usage is not None
    assert outcome.usage["requests_used"] == 1
    assert outcome.usage["response_bytes_used"] == len(page)
    assert secret_key not in json.dumps(outcome.result)
    assert secret_key not in json.dumps(outcome.diagnostics or {})


def test_inprocess_env_and_cli_flag_route_through_inprocess_without_popen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_feedback_env(monkeypatch)
    monkeypatch.setenv("RESEARCH_FEEDBACK_DISABLED", "1")
    monkeypatch.setenv("FMP_API_KEY", "d3-cli-secret-key")
    monkeypatch.delenv("FMP_API_KEY_FILE", raising=False)

    def forbid_popen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("caller-supervised --inprocess / ET_INPROCESS=1 must not spawn worker")

    monkeypatch.setattr(subprocess, "Popen", forbid_popen)
    page = fmp_payload()

    class _PatchedSession(FakeSession):
        def __init__(self) -> None:
            super().__init__(
                {FMP_URL: FakeResponse(FMP_URL, page, content_type="application/json")}
            )

    import requests

    monkeypatch.setattr(requests, "Session", _PatchedSession)

    for mode, argv in (
        ("flag", ["--request-stdin", "--include-source-payload", "--report-usage", "--inprocess"]),
        ("env", ["--request-stdin", "--include-source-payload", "--report-usage"]),
    ):
        if mode == "env":
            monkeypatch.setenv("ET_INPROCESS", "1")
        else:
            monkeypatch.delenv("ET_INPROCESS", raising=False)

        req = make_request(
            ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp",
            request_id=f"d3-cli-{mode}",
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
        out, err = io.StringIO(), io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)

        rc = tool_cli.run_tool(argv, tool_cli.TranscriptTool())
        assert rc == 0
        payload = json.loads(out.getvalue())
        receipt = json.loads(err.getvalue())
        assert payload["status"] == "fetched"
        assert receipt["usage_complete"] is True
        assert receipt["usage"]["requests_used"] == 1
        assert "d3-cli-secret-key" not in out.getvalue() + err.getvalue()


def test_feedback_inbox_bundle_is_opt_in_on_healthy_runs_and_writes_on_error_or_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_feedback_env(monkeypatch)
    fake_state = tmp_path / "default-state"
    monkeypatch.setattr(
        transcript_feedback_delivery, "state_root", lambda _env=None: fake_state
    )
    monkeypatch.setattr(
        transcript_feedback_delivery,
        "inbox_path",
        lambda _env=None: fake_state / "observations",
    )

    # 1. Clean env -> opt-in off for healthy runs (zero files created).
    assert transcript_feedback.recorder_from_env({}) is None
    assert not fake_state.exists()

    # 2. Healthy tool run without RESEARCH_FEEDBACK_* or ET_ENABLE_FEEDBACK writes zero inbox files.
    monkeypatch.setenv("FMP_API_KEY", "d3-fb-secret")
    monkeypatch.delenv("FMP_API_KEY_FILE", raising=False)
    monkeypatch.setenv("ET_INPROCESS", "1")
    page = fmp_payload()

    import requests

    class _HealthySession(FakeSession):
        def __init__(self) -> None:
            super().__init__(
                {FMP_URL: FakeResponse(FMP_URL, page, content_type="application/json")}
            )

    monkeypatch.setattr(requests, "Session", _HealthySession)
    req = make_request(
        ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp",
        request_id="d3-healthy-no-bundle",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    rc = tool_cli.run_tool(["--request-stdin", "--include-source-payload"], tool_cli.TranscriptTool())
    assert rc == 0
    assert json.loads(out.getvalue())["status"] == "fetched"
    assert not (fake_state / "observations").exists()
    assert not (fake_state / "pending").exists()

    # 3. ET_ENABLE_FEEDBACK=1 explicitly opts in and publishes inbox bundle.
    opt_in_rec = transcript_feedback.recorder_from_env({"ET_ENABLE_FEEDBACK": "1"})
    assert isinstance(opt_in_rec, transcript_feedback.DeliveryRecorder)

    # 4. Real error (on_error=True) still creates DeliveryRecorder even without env opt-in,
    #    while RESEARCH_FEEDBACK_DISABLED=1 still disables it cleanly.
    err_rec = transcript_feedback.recorder_from_env({}, on_error=True)
    assert isinstance(err_rec, transcript_feedback.DeliveryRecorder)
    assert (
        transcript_feedback.recorder_from_env({"RESEARCH_FEEDBACK_DISABLED": "1"}, on_error=True)
        is None
    )
    assert (
        transcript_feedback.recorder_from_env({"RESEARCH_FEEDBACK_OUT": ""}, on_error=True)
        is None
    )

    # 5. A real provider_error in tool_cli with clean env DOES deliver an inbox bundle.
    class _FailingSession(FakeSession):
        def __init__(self) -> None:
            super().__init__({FMP_URL: RuntimeError("boom")})

    monkeypatch.setattr(requests, "Session", _FailingSession)
    err_req = make_request(
        ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp",
        request_id="d3-error-writes-bundle",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(err_req)))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    rc = tool_cli.run_tool(["--request-stdin", "--inprocess"], tool_cli.TranscriptTool())
    assert rc == 0
    assert json.loads(out.getvalue())["status"] == "provider_error"
    ready_files = list((fake_state / "observations").glob("feedback-*.ready"))
    assert len(ready_files) == 1

    # 6. DeliveryRecorder.publish(only_on_deviation=True) skips healthy-only bundles.
    dev_inbox = tmp_path / "dev-only-inbox"
    dev_rec = transcript_feedback.DeliveryRecorder(
        tmp_path / "dev-pending" / "obs.jsonl",
        run_id="d3-dev-run",
        attempt_id="attempt-1",
        inbox_dir=dev_inbox,
    )
    dev_rec.record(
        step_id="step-1",
        check_id="outcome-naming",
        expected="fetched",
        actual="fetched",
        disposition="expected",
    )
    assert dev_rec.publish(only_on_deviation=True) is True
    assert not list(dev_inbox.glob("feedback-*.ready"))
    dev_rec.record(
        step_id="step-1",
        check_id="usage-accounting",
        expected="complete",
        actual="missing",
        disposition="deviation",
        issue_key="usage-receipt-missing",
    )
    assert dev_rec.publish(only_on_deviation=True) is True
    assert len(list(dev_inbox.glob("feedback-*.ready"))) == 1


def test_preflight_spend_cap_rail_remains_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        transcript_preflight,
        "provider_operation_capability",
        lambda *_args, **_kwargs: {
            "enabled": True,
            "supported": True,
            "incremental_cost_usd": "0.05",
        },
    )
    req = make_request(
        ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp",
        request_id="d3-spend-cap-001",
    )
    req["max_cost_usd"] = "0.01"
    blocked = transcript_preflight.preflight_transcript_fetch(
        req,
        result_schema="earnings-transcript-result/1",
        settings=ProviderSettings(),
    )
    assert blocked is not None
    assert blocked["status"] == "unavailable"
    assert blocked["error_code"] == "provider_cost_budget_exceeded"

    req["max_cost_usd"] = "0.05"
    allowed = transcript_preflight.preflight_transcript_fetch(
        req,
        result_schema="earnings-transcript-result/1",
        settings=ProviderSettings(),
    )
    assert allowed is None
    assert Decimal("0.05") > Decimal("0.01")


def test_inprocess_enforces_deadline_and_clamps_timeout_without_batch_quotas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_feedback_env(monkeypatch)
    monkeypatch.setenv("RESEARCH_FEEDBACK_DISABLED", "1")
    seen_timeouts: list[Any] = []
    seen_urls: list[str] = []
    redirect_target = (
        "https://www.fool.com/earnings/call-transcripts/2026/09/01/acme-q2-2026-redirected/"
    )

    class _RedirectingSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            seen_urls.append(url)
            seen_timeouts.append(kwargs.get("timeout"))
            if url == Q2_URL:
                # Consume the 0.05s budget before the redirect hop fires.
                time.sleep(0.08)
                resp = FakeResponse(url, b"", status_code=302)
                resp.headers["Location"] = redirect_target
                return resp
            return FakeResponse(url, transcript_html())

        def close(self) -> None:
            pass

    req = make_candidate_request(timeout_seconds=30, request_id="d3-redirect-deadline")
    outcome = retrieval_runtime.run_retrieval(
        "fetch-candidate",
        req,
        remaining_seconds=0.05,
        requests_left=None,
        response_bytes_left=None,
        provider_settings=ProviderSettings(motley_fool_enabled=True),
        inprocess=True,
        session_factory=_RedirectingSession,
    )
    assert outcome.reason is None
    assert outcome.result is not None
    assert outcome.result["status"] == "deadline_exceeded"
    assert outcome.result["error_code"] == "provider_deadline"
    assert outcome.usage is not None
    assert outcome.usage["requests_used"] == 1
    assert outcome.usage["exhausted"] == "batch_deadline"
    assert seen_urls == [Q2_URL]
    assert len(seen_timeouts) == 1
    first_timeout = seen_timeouts[0]
    if isinstance(first_timeout, tuple):
        assert all(isinstance(v, float) and 0 < v <= 0.05 for v in first_timeout)
    else:
        assert isinstance(first_timeout, float) and 0 < first_timeout <= 0.05
    # Original caller payload must not have been mutated.
    assert req["timeout_seconds"] == 30


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"remaining_seconds": float("nan")}, "invalid_budget_seconds"),
        ({"remaining_seconds": float("inf")}, "invalid_budget_seconds"),
        ({"remaining_seconds": float("-inf")}, "invalid_budget_seconds"),
        ({"remaining_seconds": True}, "invalid_budget_seconds"),
        ({"requests_left": True}, "invalid_budget_quota"),
        ({"requests_left": -1}, "invalid_budget_quota"),
        ({"requests_left": 1.5}, "invalid_budget_quota"),
        ({"response_bytes_left": True}, "invalid_budget_quota"),
        ({"response_bytes_left": -10}, "invalid_budget_quota"),
    ],
)
def test_inprocess_rejects_nonfinite_or_invalid_budget_quotas(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    expected_code: str,
) -> None:
    _clear_feedback_env(monkeypatch)
    monkeypatch.setenv("RESEARCH_FEEDBACK_DISABLED", "1")
    called = False

    def forbidden_session() -> Any:
        nonlocal called
        called = True
        raise AssertionError("provider session must not start on invalid budget")

    params: dict[str, Any] = {
        "remaining_seconds": 5.0,
        "requests_left": None,
        "response_bytes_left": None,
        **kwargs,
    }
    outcome = retrieval_runtime.run_retrieval(
        "fetch",
        make_request(ticker="MSFT", exchange="nasdaq", fiscal_quarter=3, provider="fmp"),
        inprocess=True,
        session_factory=forbidden_session,
        **params,
    )
    assert called is False
    assert outcome.result is None
    assert outcome.reason == "worker_failure"
    assert outcome.diagnostics is not None
    assert outcome.diagnostics["worker_failure_code"] == expected_code


@pytest.mark.parametrize(
    "case",
    ["unknown_disposition", "provider_error_worker_diag", "deadline_exceeded_worker_diag", "phase_failed"],
)
def test_delivery_publish_only_on_deviation_catches_unknown_worker_and_failure_statuses(
    tmp_path: Path, case: str
) -> None:
    inbox = tmp_path / f"inbox-{case}"
    rec = transcript_feedback.DeliveryRecorder(
        tmp_path / f"pending-{case}" / "obs.jsonl",
        run_id=f"d3-pub-{case}",
        attempt_id="attempt-1",
        inbox_dir=inbox,
    )
    if case == "unknown_disposition":
        rec.record(
            step_id="step-1",
            check_id="usage-accounting",
            expected="complete",
            actual="unknown",
            disposition="unknown",
        )
    elif case == "provider_error_worker_diag":
        details = transcript_feedback.build_details(
            request={"request_id": "req-1"},
            result={"status": "provider_error", "error_code": "retrieval_worker_failure"},
            operation="fetch",
            native_receipt=None,
            published_receipt=None,
            phase="finished",
            worker={"supervisor_stage": "worker_exit", "worker_exit_code": 1},
        )
        rec.record(
            step_id="step-1",
            check_id="outcome-naming",
            expected="provider_error",
            actual="provider_error",
            disposition="expected",
            details=details,
        )
    elif case == "deadline_exceeded_worker_diag":
        details = transcript_feedback.build_details(
            request={"request_id": "req-2"},
            result={"status": "deadline_exceeded", "error_code": "provider_deadline"},
            operation="fetch",
            native_receipt=None,
            published_receipt=None,
            phase="finished",
            worker={"supervisor_stage": "deadline", "worker_exit_code": None},
        )
        rec.record(
            step_id="step-1",
            check_id="outcome-naming",
            expected="deadline_exceeded",
            actual="deadline_exceeded",
            disposition="expected",
            details=details,
        )
    else:  # phase_failed
        details = transcript_feedback.build_details(
            request={},
            result={},
            operation="cli",
            native_receipt=None,
            published_receipt=None,
            phase="failed",
        )
        rec.record(
            step_id="step-1",
            check_id="invocation-refusal",
            expected="completed",
            actual="refused",
            disposition="expected",
            details=details,
        )
    assert rec.publish(only_on_deviation=True) is True
    assert len(list(inbox.glob("feedback-*.ready"))) == 1


@pytest.mark.parametrize("outcome", sorted(transcript_artifact.FAILURE_OUTCOMES))
def test_delivery_publish_only_on_deviation_publishes_all_canonical_audit_failure_outcomes(
    tmp_path: Path, outcome: str
) -> None:
    assert transcript_feedback.AUDIT_FAILURE_OUTCOMES == transcript_artifact.FAILURE_OUTCOMES
    inbox = tmp_path / f"inbox-audit-{outcome}"
    rec = transcript_feedback.DeliveryRecorder(
        tmp_path / f"pending-audit-{outcome}" / "obs.jsonl",
        run_id=f"d3-audit-fail-{outcome}",
        attempt_id="attempt-1",
        inbox_dir=inbox,
    )
    transcript_feedback.emit_stored_original_audit(
        rec,
        [{"file": "ACME/ACME_Q1_2026_earnings_call.txt", "outcome": outcome}],
    )
    assert rec.publish(only_on_deviation=True) is True
    assert len(list(inbox.glob("feedback-*.ready"))) == 1


def test_delivery_publish_only_on_deviation_healthy_fetched_quiet_but_unknown_usage_publishes(
    tmp_path: Path,
) -> None:
    # 1. Healthy fetched without --include-source-payload has exact-period-ownership
    # disposition="unknown" and usage-accounting disposition="expected" -> stays quiet.
    req = make_request(request_id="d3-healthy-no-payload-1")
    healthy_result = {
        "schema_version": "earnings-transcript-result/1",
        "request_id": "d3-healthy-no-payload-1",
        "status": "fetched",
        "fiscal_period": "2026-Q2",
    }
    known_receipt = {
        "usage_complete": True,
        "usage": {"requests_used": 1, "response_bytes_used": 128, "exhausted": None},
    }
    inbox_ok = tmp_path / "inbox-healthy"
    rec_ok = transcript_feedback.DeliveryRecorder(
        tmp_path / "pending-healthy" / "obs.jsonl",
        run_id="d3-healthy-no-payload",
        attempt_id="attempt-1",
        inbox_dir=inbox_ok,
    )
    transcript_feedback.emit_observations(
        rec_ok,
        request=req,
        result=healthy_result,
        operation="fetch",
        native_receipt=known_receipt,
        published_receipt=None,
        receipt_required=False,
    )
    assert rec_ok.publish(only_on_deviation=True) is True
    assert not inbox_ok.exists()

    # 2. Healthy stored-original audit ("verified") also stays quiet.
    inbox_audit_ok = tmp_path / "inbox-audit-ok"
    rec_audit_ok = transcript_feedback.DeliveryRecorder(
        tmp_path / "pending-audit-ok" / "obs.jsonl",
        run_id="d3-audit-verified",
        attempt_id="attempt-1",
        inbox_dir=inbox_audit_ok,
    )
    transcript_feedback.emit_stored_original_audit(
        rec_audit_ok,
        [{"file": "ACME/ACME_Q1_2026_earnings_call.txt", "outcome": "verified"}],
    )
    assert rec_audit_ok.publish(only_on_deviation=True) is True
    assert not inbox_audit_ok.exists()

    # 3. Unknown usage-accounting disposition MUST still publish.
    inbox_unknown_usage = tmp_path / "inbox-unknown-usage"
    rec_unknown_usage = transcript_feedback.DeliveryRecorder(
        tmp_path / "pending-unknown-usage" / "obs.jsonl",
        run_id="d3-unknown-usage",
        attempt_id="attempt-1",
        inbox_dir=inbox_unknown_usage,
    )
    transcript_feedback.emit_observations(
        rec_unknown_usage,
        request=req,
        result=healthy_result,
        operation="fetch",
        native_receipt=None,
        published_receipt=None,
        receipt_required=False,
    )
    assert rec_unknown_usage.publish(only_on_deviation=True) is True
    assert len(list(inbox_unknown_usage.glob("feedback-*.ready"))) == 1


def test_audit_cli_opt_in_healthy_writes_zero_inbox_files_and_failure_publishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_feedback_env(monkeypatch)
    fake_state = tmp_path / "audit-state"
    monkeypatch.setattr(
        transcript_feedback_delivery, "state_root", lambda _env=None: fake_state
    )
    monkeypatch.setattr(
        transcript_feedback_delivery,
        "inbox_path",
        lambda _env=None: fake_state / "observations",
    )

    valid_root = tmp_path / "valid_corpus" / "ACME"
    valid_root.mkdir(parents=True)
    (valid_root / "ACME_Q1_2026_earnings_call.txt").write_text(
        "=" * 70 + "\nEarnings Call Transcript\nTicker: ACME\nQuarter: Q1 2026\n"
        "Source: motley_fool\nURL: https://www.fool.com/earnings/call-transcripts/2026/04/01/acme/\n"
        + "=" * 70 + "\n\nPrepared remarks.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(audit_cli, "load_config", lambda: {"naming": {}})
    rc_ok = audit_cli.main(["--root", str(valid_root.parent)])
    assert rc_ok == 0
    assert not (fake_state / "observations").exists()
    assert not (fake_state / "pending").exists()

    corrupt_root = tmp_path / "corrupt_corpus" / "ACME"
    corrupt_root.mkdir(parents=True)
    (corrupt_root / "ACME_Q1_2026_earnings_call.txt").write_bytes(b"\xff\xfe corrupt")
    rc_fail = audit_cli.main(["--root", str(corrupt_root.parent)])
    assert rc_fail == 1
    assert len(list((fake_state / "observations").glob("feedback-*.ready"))) == 1


def test_scraper_cli_and_batch_journal_opt_in_healthy_vs_failure_under_clean_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_feedback_env(monkeypatch)
    fake_state = tmp_path / "scraper-state"
    monkeypatch.setattr(
        transcript_feedback_delivery, "state_root", lambda _env=None: fake_state
    )
    monkeypatch.setattr(
        transcript_feedback_delivery,
        "inbox_path",
        lambda _env=None: fake_state / "observations",
    )

    # 1. Healthy dry-run writes 0 inbox/pending files.
    app = scraper_cli.BatchApplication(
        read_config=lambda: {
            "paths": {
                "base_dir": str(tmp_path),
                "transcripts_dir": "out",
            }
        },
        select_companies=lambda _cfg, filter_ticker=None: [
            {"ticker": "ACME", "name_en": "Acme", "name_cn": "亚克力", "exchange": "nyse"}
        ],
    )
    rc_dry = scraper_cli.run_scraper(["--dry-run", "--periods", "2026Q1"], app)
    assert rc_dry == 0
    assert not (fake_state / "observations").exists()
    assert not (fake_state / "pending").exists()

    # 2. Healthy BatchJournal with on_error_recorder writes 0 files on exit 0.
    activated: list[str] = []
    journal_ok = transcript_feedback.BatchJournal(
        None,
        on_error_recorder=lambda: (
            activated.append("called")
            or transcript_feedback.recorder_from_env({}, on_error=True)
        ),
    )
    req = make_request(request_id="d3-batch-ok-1")
    journal_ok.begin(operation="fetch", request=req)
    journal_ok.complete(
        operation="fetch",
        request=req,
        result={"status": "fetched", "fiscal_period": "2026-Q2"},
        usage={"requests_used": 1, "response_bytes_used": 64, "exhausted": None},
        worker=None,
        item={"ticker": "ACME", "fiscal_period": "2026-Q2", "status": "fetched", "dispatched": True},
    )
    journal_ok.note_run(mode="batch", source="fmp", periods=["2026-Q2"], companies=1)
    journal_ok.summary(0)
    assert activated == []
    assert journal_ok.recorder is None
    assert not (fake_state / "observations").exists()

    # 3. Failing BatchJournal item activates on_error recorder and flushes buffered events.
    journal_err = transcript_feedback.BatchJournal(
        None,
        on_error_recorder=lambda: transcript_feedback.recorder_from_env({}, on_error=True),
    )
    err_req = make_request(request_id="d3-batch-err-1")
    journal_err.begin(operation="fetch", request=err_req)
    journal_err.complete(
        operation="fetch",
        request=err_req,
        result={"status": "provider_error", "error_code": "retrieval_worker_failure"},
        usage=None,
        worker={"supervisor_stage": "worker_exit", "worker_exit_code": 1},
        item={"ticker": "ACME", "fiscal_period": "2026-Q2", "status": "failed", "dispatched": True},
    )
    journal_err.note_run(mode="batch", source="fmp", periods=["2026-Q2"], companies=1)
    journal_err.summary(1)
    transcript_feedback.finalize_delivery(journal_err.recorder)
    assert journal_err.recorder is not None
    assert len(list((fake_state / "observations").glob("feedback-*.ready"))) == 1

    # 4. Failing scraper CLI invocation (invalid --periods) under clean env publishes refusal.
    fake_state_2 = tmp_path / "scraper-state-2"
    monkeypatch.setattr(
        transcript_feedback_delivery, "state_root", lambda _env=None: fake_state_2
    )
    monkeypatch.setattr(
        transcript_feedback_delivery,
        "inbox_path",
        lambda _env=None: fake_state_2 / "observations",
    )
    rc_bad = scraper_cli.run_scraper(["--periods", "NOT_A_PERIOD"], app)
    assert rc_bad == 2
    assert len(list((fake_state_2 / "observations").glob("feedback-*.ready"))) == 1
