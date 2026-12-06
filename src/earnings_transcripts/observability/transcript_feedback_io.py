"""Native files for owner-retained JSONL observations and atomic publications."""

from __future__ import annotations

import json
import os
import re
import tempfile

from pathlib import Path
from .runtime_scope import FEEDBACK_DIR_ENV, default_state_root, state_root
from typing import Any, Mapping


def read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    """Read complete records over the full journal, including after a torn line."""
    records: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return []
    return records


def matches_published_bytes(path: Path, expected: bytes) -> bool:
    """Compare the complete published content without a second full-size copy."""
    view = memoryview(expected)
    chunk = 64 * 1024
    with path.open("rb") as stream:
        for offset in range(0, len(view), chunk):
            if stream.read(chunk) != view[offset : offset + chunk]:
                return False
        return not stream.read(1)


def _safe_identity_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value) or "unnamed"


def identity_lock_path(pending_observations: Path | None) -> Path | None:
    """The shared writer lock for one identity, beside its pending store."""
    if pending_observations is None:
        return None
    return pending_observations.parent / (pending_observations.name + ".identity-lock")


def pending_paths(root: Path, run_id: str, attempt_id: str) -> tuple[Path, Path]:
    """The owner's durable pending observation/detail pair for one identity."""
    name = f"{_safe_identity_part(run_id)}--{_safe_identity_part(attempt_id)}.jsonl"
    observations = root / "pending" / name
    return observations, observations.with_name(observations.name + ".details.jsonl")


def inbox_path(environ: Mapping[str, str] | None = None) -> Path:
    """The public inbox ROOT consumes: ``RESEARCH_FEEDBACK_DIR`` or the default."""
    env = os.environ if environ is None else environ
    raw = env.get(FEEDBACK_DIR_ENV)
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    root = state_root(env)
    return (root if root is not None else default_state_root()) / "observations"


def encode_records(records: list[Mapping[str, Any]]) -> bytes:
    return b"".join(
        (
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        for record in records
    )


def write_atomic(path: Path, payload: bytes) -> None:
    """Same-directory temporary file, closed, then one atomic replace."""
    handle_fd, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp"
    )
    replaced = False
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
