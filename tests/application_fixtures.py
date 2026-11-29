"""Compose ET application boundaries with fixtures, leaving CLI signatures public."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path

from src.earnings_transcripts.runtime import retrieval_runtime
from src.earnings_transcripts.cli import scraper_cli as scraper
from src.earnings_transcripts.cli import tool_cli as transcript_tool
from src.earnings_transcripts.providers.transcript_api import discover_transcripts, fetch_transcript, fetch_transcript_candidate
from src.earnings_transcripts.contracts.transcript_provider_settings import DEFAULT_PROVIDER_SETTINGS


def run_tool_with_fixtures(
    argv,
    *,
    _provider_settings=DEFAULT_PROVIDER_SETTINGS,
    _session_factory=None,
    _launch_worker=retrieval_runtime.default_worker_launch,
    _retrieval_temp_root=None,
    _feedback_recorder=None,
    _feedback_evidence_ref=None,
    _cooperative_fetch=None,
    _usage_publisher=None,
):
    def retrieve(request):
        if _session_factory is None:
            supervisor = partial(
                retrieval_runtime.run_retrieval, launch_worker=_launch_worker,
                temp_root=_retrieval_temp_root,
            )
            return transcript_tool.supervised_retrieval(request, supervisor)
        options = {
            "provider_settings": request.provider_settings,
            "session_factory": _session_factory,
        }
        if request.operation == "discover":
            result = discover_transcripts(request.payload, **options)
        elif request.operation == "fetch-candidate":
            result = fetch_transcript_candidate(
                request.payload, include_source_payload=request.include_source_payload, **options,
            )
        else:
            fetch = _cooperative_fetch if _cooperative_fetch is not None else fetch_transcript
            result = fetch(
                request.payload,
                fmp_api_key=request.fmp_api_key,
                include_source_payload=request.include_source_payload,
                **options,
            )
        return transcript_tool.RetrievalCompletion(result, None)

    app = transcript_tool.TranscriptTool(
        provider_settings=_provider_settings, retrieve=retrieve, evidence_ref=_feedback_evidence_ref,
    )
    if _feedback_recorder is not None:
        app = replace(app, create_recorder=lambda **_kwargs: _feedback_recorder)
    if _usage_publisher is not None:
        app = replace(app, publish_usage=_usage_publisher)
    return transcript_tool.run_tool(argv, app)


def run_batch_with_fixtures(
    argv,
    *,
    _provider_settings=DEFAULT_PROVIDER_SETTINGS,
    _companies=None,
    _launch_worker=retrieval_runtime.default_worker_launch,
    _retrieval_temp_root=None,
):
    def select_companies(cfg, *, filter_ticker):
        return _companies if _companies is not None else scraper.load_companies(cfg, filter_ticker=filter_ticker)

    app = scraper.BatchApplication(
        scraper.load_config, select_companies, provider_settings=_provider_settings,
        launch_worker=_launch_worker,
        worker_root=Path(_retrieval_temp_root) if _retrieval_temp_root is not None else None,
    )
    return scraper.run_scraper(argv, app)
