"""Phase-4 hardening tests (ET-01, ET-02, ET-03).

Covers:
- ET-01: clean config.yaml (stable FMP URL, no MSFT-hardcoded keywords/examples),
  typed validated ETSettings, and SHA-256 translation cache keys with transparent
  legacy MD5 read fallback.
- ET-02: canonical storage/atomic_io.py (mkstemp + fsync + WinError {5, 32, 33}
  bounded retry + TOCTOU-free create_exclusive_bytes) across all unified sites.
- ET-03: canonical storage/json_io.py strict JSON / JSONL loaders across
  transcript_feedback_io, feedback_issue_cards, feedback_cli, and transcript_fmp.
"""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.earnings_transcripts import reader_assets  # noqa: E402
from src.earnings_transcripts.cli import feedback_cli  # noqa: E402
from src.earnings_transcripts.contracts.config_schema import (  # noqa: E402
    ETSettings,
    FMPSettings,
    FoolSettings,
    LLMBackendSettings,
    ParserSettings,
    TranslateSettings,
)
from src.earnings_transcripts.contracts.retrieval_budget import BatchBudget  # noqa: E402
from src.earnings_transcripts.observability import transcript_feedback_io  # noqa: E402
from src.earnings_transcripts.providers import transcript_fmp  # noqa: E402
from src.earnings_transcripts.providers.transcript_provider_transport import _ProviderFailure  # noqa: E402
from src.earnings_transcripts.providers.translator import (  # noqa: E402
    legacy_md5_text_hash,
    text_hash,
    translate_paragraphs,
)
from src.earnings_transcripts.runtime import transcript_batch_originals, worker  # noqa: E402
from src.earnings_transcripts.storage import atomic_io, json_io  # noqa: E402
from src.earnings_transcripts.storage.cache import JsonCache  # noqa: E402
from src.earnings_transcripts.storage.config import load_config, load_settings  # noqa: E402
from src.earnings_transcripts.storage.naming import FileNaming  # noqa: E402
from src.earnings_transcripts.storage.parser import LineClassifier  # noqa: E402


def _make_winerror(code: int, message: str = "transient lock") -> PermissionError:
    err = PermissionError(errno.EACCES, message)
    setattr(err, "winerror", code)
    return err


# ── ET-01: Config cleanup, typed ETSettings, and SHA-256 cache key ──


def test_config_yaml_uses_fmp_stable_and_removes_msft_hardcoding() -> None:
    raw_cfg = load_config()
    settings = load_settings()

    assert isinstance(raw_cfg, dict)
    assert isinstance(settings, ETSettings)
    assert "/api/v3" not in raw_cfg["fmp"]["base_url"]
    assert "/api/v3" not in raw_cfg["fmp"]["endpoint"]
    assert settings.fmp.transcript_url == "https://financialmodelingprep.com/stable/earning-call-transcript"
    assert transcript_fmp.FMP_TRANSCRIPT_URL == settings.fmp.transcript_url

    prompt = raw_cfg["translate"]["system_prompt"]
    for msft_product in ("Azure", "Copilot", "GitHub", "LinkedIn"):
        assert msft_product not in prompt

    removed_keywords = {
        "More Personal",
        "Intelligent Cloud",
        "Productivity",
        "AI Business",
        "Copilot",
        "GitHub",
        "Fabric",
        "Azure",
        "Dynamics",
        "LinkedIn",
        "Windows",
        "Search",
        "Gaming",
    }
    configured_keywords = set(settings.parser.header_keywords)
    assert configured_keywords.isdisjoint(removed_keywords)
    assert {"Revenue", "Operating", "Guidance", "Q&A", "Call participants"} <= configured_keywords

    for input_cfg in (raw_cfg, settings, settings.parser):
        classifier = LineClassifier(input_cfg)
        assert classifier.classify("Revenue-- $82.9 billion") == "header"
        assert classifier.classify("Q&A Session") == "header"
        assert classifier.classify("Chairman and CEO — Alex Smith") == "participant"
        assert classifier.classify("Regular narrative paragraph about operations.") == "body"


def test_et_settings_validates_fmp_llm_and_parser_fields() -> None:
    with pytest.raises(ValueError, match="/api/v3"):
        FMPSettings(base_url="https://financialmodelingprep.com/api/v3")

    with pytest.raises(ValueError, match="obsolete"):
        FMPSettings(endpoint="/api/v3/earning_call_transcript/MSFT")

    with pytest.raises(ValueError, match="host"):
        FMPSettings(base_url="https://evil.example.com")

    with pytest.raises(ValueError, match="https"):
        FMPSettings(base_url="http://financialmodelingprep.com")

    with pytest.raises(ValueError, match="query"):
        FMPSettings(base_url="https://financialmodelingprep.com?apikey=bad")

    with pytest.raises(ValueError, match="params"):
        FMPSettings(base_url="https://financialmodelingprep.com/stable;p=1")

    with pytest.raises(ValueError, match=r"\.\."):
        FMPSettings(base_url="https://financialmodelingprep.com/stable/../v3")

    with pytest.raises(ValueError, match="port"):
        FMPSettings(base_url="https://financialmodelingprep.com:notaport")

    with pytest.raises(ValueError, match="port"):
        FMPSettings(base_url="https://financialmodelingprep.com:99999")

    with pytest.raises(ValueError, match="host"):
        FoolSettings(quote_url="https://www.fool.com:8443/quote/{exchange}/{ticker}/")

    with pytest.raises(ValueError, match="port"):
        LLMBackendSettings(
            name="mimo",
            base_url="https://example.com:99999/v1",
            model="mimo-v2.5-pro",
        )

    # Reader template also has zero leftover MSFT segment keywords.
    reader_html = (Path(reader_assets.__file__).parent / "index.html").read_text(encoding="utf-8")
    for msft_segment in ("More Personal", "Intelligent Cloud", "Productivity", "AI Business"):
        assert msft_segment not in reader_html

    with pytest.raises(ValueError, match="request_timeout"):
        FMPSettings(request_timeout=0)

    with pytest.raises(ValueError, match="request_timeout"):
        FMPSettings(request_timeout=math.nan)

    with pytest.raises(ValueError, match="request_timeout"):
        FMPSettings(request_timeout=True)

    with pytest.raises(ValueError, match="user_prompt_template"):
        LLMBackendSettings(
            name="mimo",
            base_url="https://example.com/v1",
            model="mimo-v2.5-pro",
            user_prompt_template="missing placeholder",
        )

    with pytest.raises(ValueError, match="temperature"):
        LLMBackendSettings(
            name="mimo",
            base_url="https://example.com/v1",
            model="mimo-v2.5-pro",
            temperature=3.0,
        )

    with pytest.raises(ValueError, match="hash_length"):
        TranslateSettings(hash_length=65)

    with pytest.raises(ValueError, match="hash_length"):
        TranslateSettings(hash_length=0)

    with pytest.raises(ValueError, match="separator_char"):
        ParserSettings(separator_char="==")

    # Full default mapping stays valid when optional sections are omitted.
    minimal = ETSettings.from_mapping({})
    assert minimal.fmp.transcript_url == "https://financialmodelingprep.com/stable/earning-call-transcript"
    assert minimal.translate.hash_length == 16
    assert minimal.parser.header_keywords == ()


def test_text_hash_is_sha256_with_transparent_legacy_md5_cache_fallback(tmp_path: Path) -> None:
    p_legacy = "Revenue increased 18% year over year to $10.5 billion."
    p_sha256 = "Operating margin expanded by 120 basis points."
    p_new = "Free cash flow reached a record high this quarter."

    expected_sha_legacy = hashlib.sha256(p_legacy.encode("utf-8")).hexdigest()[:16]
    expected_md5_legacy = hashlib.md5(p_legacy.encode("utf-8")).hexdigest()[:16]
    assert text_hash(p_legacy) == expected_sha_legacy
    assert text_hash(p_legacy) != expected_md5_legacy
    assert legacy_md5_text_hash(p_legacy) == expected_md5_legacy

    cache_path = tmp_path / ".translate_cache.json"
    cache = JsonCache(cache_path)
    cache.set(expected_md5_legacy, "旧MD5命中译文")
    cache.set(text_hash(p_sha256), "新SHA256命中译文")
    cache.save()

    reloaded = JsonCache(cache_path)
    calls: list[str] = []

    class RecordingTranslator:
        name = "mimo"

        def translate(self, text: str) -> str:
            calls.append(text)
            return f"ZH:{text}"

    cfg = {
        "translate": {"hash_length": 16, "min_paragraph_length": 5},
        "mimo": {"sleep_between_calls": 0.0, "cache_save_interval": 10},
    }
    translated = translate_paragraphs(
        [p_legacy, p_sha256, p_new], reloaded, RecordingTranslator(), cfg
    )

    assert translated == ["旧MD5命中译文", "新SHA256命中译文", f"ZH:{p_new}"]
    assert calls == [p_new]
    assert text_hash(p_new) in reloaded
    assert legacy_md5_text_hash(p_new) not in reloaded


# ── ET-02: Canonical atomic_io (WinError retry, fsync, exclusive create) ──


@pytest.mark.parametrize("winerror_code", [5, 32, 33])
def test_replace_with_windows_retry_succeeds_after_transient_winerrors(
    tmp_path: Path, winerror_code: int
) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    attempts = 0
    sleeps: list[float] = []
    real_replace = os.replace

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _make_winerror(winerror_code)
        real_replace(src, dst)

    atomic_io.atomic_write_bytes(
        target,
        b"updated",
        max_attempts=5,
        base_delay=0.01,
        replace_fn=flaky_replace,
        sleep_fn=sleeps.append,
    )

    assert attempts == 3
    assert sleeps == [0.01, 0.02]
    assert target.read_bytes() == b"updated"
    assert list(tmp_path.iterdir()) == [target]


def test_replace_with_windows_retry_exhausts_and_cleans_temp(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"original")
    attempts = 0
    sleeps: list[float] = []

    def always_locked(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        raise _make_winerror(32, "sharing violation")

    with pytest.raises(PermissionError):
        atomic_io.atomic_write_bytes(
            target,
            b"new",
            max_attempts=4,
            base_delay=0.01,
            replace_fn=always_locked,
            sleep_fn=sleeps.append,
        )

    assert attempts == 4
    assert sleeps == [0.01, 0.02, 0.04]
    assert target.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [target]


def test_replace_with_windows_retry_propagates_non_transient_immediately(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"original")
    sleeps: list[float] = []
    attempts = 0

    def disk_full(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    with pytest.raises(OSError):
        atomic_io.atomic_write_bytes(
            target,
            b"new",
            max_attempts=5,
            replace_fn=disk_full,
            sleep_fn=sleeps.append,
        )

    assert attempts == 1
    assert sleeps == []
    assert target.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [target]


def test_replace_with_windows_retry_fails_fast_on_directory_winerror5_and_posix_eacces(
    tmp_path: Path,
) -> None:
    # (a) WinError 5 when dst is an existing real directory must fail immediately without sleeping.
    dir_target = tmp_path / "existing_dir"
    dir_target.mkdir()
    dir_attempts = 0
    dir_sleeps: list[float] = []

    def dir_access_denied(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal dir_attempts
        dir_attempts += 1
        raise _make_winerror(5, "Access is denied on directory target")

    with pytest.raises(PermissionError):
        atomic_io.atomic_write_bytes(
            dir_target,
            b"payload",
            max_attempts=5,
            replace_fn=dir_access_denied,
            sleep_fn=dir_sleeps.append,
        )
    assert dir_attempts == 1
    assert dir_sleeps == []
    assert dir_target.is_dir()
    assert list(tmp_path.iterdir()) == [dir_target]

    # (b) POSIX-style PermissionError(EACCES) without winerror must fail immediately without sleeping.
    file_target = tmp_path / "readonly.json"
    file_target.write_bytes(b"original")
    posix_attempts = 0
    posix_sleeps: list[float] = []

    def posix_eacces(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal posix_attempts
        posix_attempts += 1
        raise PermissionError(errno.EACCES, "Permission denied")

    with pytest.raises(PermissionError):
        atomic_io.atomic_write_bytes(
            file_target,
            b"updated",
            max_attempts=5,
            replace_fn=posix_eacces,
            sleep_fn=posix_sleeps.append,
        )
    assert posix_attempts == 1
    assert posix_sleeps == []
    assert file_target.read_bytes() == b"original"
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([dir_target.name, file_target.name])


def test_worker_diagnostic_and_feedback_io_do_not_create_missing_parent_dirs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_workdir = tmp_path / "removed-et-retrieval-dir"
    request_path = missing_workdir / "request.json"
    worker._write_error_diagnostic(request_path, "write", None, failure_code="deleted_workdir")
    assert not missing_workdir.exists()
    captured = capsys.readouterr()
    assert "ET worker diagnostic write failed:" in captured.err

    missing_feedback_dir = tmp_path / "missing-feedback-dir"
    with pytest.raises(FileNotFoundError):
        transcript_feedback_io.write_atomic(missing_feedback_dir / "obs.jsonl", b"{}\n")
    assert not missing_feedback_dir.exists()


def test_atomic_write_text_uses_fsync_and_unique_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "cache.json"
    fsync_calls: list[int] = []
    replace_sources: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_sources.append(Path(src).name)
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    atomic_io.atomic_write_text(target, '{"ok": true}', replace_fn=spy_replace)

    assert len(fsync_calls) == 1
    assert len(replace_sources) == 1
    assert replace_sources[0].startswith(".cache.json.tmp-")
    assert replace_sources[0].endswith(".tmp")
    assert target.read_text(encoding="utf-8") == '{"ok": true}'
    assert list(tmp_path.iterdir()) == [target]


def test_create_exclusive_bytes_prevents_overwrite_and_handles_toctou_race(tmp_path: Path) -> None:
    target = tmp_path / "ACME_Q1_2026_earnings_call.txt"
    assert atomic_io.create_exclusive_bytes(target, b"first-writer") is True
    assert target.read_bytes() == b"first-writer"
    assert list(tmp_path.iterdir()) == [target]

    # Second exclusive create must refuse without clobbering.
    assert atomic_io.create_exclusive_bytes(target, b"second-writer") is False
    assert target.read_bytes() == b"first-writer"
    assert list(tmp_path.iterdir()) == [target]

    # Simulated TOCTOU race: destination appears right before os.link runs.
    raced_target = tmp_path / "raced.txt"
    real_link = os.link

    def racing_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        Path(dst).write_bytes(b"winner-from-other-process")
        real_link(src, dst)

    assert atomic_io.create_exclusive_bytes(raced_target, b"loser", link_fn=racing_link) is False
    assert raced_target.read_bytes() == b"winner-from-other-process"
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([target.name, raced_target.name])


def test_create_exclusive_bytes_fallback_when_hardlinks_unsupported(tmp_path: Path) -> None:
    target = tmp_path / "fallback.txt"

    def no_hardlinks(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError(errno.EXDEV, "hardlink unsupported")

    assert atomic_io.create_exclusive_bytes(target, b"payload", link_fn=no_hardlinks) is True
    assert target.read_bytes() == b"payload"
    assert atomic_io.create_exclusive_bytes(target, b"other", link_fn=no_hardlinks) is False
    assert target.read_bytes() == b"payload"
    assert list(tmp_path.iterdir()) == [target]

    # WinError 50 (ERROR_NOT_SUPPORTED) on SMB/exFAT/FAT32 must also fall back cleanly.
    win50_target = tmp_path / "fallback_win50.txt"

    def winerror_50(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        err = OSError(errno.EOPNOTSUPP, "request not supported")
        setattr(err, "winerror", 50)
        raise err

    assert atomic_io.create_exclusive_bytes(win50_target, b"win50", link_fn=winerror_50) is True
    assert win50_target.read_bytes() == b"win50"
    assert atomic_io.create_exclusive_bytes(win50_target, b"other", link_fn=winerror_50) is False
    assert win50_target.read_bytes() == b"win50"


def test_store_original_toctou_race_preserves_winner_and_reports_conflict_or_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config()
    cfg["paths"]["base_dir"] = str(tmp_path)
    fn = FileNaming(cfg)
    company = {"ticker": "ACME", "name_en": "Acme", "name_cn": "亚克力", "exchange": "nyse"}
    transcript = {
        "quarter": "Q2 2026",
        "content": "fresh transcript body",
        "url": "https://www.fool.com/earnings/call-transcripts/2026/05/01/acme-q2-2026/",
        "title": "Acme Q2 2026",
        "source": "motley_fool",
        "char_count": 21,
        "scraped_at": "2026-10-03",
    }
    out = tmp_path / "out"
    budget = BatchBudget(10, 60.0, 10 * 1024 * 1024, 10 * 1024 * 1024)
    real_link = os.link

    def inject_different_winner(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        Path(dst).write_text("different content from rival", encoding="utf-8")
        real_link(src, dst)

    monkeypatch.setattr(os, "link", inject_different_winner)
    status, saved_path = transcript_batch_originals._store_original(
        cfg, fn, company, transcript, out, budget
    )
    assert status == "output_conflict"
    assert saved_path.read_text(encoding="utf-8") == "different content from rival"
    assert list(out.rglob("*.tmp*")) == []


def test_worker_diagnostic_write_uses_unique_mkstemp_not_fixed_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_path = tmp_path / "request.json"
    request_path.write_bytes(b"{}")
    seen_sources: list[str] = []
    real_replace = os.replace

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        seen_sources.append(Path(src).name)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    worker._write_error_diagnostic(request_path, "bootstrap", None, failure_code="test_code")

    assert len(seen_sources) == 1
    assert seen_sources[0] != "worker_error.json.tmp"
    assert seen_sources[0].startswith(".worker_error.json.tmp-")
    assert (tmp_path / "worker_error.json").is_file()
    assert list(tmp_path.glob("*.tmp*")) == []


# ── ET-03: Consolidated strict JSON / JSONL loader ──


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": 1, "a": 2}',
        '{"outer": {"k": 1, "k": 2}}',
        '{"v": NaN}',
        '{"v": Infinity}',
        '{"v": -Infinity}',
        b'{"a": 1, "a": 2}',
        b'{"v": NaN}',
    ],
)
def test_loads_strict_json_rejects_duplicate_keys_and_non_finite_constants(
    raw: str | bytes,
) -> None:
    with pytest.raises(ValueError):
        json_io.loads_strict_json(raw)


def test_fmp_credential_checked_json_uses_strict_loader_and_detects_leak_before_duplicate() -> None:
    secret = "SUPER_SECRET_TEST_KEY"
    # Duplicate key without credential leak -> ValueError.
    with pytest.raises(ValueError, match="duplicate"):
        transcript_fmp._credential_checked_json(b'[{"a": 1, "a": 2}]', secret)
    # Non-finite constant -> ValueError.
    with pytest.raises(ValueError, match="non-finite"):
        transcript_fmp._credential_checked_json(b'[{"a": NaN}]', secret)
    # Credential leaked inside a duplicate key value -> credential leak error wins first.
    leaked = f'[{{"content": "ok", "content": "leaked {secret}"}}]'.encode("utf-8")
    with pytest.raises(_ProviderFailure) as exc_info:
        transcript_fmp._credential_checked_json(leaked, secret)
    assert exc_info.value.error_code == "provider_credentials_leaked"
    # Credential leaked in a LATER key after an EARLIER duplicate key -> leak STILL wins first.
    leaked_after_dup = (
        f'[{{"a": 1, "a": 2, "later": "leaked {secret}"}}]'.encode("utf-8")
    )
    with pytest.raises(_ProviderFailure) as exc_info_later:
        transcript_fmp._credential_checked_json(leaked_after_dup, secret)
    assert exc_info_later.value.error_code == "provider_credentials_leaked"


def test_read_jsonl_records_survives_oserror_during_stream_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jsonl_path = tmp_path / "locked.jsonl"
    jsonl_path.write_text('{"id": 1}\n{"id": 2}\n', encoding="utf-8")

    class FailingStream:
        def __init__(self, lines: list[str | bytes]) -> None:
            self._lines = list(lines)

        def __enter__(self) -> FailingStream:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def __iter__(self) -> FailingStream:
            return self

        def __next__(self) -> str | bytes:
            if self._lines:
                return self._lines.pop(0)
            raise _make_winerror(33, "byte range lock violation during read")

    real_open = Path.open

    def flaky_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self == jsonl_path:
            if "b" in mode:
                return FailingStream([b'{"id": 1}\n'])
            return FailingStream(['{"id": 1}\n'])
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    assert json_io.read_jsonl_records(jsonl_path, ignore_os_errors=True) == [{"id": 1}]
    assert json_io.read_jsonl_records(
        jsonl_path, ignore_os_errors=True, encoding_errors="strict"
    ) == [{"id": 1}]
    with pytest.raises(PermissionError):
        json_io.read_jsonl_records(jsonl_path, ignore_os_errors=False)
    with pytest.raises(PermissionError):
        json_io.read_jsonl_records(
            jsonl_path, ignore_os_errors=False, encoding_errors="strict"
        )


def test_read_jsonl_records_and_feedback_consumers_share_strict_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert transcript_feedback_io.read_jsonl_records is json_io.read_jsonl_records

    jsonl_path = tmp_path / "obs.jsonl"
    jsonl_path.write_text(
        '{"id": 1, "ok": true}\n'
        "\n"
        "{torn line\n"
        '{"dup": 1, "dup": 2}\n'
        '{"bad": NaN}\n'
        "[1, 2, 3]\n"
        '{"id": 2, "ok": true}\n',
        encoding="utf-8",
    )
    records = json_io.read_jsonl_records(jsonl_path)
    assert records == [{"id": 1, "ok": True}, {"id": 2, "ok": True}]
    assert json_io.damaged_jsonl_lines(jsonl_path) == [3, 4, 5]

    # feedback_cli directly rejects NaN and duplicate keys on stdin and skips them in sidecars.
    assert list(feedback_cli._rows(jsonl_path)) == records
    monkeypatch.setenv("RESEARCH_FEEDBACK_STATE_ROOT", str(tmp_path / "state"))
    for bad_stdin in ('{"x": NaN}', '{"dup": 1, "dup": 2}'):
        monkeypatch.setattr(sys, "stdin", io.StringIO(bad_stdin))
        out_buf = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out_buf)
        rc = feedback_cli.main(
            ["--db", str(tmp_path / "owner.sqlite"), "--sidecar", str(jsonl_path), "reconcile"]
        )
        assert rc == 2
        assert json.loads(out_buf.getvalue()) == {
            "state": "unknown",
            "error_type": "ValueError",
        }

    # tools/feedback_issue_cards uses shared json_io without duplicating _read_jsonl.
    spec = importlib.util.spec_from_file_location(
        "et_feedback_issue_cards_p4", ROOT / "tools" / "feedback_issue_cards.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    assert not hasattr(module, "_read_jsonl")
    assert not hasattr(module, "_damaged_lines")
    summary: dict[str, Any] = module.import_observations(jsonl_path, cards_dir=tmp_path / "cards")
    assert summary["damaged_lines"] == [3, 4, 5]
