"""Read-only projection of locally retained ET originals for the web reader."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from typing import Any

from config import get_path, load_companies
from parser import parse_transcript_header
from transcript_artifact import canonical_body


def _read_optional_bilingual(
    original: Path, report_failure: Callable[[Exception], None],
) -> Any:
    name = original.name.replace("_earnings_call", "_bilingual").replace(".txt", ".json")
    try:
        return json.loads(original.with_name(name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as error:
        report_failure(error)
        return None


def _read_original(
    path: Path, ticker: str, config: dict, report_optional_failure: Callable[[Exception], None],
) -> dict[str, Any]:
    original = path.read_text(encoding="utf-8")
    metadata = parse_transcript_header(original, cfg=config)
    # Legacy text without ET metadata is already the original body.
    body = canonical_body(original, config) if metadata else original
    try:
        char_count = int(metadata.get("Characters", len(body)))
    except (ValueError, TypeError):
        char_count = len(body)
    return {
        "quarter": metadata.get("Quarter", path.stem),
        "company": metadata.get("Company", ticker),
        "url": metadata.get("URL", ""),
        "char_count": char_count,
        "content": body,
        "filename": path.name,
        "bilingual_data": _read_optional_bilingual(path, report_optional_failure),
    }


def read_local_catalog(
    config: dict, *, report_optional_failure: Callable[[Exception], None],
) -> dict[str, Any]:
    companies = load_companies(config)
    root = get_path(config, "transcripts_dir")
    transcripts = {}
    for company in companies:
        ticker = company["ticker"]
        files = sorted((root / ticker).glob("*earnings_call*.txt"), reverse=True)
        transcripts[ticker] = [
            _read_original(path, ticker, config, report_optional_failure) for path in files
        ]
    return {"companies": companies, "transcripts": transcripts}