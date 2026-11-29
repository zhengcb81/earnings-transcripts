#!/usr/bin/env python3
"""美股电话会议纪要 — 有限批次采集入口（现代 transcript_api 的薄编排层）。

职责边界：
- 所有 HTTP 经 transcript_api（流式 byte/deadline/host 约束、ProviderSettings、
  具名错误）；本文件不保留任何直连 Session 的第二套网络实现。
- ``--periods 2025Q4,2026Q1`` 是新的明确期间列表（精确 FY/Q）；legacy
  ``--quarters N`` 只在 metadata discovery 给出明确 FY/Q 后有限展开，
  无法唯一确定则 ``period_unresolved``、零正文抓取、不猜 Q4。
- 批次限额 ``--max-requests/--max-seconds/--max-response-bytes/
  --max-output-bytes`` 在每次正式采集前核对。``--max-seconds`` 是**硬截止**：
  批次自创建起共用同一 deadline，逐文件只给剩余额度、不重置，到期在统一
  清理宽限内终止内部采集 worker（retrieval_runtime/retrieval_worker）；
  触发后返回具名 partial/failure 与已完成文档，不回滚、不覆盖已有原件。
  该限额只约束网络采集，显式 ``--translate`` 的翻译耗时不在其中。
- 默认原语言保存；只有显式 ``--translate`` 才初始化翻译器。
- ``--list`` 只做 metadata（零正文、零写入）；``--dry-run`` 零 HTTP 零写入；
  两者在目录/日志/锁初始化之前结束。
- ``--output`` 覆盖本次原件/日志/缓存/临时/锁全部写入位置。

退出码：0 成功；1 具名失败；2 用法/锁冲突；3 限额 partial。
"""

from __future__ import annotations

import argparse
import math
import sys
import transcript_feedback

from config import get_path, load_companies, load_config
from naming import FileNaming
from pathlib import Path
from runtime_logging import EntryDiagnostics
from runtime_scope import redact_text
from transcript_batch_execution import run_batch, run_list
from transcript_batch_originals import (
    completed_entry as completed_entry,
    find_english_file as find_english_file,
    plan_action as plan_action,
    quarter_from_filename as quarter_from_filename,
    render_original as render_original,
    save_summary as save_summary,
)
from transcript_batch_policy import (
    DEFAULT_MAX_OUTPUT_BYTES as DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_REQUESTS as DEFAULT_MAX_REQUESTS,
    DEFAULT_MAX_RESPONSE_BYTES as DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_MAX_SECONDS as DEFAULT_MAX_SECONDS,
    DEFAULT_REQUEST_TIMEOUT as DEFAULT_REQUEST_TIMEOUT,
    EXIT_FAILURE as EXIT_FAILURE,
    EXIT_OK as EXIT_OK,
    EXIT_PARTIAL as EXIT_PARTIAL,
    EXIT_USAGE as EXIT_USAGE,
    fiscal_label as fiscal_label,
    new_request_id as new_request_id,
    parse_periods as parse_periods,
    quarter_label as quarter_label,
)
from transcript_batch_records import MANIFEST_NAME as MANIFEST_NAME
from transcript_batch_retrieval import RetrievalContext
from transcript_batch_translation import translate_after_download as translate_after_download
from transcript_provider_settings import DEFAULT_PROVIDER_SETTINGS, ProviderSettings
from typing import Any


def build_argument_parser() -> transcript_feedback.RefusalCapturingParser:
    parser = transcript_feedback.RefusalCapturingParser(
        description="美股电话会议纪要有限批次采集（transcript_api 薄编排，默认原语言）"
    )
    parser.add_argument("--ticker", help="只处理指定股票代码")
    parser.add_argument(
        "--quarters", type=int, default=None,
        help="legacy 最近 N 期；仅当 metadata discovery 给出明确 FY/Q 时有限展开（未给 --periods 时默认 1）",
    )
    parser.add_argument(
        "--periods", default=None,
        help="明确期间列表（精确 FY/Q），如 2025Q4,2026Q1",
    )
    parser.add_argument("--source", choices=["fool", "fmp"], default="fool")
    parser.add_argument("--api-key", help="FMP API key（缺省读 FMP_API_KEY 环境变量）")
    parser.add_argument("--output", type=Path, default=None,
                        help="覆盖本次原件/日志/缓存/临时/锁全部写入位置")
    parser.add_argument("--list", action="store_true",
                        help="只做 metadata 发现/列表：零正文、零写入")
    parser.add_argument("--dry-run", action="store_true",
                        help="只报告本地计划与 unknown 项：零 HTTP、零写入")
    parser.add_argument("--translate", action="store_true",
                        help="显式启用翻译（默认原语言，不创建翻译器）")
    parser.add_argument(
        "--no-translate", "--disable-translation", dest="no_translate",
        action="store_true",
        help="只保存原文（兼容旧旗标；当前默认即为不翻译）",
    )
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS,
                        help=f"批次累计 HTTP 请求上限（默认 {DEFAULT_MAX_REQUESTS}）")
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS,
                        help=f"批次采集总时长上限（硬截止，正有限秒；只约束网络采集，"
                             f"不含显式 --translate 的翻译耗时；默认 {DEFAULT_MAX_SECONDS:g}）")
    parser.add_argument("--max-response-bytes", type=int, default=DEFAULT_MAX_RESPONSE_BYTES,
                        help=f"批次累计响应字节上限（默认 {DEFAULT_MAX_RESPONSE_BYTES}）")
    parser.add_argument("--max-output-bytes", type=int, default=DEFAULT_MAX_OUTPUT_BYTES,
                        help=f"本次新保存原件字节上限（默认 {DEFAULT_MAX_OUTPUT_BYTES}）")
    return parser


def _validate_args(args: argparse.Namespace) -> str | None:
    if args.periods is not None and args.quarters is not None:
        return "--periods 与 --quarters 不能同时使用"
    if args.list and args.dry_run:
        return "--list 与 --dry-run 不能同时使用"
    if args.translate and args.no_translate:
        return "--translate 与 --no-translate 不能同时使用"
    if args.quarters is not None and args.quarters < 1:
        return "--quarters 必须是正整数"
    if args.max_requests < 1:
        return "--max-requests 必须是正整数"
    if not (args.max_seconds > 0 and math.isfinite(args.max_seconds)):
        return "--max-seconds 必须是正有限秒"
    if args.max_response_bytes < 1:
        return "--max-response-bytes 必须是正整数"
    if args.max_output_bytes < 1:
        return "--max-output-bytes 必须是正整数"
    return None


def _cfg_with_output(cfg: dict, output_root: Path) -> dict:
    """把本批次所有写入路径（原件/日志/锁/缓存）指到 --output 根下。"""
    cfg = dict(cfg)
    paths = dict(cfg.get("paths") or {})
    paths["transcripts_dir"] = str(output_root)
    paths["logs_dir"] = str(output_root / "logs")
    paths["lock_file"] = str(output_root / ".instance.lock")
    paths["translate_cache"] = str(output_root / ".translate_cache.json")
    paths["cache_file"] = str(output_root / ".cache.json")
    cfg["paths"] = paths
    return cfg


def _run_dry_plan(
    cfg: dict,
    args: argparse.Namespace,
    companies: list[dict],
    periods: list[tuple[int, int]] | None,
    transcripts_root: Path,
    translate_enabled: bool,
) -> int:
    """本地可知的计划 + unknown 项；零 HTTP、零写入、零翻译。"""
    fn = FileNaming(cfg)
    counts = {"download": 0, "skip": 0, "translate": 0, "unknown": 0}
    print("=" * 70)
    print("DRY RUN — 零 HTTP、零写入、零翻译")
    print("=" * 70)
    for company in companies:
        ticker = company["ticker"]
        if periods is None:
            counts["unknown"] += 1
            print(
                f"  [unknown  ] {ticker} "
                f"(recent {args.quarters or 1} quarter(s) need metadata discovery)"
            )
            continue
        for year, quarter in periods:
            label = quarter_label(year, quarter)
            action = plan_action(
                fn, ticker, label, transcripts_root, translate_enabled=translate_enabled
            )
            counts[action] += 1
            print(f"  [{action:9s}] {ticker} {label}")
    print("-" * 70)
    print(
        f"  download: {counts['download']}  skip: {counts['skip']}  "
        f"translate: {counts['translate']}  unknown: {counts['unknown']}"
    )
    print("=" * 70)
    return EXIT_OK


@transcript_feedback.observed_entry("scraper")
def main(
    argv: list[str] | None = None,
    *,
    runtime: EntryDiagnostics,
    _provider_settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
    _companies: list[dict] | None = None,
    _retrieval_launcher: str | None = None,
    _retrieval_spec: dict[str, Any] | None = None,
    _retrieval_temp_root: Path | None = None,
) -> int:
    """CLI entry; private injection points are for offline tests only."""
    # 普通启动在参数解析与副作用之前建立本次身份：被拒绝的调用同样可观察，
    # 导出失败绝不改变业务原返回。
    recorder = transcript_feedback.recorder_from_env(identity=runtime.identity)
    # 逐项观测与普通拒绝共用同一个 recorder：一个位置只有一个写者。
    journal = transcript_feedback.BatchJournal(recorder)
    parser = build_argument_parser()
    try:
        try:
            args = parser.parse_args(argv)
        except transcript_feedback.InvocationRefusal as refusal:
            return transcript_feedback.refuse_invocation(
                parser,
                refusal,
                recorder,
                entry="scraper",
                stage="argument-parsing",
                refusal_code="invalid_cli_arguments",
                location="scraper.py#parse_args",
                runtime=runtime,
            )

        error = _validate_args(args)
        if error:
            transcript_feedback.emit_invocation_refusal(
                recorder,
                entry="scraper",
                stage="argument-validation",
                refusal_code="invalid_argument_value",
                location="scraper.py#_validate_args",
                runtime=runtime,
            )
            print(redact_text(f"error: {error}"), file=sys.stderr)
            return EXIT_USAGE
        try:
            periods = parse_periods(args.periods) if args.periods else None
        except ValueError as exc:
            transcript_feedback.emit_invocation_refusal(
                recorder,
                entry="scraper",
                stage="argument-validation",
                refusal_code="invalid_argument_value",
                location="scraper.py#parse_periods",
                runtime=runtime,
                argument="--periods",
                error=exc,
            )
            print(redact_text(f"error: invalid --periods token: {exc.args[0]}"), file=sys.stderr)
            return EXIT_USAGE
        translate_enabled = bool(args.translate)

        runtime.begin("config-load", persist=not (args.dry_run or args.list))
        try:
            cfg = load_config()
        except FileNotFoundError as exc:
            transcript_feedback.emit_invocation_refusal(
                recorder,
                entry="scraper",
                stage="config-load",
                refusal_code="config_unavailable",
                location="scraper.py#main",
                runtime=runtime,
                error=exc,
            )
            print(redact_text(f"error: {exc}"), file=sys.stderr)
            return EXIT_FAILURE
        runtime.stage = "company-selection"
        if args.output is not None:
            cfg = _cfg_with_output(cfg, args.output.resolve())
        transcripts_root = get_path(cfg, "transcripts_dir")

        if _companies is not None:
            companies = _companies
        else:
            companies = load_companies(cfg, filter_ticker=args.ticker)
        if not companies:
            transcript_feedback.emit_invocation_refusal(
                recorder,
                entry="scraper",
                stage="company-selection",
                refusal_code="empty_company_selection",
                location="scraper.py#main",
                runtime=runtime,
                argument="--ticker" if args.ticker else None,
            )
            print("error: no companies found in companies.txt", file=sys.stderr)
            return EXIT_FAILURE

        runtime.stage = "batch-plan" if args.dry_run else "metadata-discovery" if args.list else "batch-execution"
        if args.dry_run:
            return _run_dry_plan(
                cfg, args, companies, periods, transcripts_root, translate_enabled
            )
        retrieval_ctx = RetrievalContext(
            launcher=_retrieval_launcher,
            launcher_spec=_retrieval_spec,
            temp_root=_retrieval_temp_root,
            api_key=args.api_key or None,
            diagnostic_identity=(recorder.run_id, recorder.attempt_id) if recorder is not None else runtime.identity,
        )
        if args.list:
            return run_list(
                args, companies, periods, retrieval_ctx, _provider_settings, journal
            )
        return run_batch(
            cfg, args, companies, periods, retrieval_ctx, _provider_settings,
            translate_enabled, journal, runtime=runtime,
        )
    finally:
        transcript_feedback.finalize_delivery(recorder)
        transcript_feedback.warn_incomplete_feedback(recorder)


if __name__ == "__main__":
    raise SystemExit(main())
