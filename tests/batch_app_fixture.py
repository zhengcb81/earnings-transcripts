"""Compose only the batch application for offline batch tests."""
from __future__ import annotations

from pathlib import Path

from src.earnings_transcripts.cli import scraper_cli as scraper
from src.earnings_transcripts.contracts.transcript_provider_settings import DEFAULT_PROVIDER_SETTINGS
from src.earnings_transcripts.runtime import retrieval_runtime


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
