"""Optional translation of a retained original, requested explicitly by the caller."""

from __future__ import annotations

import json
import logging

from ..storage.cache import JsonCache
from ..storage.config import get_path
from ..storage.naming import FileNaming
from ..storage.parser import (
    build_bilingual_data,
    extract_body,
    parse_transcript_header,
    split_paragraphs,
)
from pathlib import Path
from ..observability.retrieval_diagnostics import log_exception_trace
from .transcript_interleaving import make_interleaved
from ..providers.translator import TranslatorFactory, translate_paragraphs


log = logging.getLogger("scraper")


def translate_after_download(cfg: dict, fn: FileNaming, english_path: Path, skip: bool = False):
    """把已下载的英文原文翻译成 bilingual。仅在显式 --translate 时被调用。"""
    if skip:
        return None

    bilingual_path = fn.english_to_bilingual(english_path)
    if bilingual_path.exists():
        log.info("  Bilingual exists, skipping: %s", bilingual_path.name)
        return bilingual_path

    content = english_path.read_text(encoding="utf-8")
    header_meta = parse_transcript_header(content)
    body = extract_body(content)
    paragraphs = split_paragraphs(body)

    translator = TranslatorFactory.create(cfg, "auto")
    tcache_path = get_path(cfg, "translate_cache")
    tcache = JsonCache(tcache_path)

    log.info("  Translating with %s...", translator.name)
    translated_parts = translate_paragraphs(paragraphs, tcache, translator, cfg, log)
    bilingual_data = build_bilingual_data(header_meta, paragraphs, translated_parts, translator.name)
    bilingual_path.write_text(json.dumps(bilingual_data, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("  Bilingual saved: %s (%d pairs)", bilingual_path.name, len(bilingual_data["pairs"]))

    try:
        txt_path = make_interleaved(cfg, bilingual_path)
        if txt_path:
            log.info("  Interleaved saved: %s", txt_path.name)
    except Exception as error:
        log_exception_trace(log, logging.WARNING, "interleaved_generation_failed", error)

    return bilingual_path


def maybe_translate(cfg: dict, fn: FileNaming, english_path: Path, translate_enabled: bool) -> None:
    if not translate_enabled:
        return
    try:
        translate_after_download(cfg, fn, english_path, skip=False)
    except Exception as exc:
        log_exception_trace(log, logging.WARNING, "translation_after_download_failed", exc)
