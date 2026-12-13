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

from src.earnings_transcripts.cli import tool_cli  # noqa: E402
from src.earnings_transcripts.contracts import retrieval_protocol, transcript_preflight  # noqa: E402
from src.earnings_transcripts.contracts.transcript_provider_settings import ProviderSettings  # noqa: E402
from src.earnings_transcripts.observability import (  # noqa: E402
    transcript_feedback,
    transcript_feedback_delivery,
)
from src.earnings_transcripts.runtime import retrieval_runtime  # noqa: E402
from tests.test_transcript_api import (  # noqa: E402
    FMP_URL,
    FakeResponse,
    FakeSession,
    fmp_payload,
    make_request,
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
