"""Publish job, item, usage and manifest evidence for one batch."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from ..contracts.retrieval_budget import BatchBudget
from ..observability.runtime_logging import EntryDiagnostics, configure_run_logging as configure_file_logging
from ..storage.transcript_artifact import write_atomic
from ..observability.runtime_scope import storage_path
from .transcript_batch_policy import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_PARTIAL,
    ERROR_STATUSES,
    could_have_dispatched,
    item_request,
    stage_for,
    fiscal_label,
)
from ..observability.transcript_feedback_batch import BatchJournal
from typing import Any


log = logging.getLogger("scraper")


MANIFEST_NAME = "run_manifest.json"


def configure_run_logging(cfg: dict, log_file: Path, runtime: EntryDiagnostics | None) -> None:
    """Capture all ET components in the batch's existing file log."""
    configure_file_logging(cfg.get("logging", {}), log_file, runtime=runtime)


def record_entry(
    entries: list[dict[str, Any]],
    *,
    request_id: str,
    company: dict,
    fiscal_period: str | None,
    status: str,
    error_code: str | None = None,
    content_bytes: int | None = None,
    canonical_sha256: str | None = None,
    file: Path | None = None,
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "request_id": request_id,
        "ticker": company["ticker"],
        "exchange": company.get("exchange") or "auto",
        "fiscal_period": fiscal_period,
        "status": status,
        "elapsed_seconds": round(elapsed_seconds, 3),
    }
    if error_code:
        entry["error_code"] = error_code
    if content_bytes is not None:
        entry["content_bytes"] = content_bytes
    if canonical_sha256:
        entry["canonical_content_sha256"] = canonical_sha256
    if file is not None:
        entry["file"] = str(file)
    entries.append(entry)
    log.info(
        "request %s status=%s bytes=%s elapsed=%.2fs",
        request_id, status, content_bytes if content_bytes is not None else 0,
        elapsed_seconds,
    )
    return entry


def observe_fetched(
    journal: BatchJournal | None,
    *,
    entry: dict[str, Any],
    operation: str,
    request: dict[str, Any] | None,
    result: dict[str, Any],
    usage: dict[str, Any] | None,
    worker: dict[str, Any] | None,
) -> None:
    """一个真正到过提供方的项：它的原阶段、原结果与原计量都在这里。"""
    if journal is None:
        return
    status = entry.get("status")
    error_code = entry.get("error_code")
    observe_item(
        journal,
        entry=entry,
        operation=operation,
        request=request or {},
        result=result,
        dispatched=could_have_dispatched(worker),
        usage=usage,
        worker=worker,
        stage=stage_for(str(status), error_code),
    )


def observe_interrupted(
    journal: BatchJournal | None,
    *,
    entry: dict[str, Any],
    operation: str,
    request: dict[str, Any] | None,
    result: dict[str, Any],
    usage: dict[str, Any] | None,
    worker: dict[str, Any] | None,
    stopped_by: str,
) -> None:
    """一个已经派发、但没有走完的项：用量未知，绝不用零代替。"""
    if journal is None:
        return
    observe_item(
        journal,
        entry=entry,
        operation=operation,
        request=request or {},
        result=result,
        dispatched=could_have_dispatched(worker),
        usage=usage,
        worker=worker,
        stage=stage_for(str(entry.get("status")), entry.get("error_code")),
        stopped_by=stopped_by,
        ledger_entry=False,
        branch="interrupted",
    )


def observe_not_dispatched(
    journal: BatchJournal | None,
    *,
    company: dict,
    fiscal: str | None,
    request_id: str,
    reason: str,
) -> None:
    """一个明确没有派发的项：计量已知为零请求、零字节，费用不适用。"""
    if journal is None:
        return
    request = item_request(request_id, company, fiscal)
    observe_item(
        journal,
        entry={
            "request_id": request_id,
            "ticker": company["ticker"],
            "exchange": company.get("exchange") or "auto",
            "fiscal_period": fiscal,
            "status": "not_dispatched",
            "error_code": reason,
            "elapsed_seconds": 0.0,
        },
        operation="fetch",
        request=request,
        result={"status": "not_dispatched", "error_code": reason},
        dispatched=False,
        usage={"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
        worker=None,
        stage="fetch",
        ledger_entry=False,
        stopped_by=reason,
        branch="not-dispatched",
    )


def write_batch_outcome(
    journal: BatchJournal | None,
    *,
    mode: str,
    source: str,
    periods: list[tuple[int, int]] | None,
    companies: int,
    exit_code: int,
    budget: BatchBudget | None,
    manifest: dict[str, Any] | None,
    publication_failure: str | None = None,
    execution_failure: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """写下一批的整体结果：真实退出码、原 manifest 引用与计量。"""
    if journal is None:
        return
    journal.note_run(
        mode=mode,
        source=source,
        periods=[fiscal_label(year, quarter) for year, quarter in (periods or [])],
        companies=companies,
        manifest=manifest,
        budget=budget.report() if budget is not None else None,
        exhausted=budget.exhausted if budget is not None else None,
        publication_failure=publication_failure,
        execution_failure=execution_failure,
    )
    journal.summary(exit_code)


def observe_local(
    journal: BatchJournal | None,
    entry: dict[str, Any],
    *,
    company: dict,
    stage: str,
) -> None:
    """一个只在本机判定的项：没有发出任何请求，计量已知为零。"""
    if journal is None:
        return
    request = item_request(entry["request_id"], company, entry.get("fiscal_period"))
    observe_item(
        journal,
        entry=entry,
        operation="local",
        request=request,
        result={"status": entry["status"], "error_code": entry.get("error_code")},
        dispatched=False,
        usage={"requests_used": 0, "response_bytes_used": 0, "exhausted": None},
        worker=None,
        stage=stage,
    )


def observe_item(
    journal: BatchJournal | None,
    *,
    entry: dict[str, Any],
    operation: str,
    request: dict[str, Any],
    result: dict[str, Any],
    dispatched: bool,
    usage: dict[str, Any] | None,
    worker: dict[str, Any] | None,
    stage: str,
    ledger_entry: bool = True,
    stopped_by: str | None = None,
    answer_bytes: int | None = None,
    candidate_count: int | None = None,
    branch: str = "batch-item",
) -> None:
    """把一个工作项的原生终态写入反馈旁路。

    这里只写旁路：业务 stdout、退出码、manifest 与原件一个字节都不变。
    路径只留文件名，完整路径仍在本仓的 manifest 里。
    """
    if journal is None:
        return
    facts: dict[str, Any] = {
        "request_id": entry.get("request_id"),
        "ticker": entry.get("ticker"),
        "exchange": entry.get("exchange"),
        "fiscal_period": entry.get("fiscal_period"),
        "operation": operation,
        "stage": stage,
        "dispatched": dispatched,
        "status": entry.get("status"),
        "error_code": entry.get("error_code"),
        "ledger_entry": ledger_entry,
        "stopped_by": stopped_by,
        "answer_bytes": answer_bytes,
        "content_bytes": entry.get("content_bytes"),
        "canonical_sha256": entry.get("canonical_content_sha256"),
        "file": Path(entry["file"]).name if entry.get("file") else None,
        "candidate_count": candidate_count,
        "elapsed_seconds": entry.get("elapsed_seconds"),
    }
    journal.complete(
        operation=operation,
        request=request,
        result=result,
        usage=usage,
        worker=worker,
        item=facts,
        branch=branch,
    )


def write_manifest(
    transcripts_root: Path,
    args: argparse.Namespace,
    budget: BatchBudget | None,
    entries: list[dict[str, Any]],
    started_at: str,
    periods: list[tuple[int, int]] | None,
) -> dict[str, Any]:
    manifest = {
        "manifest_version": "et-batch-manifest/1",
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "source": args.source,
        "periods": [fiscal_label(y, q) for y, q in periods] if periods else None,
        "recent_quarters": None if periods else (args.quarters or 1),
        "translate": bool(args.translate),
        "budget": budget.report() if budget is not None else None,
        "entries": entries,
    }
    payload = json.dumps(manifest, ensure_ascii=False, indent=1).replace("\n", os.linesep).encode("utf-8")
    write_atomic(storage_path(transcripts_root / MANIFEST_NAME), payload)
    return {"reference": MANIFEST_NAME, "sha256": hashlib.sha256(payload).hexdigest(), "entries": len(entries)}


def report(
    budget: BatchBudget, entries: list[dict[str, Any]], *, publication_failed: bool = False,
) -> int:
    print("=" * 70)
    print("BATCH REPORT")
    print("=" * 70)
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        print(
            f"  {entry['ticker']:6s} {(entry['fiscal_period'] or '-'):10s} "
            f"{entry['status']:20s} bytes={entry.get('content_bytes', 0)}  "
            f"{entry['elapsed_seconds']:.2f}s"
        )
    print("-" * 70)
    print("  " + ("  ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no work"))
    report = budget.report()
    if report["usage_unknown"]:
        print(
            "  budget: requests=unknown  response_bytes=unknown  "
            f"output_bytes={report['output_bytes_used']}/{report['max_output_bytes']}  "
            "(worker ended without a usage report)"
        )
    else:
        print(
            f"  budget: requests={report['requests_used']}/{report['max_requests']}  "
            f"response_bytes={report['response_bytes_used']}/{report['max_response_bytes']}  "
            f"output_bytes={report['output_bytes_used']}/{report['max_output_bytes']}"
        )
    if publication_failed:
        print("  exit: failure: manifest_write_failed")
        code = EXIT_FAILURE
    elif budget.exhausted:
        print(f"  exit: limit_exceeded: {budget.exhausted}")
        code = EXIT_PARTIAL
    elif any(entry["status"] in ERROR_STATUSES for entry in entries):
        print("  exit: failure")
        code = EXIT_FAILURE
    else:
        print("  exit: ok")
        code = EXIT_OK
    print("=" * 70)
    return code
