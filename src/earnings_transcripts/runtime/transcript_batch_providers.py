"""The exact-period workflows for collecting one company from either provider."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from datetime import date
from ..storage.naming import FileNaming
from pathlib import Path
from ..contracts.retrieval_budget import BatchBudget
from .transcript_batch_originals import finalize_existing, finalize_fetched, find_english_file
from .transcript_batch_policy import (
    PROVIDER_SCOPE_STATUSES,
    base_request,
    could_have_dispatched,
    expand_recent,
    interrupted_result,
    request_timeout,
    fiscal_label,
    new_request_id,
    quarter_label,
)
from .transcript_batch_records import (
    observe_fetched,
    observe_interrupted,
    observe_item,
    observe_local,
    observe_not_dispatched,
    record_entry,
)
from .transcript_batch_retrieval import RetrievalContext, supervise
from ..contracts.transcript_contracts import CANDIDATE_FETCH_REQUEST_SCHEMA
from ..observability.transcript_feedback_batch import BatchJournal
from ..contracts.transcript_provider_settings import ProviderSettings
from typing import Any


log = logging.getLogger("scraper")


def process_fool_company(
    *,
    cfg: dict,
    fn: FileNaming,
    company: dict,
    args: argparse.Namespace,
    periods: list[tuple[int, int]] | None,
    budget: BatchBudget,
    ctx: RetrievalContext,
    provider_settings: ProviderSettings,
    entries: list[dict[str, Any]],
    transcripts_root: Path,
    translate_enabled: bool,
    journal: BatchJournal | None = None,
) -> str:
    """Metadata listing → explicit periods → candidate fetch. Returns '' | 'budget' | 'stop'."""
    ticker = company["ticker"]
    exchange = company.get("exchange") or "auto"
    listing_request_id = new_request_id()
    listing_started = time.monotonic()
    listing_request = {
        "request_id": listing_request_id,
        "ticker": ticker,
        "exchange": exchange,
        "as_of_date": date.today().isoformat(),
        "timeout_seconds": request_timeout(budget),
        "download_authorized": True,
    }
    if journal is not None:
        journal.plan({"ticker": ticker, "fiscal_period": None})
        journal.begin(operation="list", request=listing_request)
    sup = supervise(budget, ctx, provider_settings, "list", listing_request)
    if sup is None or budget.exhausted:
        if journal is not None:
            observe_not_dispatched(
                journal, company=company, fiscal=None, request_id=listing_request_id,
                reason=budget.exhausted or "request_limit",
            )
        return "budget"
    if sup.result is None:
        print(
            f"error: {ticker}: provider_error/retrieval_worker_failure",
            file=sys.stderr,
        )
        entry = record_entry(
            entries, request_id=listing_request_id, company=company, fiscal_period=None,
            status="provider_error", error_code="retrieval_worker_failure",
            elapsed_seconds=time.monotonic() - listing_started,
        )
        observe_fetched(
            journal, entry=entry, operation="list", request=listing_request,
            result={"status": "provider_error", "error_code": "retrieval_worker_failure"},
            usage=sup.usage, worker=sup.diagnostics,
        )
        return "stop"
    listing = sup.result
    listing_status = listing["status"]
    listing_failed = listing_status not in ("discovered", "not_found")
    if listing_failed:
        print(
            f"error: {ticker}: {listing_status}/{listing.get('error_code') or '-'}",
            file=sys.stderr,
        )
        entry = record_entry(
            entries, request_id=listing_request_id, company=company, fiscal_period=None,
            status=listing_status, error_code=listing.get("error_code"),
            elapsed_seconds=time.monotonic() - listing_started,
        )
    else:
        entry = None
    if journal is not None:
        observe_item(
            journal,
            entry={
                "request_id": listing_request_id,
                "ticker": ticker,
                "exchange": exchange,
                "fiscal_period": None,
                "status": listing_status,
                "error_code": listing.get("error_code"),
                "elapsed_seconds": round(time.monotonic() - listing_started, 3),
            },
            operation="list",
            request=listing_request,
            result={"status": listing_status, "error_code": listing.get("error_code")},
            dispatched=could_have_dispatched(sup.diagnostics),
            usage=sup.usage,
            worker=sup.diagnostics,
            stage="discovery",
            ledger_entry=listing_failed,
            candidate_count=len(listing.get("candidates", [])),
        )
    if listing_failed:
        if listing_status in PROVIDER_SCOPE_STATUSES:
            return "stop"
        return ""
    candidates = listing["candidates"]
    if periods is None:
        resolved, unresolved = expand_recent(candidates, args.quarters or 1)
        if unresolved:
            log.info(
                "%s: %d candidate(s) without explicit FY/Q skipped", ticker, unresolved
            )
        if not resolved:
            print(
                f"error: {ticker}: period_unresolved: recent quarters require explicit FY/Q metadata",
                file=sys.stderr,
            )
            entry = record_entry(
                entries, request_id=new_request_id(), company=company, fiscal_period=None,
                status="period_unresolved", error_code="need_explicit_periods",
                elapsed_seconds=time.monotonic() - listing_started,
            )
            observe_local(journal, entry, company=company, stage="discovery")
            return ""
    else:
        resolved = periods

    for year, quarter in resolved:
        if budget.exhausted:
            return "budget"
        label = quarter_label(year, quarter)
        fiscal = fiscal_label(year, quarter)
        period_candidates = [
            c for c in candidates if c["fiscal_period"] == fiscal
        ]
        path = find_english_file(fn, ticker, label, transcripts_root)
        if path.exists():
            expected_url = (
                period_candidates[0]["source_url"] if len(period_candidates) == 1 else None
            )
            finalize_existing(
                cfg, fn, company, label, fiscal, path, expected_url,
                entries, translate_enabled, journal=journal,
            )
            continue
        if not period_candidates:
            entry = record_entry(
                entries, request_id=new_request_id(), company=company, fiscal_period=fiscal,
                status="not_found",
            )
            observe_local(journal, entry, company=company, stage="discovery")
            continue
        if len(period_candidates) > 1:
            entry = record_entry(
                entries, request_id=new_request_id(), company=company, fiscal_period=fiscal,
                status="ambiguous",
            )
            observe_local(journal, entry, company=company, stage="discovery")
            continue

        candidate = period_candidates[0]
        request = base_request(
            budget, ticker=ticker, exchange=exchange,
            year=year, quarter=quarter, provider="motley_fool",
        )
        request_id = request["request_id"]
        request["schema_version"] = CANDIDATE_FETCH_REQUEST_SCHEMA
        request["candidate"] = {
            "provider_document_id": candidate["provider_document_id"],
            "source_url": candidate["source_url"],
            "published_date": candidate["published_date"],
        }
        started = time.monotonic()
        if journal is not None:
            journal.begin(operation="fetch-candidate", request=request)
        sup = supervise(
            budget, ctx, provider_settings, "fetch-candidate", request
        )
        elapsed = time.monotonic() - started
        if sup is None or budget.exhausted:
            if journal is not None:
                if sup is None:
                    observe_not_dispatched(
                        journal, company=company, fiscal=fiscal, request_id=request_id,
                        reason=budget.exhausted or "request_limit",
                    )
                else:
                    observe_interrupted(
                        journal,
                        entry={
                            "request_id": request_id,
                            "ticker": ticker,
                            "exchange": exchange,
                            "fiscal_period": fiscal,
                            "elapsed_seconds": round(elapsed, 3),
                            **interrupted_result(sup),
                        },
                        operation="fetch-candidate",
                        request=request,
                        result=interrupted_result(sup),
                        usage=sup.usage,
                        worker=sup.diagnostics,
                        stopped_by=budget.exhausted,
                    )
            return "budget"
        if sup.result is None:
            finalize_fetched(
                cfg, fn, company, label, fiscal,
                {"status": "provider_error", "error_code": "retrieval_worker_failure"},
                entries, translate_enabled, transcripts_root, budget, request_id, elapsed,
                journal=journal, request=request, usage=sup.usage, worker=sup.diagnostics,
            )
            return "stop"
        outcome = finalize_fetched(
            cfg, fn, company, label, fiscal, sup.result, entries,
            translate_enabled, transcripts_root, budget, request_id, elapsed,
            journal=journal, request=request, usage=sup.usage, worker=sup.diagnostics,
        )
        if outcome:
            return outcome
    return ""


def process_fmp_company(
    *,
    cfg: dict,
    fn: FileNaming,
    company: dict,
    periods: list[tuple[int, int]],
    budget: BatchBudget,
    ctx: RetrievalContext,
    provider_settings: ProviderSettings,
    entries: list[dict[str, Any]],
    transcripts_root: Path,
    translate_enabled: bool,
    journal: BatchJournal | None = None,
) -> str:
    """Exact-period FMP fetches; no discovery endpoint exists, so periods must be explicit."""
    ticker = company["ticker"]
    exchange = company.get("exchange") or "auto"
    for year, quarter in periods:
        if budget.exhausted:
            return "budget"
        label = quarter_label(year, quarter)
        fiscal = fiscal_label(year, quarter)
        if journal is not None:
            journal.plan({"ticker": ticker, "fiscal_period": fiscal})
        path = find_english_file(fn, ticker, label, transcripts_root)
        if path.exists():
            finalize_existing(
                cfg, fn, company, label, fiscal, path, None, entries, translate_enabled,
                journal=journal,
            )
            continue
        request = base_request(
            budget, ticker=ticker, exchange=exchange,
            year=year, quarter=quarter, provider="fmp",
        )
        request_id = request["request_id"]
        started = time.monotonic()
        if journal is not None:
            journal.begin(operation="fetch", request=request)
        sup = supervise(budget, ctx, provider_settings, "fetch", request)
        elapsed = time.monotonic() - started
        if sup is None or budget.exhausted:
            if journal is not None:
                if sup is None:
                    observe_not_dispatched(
                        journal, company=company, fiscal=fiscal, request_id=request_id,
                        reason=budget.exhausted or "request_limit",
                    )
                else:
                    observe_interrupted(
                        journal,
                        entry={
                            "request_id": request_id,
                            "ticker": ticker,
                            "exchange": exchange,
                            "fiscal_period": fiscal,
                            "elapsed_seconds": round(elapsed, 3),
                            **interrupted_result(sup),
                        },
                        operation="fetch",
                        request=request,
                        result=interrupted_result(sup),
                        usage=sup.usage,
                        worker=sup.diagnostics,
                        stopped_by=budget.exhausted,
                    )
            return "budget"
        if sup.result is None:
            finalize_fetched(
                cfg, fn, company, label, fiscal,
                {"status": "provider_error", "error_code": "retrieval_worker_failure"},
                entries, translate_enabled, transcripts_root, budget, request_id, elapsed,
                journal=journal, request=request, usage=sup.usage, worker=sup.diagnostics,
            )
            return "stop"
        outcome = finalize_fetched(
            cfg, fn, company, label, fiscal, sup.result, entries,
            translate_enabled, transcripts_root, budget, request_id, elapsed,
            journal=journal, request=request, usage=sup.usage, worker=sup.diagnostics,
        )
        if outcome:
            return outcome
    return ""
