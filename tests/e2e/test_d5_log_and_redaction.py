"""D5 — dual read-only log directories, pure machine stdout, 32-vector redaction.

Three independent properties, all through real shipped entry points:

1. **Exit codes do not change** when both configured diagnostic sinks are
   unwritable (a read-only file occupies each log directory), driven by the
   canonical ``compliance_rollover.check_r05_dual_readonly_fault`` suite.
2. **The machine protocol stays pure**: with ``--report-usage`` the machine
   entry writes exactly one JSON result on stdout and exactly one JSON usage
   receipt on stderr even while every log write fails; without it, the same run
   still reports the log failure as a typed stderr diagnostic carrying the
   exception class name.
3. **No credential shape leaks**: all 32 canonical adversarial vectors are
   pushed through a real CLI refusal and must not appear in stdout, stderr or the
   owner's rotated runtime log.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from quality.anti_trick_gate_spec.compliance_redaction import (
    REDACTION_VECTORS,
    evaluate_redaction_compliance,
)
from quality.anti_trick_gate_spec.compliance_rollover import (
    check_r05_dual_readonly_fault,
)
from quality.anti_trick_gate_spec.fixtures import (
    create_readonly_dir_blocker,
    remove_readonly_dir_blocker,
)
from src.earnings_transcripts.observability.runtime_scope import redact_text
from tests.e2e import support
from tests.e2e.world import World

TICKER = "ACME"
YEAR, QUARTER = 2026, 1


def _corrupt_audit_corpus(base: Path) -> Path:
    """A real transcript root that makes the read-only audit fail (rc 1)."""
    target = base / "corrupt" / TICKER
    target.mkdir(parents=True)
    (target / f"{TICKER}_Q1_2026_earnings_call.txt").write_bytes(b"\xff\xfe not utf-8 at all")
    return base / "corrupt"


def _blocked_child_env(world: World, blocked: Path) -> dict[str, str]:
    blocker = create_readonly_dir_blocker(blocked)
    env = support.base_env(world.state, ET_CONFIG_PATH=str(world.config_path))
    env["RESEARCH_FEEDBACK_STATE_ROOT"] = str(blocker)
    env["RESEARCH_FEEDBACK_DIR"] = str(blocker)
    return env


def test_d5_exit_codes_survive_dual_readonly_log_directories(world: World) -> None:
    corrupt_root = _corrupt_audit_corpus(world.root)
    base_env = support.base_env(world.state, ET_CONFIG_PATH=str(world.config_path))
    base_env.update(
        RESEARCH_FEEDBACK_RUN_ID="d5-readonly-run",
        RESEARCH_FEEDBACK_ATTEMPT_ID="d5-readonly-attempt",
    )

    report = check_r05_dual_readonly_fault(
        [sys.executable, "-B", str(support.REPO_ROOT / "transcript_tool.py"), "--capabilities"],
        [
            sys.executable, "-B", str(support.REPO_ROOT / "transcript_audit.py"),
            "--root", str(corrupt_root),
        ],
        world.root / "readonly",
        primary_env_var="RESEARCH_FEEDBACK_STATE_ROOT",
        fallback_env_var="RESEARCH_FEEDBACK_DIR",
        base_env=base_env,
        cwd=support.REPO_ROOT,
        stderr_mode="human",
        timeout_s=180,
    )
    assert report["passed"] is True
    assert report["success_exit_code"] == 0
    assert report["failure_exit_code"] == 1


def test_d5_machine_stdout_and_stderr_stay_pure_under_failed_log_writes(world: World) -> None:
    world.provider.add_route("/stable/earning-call-transcript", b"[]", content_type="application/json")
    payload = "{ this is not valid ET request json }"

    baseline_env = support.base_env(world.state, ET_CONFIG_PATH=str(world.config_path))
    baseline = world.plain(
        "transcript_tool.py", "--request-stdin", "--report-usage",
        stdin_text=payload, env=baseline_env,
    )
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    baseline_result = json.loads(baseline.stdout)
    assert baseline_result["error_code"] == "invalid_json"

    blocked = world.root / "blocked-logs"
    env = _blocked_child_env(world, blocked)
    try:
        faulted = world.plain(
            "transcript_tool.py", "--request-stdin", "--report-usage",
            stdin_text=payload, env=env,
        )
    finally:
        remove_readonly_dir_blocker(blocked)

    assert faulted.returncode == baseline.returncode, (
        "a failed log write changed the machine exit code: "
        f"{baseline.returncode} -> {faulted.returncode}"
    )
    # stdout is still exactly one JSON document, byte-identical to the baseline.
    assert faulted.stdout == baseline.stdout, faulted.stdout
    assert faulted.stdout.count("\n") <= 1
    json.loads(faulted.stdout)

    # stderr is still exactly one JSON usage receipt (JSON stderr mode).
    receipt = json.loads(faulted.stderr)
    assert receipt["schema_version"] == "earnings-retrieval-usage/1"
    assert receipt["usage_complete"] is True
    assert receipt["usage"]["requests_used"] == 0
    assert faulted.stderr.count("\n") <= 1


def test_d5_human_stderr_reports_the_typed_log_failure(world: World) -> None:
    """Without JSON stderr the failed log write surfaces as a typed warning."""
    payload = "{ not valid json }"
    blocked = world.root / "blocked-human-logs"
    env = _blocked_child_env(world, blocked)
    try:
        faulted = world.plain(
            "transcript_tool.py", "--request-stdin", stdin_text=payload, env=env
        )
    finally:
        remove_readonly_dir_blocker(blocked)

    assert faulted.returncode == 0, faulted.stdout + faulted.stderr
    json.loads(faulted.stdout)  # machine stdout is still one clean JSON document
    assert faulted.stderr.strip(), "the failed log write produced no diagnostic at all"
    assert "warning:" in faulted.stderr, faulted.stderr
    assert any(
        kind in faulted.stderr
        for kind in ("et_log_write_failed", "et_log_setup_failed", "et_log_root_unavailable")
    ), faulted.stderr
    # The diagnostic keeps the exception class name in parentheses.
    assert "(" in faulted.stderr and ")" in faulted.stderr, faulted.stderr


def test_d5_all_32_credential_vectors_stay_out_of_every_owned_surface(world: World) -> None:
    """All canonical adversarial vectors, pushed through one real CLI refusal."""
    assert len(REDACTION_VECTORS) == 32
    forbidden = sorted({value for vector in REDACTION_VECTORS for value in vector.forbidden_substrings})
    assert forbidden

    probe = "\n".join(vector.sample for vector in REDACTION_VECTORS)
    result = world.plain("scraper.py", probe)

    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stdout == "", f"refusal wrote to machine stdout: {result.stdout[:200]}"

    surfaces = {"stderr": result.stderr}
    logs = world.state / "logs"
    if logs.is_dir():
        surfaces["runtime_log"] = "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(logs.glob("*"))
            if path.is_file()
        )
    for name, text in surfaces.items():
        leaked = [value for value in forbidden if value in text]
        assert leaked == [], f"{name} leaked credential shapes: {leaked[:3]}"

    # The refusal is still recorded with its entry/stage identity.
    records = support.runtime_error_records(world.state)
    refusals = [record for record in records if record["event"] == "invocation_refusal"]
    assert refusals, records
    assert refusals[-1]["facts"]["entry"] == "scraper"
    assert refusals[-1]["facts"]["refusal_code"] == "invalid_cli_arguments"


def test_d5_canonical_redaction_suite_agrees_with_the_shipped_redactor() -> None:
    """The 32-vector suite and its 4 benign controls hold for the shipped redactor."""
    report = evaluate_redaction_compliance(redact_text)
    assert report.passed is True, report
    assert report.total_vectors == 32
    assert report.passed_vectors == 32
    assert report.total_benign == 4
    assert report.passed_benign == 4
