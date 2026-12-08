"""段落解析、文件头解析、行分类。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import re
from typing import Any

from ..contracts.config_schema import ETSettings, ParserSettings


class LineClassifier:
    """根据行内容分类（datetime / participant / header / body）。"""

    def __init__(self, cfg: Mapping[str, Any] | ETSettings | ParserSettings):
        if isinstance(cfg, ETSettings):
            settings = cfg.parser
        elif isinstance(cfg, ParserSettings):
            settings = cfg
        else:
            settings = ParserSettings.from_mapping(cfg)
        self.max_participant = settings.max_participant_length
        self.max_header = settings.max_header_length
        keywords = settings.header_keywords
        self.header_pattern = re.compile(
            r"^(" + "|".join(re.escape(k) for k in keywords) + r")",
            re.IGNORECASE
        ) if keywords else None

    def classify(self, line: str) -> str:
        s = line.strip()
        if re.match(r"^\w+,\s+\w+\.\s+\d+", s) or re.match(r"^\d{1,2}:\d{2}", s):
            return "datetime"
        if "—" in s and len(s) < self.max_participant:
            return "participant"
        if self.header_pattern and len(s) < self.max_header and self.header_pattern.search(s):
            return "header"
        return "body"


def split_paragraphs(text: str, min_length: int = 5) -> list[str]:
    """将文本按空行分割为段落列表。"""
    paragraphs = []
    current: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            if current:
                paragraphs.append("\n".join(current))
                current = []
        else:
            current.append(stripped)
    if current:
        paragraphs.append("\n".join(current))
    return [p for p in paragraphs if len(p.strip()) >= min_length]


def _transcript_parts(content: str, sep: str | None, cfg: dict | None) -> list[str]:
    if sep is None:
        fmt = (cfg or {}).get("format", {})
        sep = fmt.get("separator_char", "=") * fmt.get("separator_width", 70)
    return content.split(sep, 2)


def _parse_metadata(header: str) -> dict[str, str]:
    meta = {}
    for line in header.strip().split("\n"):
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
    return meta


def parse_transcript_header(content: str, sep: str | None = None, cfg: dict | None = None) -> dict:
    """从 transcript 文件内容解析头部元数据。"""
    parts = _transcript_parts(content, sep, cfg)
    return _parse_metadata(parts[1]) if len(parts) == 3 else {}


def extract_body(content: str, sep: str | None = None, cfg: dict | None = None) -> str:
    """从 transcript 文件内容提取正文（头部之后的部分）。"""
    parts = _transcript_parts(content, sep, cfg)
    return parts[2] if len(parts) == 3 else content


def parse_stored_original(content: str, *, cfg: dict) -> tuple[dict[str, str], str]:
    """Separate an ET file's opening header block from the untouched original text."""
    parts = _transcript_parts(content, None, cfg)
    if len(parts) != 3:
        return {}, content
    before, header, body = parts
    line_break = ("\r", "\n")
    if (
        before.strip("\ufeff \t\r\n")
        or not header.startswith(line_break) or not header.endswith(line_break)
        or (body and not body.startswith(line_break))
    ):
        return {}, content
    metadata = _parse_metadata(header)
    return (metadata, body.strip()) if metadata else ({}, content)


def build_bilingual_data(header_meta: dict, paragraphs: list, translated: list, backend_name: str) -> dict:
    """构建 bilingual JSON 数据结构。"""
    pairs = [{"en": orig, "zh": trans} for orig, trans in zip(paragraphs, translated)]
    return {
        "meta": {
            "company": header_meta.get("Company", ""),
            "quarter": header_meta.get("Quarter", ""),
            "source": header_meta.get("Source", ""),
            "url": header_meta.get("URL", ""),
            "translated": datetime.now().isoformat(),
            "backend": backend_name,
        },
        "pairs": pairs,
    }
