"""Plan, verify and atomically retain original transcript files and their receipts."""

from __future__ import annotations

import logging
import os
import re
import sys

from ..storage.config import get_path
from datetime import datetime
from ..storage.naming import FileNaming
from ..storage.parser import extract_body, parse_transcript_header
from pathlib import Path
from ..contracts.retrieval_budget import BatchBudget, BatchBudgetExceeded
from ..observability.retrieval_diagnostics import log_exception_trace
from ..storage.transcript_artifact import (
    OUTCOME_IDENTITY_MISSING,
    OUTCOME_LEGACY_UNVERIFIED,
    OUTCOME_VERIFIED,
    build_download_receipt,
    parse_quarter_label,
    receipt_json_bytes,
    receipt_path,
    verify_stored_original,
    write_atomic,
)
from .transcript_batch_policy import PROVIDER_SCOPE_STATUSES, new_request_id
from .transcript_batch_records import observe_fetched, observe_local, record_entry
from .transcript_batch_translation import maybe_translate
from ..contracts.transcript_contracts import CANDIDATE_FETCH_REQUEST_SCHEMA
from ..observability.transcript_feedback_batch import BatchJournal
from typing import Any


log = logging.getLogger("scraper")


def find_english_file(fn: FileNaming, ticker: str, quarter: str, output_dir: Path | None = None) -> Path:
    """返回该季度英文原文应处的路径（不保证存在）。与保存落盘规则保持一致。"""
    if output_dir:
        q = quarter.replace(" ", "_")
        return output_dir / ticker / f"{ticker}_{q}{fn.english_suffix}{fn.english_ext}"
    return fn.english_path(ticker, quarter)


def plan_action(
    fn: FileNaming,
    ticker: str,
    quarter: str,
    output_dir: Path | None = None,
    translate_enabled: bool = False,
) -> str:
    """这个季度接下来会做什么：skip / translate / download。--dry-run 与真实跳过判断共用。"""
    english = find_english_file(fn, ticker, quarter, output_dir)
    if not english.exists():
        return "download"
    if translate_enabled and not fn.english_to_bilingual(english).exists():
        return "translate"
    return "skip"


def completed_entry(cfg: dict, english_path: Path, company: dict, quarter: str, url: str = "N/A") -> dict:
    """从已存在的英文原文中读取元信息，构造结果条目（供复用报告使用）。"""
    ticker = company["ticker"]
    entry = {
        "title": f"{company['name_en']} ({ticker}) {quarter} Earnings Call Transcript",
        "quarter": quarter,
        "source": "motley_fool",
        "url": url,
        "char_count": 0,
        "local_file": str(english_path),
    }
    try:
        meta = parse_transcript_header(
            english_path.read_text(encoding="utf-8", errors="ignore"), cfg=cfg
        )
    except OSError:
        meta = {}

    if meta.get("Source"):
        entry["source"] = meta["Source"]
    if entry["url"] == "N/A" and meta.get("URL") and meta["URL"] != "N/A":
        entry["url"] = meta["URL"]
    try:
        entry["char_count"] = int(str(meta.get("Characters", 0)).replace(",", ""))
    except ValueError:
        entry["char_count"] = 0
    return entry


def quarter_from_filename(fn: FileNaming, ticker: str, path: Path) -> str:
    """从文件名反解季度，如 MSFT_Q3_2026_earnings_call.txt → 'Q3 2026'。"""
    stem = path.name[len(ticker) + 1:]
    suffix = fn.english_suffix + fn.english_ext
    if stem.endswith(suffix):
        stem = stem[: -len(suffix)]
    return stem.replace("_", " ")


def save_summary(cfg: dict, fn: FileNaming, companies: list, output_dir: Path | None = None):
    """按磁盘上的实际文件生成本地语料清单（不按本次运行结果截断）。"""
    transcripts_dir = output_dir or get_path(cfg, "transcripts_dir")
    summary_path = transcripts_dir / "summary.txt"
    sep_char = cfg.get("format", {}).get("separator_char", "=")
    sep_width = cfg.get("format", {}).get("separator_width", 70)
    sep = sep_char * sep_width

    def newest_first(q: str):
        m = re.search(r"Q(\d)\s+(\d{4})", q)
        return (-int(m.group(2)), -int(m.group(1))) if m else (0, 0)

    lines = [
        sep,
        "Earnings Call Transcripts - Summary Report",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        sep, "",
    ]
    total = 0
    for company in companies:
        ticker = company["ticker"]
        quarters = sorted(
            (quarter_from_filename(fn, ticker, p) for p in fn.find_english_files(ticker)),
            key=newest_first,
        )
        total += len(quarters)
        lines.append(f"{company['name_en']} ({company['name_cn']}) [{ticker}]")
        if not quarters:
            lines.append("  [NO TRANSCRIPTS FOUND]")
        else:
            for quarter in quarters:
                entry = completed_entry(
                    cfg, find_english_file(fn, ticker, quarter, output_dir), company, quarter
                )
                lines.append(f"  - {quarter}: {entry['title']}")
                lines.append(f"    Source: {entry['source']} | Chars: {entry['char_count']}")
                lines.append(f"    URL: {entry['url']}")
        lines.append("")
    lines.append(f"Total: {total} transcripts across {len(companies)} companies")
    lines.append(sep)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text("\n".join(lines), encoding="utf-8")
    log.info("Summary saved: %s (%d transcripts)", summary_path, total)


def render_original(cfg: dict, company: dict, transcript: dict) -> str:
    """渲染英文原件全文（与既有 *_earnings_call.txt 头部格式完全一致）。"""
    sep_char = cfg.get("format", {}).get("separator_char", "=")
    sep_width = cfg.get("format", {}).get("separator_width", 70)
    sep = sep_char * sep_width
    header = f"""{sep}
Earnings Call Transcript
Company: {company['name_en']} ({company['name_cn']})
Ticker: {company['ticker']}
Quarter: {transcript.get('quarter', 'N/A')}
Source: {transcript.get('source', 'N/A')}
URL: {transcript.get('url', 'N/A')}
Scraped: {transcript.get('scraped_at', 'N/A')}
Characters: {transcript.get('char_count', 'N/A')}
{sep}

"""
    return header + transcript["content"]


def _existing_status(cfg: dict, existing_text: str, transcript: dict) -> str:
    """已有原件：身份（URL）匹配且正文一致 → reused；否则 → output_conflict。"""
    meta = parse_transcript_header(existing_text, cfg=cfg)
    url = meta.get("URL")
    if url and url not in ("N/A",) and url != transcript.get("url"):
        return "output_conflict"
    if extract_body(existing_text, cfg=cfg).strip() == transcript["content"].strip():
        return "reused"
    return "output_conflict"


def _download_receipt_bytes(
    cfg: dict, company: dict, transcript: dict, text: str, payload: bytes
) -> bytes:
    """新原件的 sidecar 收据字节；季度不可解析时跳过并具名 log（原件不受影响）。"""
    period = parse_quarter_label(transcript.get("quarter", ""))
    if period is None:
        log.warning(
            "receipt_write_skipped: unparseable quarter %r for %s",
            transcript.get("quarter"),
            company["ticker"],
        )
        return b""
    receipt = build_download_receipt(
        ticker=company["ticker"],
        fiscal_year=period[0],
        fiscal_quarter=period[1],
        source=transcript.get("source"),
        url=transcript.get("url"),
        obtained_at=datetime.now().isoformat(timespec="seconds"),
        text=text,
        payload=payload,
        cfg=cfg,
    )
    return receipt_json_bytes(receipt)


def _store_original(
    cfg: dict,
    fn: FileNaming,
    company: dict,
    transcript: dict,
    output_dir: Path,
    budget: BatchBudget,
) -> tuple[str, Path]:
    """保存一份原件：绝不覆盖已有文件；重复内容复用；冲突具名失败。

    新文件先写同目录临时文件再原子替换，落盘成功后附 ``et-local-text-receipt/1``
    收据（同目录 sidecar，同样原子）；收据字节计入输出额度，任何失败路径都在
    finally 清理临时文件，原件不丢。
    """
    ticker = company["ticker"]
    path = find_english_file(fn, ticker, transcript["quarter"], output_dir)
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return ("output_conflict", path)
        return (_existing_status(cfg, existing, transcript), path)

    text = render_original(cfg, company, transcript)
    payload = text.encode("utf-8")
    receipt_bytes = _download_receipt_bytes(cfg, company, transcript, text, payload)
    budget.take_output(len(payload) + len(receipt_bytes))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp-{os.getpid()}"
    replaced = False
    try:
        tmp_path.write_bytes(payload)
        if path.exists():  # 并发竞态：已有原件绝不覆盖
            try:
                existing = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                return ("output_conflict", path)
            return (_existing_status(cfg, existing, transcript), path)
        os.replace(tmp_path, path)
        replaced = True
        if receipt_bytes:
            try:
                write_atomic(receipt_path(path), receipt_bytes)
            except OSError as exc:
                log_exception_trace(log, logging.WARNING, "receipt_write_failed", exc)
        return ("fetched", path)
    finally:
        if not replaced and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError as error:
                log_exception_trace(log, logging.WARNING, "partial_original_cleanup_failed", error)


_ENTRY_STATUS_FOR_OUTCOME = {
    OUTCOME_VERIFIED: "reused",
    OUTCOME_LEGACY_UNVERIFIED: "legacy_unverified",
    OUTCOME_IDENTITY_MISSING: "unknown",
}


def finalize_existing(
    cfg: dict,
    fn: FileNaming,
    company: dict,
    label: str,
    fiscal: str,
    path: Path,
    expected_url: str | None,
    entries: list[dict[str, Any]],
    translate_enabled: bool,
    journal: BatchJournal | None = None,
) -> None:
    """已有原件：验证（身份/期间/字节/收据）后复用，绝不覆盖。

    - 头部或收据与期望矛盾、文件损坏、收据实际绑定不匹配 → 具名
      ``output_conflict/<code>`` 失败，原件原样保留；
    - 坏非权威旁注只记录diagnostics，不更改原件或升级verified；
    - download 收据逐项吻合 → ``reused``（verified）；无收据但头部可证明
      身份+期间且正文非空 → ``legacy_unverified``；
    - 证明不了身份/期间 → ``unknown``/``identity_missing``（非 verified reused）。
    ``content_bytes`` 一律为实算正文 UTF-8 字节，头部 ``Characters`` 只作诊断。
    """
    request_id = new_request_id()
    verdict = verify_stored_original(
        path,
        ticker=company["ticker"],
        quarter=label,
        cfg=cfg,
        expected_url=expected_url,
    )
    status = _ENTRY_STATUS_FOR_OUTCOME.get(verdict.outcome, "output_conflict")
    if verdict.outcome in (OUTCOME_VERIFIED, OUTCOME_LEGACY_UNVERIFIED):
        entry = record_entry(
            entries,
            request_id=request_id,
            company=company,
            fiscal_period=fiscal,
            status=status,
            content_bytes=verdict.body_bytes,
            file=path,
        )
        if verdict.diagnostics:
            entry["diagnostics"] = list(verdict.diagnostics)
            log.warning("local receipt observation unavailable: %s", ",".join(verdict.diagnostics))
        observe_local(journal, entry, company=company, stage="save")
        maybe_translate(cfg, fn, path, translate_enabled)
        return
    if verdict.outcome == OUTCOME_IDENTITY_MISSING:
        print(
            f"warning: {company['ticker']} {fiscal}: unknown/identity_missing",
            file=sys.stderr,
        )
    else:
        print(
            f"error: {company['ticker']} {fiscal}: output_conflict/{verdict.error_code}",
            file=sys.stderr,
        )
    entry = record_entry(
        entries,
        request_id=request_id,
        company=company,
        fiscal_period=fiscal,
        status=status,
        error_code=verdict.error_code,
        content_bytes=verdict.body_bytes,
        file=path,
    )
    observe_local(journal, entry, company=company, stage="save")


def finalize_fetched(
    cfg: dict,
    fn: FileNaming,
    company: dict,
    label: str,
    fiscal: str,
    result: dict[str, Any],
    entries: list[dict[str, Any]],
    translate_enabled: bool,
    transcripts_root: Path,
    budget: BatchBudget,
    request_id: str,
    elapsed: float,
    journal: BatchJournal | None = None,
    request: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    worker: dict[str, Any] | None = None,
    operation: str = "fetch",
) -> str:
    """Store a fetched result or record its named outcome; returns 'budget' to stop."""
    if (
        operation == "fetch"
        and isinstance(request, dict)
        and request.get("schema_version") == CANDIDATE_FETCH_REQUEST_SCHEMA
    ):
        operation = "fetch-candidate"
    status = result["status"]
    if status != "fetched":
        print(
            f"error: {company['ticker']} {fiscal}: {status}/{result.get('error_code') or '-'}",
            file=sys.stderr,
        )
        entry = record_entry(
            entries, request_id=request_id, company=company, fiscal_period=fiscal,
            status=status, error_code=result.get("error_code"), elapsed_seconds=elapsed,
        )
        observe_fetched(
            journal, entry=entry, operation=operation, request=request, result=result,
            usage=usage, worker=worker,
        )
        if status in PROVIDER_SCOPE_STATUSES:
            return "stop"
        return ""
    transcript = {
        "quarter": label,
        "content": result["content_utf8"],
        "url": result["source_url"],
        "title": result["title"],
        "source": "fmp_api" if result.get("provider") == "fmp" else "motley_fool",
        "char_count": result["content_bytes"],
        "scraped_at": datetime.now().isoformat(),
    }
    try:
        store_status, path = _store_original(
            cfg, fn, company, transcript, transcripts_root, budget
        )
    except BatchBudgetExceeded:
        return "budget"
    if store_status == "output_conflict":
        print(
            f"error: {company['ticker']} {fiscal}: output_conflict/existing_original",
            file=sys.stderr,
        )
    entry = record_entry(
        entries, request_id=request_id, company=company, fiscal_period=fiscal,
        status=store_status,
        error_code="existing_original_conflict" if store_status == "output_conflict" else None,
        content_bytes=result["content_bytes"],
        canonical_sha256=result.get("canonical_content_sha256"),
        file=path, elapsed_seconds=elapsed,
    )
    observe_fetched(
        journal, entry=entry, operation=operation, request=request, result=result,
        usage=usage, worker=worker,
    )
    if store_status == "fetched":
        maybe_translate(cfg, fn, path, translate_enabled)
    return ""
