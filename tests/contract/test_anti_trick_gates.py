"""Local contract lock for anti_trick_gate_spec v2.0.0 manifest, CI contract, policy, and scan."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from quality.anti_trick_gate_spec.ci_contract import check_ci_contract
from quality.anti_trick_gate_spec.evidence import repo_coverage_findings, verify_manifest

ROOT = Path(__file__).resolve().parents[2]
_CREATE_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_spec_manifest_v2_matches_with_zero_drift() -> None:
    spec_dir = ROOT / "quality" / "anti_trick_gate_spec"
    errors = verify_manifest(spec_dir, expected_version="2.0.0")
    assert errors == (), f"spec_manifest drift detected: {errors}"


def test_ci_contract_is_valid() -> None:
    config = json.loads((ROOT / "ci_contract.json").read_text(encoding="utf-8-sig"))
    result = check_ci_contract(ROOT, config)
    assert result["valid"] is True, f"ci-contract errors: {result['errors']}"
    assert result["errors"] == []


def test_policy_v2_has_zero_repo_coverage_findings() -> None:
    policy = json.loads(
        (ROOT / "quality" / "test_policy.json").read_text(encoding="utf-8-sig")
    )
    assert policy["schema"] == "s6-test-policy/2"
    assert policy["required_platforms"] == ["linux", "windows"]
    findings = repo_coverage_findings(ROOT, policy, platforms=("linux", "windows"))
    assert findings == (), f"AT-12 v2 repo coverage findings: {findings}"


def test_strict_v2_static_scan_has_zero_slack_cycles_and_zero_rule_violations() -> None:
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "quality.source_checks", "--root", str(ROOT)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        creationflags=_CREATE_HIDDEN,
        cwd=str(ROOT),
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + "\n" + completed.stderr
    report = json.loads(completed.stdout)
    assert report["spec_version"] == "2.0.0"
    assert report["internal_import_edges"] > 0
    assert report["cycle_metrics"] == {
        "cycle_edge_count": 0,
        "cycle_node_count": 0,
        "scc_count": 0,
    }
    assert report["issues"] == []
    assert report["new_issues"] == []
    assert report["slack_findings"] == []
    assert report["unregistered_sources"] == []
    assert report["stale_baseline_sources"] == []
    assert report["cycle_metrics_mismatch"] is None
    assert report["zero_rule_violations"] == []
    assert report["omitted_existing_sources"] == []
