#!/usr/bin/env python3
"""
Transcript翻译器: 多后端LLM翻译 (MiniMax → MiMo → DeepSeek fallback), Google Translate兜底
Usage: python3 translate.py              # 翻译所有
       python3 translate.py --ticker MSFT # 只翻译指定
       python3 translate.py --backend google # 强制用Google
"""

import json
import logging
import sys
from pathlib import Path

from ..storage.cache import JsonCache, atomic_write_text
from ..storage.lock import ScopedLocks
from ..storage.common import (
    load_config, get_path, setup_logging,
    FileNaming,
    split_paragraphs,
    parse_transcript_header, extract_body,
    TranslatorFactory, translate_paragraphs,
    build_bilingual_data,
)

from ..observability.runtime_logging import DiagnosticArgumentParser, EntryDiagnostics
from ..observability.runtime_scope import state_root
from ..runtime.transcript_interleaving import make_interleaved
from ..observability.transcript_feedback import observed_entry, report_entry_failure

log = logging.getLogger(__name__)

#: ET-G06: a same-ticker conflict waits this long before it gives up; another
#: ticker's translation never waits on this one.
TARGET_LOCK_WAIT_SECONDS = 5.0


def _save_cache(locks: ScopedLocks, cache: JsonCache, cache_path: Path) -> None:
    """Persist the translation cache under its own target lock.

    ET-G06: ``.translate_cache.json`` is one shared file, so it is its own lock
    target. ``JsonCache.save`` already merges the entries a concurrent run
    wrote and replaces the file atomically, so the lock is the short courtesy
    that keeps two writers from interleaving at all — and a busy lock is
    reported instead of being ignored.
    """
    with locks.hold("translate-cache") as (locked, holder):
        if not locked:
            log.warning("translate cache written without the cache lock: %s", holder)
        cache.save()


# ── Main translate function ──
def translate_transcript(
    cfg: dict, fn: FileNaming, filepath: Path, cache: JsonCache, backend, *, runtime: EntryDiagnostics | None = None,
) -> Path:
    content = filepath.read_text(encoding="utf-8")
    header_meta = parse_transcript_header(content)
    body = extract_body(content)

    # Split into paragraphs
    paragraphs = split_paragraphs(body)

    log.info(f"  {len(paragraphs)} paragraphs, backend={backend.name}")

    # Translate using common translate_paragraphs
    translated = translate_paragraphs(paragraphs, cache, backend, cfg, log, runtime=runtime)

    # Build and save bilingual JSON
    bilingual_data = build_bilingual_data(header_meta, paragraphs, translated, backend.name)
    out_path = fn.english_to_bilingual(filepath)
    atomic_write_text(out_path, json.dumps(bilingual_data, ensure_ascii=False, indent=1))
    log.info(f"  Saved: {out_path.name} ({len(bilingual_data['pairs'])} pairs)")

    # Generate interleaved txt
    try:
        txt_path = make_interleaved(cfg, out_path, runtime=runtime)
        if txt_path:
            log.info(f"  Interleaved: {txt_path.name}")
    except Exception as error:
        report_entry_failure("translate", "optional-interleaved", error, runtime=runtime)

    return out_path


@observed_entry("translate")
def main(argv=None, *, runtime: EntryDiagnostics):
    parser = DiagnosticArgumentParser(description="Transcript翻译器")
    parser.add_argument("--ticker", help="只翻译指定股票")
    parser.add_argument("--backend", choices=["minimax", "mimo", "deepseek", "google", "auto"], default="auto")
    parser.add_argument("--force", action="store_true", help="重译已存在的中英对照文件")
    args = parser.parse_args(argv)

    # Load config
    runtime.begin("config-load")
    cfg = load_config()
    fn = FileNaming(cfg)

    root = state_root()
    setup_logging(cfg, str(root / "logs" / "translation.log") if root is not None else None, runtime=runtime)

    # ET-G06: 每个 ticker 一把目标锁，翻译缓存是另一个具体目标文件。
    # 别的 ticker 正在翻译时不等待也不覆盖；同一 ticker 重叠才互斥。
    runtime.stage = "batch-lock"
    lock_file = get_path(cfg, "lock_file")
    locks = ScopedLocks(lock_file, wait_seconds=TARGET_LOCK_WAIT_SECONDS)

    # Cache
    runtime.stage = "cache-open"
    cache_path = get_path(cfg, "translate_cache")
    cache = JsonCache(cache_path)
    log.info(f"Cache: {len(cache)} entries")

    # Init backend
    runtime.stage = "translation-backend"
    backend = TranslatorFactory.create(cfg, args.backend)
    log.info(f"Using {backend.name} backend")

    # Find companies
    companies = []
    if args.ticker:
        companies = [args.ticker.upper()]
    else:
        files = fn.find_english_files()
        companies = sorted(set(f.parent.name for f in files))

    log.info(f"Companies: {companies}")

    total = 0
    skipped = 0
    contended: list[str] = []
    try:
        for ticker in companies:
            scope = ("translate", ticker)
            acquired, holder = locks.acquire(*scope)
            if not acquired:
                msg = f"{ticker}: 该目标正被另一个 translate 实例写入：{holder}"
                log.error(msg)
                print(f"error: target_lock_held: {msg}", file=sys.stderr)
                contended.append(ticker)
                continue
            try:
                files = fn.find_english_files(ticker)
                log.info(f"\n{'─'*50}")
                log.info(f"{ticker}: {len(files)} file(s)")
                log.info(f"{'─'*50}")

                for f in files:
                    if not args.force and fn.english_to_bilingual(f).exists():
                        log.info(f"  Skip (already translated): {f.name}")
                        skipped += 1
                        continue
                    log.info(f"  {f.name}")
                    runtime.stage = "document-translation"
                    result = translate_transcript(cfg, fn, f, cache, backend, runtime=runtime)
                    if result:
                        total += 1
                    _save_cache(locks, cache, cache_path)
            finally:
                locks.release(*scope)

        _save_cache(locks, cache, cache_path)
    finally:
        locks.release_all()
    print(f"\n{'='*50}")
    print(f"翻译完成: 新译 {total} 个, 跳过 {skipped} 个（已有译文）, {len(cache)} 条缓存")
    print(f"{'='*50}")
    if contended:
        print(f"error: 以下目标被其它实例占用，未处理：{', '.join(contended)}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    raise SystemExit(main())
