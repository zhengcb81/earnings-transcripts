"""配置加载与路径解析。"""

import logging
import os
from pathlib import Path

from ..observability.runtime_logging import EntryDiagnostics, configure_run_logging


def load_config(config_path: Path | None = None) -> dict:
    """加载显式配置；源码方式仍默认使用同目录的 config.yaml。"""
    import yaml  # 延迟导入，仅此处使用

    if config_path is None:
        configured = os.environ.get("ET_CONFIG_PATH")
        if configured:
            config_path = Path(configured)
        elif __package__.startswith("src."):
            config_path = Path(__file__).resolve().parents[3] / "config.yaml"
        else:
            raise FileNotFoundError("set ET_CONFIG_PATH for the installed ET commands")
    if not config_path.exists():
        raise FileNotFoundError(f"Config not found: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def get_path(cfg: dict, key: str) -> Path:
    """从 config.paths 获取绝对路径。"""
    base = Path(cfg["paths"]["base_dir"]).resolve()
    return base / cfg["paths"][key]


def setup_logging(cfg: dict, log_file: str = None, *, runtime: EntryDiagnostics | None = None) -> logging.Logger:
    """根据配置初始化日志。"""
    return configure_run_logging(cfg.get("logging", {}), Path(log_file) if log_file else None, runtime=runtime)


def load_companies(cfg: dict, filter_ticker: str = None) -> list[dict]:
    """从 companies.txt 加载公司列表。"""
    comp_cfg = cfg.get("companies", {})
    delimiter = comp_cfg.get("delimiter", "|")
    comment = comp_cfg.get("comment_prefix", "#")
    fields = comp_cfg.get("fields", ["ticker", "name_cn", "name_en", "exchange"])

    path = get_path(cfg, "companies_file")
    if not path.exists():
        return []

    companies = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(comment):
            continue
        parts = [p.strip() for p in line.split(delimiter)]
        if len(parts) >= 3:
            entry = {fields[i]: parts[i] for i in range(min(len(parts), len(fields)))}
            if len(parts) < 4:
                entry.setdefault("exchange", "auto")
            companies.append(entry)

    if filter_ticker:
        companies = [c for c in companies if c["ticker"].upper() == filter_ticker.upper()]
    return companies
