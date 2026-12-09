"""Execute one bounded metadata-only job or transcript batch."""

from __future__ import annotations

import argparse
import logging
import sys

from ..storage.config import get_path
from datetime import date, datetime
from ..storage.lock import ScopedLocks
from ..storage.naming import FileNaming
from ..contracts.retrieval_budget import BatchBudget, BatchBudgetExceeded
from ..observability.retrieval_diagnostics import ExceptionFact, exception_trace, log_exception_trace
from ..observability.runtime_logging import EntryDiagnostics, record_local_failure
from ..observability.runtime_scope import storage_path
from .transcript_batch_originals import save_summary
from .transcript_batch_policy import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_PARTIAL,
    PROVIDER_SCOPE_STATUSES,
    could_have_dispatched,
    expand_recent,
    item_request,
    request_timeout,
    fiscal_label,
    new_request_id,
)
from .transcript_batch_providers import process_fmp_company, process_fool_company
from .transcript_batch_records import (
    configure_run_logging,
    observe_item,
    observe_not_dispatched,
    record_entry,
    report,
    write_batch_outcome,
    write_manifest,
)
from .transcript_batch_retrieval import RetrievalContext, supervise
from ..observability.transcript_feedback_batch import BatchJournal
from ..contracts.transcript_provider_settings import ProviderSettings
from typing import Any


log = logging.getLogger("scraper")

#: ET-G06: a same-target conflict waits this long before it gives up; a
#: different target is never delayed at all.
TARGET_LOCK_WAIT_SECONDS = 5.0


def run_list(
    args: argparse.Namespace,
    companies: list[dict],
    periods: list[tuple[int, int]] | None,
    ctx: RetrievalContext,
    provider_settings: ProviderSettings,
    journal: BatchJournal | None = None,
) -> int:
    """metadata-only 列表：零正文、零写入；metadata 请求计入批次额度。"""
    if args.source == "fmp":
        if periods is None:
            print(
                "error: period_unresolved: --source fmp has no metadata listing; pass explicit --periods",
                file=sys.stderr,
            )
            if journal is not None:
                journal.refusal(
                    entry="scraper",
                    stage="listing-capability",
                    refusal_code="period_unresolved",
                    location="scraper.py#_run_list",
                    argument="--source",
                )
        else:
            print(
                "error: candidate_discovery_unavailable: --source fmp has no metadata-only listing",
                file=sys.stderr,
            )
            if journal is not None:
                journal.refusal(
                    entry="scraper",
                    stage="listing-capability",
                    refusal_code="candidate_discovery_unavailable",
                    location="scraper.py#_run_list",
                    argument="--source",
                )
        return EXIT_FAILURE

    budget = BatchBudget(
        args.max_requests, args.max_seconds,
        args.max_response_bytes, args.max_output_bytes,
    )
    failed = False
    today = date.today().isoformat()
    print("=" * 70)
    print("AVAILABLE TRANSCRIPTS (metadata only, no bodies)")
    print("=" * 70)
    for company in companies:
        ticker = company["ticker"]
        listing_request_id = new_request_id()
        listing_request = {
            "request_id": listing_request_id,
            "ticker": ticker,
            "exchange": company.get("exchange") or "auto",
            "as_of_date": today,
            "timeout_seconds": request_timeout(budget),
        }
        if journal is not None:
            journal.plan({"ticker": ticker, "fiscal_period": None})
            journal.begin(operation="list", request=listing_request)
        sup = supervise(
            budget, ctx, provider_settings, "list", listing_request
        )
        if sup is None or budget.exhausted:
            print(f"  exit: limit_exceeded: {budget.exhausted}")
            if journal is not None:
                observe_not_dispatched(
                    journal, company=company, fiscal=None, request_id=listing_request_id,
                    reason=budget.exhausted or "request_limit",
                )
                write_batch_outcome(
                    journal, mode="list", source=args.source, periods=periods,
                    companies=len(companies), exit_code=EXIT_PARTIAL, budget=budget,
                    manifest=None,
                )
            return EXIT_PARTIAL
        if sup.result is None:
            print(
                f"error: {ticker}: provider_error/retrieval_worker_failure",
                file=sys.stderr,
            )
            if journal is not None:
                observe_item(
                    journal,
                    entry={
                        "request_id": listing_request_id,
                        "ticker": ticker,
                        "exchange": listing_request["exchange"],
                        "fiscal_period": None,
                        "status": "provider_error",
                        "error_code": "retrieval_worker_failure",
                        "elapsed_seconds": 0.0,
                    },
                    operation="list",
                    request=listing_request,
                    result={
                        "status": "provider_error",
                        "error_code": "retrieval_worker_failure",
                    },
                    dispatched=could_have_dispatched(sup.diagnostics),
                    usage=sup.usage,
                    worker=sup.diagnostics,
                    stage="discovery",
                    ledger_entry=False,
                )
                write_batch_outcome(
                    journal, mode="list", source=args.source, periods=periods,
                    companies=len(companies), exit_code=EXIT_FAILURE, budget=budget,
                    manifest=None,
                )
            return EXIT_FAILURE  # unknown usage stops the listing
        listing = sup.result
        listing_status = listing["status"]
        listing_failed = listing_status not in ("discovered", "not_found")
        if journal is not None:
            observe_item(
                journal,
                entry={
                    "request_id": listing_request_id,
                    "ticker": ticker,
                    "exchange": listing_request["exchange"],
                    "fiscal_period": None,
                    "status": listing_status,
                    "error_code": listing.get("error_code"),
                    "elapsed_seconds": 0.0,
                },
                operation="list",
                request=listing_request,
                result={
                    "status": listing_status,
                    "error_code": listing.get("error_code"),
                },
                dispatched=could_have_dispatched(sup.diagnostics),
                usage=sup.usage,
                worker=sup.diagnostics,
                stage="discovery",
                ledger_entry=False,
                candidate_count=len(listing.get("candidates", [])),
            )
        if listing_failed:
            print(
                f"error: {ticker}: {listing_status}/{listing.get('error_code') or '-'}",
                file=sys.stderr,
            )
            failed = True
            if listing_status in PROVIDER_SCOPE_STATUSES:
                if journal is not None:
                    write_batch_outcome(
                        journal, mode="list", source=args.source, periods=periods,
                        companies=len(companies), exit_code=EXIT_FAILURE, budget=budget,
                        manifest=None,
                    )
                return EXIT_FAILURE
            continue
        candidates = listing["candidates"]
        if periods is None:
            resolved, unresolved = expand_recent(candidates, args.quarters or 1)
            if unresolved:
                print(
                    f"  [period_unresolved] {ticker}: {unresolved} candidate(s) without explicit FY/Q skipped"
                )
            if not resolved:
                print(
                    f"error: {ticker}: period_unresolved: recent quarters require explicit FY/Q metadata",
                    file=sys.stderr,
                )
                failed = True
                if journal is not None:
                    unresolved_id = new_request_id()
                    observe_item(
                        journal,
                        entry={
                            "request_id": unresolved_id,
                            "ticker": ticker,
                            "exchange": listing_request["exchange"],
                            "fiscal_period": None,
                            "status": "period_unresolved",
                            "error_code": "need_explicit_periods",
                            "elapsed_seconds": 0.0,
                        },
                        operation="list",
                        request=item_request(unresolved_id, company, None),
                        result={
                            "status": "period_unresolved",
                            "error_code": "need_explicit_periods",
                        },
                        dispatched=False,
                        usage={"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
                        worker=None,
                        stage="discovery",
                        ledger_entry=False,
                    )
                continue
            wanted = {fiscal_label(y, q) for y, q in resolved}
        else:
            wanted = {fiscal_label(y, q) for y, q in periods}
        shown = [c for c in candidates if c["fiscal_period"] in wanted]
        print(f"\n{company['name_en']} ({company['name_cn']}) [{ticker}]")
        if not shown:
            print("  [NONE FOUND]")
        else:
            for candidate in shown:
                print(
                    f"  {candidate['fiscal_period']:10s}  {candidate['published_date']}  "
                    f"{candidate['source_url']}"
                )
    exit_code = EXIT_FAILURE if failed else EXIT_OK
    if journal is not None:
        write_batch_outcome(
            journal, mode="list", source=args.source, periods=periods,
            companies=len(companies), exit_code=exit_code, budget=budget, manifest=None,
        )
    return exit_code


def run_batch(
    cfg: dict,
    args: argparse.Namespace,
    companies: list[dict],
    periods: list[tuple[int, int]] | None,
    ctx: RetrievalContext,
    provider_settings: ProviderSettings,
    translate_enabled: bool,
    journal: BatchJournal | None = None,
    *, runtime: EntryDiagnostics | None = None,
) -> int:
    if args.source == "fmp" and periods is None:
        print(
            "error: period_unresolved: --source fmp requires explicit --periods "
            "(no metadata discovery for recent-N)",
            file=sys.stderr,
        )
        if journal is not None:
            journal.refusal(
                entry="scraper",
                stage="period-resolution",
                refusal_code="period_unresolved",
                location="scraper.py#_run_batch",
                argument="--source",
            )
        return EXIT_FAILURE

    transcripts_root = get_path(cfg, "transcripts_dir")
    logs_dir = get_path(cfg, "logs_dir")
    lock_file = get_path(cfg, "lock_file")

    # ET-G06: one lock per target (provider + ticker), not one lock for the whole
    # instance root. Another ticker's batch never waits on this one; the same
    # target is still protected, with a short backoff instead of a 0-wait exit.
    locks = ScopedLocks(lock_file, wait_seconds=TARGET_LOCK_WAIT_SECONDS)

    budget: BatchBudget | None = None
    fn: FileNaming | None = None
    entries: list[dict[str, Any]] = []
    started_at = datetime.now().isoformat(timespec="seconds")
    exit_code = EXIT_FAILURE
    manifest_facts: dict[str, Any] | None = None
    publication_failure: str | None = None
    execution_failure: list[ExceptionFact] | None = None
    report_ready = False
    try:
        storage_path(transcripts_root).mkdir(parents=True, exist_ok=True)
        configure_run_logging(cfg, logs_dir / "scraper.log", runtime)
        budget = BatchBudget(
            args.max_requests, args.max_seconds,
            args.max_response_bytes, args.max_output_bytes,
        )
        fn = FileNaming(cfg)

        for company in companies:
            if budget.exhausted:
                break
            scope = ("scraper", args.source, company["ticker"])
            acquired, holder = locks.acquire(*scope)
            if not acquired:
                print(
                    f"error: {company['ticker']}: target_lock_held: {holder}\n"
                    f"该目标正被另一个 scraper 写入；其它公司继续。",
                    file=sys.stderr,
                )
                if journal is not None:
                    journal.refusal(
                        entry="scraper",
                        stage="target-lock",
                        refusal_code="target_lock_held",
                        location="scraper.py#_run_batch",
                        argument=company["ticker"],
                    )
                record_entry(
                    entries,
                    request_id=new_request_id(),
                    company=company,
                    fiscal_period=None,
                    status="output_conflict",
                    error_code="target_lock_held",
                )
                continue
            try:
                if args.source == "fool":
                    outcome = process_fool_company(
                        cfg=cfg, fn=fn, company=company, args=args, periods=periods,
                        budget=budget, ctx=ctx,
                        provider_settings=provider_settings, entries=entries,
                        transcripts_root=transcripts_root,
                        translate_enabled=translate_enabled,
                        journal=journal,
                    )
                else:
                    assert periods is not None
                    outcome = process_fmp_company(
                        cfg=cfg, fn=fn, company=company, periods=periods,
                        budget=budget, ctx=ctx,
                        provider_settings=provider_settings, entries=entries,
                        transcripts_root=transcripts_root,
                        translate_enabled=translate_enabled,
                        journal=journal,
                    )
            finally:
                locks.release(*scope)
            if outcome in ("budget", "stop"):
                break

        # The summary and the run manifest are the batch's own shared outputs;
        # they stay behind one short output lock so two different tickers cannot
        # interleave their writes while their fetches run independently.
        with locks.hold("scraper-outputs", args.source) as (outputs_locked, holder):
            if not outputs_locked:
                # Never lose the run record: write it, but say the lock was busy.
                log.warning("batch outputs written without the output lock: %s", holder)
            save_summary(cfg, fn, companies, transcripts_root)
        report_ready = True
    except BatchBudgetExceeded as error:
        log_exception_trace(log, logging.WARNING, "batch budget exceeded: %s", error,
                            budget.exhausted if budget else "unknown")
        if budget is not None and fn is not None:
            try:
                with locks.hold("scraper-outputs", args.source):
                    save_summary(cfg, fn, companies, transcripts_root)
            except Exception as error:
                log_exception_trace(log, logging.WARNING, "batch_summary_failed", error)
            else:
                report_ready = True
    except Exception as exc:
        trace_facts = log_exception_trace(log, logging.ERROR, "unexpected batch failure", exc)
        execution_failure = trace_facts
        print(f"error: unexpected_batch_failure ({trace_facts[0]['type']})", file=sys.stderr)
        record_local_failure(
            "unexpected_batch_failure", {"trace": trace_facts}, identity=ctx.diagnostic_identity,
        )
        exit_code = EXIT_FAILURE
    finally:
        try:
            with locks.hold("scraper-outputs", args.source) as (outputs_locked, holder):
                if not outputs_locked:
                    log.warning("run manifest written without the output lock: %s", holder)
                manifest_facts = write_manifest(transcripts_root, args, budget, entries, started_at, periods)
        except Exception as exc:
            publication_failure = type(exc).__name__
            print(f"error: manifest_write_failed ({publication_failure})", file=sys.stderr)
            record_local_failure(
                "manifest_write_failed",
                {"exception_type": publication_failure, "entry_count": len(entries), "exception_trace": exception_trace(exc)},
                identity=ctx.diagnostic_identity,
            )
        finally:
            for handler in list(log.handlers):
                handler.close()
                log.removeHandler(handler)
            locks.release_all()
    if report_ready and budget is not None:
        exit_code = report(budget, entries, publication_failed=publication_failure is not None)
    if journal is not None:
        write_batch_outcome(
            journal, mode="batch", source=args.source, periods=periods,
            companies=len(companies), exit_code=exit_code, budget=budget,
            manifest=manifest_facts,
            publication_failure=publication_failure,
            execution_failure=execution_failure,
        )
    return exit_code
