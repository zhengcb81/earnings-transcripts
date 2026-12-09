"""D3 — hard kill of a real retrieval tree, cold recovery, idempotent zero-duplicate.

Sequence:

1. A real ``scraper`` subprocess starts a two-period batch. The loopback
   provider serves period Q1, then commits headers for Q2 and never sends its
   body (the worker blocks on a real socket read).
2. The test snapshots the live descendant process tree and terminates it the way
   an operator or CI timeout would (``taskkill /F /T`` on Windows,
   ``killpg(SIGKILL)`` on POSIX). Every descendant must be gone.
3. The same task is then re-run cold against a now-healthy provider. The period
   that had already been stored must be reused with **zero** new body requests,
   its bytes must be unchanged, and the recovered period must be fetched exactly
   once — no duplicate originals.
4. A late worker whose workspace directory was deleted must not resurrect it:
   the worker writes with ``mkdir_parents=False`` and fails cleanly.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from tests.e2e import support
from tests.e2e.payloads import transcript_path
from tests.e2e.world import World

TICKER = "ACME"
YEAR = 2026
FIRST, SECOND = 1, 2


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_d3_hard_kill_then_cold_recovery_is_idempotent(world: World) -> None:
    q1_path = transcript_path(TICKER, YEAR, FIRST)
    q2_path = transcript_path(TICKER, YEAR, SECOND)
    world.serve_transcripts(TICKER, [(YEAR, FIRST), (YEAR, SECOND)])
    world.provider.set_fault(q2_path, "stall")

    proc = world.spawn_retrieval(
        "--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}"
    )
    try:
        assert world.provider.wait_for_event("stall", q2_path, timeout=180), (
            f"the second period never blocked; requests={world.provider.requests}"
        )

        # The first period is already durable before the kill.
        first_original = world.original(TICKER, YEAR, FIRST)
        assert first_original.is_file(), "the first period was not stored before the stall"
        first_bytes = first_original.read_bytes()
        first_sha = _sha(first_original)
        assert not world.original(TICKER, YEAR, SECOND).exists()

        # Snapshot the real process tree, then kill it as a hard stop would.
        tree = support.process_tree_pids(proc.pid)
        descendants = tree - {proc.pid}
        assert descendants, "no live retrieval worker descendant was observed to kill"

        support.kill_process_tree(proc.pid)
        survivors = support.wait_for_dead([proc.pid, *sorted(descendants)], timeout=60.0)
        assert survivors == [], f"descendant processes survived the kill: {survivors}"
    finally:
        world.provider.release_stalls()
        try:
            proc.communicate(timeout=60)
        except (OSError, ValueError):
            support.kill_process_tree(proc.pid)

    assert proc.returncode != 0, "the killed batch must not report success"
    assert first_original.read_bytes() == first_bytes
    assert not world.original(TICKER, YEAR, SECOND).exists()

    # A hard kill cannot clean its own worker workspace; that residue is
    # expected and is exactly what the recovery run must not amplify.
    workspaces_after_kill = set(world.worker_root.iterdir())

    # ── cold recovery against the same task ─────────────────────────────
    world.provider.set_fault(q2_path, None)
    world.provider.reset_requests()
    recovery = world.retrieval(
        "--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}"
    )
    assert recovery.returncode == 0, recovery.stdout + recovery.stderr

    # Already-completed work incurs zero new body requests and no byte change.
    assert world.provider.count(q1_path) == 0, (
        f"cold recovery re-downloaded the stored period: {world.provider.requests}"
    )
    assert world.original(TICKER, YEAR, FIRST).read_bytes() == first_bytes
    assert _sha(world.original(TICKER, YEAR, FIRST)) == first_sha

    # The interrupted period is recovered exactly once.
    assert world.provider.count(q2_path) == 1, world.provider.requests
    second_original = world.original(TICKER, YEAR, SECOND)
    assert second_original.is_file(), recovery.stdout + recovery.stderr
    assert world.receipt(TICKER, YEAR, SECOND).is_file()

    # Exactly one original per period: no duplicates, no shadow copies.
    stored = sorted(
        path.name
        for path in (world.transcripts / TICKER).glob("*_earnings_call.txt")
    )
    assert stored == [
        f"{TICKER}_Q{FIRST}_{YEAR}_earnings_call.txt",
        f"{TICKER}_Q{SECOND}_{YEAR}_earnings_call.txt",
    ], stored

    manifest = world.manifest_document()
    statuses = {entry["fiscal_period"]: entry["status"] for entry in manifest["entries"]}
    assert statuses == {f"{YEAR}-Q{FIRST}": "reused", f"{YEAR}-Q{SECOND}": "fetched"}, statuses
    assert manifest["budget"]["output_bytes_used"] > 0

    # The recovery run reaped every worker workspace it created itself.
    assert set(world.worker_root.iterdir()) == workspaces_after_kill, (
        "the recovery run leaked a worker workspace: "
        f"{set(world.worker_root.iterdir()) - workspaces_after_kill}"
    )


def test_d3_late_worker_never_resurrects_a_deleted_workspace(world: World) -> None:
    """A worker writing into a deleted workspace fails without recreating it."""
    ghost = world.worker_root / "deleted-workspace"
    ghost.mkdir()
    request = ghost / "request.json"
    request.write_text(json.dumps({"schema": "invalid"}), encoding="utf-8")
    ghost_rm = ghost
    for entry in sorted(ghost_rm.rglob("*"), reverse=True):
        entry.unlink()
    ghost_rm.rmdir()
    assert not ghost_rm.exists()

    result = support.run(
        [sys.executable, "-B", str(support.REPO_ROOT / "retrieval_worker.py"), str(request)],
        env=world.env,
        timeout=120,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert not ghost_rm.exists(), (
        "a late worker recreated its deleted workspace instead of writing with mkdir_parents=False"
    )
