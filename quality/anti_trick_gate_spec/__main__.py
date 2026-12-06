"""CLI for the standard-library S6 reference implementation (spec v2.0.0)."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from . import SPEC_VERSION
from .ci_contract import check_ci_contract
from .evidence import (
    _CANONICAL_SOURCE,
    _parse_policy,
    baseline,
    baseline_diff_errors,
    changed_inventory,
    compare,
    coverage,
    cycle_metrics_mismatch,
    generate_manifest,
    renamed_waivers,
    repo_coverage_findings,
    review_errors,
    slack,
    stale_sources,
    test_records_v2,
    unregistered_sources,
    verify_manifest,
    zero_rule_violations,
)
from .static_scan import scan


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read JSON evidence: {type(error).__name__}") from error


def _emit(value):
    print(json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2))


def _scan(args):
    root = args.root.resolve(strict=True)
    zero_rules = getattr(args, "zero_rule", []) or []
    result = scan(
        root,
        args.source,
        args.storage,
        args.machine_entry,
        args.log_context,
        pyproject=args.pyproject,
        log_sinks=args.log_sink,
        log_writer_bools=args.log_writer_bool,
        bootstrap_fns=args.bootstrap_fn,
        legacy_entry_allowlist=args.legacy_entry_allowlist,
        root_logger=args.root_logger or None,
        allow_zero_internal_edges=args.allow_zero_internal_edges,
        enforce_entrypoints="AT-14" in zero_rules,
        ruleset=args.ruleset,
    )
    recorded = baseline(result)
    if args.command == "baseline":
        _emit(recorded)
        return 0

    slack_items: tuple[dict, ...] = ()
    unreg: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    cm_mismatch: dict | None = None

    if args.no_slack and not args.baseline:
        raise ValueError("--no-slack requires --baseline")

    if args.baseline:
        before = _read(args.baseline)
        new = compare(recorded, before) + renamed_waivers(recorded, before)
        omitted = changed_inventory(result, before, root)
        if args.no_slack:
            slack_items = slack(recorded, before)
            unreg = unregistered_sources(result, before)
            stale = stale_sources(result, before)
            cm_mismatch = cycle_metrics_mismatch(recorded, before)
    else:
        new, omitted = result.findings, ()

    zero_hits = zero_rule_violations(result.findings, zero_rules) if zero_rules else ()

    _emit({
        "spec_version": SPEC_VERSION,
        "scope": "source_ast",
        "source_files": result.files,
        "internal_import_edges": result.internal_import_edges,
        "cycle_metrics": result.cycle_metrics,
        "issues": [asdict(item) for item in result.findings],
        "new_issues": [asdict(item) for item in new],
        "slack_findings": list(slack_items),
        "unregistered_sources": list(unreg),
        "stale_baseline_sources": list(stale),
        "cycle_metrics_mismatch": cm_mismatch,
        "zero_rule_violations": [asdict(item) for item in zero_hits],
        "omitted_existing_sources": omitted,
        "metrics_only_at_09": result.metrics,
        "cycles": result.cycles,
        "ci_execution_evidence": "run the separate coverage command",
    })
    failed = (
        (args.strict and bool(new or omitted))
        or (args.no_slack and bool(slack_items or unreg or stale or cm_mismatch))
        or bool(zero_hits)
    )
    return int(failed)


def _baseline_diff(args):
    old_doc = _read(args.old)
    new_doc = _read(args.new)
    root = args.root.resolve(strict=True) if args.root is not None else None
    errors = baseline_diff_errors(old_doc, new_doc, root=root)
    _emit({
        "valid": not errors,
        "errors": list(errors),
        "old_cycle_metrics": old_doc.get("cycle_metrics"),
        "new_cycle_metrics": new_doc.get("cycle_metrics"),
    })
    return int(bool(errors))


def _generate_manifest(args):
    spec_dir = args.spec_dir.resolve(strict=True)
    doc = generate_manifest(
        spec_dir,
        spec_version=args.version,
        canonical_source=args.canonical_source,
    )
    output_path = args.output.resolve() if args.output is not None else (spec_dir / "spec_manifest.json")
    payload = json.dumps(doc, ensure_ascii=True, indent=2, sort_keys=False) + "\n"
    output_path.write_bytes(payload.encode("utf-8"))
    _emit({
        "generated": True,
        "manifest_path": str(output_path),
        "spec_version": doc["spec_version"],
        "file_count": len(doc["files"]),
    })
    return 0


def _verify_manifest(args):
    errors = verify_manifest(
        args.spec_dir,
        expected_version=args.expected_version,
        manifest_path=args.manifest,
    )
    _emit({
        "valid": not errors,
        "expected_version": args.expected_version,
        "errors": list(errors),
    })
    return int(bool(errors))


def _coverage(args):
    policy = _read(args.policy)
    parsed_policy = _parse_policy(policy)
    required = sorted(set(args.platform) | set(parsed_policy["required_platforms"]))
    if not required:
        raise ValueError("coverage requires at least one --platform or policy required_platforms")
    expected, executed, runtime_skips = test_records_v2(
        args.revision, [_read(path) for path in args.evidence], policy
    )
    findings = coverage(expected, executed, required=required)
    extra = repo_coverage_findings(
        args.repo_root,
        policy,
        runtime_skips=runtime_skips,
        platforms=tuple(required),
    )
    all_findings = (*findings, *extra)
    _emit({
        "scope": "pytest_execution",
        "revision": args.revision,
        "collected_by_platform": {key: len(value) for key, value in expected.items()},
        "runtime_skips_by_platform": runtime_skips,
        "issues": [asdict(item) for item in all_findings],
    })
    return int(bool(all_findings))


def _ci_contract(args):
    config = _read(args.config)
    result = check_ci_contract(args.root, config)
    _emit(result)
    return int(not result["valid"])


def _review(args):
    receipt = _read(args.document)
    evidence = _read(args.gate_evidence) if args.gate_evidence is not None else None
    ledger = args.gate_ledger.read_text(encoding="utf-8-sig") if args.gate_ledger is not None else None
    problems = review_errors(
        receipt,
        args.revision,
        root=args.root,
        gate_evidence=evidence,
        gate_ledger=ledger,
    )
    _emit({"valid": not problems, "errors": problems})
    return int(bool(problems))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    choices = parser.add_subparsers(dest="command", required=True)

    for name in ("scan", "baseline"):
        command = choices.add_parser(name)
        command.add_argument("--root", type=Path, default=Path.cwd())
        command.add_argument("--source", action="append", required=True, help="Repository-relative Python source directory or file")
        command.add_argument("--storage", action="append", default=[], help="Repository-relative path of an existing storage owner")
        command.add_argument("--machine-entry", action="append", default=[], help="Source file whose stdout is a machine protocol")
        command.add_argument("--log-context", action="append", default=[], help="Qualified path:name of a logging-only ContextVar")
        command.add_argument("--pyproject", type=Path, default=None, help="Path to pyproject.toml for package-dir and scripts parsing")
        command.add_argument("--log-sink", action="append", default=[], help="Recognized repo-specific diagnostic sink function name")
        command.add_argument("--log-writer-bool", action="append", default=[], help="Bool-returning log writer whose return value must not be discarded")
        command.add_argument("--bootstrap-fn", action="append", default=[], help="Required bootstrap wrapper function for AT-14 entrypoint checks")
        command.add_argument("--legacy-entry-allowlist", type=Path, default=None, help="Ratcheted allowlist of legacy entrypoints for AT-14")
        command.add_argument("--root-logger", action="append", default=[], help="Named package root logger for AT-13 unrooted-logger detection")
        command.add_argument("--allow-zero-internal-edges", action="store_true", help="Explicitly exempt single/standalone bundles from AT-00")
        command.add_argument("--ruleset", choices=("1", "2"), default="2", help="Static ruleset version (default: 2)")
        if name == "scan":
            command.add_argument("--baseline", type=Path, help="Versioned baseline from the unchanged integration target")
            command.add_argument("--strict", action="store_true", help="Fail when the scan contains new findings or narrows the baseline's source inventory")
            command.add_argument("--no-slack", action="store_true", help="Fail when baseline counts exceed actual counts or source_files differ")
            command.add_argument("--zero-rule", action="append", default=[], help="Rule ID that must have zero current findings regardless of baseline")

    command = choices.add_parser("baseline-diff")
    command.add_argument("--old", type=Path, required=True, help="Previous baseline JSON file")
    command.add_argument("--new", type=Path, required=True, help="Candidate baseline JSON file")
    command.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root for checking whether vanished source_files still exist on disk")

    command = choices.add_parser("generate-manifest")
    command.add_argument("--spec-dir", type=Path, required=True, help="Canonical anti_trick_gate_spec directory")
    command.add_argument("--version", default=SPEC_VERSION, help="Spec version string (default: 2.0.0)")
    command.add_argument("--canonical-source", default=_CANONICAL_SOURCE, help="Canonical source label")
    command.add_argument("--output", type=Path, default=None, help="Output manifest path (default: <spec-dir>/spec_manifest.json)")

    command = choices.add_parser("verify-manifest")
    command.add_argument("--spec-dir", type=Path, required=True, help="anti_trick_gate_spec directory to verify")
    command.add_argument("--expected-version", default=SPEC_VERSION, help="Expected spec_version (default: 2.0.0)")
    command.add_argument("--manifest", type=Path, default=None, help="Optional explicit spec_manifest.json path")

    command = choices.add_parser("coverage")
    command.add_argument("--revision", required=True)
    command.add_argument("--platform", action="append", default=[])
    command.add_argument("--policy", type=Path, required=True, help="Reviewed canonical test roots and markers")
    command.add_argument("--repo-root", type=Path, default=None, help="Repository root for AT-12 v2 test-directory and marker-cap checks")
    command.add_argument("evidence", nargs="+")

    command = choices.add_parser("ci-contract")
    command.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root")
    command.add_argument("--config", type=Path, required=True, help="CI contract JSON configuration")

    command = choices.add_parser("review")
    command.add_argument("--revision", required=True)
    command.add_argument("--root", type=Path)
    command.add_argument("--gate-evidence", type=Path, help="Check runtime gate decisions against this review")
    command.add_argument("--gate-ledger", type=Path, help="Reconcile all owner gate IDs with the frozen audit table")
    command.add_argument("document")

    args = parser.parse_args(argv)
    handler = {
        "scan": _scan,
        "baseline": _scan,
        "baseline-diff": _baseline_diff,
        "generate-manifest": _generate_manifest,
        "verify-manifest": _verify_manifest,
        "coverage": _coverage,
        "ci-contract": _ci_contract,
        "review": _review,
    }[args.command]
    try:
        return handler(args)
    except (OSError, ValueError) as error:
        message = str(error) if isinstance(error, ValueError) else type(error).__name__
        print(f"Cannot evaluate evidence: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
