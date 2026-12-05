"""ET-G06：细粒度目标锁取代根目录单锁 ``.instance.lock``。

旧版在输出根放一把 0 等待的单实例锁：抓 AAPL 时同时抓 NVDA 会直接退出码 2，
即使两者没有任何共享目标。新版按目标（``provider``/``ticker``、翻译缓存等具体
目标文件）加锁，带短退避等待；同一目标仍互斥，崩溃由内核锁释放，残留的持有者
PID 会被识别并清理。这里固定：跨目标立即通过、同目标受保护、退避能等到短暂
持有者、死 PID 被清理，且真实批次子进程同样成立。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from src.earnings_transcripts.observability import transcript_feedback as feedback
from src.earnings_transcripts.storage.cache import JsonCache
from src.earnings_transcripts.storage.lock import (
    ScopedLocks,
    SingleInstanceLock,
    pid_alive,
    scope_lock_path,
)
from tests.test_f4_batch_replay import (
    batch_spec,
    delivered,
    detail_for,
    fmp_json,
    gets,
    make_env,
    new_case,
    short_root,  # noqa: F401 - pytest fixture reused from the batch harness
)
from tests.test_transcript_api import fmp_payload

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: The real ``scraper.py`` batch through its existing private seams, with one
#: explicit company so the case can name any ticker (AAPL / NVDA).
DRIVER = (
    "import json; import sys\n"
    "from tests.batch_app_fixture import run_batch_with_fixtures\n"
    "from tests.worker_fixture import fixture_worker\n"
    "from tests.test_f4_batch_replay import BATCH_LAUNCHER\n"
    "from src.earnings_transcripts.providers.transcript_api import ProviderSettings\n"
    "ticker = sys.argv[4]\n"
    "code = run_batch_with_fixtures(\n"
    "    sys.argv[5:],\n"
    "    _companies=[{'ticker': ticker, 'name_en': ticker, 'name_cn': ticker,"
    " 'exchange': 'nasdaq'}],\n"
    "    _provider_settings=ProviderSettings(),\n"
    "    _launch_worker=fixture_worker(BATCH_LAUNCHER, json.loads(sys.argv[1])),\n"
    "    _retrieval_temp_root=sys.argv[2],\n"
    ")\n"
    "raise SystemExit(code)\n"
)


def run_scoped(case: Path, ticker: str, spec: dict, *, timeout: float = 240):
    output = case / "out"
    argv = [
        "--source", "fmp", "--periods", "2025Q4,2026Q1", "--output", str(output),
    ]
    return subprocess.run(
        [PYTHON, "-B", "-c", DRIVER, json.dumps(spec), str(case / "rt"), "default", ticker, *argv],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        creationflags=NO_CONSOLE,
        env=make_env(case),
        cwd=str(ROOT),
        timeout=timeout,
        check=False,
    )


def periods_for(ticker: str, **dates: str) -> dict:
    return {
        "2025-Q4": fmp_json(fmp_payload(symbol=ticker, period="Q4", year=2025,
                                        date=dates.get("q4", "2025-11-20"))),
        "2026-Q1": fmp_json(fmp_payload(symbol=ticker, period="Q1", year=2026,
                                        date=dates.get("q1", "2026-04-22"))),
    }


def scope_case_lock(case: Path, *scope: object) -> SingleInstanceLock:
    return SingleInstanceLock(scope_lock_path(case / "out" / ".instance.lock", *scope))


# ── 目标粒度：位置与互斥 ───────────────────────────────────────


def test_each_target_gets_its_own_lock_file(tmp_path):
    base = tmp_path / ".instance.lock"
    aapl = scope_lock_path(base, "scraper", "fmp", "AAPL")
    nvda = scope_lock_path(base, "scraper", "fmp", "NVDA")
    assert aapl != nvda
    assert aapl.parent == nvda.parent == tmp_path / ".instance-locks"
    assert aapl == scope_lock_path(base, "scraper", "fmp", "AAPL")


def test_a_held_target_never_delays_another_target(tmp_path):
    locks = ScopedLocks(tmp_path / ".instance.lock", wait_seconds=5.0)
    try:
        assert locks.acquire("scraper", "fmp", "AAPL")[0] is True
        started = time.monotonic()
        assert locks.acquire("scraper", "fmp", "NVDA")[0] is True
        assert time.monotonic() - started < 0.5
    finally:
        locks.release_all()


def test_the_same_target_is_still_refused_with_its_holder(tmp_path):
    path = scope_lock_path(tmp_path / ".instance.lock", "scraper", "fmp", "AAPL")
    first = SingleInstanceLock(path)
    assert first.acquire()[0] is True
    try:
        ok, holder = SingleInstanceLock(path).acquire()
        assert ok is False
        assert f"pid={os.getpid()}" in holder
    finally:
        first.release()


def test_a_short_holder_is_waited_out_by_the_backoff(tmp_path):
    path = tmp_path / "waited.lock"
    holder = SingleInstanceLock(path)
    assert holder.acquire()[0] is True
    threading.Thread(target=lambda: (time.sleep(0.15), holder.release()), daemon=True).start()
    waiter = SingleInstanceLock(path, wait_seconds=5.0, poll_seconds=0.02)
    started = time.monotonic()
    ok, _ = waiter.acquire()
    try:
        assert ok is True
        assert time.monotonic() - started >= 0.1
    finally:
        waiter.release()


def test_a_dead_holder_pid_is_reported_and_cleared(tmp_path):
    path = tmp_path / "stale.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" + b"pid=999999 started=2020-01-01T00:00:00")
    lock = SingleInstanceLock(path)
    try:
        assert lock.acquire()[0] is True
        # Read past the locked byte: Windows mandatory locks refuse byte 0.
        with open(path, "rb") as handle:
            handle.seek(1)
            info = handle.read().decode("utf-8", "ignore")
        assert f"pid={os.getpid()}" in info
        assert "999999" not in info
    finally:
        lock.release()


def test_pid_liveness_only_tells_running_from_gone():
    assert pid_alive(os.getpid()) is True
    assert pid_alive(2**31 - 2) is False
    assert pid_alive(0) is False


# ── 缓存是另一个具体目标文件 ───────────────────────────────────


def test_json_cache_save_merges_a_concurrent_entry_and_replaces_atomically(tmp_path):
    """A stale in-memory snapshot must not overwrite the other writer's entry."""
    cache_path = tmp_path / ".translate_cache.json"
    cache = JsonCache(cache_path)          # opened before the concurrent writer landed
    cache.set("ours", "translated")
    cache_path.write_text(json.dumps({"theirs": "translated elsewhere"}), encoding="utf-8")

    cache.save()

    assert json.loads(cache_path.read_text(encoding="utf-8")) == {
        "theirs": "translated elsewhere",
        "ours": "translated",
    }
    # The atomic replace leaves no half-written temporary behind.
    assert sorted(path.name for path in tmp_path.iterdir()) == [".translate_cache.json"]


def test_a_torn_cache_file_never_leaves_an_unreadable_file_behind(tmp_path):
    """A half-written file from another writer is replaced by a valid document."""
    cache_path = tmp_path / ".translate_cache.json"
    cache_path.write_text('{"kept": "ok", "half":', encoding="utf-8")
    cache = JsonCache(cache_path)
    assert len(cache) == 0
    cache.set("ours", "translated")

    cache.save()

    assert json.loads(cache_path.read_text(encoding="utf-8")) == {"ours": "translated"}


def test_translate_cache_save_keeps_a_concurrent_entry(tmp_path):
    from src.earnings_transcripts.cli import translate_cli

    locks = ScopedLocks(tmp_path / ".instance.lock")
    cache_path = tmp_path / ".translate_cache.json"
    # This run opened the cache before the concurrent writer landed its entry.
    cache = JsonCache(cache_path)
    cache.set("ours", "translated")
    cache_path.write_text(json.dumps({"theirs": "translated elsewhere"}), encoding="utf-8")
    try:
        translate_cli._save_cache(locks, cache, cache_path)
    finally:
        locks.release_all()
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert saved == {"theirs": "translated elsewhere", "ours": "translated"}


# ── 批次翻译与独立 translate 共用同一个 ticker 目标 ─────────────


def _batch_cfg(tmp_path):
    return {
        "paths": {
            "base_dir": str(tmp_path),
            "transcripts_dir": "transcripts",
            "lock_file": ".instance.lock",
            "translate_cache": ".translate_cache.json",
        },
    }


def _seed_english(fn, ticker):
    path = fn.english_path(ticker, "Q2 2026")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"{'=' * 70}\nEarnings Call Transcript\nURL: https://example.invalid/{ticker}\n"
        f"{'=' * 70}\n\nOperator: welcome to the call.\n",
        encoding="utf-8",
    )
    return path


def test_batch_translation_shares_the_per_ticker_target_with_the_cli(tmp_path, monkeypatch):
    """ET-G06: the batch's --translate and translate.py never write one ticker twice."""
    from types import SimpleNamespace

    from src.earnings_transcripts.runtime import transcript_batch_translation as batch
    from src.earnings_transcripts.storage.naming import FileNaming

    cfg = _batch_cfg(tmp_path)
    fn = FileNaming(cfg)
    monkeypatch.setattr(
        batch, "TranslatorFactory", SimpleNamespace(create=lambda cfg, backend: SimpleNamespace(name="stub")),
    )
    monkeypatch.setattr(
        batch, "translate_paragraphs",
        lambda paragraphs, cache, translator, cfg, log: [f"[zh] {text}" for text in paragraphs],
    )

    held = SingleInstanceLock(scope_lock_path(tmp_path / ".instance.lock", "translate", "AAPL"))
    assert held.acquire()[0] is True
    try:
        locked_english = _seed_english(fn, "AAPL")
        assert batch.translate_after_download(cfg, fn, locked_english) is None
        assert not fn.english_to_bilingual(locked_english).exists()
    finally:
        held.release()

    other_english = _seed_english(fn, "NVDA")
    written = batch.translate_after_download(cfg, fn, other_english)
    assert written is not None and written.exists()
    assert json.loads(written.read_text(encoding="utf-8"))["pairs"]


def test_a_bilingual_file_is_never_written_half_way(tmp_path, monkeypatch):
    """The batch writes the bilingual through one atomic replace."""
    from types import SimpleNamespace

    from src.earnings_transcripts.runtime import transcript_batch_translation as batch
    from src.earnings_transcripts.storage.naming import FileNaming

    cfg = _batch_cfg(tmp_path)
    fn = FileNaming(cfg)
    monkeypatch.setattr(
        batch, "TranslatorFactory", SimpleNamespace(create=lambda cfg, backend: SimpleNamespace(name="stub")),
    )
    monkeypatch.setattr(
        batch, "translate_paragraphs",
        lambda paragraphs, cache, translator, cfg, log: [f"[zh] {text}" for text in paragraphs],
    )
    english = _seed_english(fn, "MSFT")

    written = batch.translate_after_download(cfg, fn, english)

    assert written is not None
    assert json.loads(written.read_text(encoding="utf-8"))["pairs"]
    assert not [path for path in written.parent.iterdir() if path.name.endswith(".tmp")]


# ── 真实批次子进程：跨目标通过、同目标受保护 ───────────────────


def test_a_locked_ticker_does_not_block_another_ticker(short_root):  # noqa: F811
    """The card's regression: AAPL's lock is held, NVDA's fetch still succeeds."""
    case = new_case(short_root, "cross-target")
    calls = case / "calls.jsonl"
    held = scope_case_lock(case, "scraper", "fmp", "AAPL")
    assert held.acquire()[0] is True
    try:
        completed = run_scoped(
            case, "NVDA", batch_spec(periods=periods_for("NVDA"), calls_file=calls),
        )
    finally:
        held.release()
    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    assert len(gets(calls)) == 2
    assert b"target_lock_held" not in completed.stderr
    manifest = json.loads((case / "out" / "run_manifest.json").read_text(encoding="utf-8"))
    assert [entry["status"] for entry in manifest["entries"]] == ["fetched", "fetched"]
    assert {entry["ticker"] for entry in manifest["entries"]} == {"NVDA"}


def test_the_same_target_is_protected_and_the_rest_of_the_batch_continues(short_root):  # noqa: F811
    """Same key stays protected: no HTTP, an explicit refusal, a failing exit code."""
    case = new_case(short_root, "same-target")
    calls = case / "calls.jsonl"
    held = scope_case_lock(case, "scraper", "fmp", "MSFT")
    assert held.acquire()[0] is True
    try:
        completed = run_scoped(
            case, "MSFT", batch_spec(periods=periods_for("MSFT"), calls_file=calls),
        )
    finally:
        held.release()
    assert completed.returncode == 1
    assert b"target_lock_held" in completed.stderr
    assert gets(calls) == []
    rows, details = delivered(case)
    refusals = [row for row in rows if row["check_id"] == feedback.CHECK_INVOCATION_REFUSAL]
    assert len(refusals) == 1
    record = detail_for(details, refusals[0]["details_ref"])
    assert (record["entry"], record["refusal_code"]) == ("scraper", "target_lock_held")
    manifest = json.loads((case / "out" / "run_manifest.json").read_text(encoding="utf-8"))
    assert [(entry["ticker"], entry["status"], entry.get("error_code"))
            for entry in manifest["entries"]] == [("MSFT", "output_conflict", "target_lock_held")]
