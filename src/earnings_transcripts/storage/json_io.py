"""Strict JSON and resilient JSONL loaders shared across ET layers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
from pathlib import Path
from typing import Any, TextIO


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON ``object_pairs_hook`` that rejects duplicate object keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def reject_non_finite_constant(value: str) -> Any:
    """JSON ``parse_constant`` hook that rejects NaN, Infinity, and -Infinity."""
    raise ValueError(f"non-finite JSON constant: {value}")


def loads_strict_json(
    raw: str | bytes | bytearray,
    *,
    on_pair: Callable[[str, Any], None] | None = None,
) -> Any:
    """Decode JSON strictly, rejecting duplicate object keys and non-finite constants.

    When ``on_pair`` is supplied, it is invoked for every ``(key, value)`` pair before
    duplicate-key rejection so security hooks (such as credential leak checks) inspect
    every raw field before duplicates can collapse.
    """
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8")
    else:
        text = raw

    if on_pair is None:
        pairs_hook: Callable[[list[tuple[str, Any]]], dict[str, Any]] = unique_json_object
    else:
        def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                on_pair(key, value)
                if key in result:
                    raise ValueError(f"duplicate JSON key: {key!r}")
                result[key] = value
            return result

    return json.loads(
        text,
        object_pairs_hook=pairs_hook,
        parse_constant=reject_non_finite_constant,
    )


def load_strict_json(stream: TextIO) -> Any:
    """Read and strictly decode one JSON document from a text stream."""
    return loads_strict_json(stream.read())


def iter_jsonl_records(
    path: Path,
    *,
    strict: bool = True,
    ignore_os_errors: bool = True,
    encoding_errors: str = "replace",
) -> Iterator[dict[str, Any]]:
    """Yield JSON object records from a JSONL file, surviving torn or damaged lines."""
    if encoding_errors == "strict":
        try:
            binary_stream = path.open("rb")
        except FileNotFoundError:
            return
        except OSError:
            if ignore_os_errors:
                return
            raise
        with binary_stream:
            for raw_bytes in binary_stream:
                if not raw_bytes.strip():
                    continue
                try:
                    record = loads_strict_json(raw_bytes) if strict else json.loads(raw_bytes)
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    yield record
        return

    try:
        text_stream = path.open(encoding="utf-8", errors=encoding_errors)
    except FileNotFoundError:
        return
    except OSError:
        if ignore_os_errors:
            return
        raise
    with text_stream:
        for line in text_stream:
            if not line.strip():
                continue
            try:
                record = loads_strict_json(line) if strict else json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                yield record


def read_jsonl_records(
    path: Path,
    *,
    strict: bool = True,
    ignore_os_errors: bool = True,
    encoding_errors: str = "replace",
) -> list[dict[str, Any]]:
    """Read complete JSON object records over a JSONL file, skipping torn lines."""
    return list(
        iter_jsonl_records(
            path,
            strict=strict,
            ignore_os_errors=ignore_os_errors,
            encoding_errors=encoding_errors,
        )
    )


def damaged_jsonl_lines(path: Path, *, strict: bool = True) -> list[int]:
    """Return 1-based line numbers of non-blank lines that fail JSON decoding."""
    if not path.is_file():
        return []
    damaged: list[int] = []
    with path.open(encoding="utf-8", errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                if strict:
                    loads_strict_json(line)
                else:
                    json.loads(line)
            except (ValueError, RecursionError):
                damaged.append(number)
    return damaged
