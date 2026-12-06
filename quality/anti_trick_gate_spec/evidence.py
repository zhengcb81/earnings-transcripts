"""Baseline, manifest, test-coverage and review evidence formats (spec v2.0.0)."""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

from . import SPEC_VERSION
from .runtime_gate_evidence import gate_evidence_errors, gate_ledger_errors
from .static_scan import Finding

_BASELINE_V1 = "s6-static-baseline/1"
_BASELINE_V2 = "s6-static-baseline/2"
_BASELINE = _BASELINE_V2
_BASELINE_SCHEMAS = frozenset({_BASELINE_V1, _BASELINE_V2})

_TEST_EVIDENCE_V2 = "s6-pytest-evidence/2"
_TEST_EVIDENCE_V3 = "s6-pytest-evidence/3"
_TEST_EVIDENCE = _TEST_EVIDENCE_V3
_TEST_EVIDENCE_SCHEMAS = frozenset({_TEST_EVIDENCE_V2, _TEST_EVIDENCE_V3})

_TEST_POLICY_V1 = "s6-test-policy/1"
_TEST_POLICY_V2 = "s6-test-policy/2"
_TEST_POLICY = _TEST_POLICY_V2
_TEST_POLICY_SCHEMAS = frozenset({_TEST_POLICY_V1, _TEST_POLICY_V2})

_SPEC_MANIFEST = "s6-spec-manifest/1"
_CANONICAL_SOURCE = "company-wiki/tools/anti_trick_gate_spec"
_REVIEW_RECEIPT = "anti-trick-review-receipt/1"

_REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PLATFORM = re.compile(r"[a-z][a-z0-9_-]+")
_ALLOWED_EXCLUDE_MARKERS_MAX = frozenset({"live", "manual_paid"})
_IGNORED_TEST_DISCOVERY_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "build", "dist",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".eggs",
})


# ---------------------------------------------------------------------------
# Spec manifest (s6-spec-manifest/1)
# ---------------------------------------------------------------------------

def lf_sha256(path: Path) -> str:
    """Compute SHA-256 after normalizing CRLF -> LF for Windows/Linux parity."""
    normalized = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(normalized).hexdigest()


def discover_spec_files(spec_dir: Path) -> dict[str, Path]:
    """List all non-test, non-pycache Python files under spec_dir."""
    root = Path(spec_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"spec directory does not exist: {spec_dir}")
    discovered: dict[str, Path] = {}
    for file in sorted(root.rglob("*.py")):
        rel_parts = file.relative_to(root).parts
        if (rel_parts and rel_parts[0] == "tests") or "__pycache__" in rel_parts:
            continue
        discovered[file.relative_to(root).as_posix()] = file
    return discovered


def generate_manifest(
    spec_dir: Path,
    *,
    spec_version: str = SPEC_VERSION,
    canonical_source: str = _CANONICAL_SOURCE,
) -> dict:
    """Build an s6-spec-manifest/1 document for spec_dir."""
    discovered = discover_spec_files(spec_dir)
    if not discovered:
        raise ValueError("spec directory contains no production Python files")
    return {
        "schema": _SPEC_MANIFEST,
        "spec_version": spec_version,
        "canonical_source": canonical_source,
        "files": {rel: lf_sha256(path) for rel, path in sorted(discovered.items())},
    }


def verify_manifest(
    spec_dir: Path,
    *,
    expected_version: str = SPEC_VERSION,
    manifest_path: Path | None = None,
) -> tuple[str, ...]:
    """Verify spec_dir matches spec_manifest.json 100% with zero drift."""
    root = Path(spec_dir).resolve()
    if not root.is_dir():
        return (f"missing-spec-dir:{spec_dir}",)
    manifest_file = Path(manifest_path).resolve() if manifest_path is not None else (root / "spec_manifest.json")
    if not manifest_file.is_file():
        return (f"missing-manifest:{manifest_file.name}",)
    try:
        doc = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        return (f"invalid-manifest-json:{type(error).__name__}",)
    if not isinstance(doc, dict):
        return ("manifest-not-object",)

    errors: list[str] = []
    if doc.get("schema") != _SPEC_MANIFEST:
        errors.append(f"invalid-manifest-schema:{doc.get('schema')!r}")
    actual_version = doc.get("spec_version")
    if actual_version != expected_version:
        errors.append(f"version-mismatch:expected={expected_version},actual={actual_version}")
    canonical_source = doc.get("canonical_source")
    if not isinstance(canonical_source, str) or not canonical_source.strip():
        errors.append("missing-canonical-source")

    declared = doc.get("files")
    if not isinstance(declared, dict) or not declared:
        errors.append("missing-manifest-files")
        return tuple(errors)

    discovered = discover_spec_files(root)
    declared_keys = set(declared.keys())
    discovered_keys = set(discovered.keys())

    for rel in sorted(declared_keys - discovered_keys):
        errors.append(f"missing-file:{rel}")
    for rel in sorted(discovered_keys - declared_keys):
        errors.append(f"extra-file:{rel}")

    for rel in sorted(declared_keys & discovered_keys):
        expected_digest = declared[rel]
        if not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest):
            errors.append(f"invalid-digest-entry:{rel}")
            continue
        actual_digest = lf_sha256(discovered[rel])
        if actual_digest != expected_digest:
            errors.append(f"sha256-mismatch:{rel}")

    return tuple(errors)


# ---------------------------------------------------------------------------
# Static baseline (s6-static-baseline/1 & s6-static-baseline/2)
# ---------------------------------------------------------------------------

def baseline(
    findings_or_scan,
    *,
    cycle_metrics: dict[str, int] | None = None,
    internal_import_edges: int | None = None,
    source_files: list[str] | tuple[str, ...] | None = None,
    constant_shapes: dict[str, str] | None = None,
) -> dict:
    if hasattr(findings_or_scan, "findings") and hasattr(findings_or_scan, "files"):
        scan_obj = findings_or_scan
        findings = scan_obj.findings
        if cycle_metrics is None:
            cycle_metrics = dict(getattr(scan_obj, "cycle_metrics", {
                "scc_count": len(scan_obj.cycles),
                "cycle_node_count": len({n for c in scan_obj.cycles for n in c}),
                "cycle_edge_count": 0,
            }))
        if internal_import_edges is None:
            internal_import_edges = int(getattr(scan_obj, "internal_import_edges", 0))
        if source_files is None:
            source_files = list(scan_obj.files)
        if constant_shapes is None:
            constant_shapes = dict(scan_obj.constant_shapes)
    else:
        findings = findings_or_scan

    counts = Counter((item.rule, item.path, item.signal) for item in findings)
    cm = cycle_metrics or {"scc_count": 0, "cycle_node_count": 0, "cycle_edge_count": 0}
    return {
        "schema": _BASELINE_V2,
        "spec_version": SPEC_VERSION,
        "cycle_metrics": {
            "scc_count": int(cm.get("scc_count", 0)),
            "cycle_node_count": int(cm.get("cycle_node_count", 0)),
            "cycle_edge_count": int(cm.get("cycle_edge_count", 0)),
        },
        "internal_import_edges": 0 if internal_import_edges is None else int(internal_import_edges),
        "source_files": list(source_files) if source_files is not None else [],
        "findings": [
            {"rule": rule, "path": path, "signal": signal, "count": count}
            for (rule, path, signal), count in sorted(counts.items())
        ],
        "constant_shapes": dict(constant_shapes) if constant_shapes is not None else {},
    }


def _count_records(document):
    if not isinstance(document, dict) or document.get("schema") not in _BASELINE_SCHEMAS:
        raise ValueError("unrecognized baseline schema")
    records = document.get("findings")
    if not isinstance(records, list):
        raise ValueError("baseline findings must be an array")
    result = {}
    for item in records:
        if not isinstance(item, dict):
            raise ValueError("baseline finding must be an object")
        key = (item.get("rule"), item.get("path"), item.get("signal"))
        if not all(isinstance(value, str) and value for value in key):
            raise ValueError("missing baseline rule, path or signal")
        count = item.get("count")
        if type(count) is not int or count <= 0 or key in result:
            raise ValueError("invalid or duplicate baseline count")
        result[key] = count
    return result


def compare(current, previous) -> tuple[Finding, ...]:
    """Return every new finding instance, matched by relative path and signal."""
    old = _count_records(previous)
    new = _count_records(current)
    return tuple(
        Finding(rule, path, signal)
        for (rule, path, signal), count in sorted(new.items())
        for _ in range(max(0, count - old.get((rule, path, signal), 0)))
    )


def slack(current, previous) -> tuple[dict, ...]:
    """Return any baseline entries where saved_count > actual_count."""
    if not isinstance(previous, dict) or previous.get("schema") != _BASELINE_V2:
        raise ValueError("--no-slack requires s6-static-baseline/2")
    old = _count_records(previous)
    new = _count_records(current)
    items = []
    for (rule, path, signal), saved_count in sorted(old.items()):
        actual_count = new.get((rule, path, signal), 0)
        if saved_count > actual_count:
            items.append({
                "rule": rule,
                "path": path,
                "signal": signal,
                "saved_count": saved_count,
                "actual_count": actual_count,
                "slack": saved_count - actual_count,
            })
    return tuple(items)


def cycle_metrics_mismatch(current: dict, previous: dict) -> dict | None:
    """Return mismatch details if saved cycle_metrics differs from current under --no-slack."""
    if not isinstance(previous, dict) or previous.get("schema") != _BASELINE_V2:
        raise ValueError("--no-slack requires s6-static-baseline/2")
    saved_cm = previous.get("cycle_metrics")
    actual_cm = current.get("cycle_metrics")
    if saved_cm != actual_cm:
        return {"saved": saved_cm, "actual": actual_cm}
    return None


def unregistered_sources(report, saved) -> tuple[str, ...]:
    """Return source files present in report.files but missing from saved['source_files']."""
    before = saved.get("source_files")
    if not isinstance(before, list) or not all(isinstance(item, str) for item in before):
        raise ValueError("baseline source_files must be an array of strings")
    return tuple(sorted(set(report.files) - set(before)))


def stale_sources(report, saved) -> tuple[str, ...]:
    """Return source files listed in saved['source_files'] that are absent from report.files."""
    before = saved.get("source_files")
    if not isinstance(before, list) or not all(isinstance(item, str) for item in before):
        raise ValueError("baseline source_files must be an array of strings")
    return tuple(sorted(set(before) - set(report.files)))


def zero_rule_violations(findings, rules) -> tuple[Finding, ...]:
    target = set(rules)
    return tuple(item for item in findings if item.rule in target)


def renamed_waivers(current, previous):
    """Surface named allowances whose binding reappears under another name."""
    before, after = previous.get("constant_shapes", {}), current.get("constant_shapes", {})
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise ValueError("baseline constant_shapes must be an object")
    allowances = {
        (item["path"], item["signal"].removeprefix("allowance:"))
        for item in previous["findings"]
        if item["rule"] == "AT-10" and item["signal"].startswith("allowance:")
    }
    new_names = {(name, digest) for name, digest in after.items() if before.get(name) != digest}
    findings = []
    for path, name in sorted(allowances):
        key = f"{path}:{name}"
        if key in after or key not in before:
            continue
        for replacement, digest in sorted(new_names):
            if digest == before[key]:
                new_path, new_name = replacement.rsplit(":", 1)
                findings.append(Finding("AT-10", new_path, f"renamed-allowance:{name}->{new_name}"))
    return tuple(findings)


def changed_inventory(report, saved, root: Path) -> tuple[str, ...]:
    """Check a narrower scan cannot hide pre-existing, still-present sources."""
    root = root.resolve(strict=True)
    before = saved.get("source_files")
    if not isinstance(before, list) or not before or not all(isinstance(item, str) for item in before):
        raise ValueError("baseline source_files must name its scanned source inventory")
    files = set(report.files)
    missing = []
    for location in before:
        candidate = (root / location).resolve()
        if not candidate.is_relative_to(root):
            raise ValueError("baseline source is outside the selected repository")
        if location not in files and candidate.is_file():
            missing.append(location)
    return tuple(sorted(set(missing)))


def _extract_cycle_nodes(counts: dict[tuple[str, str, str], int]) -> set[str]:
    nodes: set[str] = set()
    for (rule, _, signal) in counts:
        if rule == "AT-01" and signal.startswith("import-cycle:"):
            for part in signal.removeprefix("import-cycle:").split(","):
                cleaned = part.strip()
                if cleaned:
                    nodes.add(cleaned)
    return nodes


def _read_cycle_metrics(document: dict, counts: dict[tuple[str, str, str], int]) -> tuple[int, int | None, int | None]:
    cm = document.get("cycle_metrics")
    if isinstance(cm, dict):
        node_count = cm.get("cycle_node_count")
        edge_count = cm.get("cycle_edge_count")
        scc_count = cm.get("scc_count")
        if type(node_count) is not int or node_count < 0:
            raise ValueError("invalid cycle_metrics.cycle_node_count")
        if edge_count is not None and (type(edge_count) is not int or edge_count < 0):
            raise ValueError("invalid cycle_metrics.cycle_edge_count")
        if scc_count is not None and (type(scc_count) is not int or scc_count < 0):
            raise ValueError("invalid cycle_metrics.scc_count")
        return node_count, edge_count, scc_count
    return len(_extract_cycle_nodes(counts)), None, None


def baseline_diff_errors(old_doc: dict, new_doc: dict, *, root: Path | None = None) -> tuple[str, ...]:
    """Assert strict cross-commit monotonicity between old and new baselines."""
    old_counts = _count_records(old_doc)
    new_counts = _count_records(new_doc)
    errors: list[str] = []

    # 1. Per-key non-increasing count for all non-AT-01 findings (AT-01 uses monotonic node/edge metrics)
    for (rule, path, signal), new_count in sorted(new_counts.items()):
        if rule == "AT-01":
            continue
        old_count = old_counts.get((rule, path, signal), 0)
        if new_count > old_count:
            errors.append(f"inflated-finding:{rule}:{path}:{signal}:{old_count}->{new_count}")

    # 2. Cycle node & edge count monotonicity + self-consistency against AT-01 findings
    old_node_count, old_edge_count, _ = _read_cycle_metrics(old_doc, old_counts)
    new_node_count, new_edge_count, new_scc_count = _read_cycle_metrics(new_doc, new_counts)
    old_cycle_nodes = _extract_cycle_nodes(old_counts)
    new_cycle_nodes = _extract_cycle_nodes(new_counts)
    new_at01_sccs = sum(
        count for (rule, _, signal), count in new_counts.items()
        if rule == "AT-01" and signal.startswith("import-cycle:")
    )

    if isinstance(new_doc.get("cycle_metrics"), dict):
        if new_node_count != len(new_cycle_nodes):
            errors.append(
                f"cycle-metrics-inconsistent-nodes:metrics={new_node_count},findings={len(new_cycle_nodes)}"
            )
        if new_scc_count is not None and new_scc_count != new_at01_sccs:
            errors.append(
                f"cycle-metrics-inconsistent-sccs:metrics={new_scc_count},findings={new_at01_sccs}"
            )
        if new_edge_count is not None:
            if new_node_count > 0 and new_edge_count < new_node_count:
                errors.append(
                    f"cycle-metrics-impossible-edges:nodes={new_node_count},edges={new_edge_count}"
                )
            elif new_node_count == 0 and new_edge_count != 0:
                errors.append(
                    f"cycle-metrics-impossible-edges:nodes=0,edges={new_edge_count}"
                )

    if new_node_count > old_node_count:
        errors.append(f"cycle-node-count-increased:{old_node_count}->{new_node_count}")
    if old_edge_count is not None and new_edge_count is not None and new_edge_count > old_edge_count:
        errors.append(f"cycle-edge-count-increased:{old_edge_count}->{new_edge_count}")
    elif old_edge_count is None and new_edge_count is not None and old_node_count == 0 and new_edge_count > 0:
        errors.append(f"cycle-edge-count-increased:0->{new_edge_count}")

    if old_cycle_nodes or new_cycle_nodes:
        for added_node in sorted(new_cycle_nodes - old_cycle_nodes):
            errors.append(f"new-cycle-node:{added_node}")

    # 3. No renamed waivers
    for waiver in renamed_waivers(new_doc, old_doc):
        errors.append(f"renamed-waiver:{waiver.path}:{waiver.signal}")

    # 4. No still-present on-disk source files vanished from new baseline
    old_sources = old_doc.get("source_files")
    new_sources = new_doc.get("source_files")
    if old_sources is not None:
        if not isinstance(old_sources, list) or not all(isinstance(item, str) for item in old_sources):
            raise ValueError("old baseline source_files must be an array of strings")
        if not isinstance(new_sources, list) or not all(isinstance(item, str) for item in new_sources):
            raise ValueError("new baseline source_files must be an array of strings")
        new_set = set(new_sources)
        resolved_root = Path(root).resolve(strict=True) if root is not None else None
        for loc in sorted(set(old_sources) - new_set):
            if resolved_root is not None:
                candidate = (resolved_root / loc).resolve()
                if not candidate.is_relative_to(resolved_root):
                    raise ValueError("baseline source is outside the selected repository")
                if candidate.is_file():
                    errors.append(f"vanished-source-file:{loc}")
            else:
                errors.append(f"vanished-source-file:{loc}")

    return tuple(errors)


# ---------------------------------------------------------------------------
# Pytest coverage & AT-12 v2 (s6-test-policy/1 & /2, s6-pytest-evidence/2 & /3)
# ---------------------------------------------------------------------------

def _cases(values):
    if not isinstance(values, list) or not all(isinstance(node, str) and node for node in values):
        raise ValueError("test evidence node IDs must be an array of non-empty strings")
    return set(values)


def _canonical_rel_path(value: str) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not PurePosixPath(value).is_absolute()
        and "::" not in value
        and "\\" not in value
        and ".." not in PurePosixPath(value).parts
        and value == PurePosixPath(value).as_posix()
    )


def coverage(expected, executed, *, required=()) -> tuple[Finding, ...]:
    """Compare independently collected nodes with executed call-phase nodes."""
    if not isinstance(expected, dict) or not expected or not isinstance(executed, dict):
        raise ValueError("expected and executed inventories must be platform mappings")
    findings = []
    for platform in sorted(set(expected) | set(required)):
        if platform not in expected:
            findings.append(Finding("AT-12", platform, "missing-platform-inventory"))
            continue
        wanted = _cases(expected[platform])
        if not wanted:
            raise ValueError(f"test inventory is empty on {platform}")
        actual = _cases(executed.get(platform, []))
        findings.extend(Finding("AT-12", platform, f"unexecuted:{node}") for node in sorted(wanted - actual))
    return tuple(findings)


def _parse_policy(value: dict) -> dict:
    if not isinstance(value, dict) or value.get("schema") not in _TEST_POLICY_SCHEMAS:
        raise ValueError("unrecognized owner test policy")
    schema = value["schema"]
    platforms = value.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        raise ValueError("owner test policy requires platform-specific selections")
    for platform, selection in platforms.items():
        if not isinstance(selection, dict) or not isinstance(selection.get("markexpr"), str):
            raise ValueError(f"owner test policy lacks its marker selection for {platform}")
        roots = selection.get("roots")
        if (
            not isinstance(roots, list)
            or not roots
            or any(not _canonical_rel_path(root) for root in roots)
            or len(set(roots)) != len(roots)
        ):
            raise ValueError(f"owner test policy requires canonical repository-relative roots for {platform}")
        if "max_runtime_skips" in selection:
            max_skips = selection["max_runtime_skips"]
            if type(max_skips) is not int or max_skips < 0:
                raise ValueError(f"invalid max_runtime_skips for {platform}")

    required_platforms: list[str] = []
    allowed_exclude_markers: set[str] = set(_ALLOWED_EXCLUDE_MARKERS_MAX)
    legacy_marker_caps: dict[str, dict] = {}
    excluded_test_dirs: dict[str, dict] = {}

    if schema == _TEST_POLICY_V2:
        req = value.get("required_platforms", [])
        if not isinstance(req, list) or not all(isinstance(p, str) and _PLATFORM.fullmatch(p) for p in req):
            raise ValueError("s6-test-policy/2 required_platforms must be an array of platform names")
        required_platforms = list(req)

        allowed = value.get("allowed_exclude_markers", list(_ALLOWED_EXCLUDE_MARKERS_MAX))
        if not isinstance(allowed, list) or not all(isinstance(m, str) and m for m in allowed):
            raise ValueError("s6-test-policy/2 allowed_exclude_markers must be an array of marker names")
        if not set(allowed).issubset(_ALLOWED_EXCLUDE_MARKERS_MAX):
            extras = sorted(set(allowed) - _ALLOWED_EXCLUDE_MARKERS_MAX)
            raise ValueError(f"s6-test-policy/2 disallowed markers in allowed_exclude_markers: {extras}")
        allowed_exclude_markers = set(allowed)

        caps = value.get("legacy_marker_caps", {})
        if not isinstance(caps, dict):
            raise ValueError("s6-test-policy/2 legacy_marker_caps must be an object")
        for marker, spec in caps.items():
            if not isinstance(marker, str) or not marker or not isinstance(spec, dict):
                raise ValueError(f"invalid legacy_marker_caps entry: {marker!r}")
            max_cases = spec.get("max_cases")
            if type(max_cases) is not int or max_cases < 0:
                raise ValueError(f"legacy_marker_caps[{marker!r}] requires non-negative integer max_cases")
            legacy_marker_caps[marker] = spec

        excluded = value.get("excluded_test_dirs", {})
        if not isinstance(excluded, dict):
            raise ValueError("s6-test-policy/2 excluded_test_dirs must be an object")
        for rel_dir, spec in excluded.items():
            if not _canonical_rel_path(rel_dir) or not isinstance(spec, dict):
                raise ValueError(f"invalid excluded_test_dirs entry: {rel_dir!r}")
            reason = spec.get("reason")
            max_files = spec.get("max_files")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"excluded_test_dirs[{rel_dir!r}] requires a non-empty reason")
            if type(max_files) is not int or max_files < 0:
                raise ValueError(f"excluded_test_dirs[{rel_dir!r}] requires non-negative integer max_files")
            excluded_test_dirs[rel_dir] = spec

    return {
        "schema": schema,
        "platforms": platforms,
        "required_platforms": tuple(required_platforms),
        "allowed_exclude_markers": frozenset(allowed_exclude_markers),
        "legacy_marker_caps": legacy_marker_caps,
        "excluded_test_dirs": excluded_test_dirs,
    }


def _test_policy(value):
    return _parse_policy(value)["platforms"]


def _validate_runtime_skips(raw) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("runtime_skips must be an array")
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("runtime_skips entry must be an object")
        nodeid = item.get("nodeid")
        when = item.get("when", "call")
        reason = item.get("reason", "")
        if not isinstance(nodeid, str) or not nodeid or not isinstance(when, str) or not isinstance(reason, str):
            raise ValueError("invalid runtime_skips entry")
        cleaned.append({"nodeid": nodeid, "when": when, "reason": reason})
    return cleaned


def test_records_v2(revision, reports, policy):
    """Combine inventory/execution shards and preserve runtime skip records."""
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        raise ValueError("test evidence requires a full Git revision")
    parsed_policy = _parse_policy(policy)
    ownership = parsed_policy["platforms"]
    expected: dict[str, set[str]] = {}
    executed: dict[str, set[str]] = {}
    skips: dict[str, dict[tuple[str, str], dict[str, str]]] = {}

    for report in reports:
        if (
            not isinstance(report, dict)
            or report.get("schema") not in _TEST_EVIDENCE_SCHEMAS
            or report.get("revision") != revision
        ):
            raise ValueError("test evidence has an unexpected schema or revision")
        platform = report.get("platform")
        role = report.get("role")
        if not isinstance(platform, str) or not _PLATFORM.fullmatch(platform):
            raise ValueError("invalid platform in test evidence")
        if type(report.get("exit_code")) is not int or report["exit_code"] != 0:
            raise ValueError("pytest evidence requires a successful collection or execution")
        entries = _cases(report.get("node_ids"))
        if role == "inventory":
            selection = report.get("selection")
            approved = ownership.get(platform)
            if not approved or selection != {
                "roots": sorted(approved["roots"]),
                "markexpr": approved["markexpr"].strip(),
                "filters": [],
            }:
                raise ValueError(f"inventory selection does not match the owner policy for {platform}")
            if platform in expected:
                raise ValueError("only one full collection inventory per platform")
            expected[platform] = entries
        elif role == "execution":
            executed.setdefault(platform, set()).update(entries)
            platform_skips = skips.setdefault(platform, {})
            for entry in _validate_runtime_skips(report.get("runtime_skips")):
                platform_skips[(entry["nodeid"], entry["when"])] = entry
        else:
            raise ValueError("invalid pytest evidence role")

    return (
        {key: sorted(value) for key, value in expected.items()},
        {key: sorted(value) for key, value in executed.items()},
        {key: [val for _, val in sorted(items.items())] for key, items in skips.items()},
    )


def test_records(revision, reports, policy):
    """Combine shards without treating a collector's selected list as execution."""
    expected, executed, _ = test_records_v2(revision, reports, policy)
    return expected, executed


def _parse_markexpr(markexpr: str) -> tuple[set[str], set[str]]:
    """Return (excluded_markers, positive_markers) parsed with boolean negation polarity."""
    text = markexpr.strip()
    if not text:
        return set(), set()
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as error:
        raise ValueError(f"invalid pytest markexpr {markexpr!r}: {error.msg}") from error

    excluded: set[str] = set()
    positive: set[str] = set()

    def _visit(node: ast.AST, negated: bool) -> None:
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            _visit(node.operand, not negated)
        elif isinstance(node, ast.BoolOp):
            for val in node.values:
                _visit(val, negated)
        elif isinstance(node, ast.Name):
            if negated:
                excluded.add(node.id)
            else:
                positive.add(node.id)

    _visit(tree.body, False)
    return excluded, positive


def _discover_repo_test_files(repo_root: Path) -> list[Path]:
    root = Path(repo_root).resolve(strict=True)
    discovered: list[Path] = []
    for current_dir, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _IGNORED_TEST_DISCOVERY_DIRS and not d.startswith(".")
        )
        base = Path(current_dir)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            if filename.startswith("test_") or filename.endswith("_test.py"):
                full = base / filename
                try:
                    resolved = full.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(root):
                    discovered.append(full)
    return sorted(discovered)


def _expr_marker_names(expr: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(expr):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
            if node.value.attr == "mark":
                names.add(node.attr)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "mark":
            names.add(node.attr)
    return names


def _is_test_class(stmt: ast.ClassDef) -> bool:
    if stmt.name.startswith("Test"):
        return True
    for base in stmt.bases:
        if isinstance(base, ast.Name) and base.id.endswith("TestCase"):
            return True
        if isinstance(base, ast.Attribute) and base.attr.endswith("TestCase"):
            return True
    return any(
        isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_")
        for member in stmt.body
    )


def _count_marker_cases(test_files: list[Path], target_markers: set[str]) -> dict[str, int]:
    counts: dict[str, int] = {marker: 0 for marker in target_markers}
    if not target_markers:
        return counts
    for file in test_files:
        try:
            tree = ast.parse(file.read_text(encoding="utf-8-sig"), filename=str(file))
        except (OSError, UnicodeError, SyntaxError):
            continue
        module_markers: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets):
                    module_markers.update(_expr_marker_names(stmt.value) & target_markers)
            elif isinstance(stmt, ast.AnnAssign):
                if isinstance(stmt.target, ast.Name) and stmt.target.id == "pytestmark" and stmt.value is not None:
                    module_markers.update(_expr_marker_names(stmt.value) & target_markers)

        test_fn_count = 0
        counted_in_file: Counter[str] = Counter()

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
                test_fn_count += 1
                fn_marks: set[str] = set(module_markers)
                for dec in stmt.decorator_list:
                    fn_marks.update(_expr_marker_names(dec) & target_markers)
                for mark in fn_marks:
                    counted_in_file[mark] += 1
            elif isinstance(stmt, ast.ClassDef) and _is_test_class(stmt):
                cls_marks: set[str] = set(module_markers)
                for dec in stmt.decorator_list:
                    cls_marks.update(_expr_marker_names(dec) & target_markers)
                class_tests = [
                    m for m in stmt.body
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test_")
                ]
                test_fn_count += len(class_tests)
                if class_tests:
                    for method in class_tests:
                        m_marks = set(cls_marks)
                        for dec in method.decorator_list:
                            m_marks.update(_expr_marker_names(dec) & target_markers)
                        for mark in m_marks:
                            counted_in_file[mark] += 1
                else:
                    for mark in cls_marks:
                        counted_in_file[mark] += 1

        # Also count pytest.param(..., marks=pytest.mark.<m>) occurrences
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func_name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
                if func_name == "param":
                    for kw in node.keywords:
                        if kw.arg == "marks":
                            for mark in _expr_marker_names(kw.value) & target_markers:
                                counted_in_file[mark] += 1

        # If a module set pytestmark on a file with 0 test_* defs, still count 1 reference
        for mark in module_markers:
            if counted_in_file[mark] == 0:
                counted_in_file[mark] = 1

        for mark, num in counted_in_file.items():
            counts[mark] += num
    return counts


def _path_in_dir(rel_file: str, rel_dir: str) -> bool:
    return rel_file == rel_dir or rel_file.startswith(rel_dir + "/")


def repo_coverage_findings(
    repo_root: Path | None,
    policy: dict,
    *,
    runtime_skips: dict[str, list[dict[str, str]]] | None = None,
    platforms: tuple[str, ...] = (),
) -> tuple[Finding, ...]:
    """Enforce AT-12 v2 repo-wide test asset, excluded-marker and runtime-skip controls."""
    parsed = _parse_policy(policy)
    schema = parsed["schema"]
    platform_cfg = parsed["platforms"]
    checked_platforms = tuple(sorted(set(platforms) | set(parsed["required_platforms"]) | set(platform_cfg.keys())))
    findings: list[Finding] = []

    if repo_root is not None:
        root = Path(repo_root).resolve(strict=True)
        test_files = _discover_repo_test_files(root)

        excluded_dirs = parsed["excluded_test_dirs"]
        max_excluded_counts: Counter[str] = Counter()
        evacuated_dirs: set[str] = set()

        # Check evacuated directories per platform so one platform dropping a root cannot hide behind another.
        for plat in checked_platforms:
            sel = platform_cfg.get(plat)
            if not sel:
                continue
            plat_roots = tuple(sel["roots"])
            plat_excluded_counts: Counter[str] = Counter()
            for file in test_files:
                rel_file = file.relative_to(root).as_posix()
                if any(_path_in_dir(rel_file, root_dir) for root_dir in plat_roots):
                    continue
                matched_excluded = next(
                    (exc_dir for exc_dir in sorted(excluded_dirs, key=len, reverse=True)
                     if _path_in_dir(rel_file, exc_dir)),
                    None,
                )
                if matched_excluded is not None:
                    plat_excluded_counts[matched_excluded] += 1
                else:
                    parent_rel = file.parent.relative_to(root).as_posix()
                    evacuated_dirs.add(parent_rel)
            for exc_dir, count in plat_excluded_counts.items():
                if count > max_excluded_counts[exc_dir]:
                    max_excluded_counts[exc_dir] = count

        for rel_dir in sorted(evacuated_dirs):
            findings.append(Finding("AT-12", rel_dir, f"evacuated-test-dir:{rel_dir}"))

        for exc_dir, spec in sorted(excluded_dirs.items()):
            actual_count = max_excluded_counts[exc_dir]
            max_files = spec["max_files"]
            if actual_count > max_files:
                findings.append(
                    Finding("AT-12", exc_dir, f"excluded-test-dir-exceeded:{exc_dir}:{actual_count}>{max_files}")
                )

        if schema == _TEST_POLICY_V2:
            allowed_markers = parsed["allowed_exclude_markers"]
            legacy_caps = parsed["legacy_marker_caps"]
            markers_to_count: set[str] = set()
            platform_excluded: dict[str, set[str]] = {}
            for plat in checked_platforms:
                sel = platform_cfg.get(plat)
                if not sel:
                    continue
                excluded_markers, positive_markers = _parse_markexpr(sel["markexpr"])
                for pos_marker in sorted(positive_markers):
                    findings.append(Finding("AT-12", plat, f"positive-marker-filter:{pos_marker}"))
                platform_excluded[plat] = excluded_markers
                for marker in sorted(excluded_markers):
                    if marker in allowed_markers:
                        continue
                    if marker not in legacy_caps:
                        findings.append(Finding("AT-12", plat, f"unapproved-exclude-marker:{marker}"))
                    else:
                        markers_to_count.add(marker)

            if markers_to_count:
                actual_marker_counts = _count_marker_cases(test_files, markers_to_count)
                for plat, excluded_markers in sorted(platform_excluded.items()):
                    for marker in sorted(excluded_markers & markers_to_count):
                        max_cases = legacy_caps[marker]["max_cases"]
                        actual_cases = actual_marker_counts[marker]
                        if actual_cases > max_cases:
                            findings.append(
                                Finding(
                                    "AT-12",
                                    plat,
                                    f"legacy-marker-cap-exceeded:{marker}:{actual_cases}>{max_cases}",
                                )
                            )

    if runtime_skips is not None:
        for plat in sorted(set(runtime_skips.keys()) | set(platform_cfg.keys())):
            sel = platform_cfg.get(plat)
            if not sel:
                continue
            if schema == _TEST_POLICY_V2 or "max_runtime_skips" in sel:
                limit = int(sel.get("max_runtime_skips", 0))
                skip_list = runtime_skips.get(plat, [])
                if len(skip_list) > limit:
                    findings.append(
                        Finding("AT-12", plat, f"runtime-skips-exceeded:{len(skip_list)}>{limit}")
                    )

    return tuple(sorted(findings))


# ---------------------------------------------------------------------------
# Review receipt verification (anti-trick-review-receipt/1)
# ---------------------------------------------------------------------------

def review_errors(
    document,
    revision,
    *,
    root: Path | None = None,
    gate_evidence: dict | None = None,
    gate_ledger: str | None = None,
) -> tuple[str, ...]:
    if not isinstance(document, dict):
        return ("review receipt must be an object",)
    problems = []
    if document.get("schema_version") != _REVIEW_RECEIPT:
        problems.append("unrecognized review receipt schema")
    for field in ("card_id", "repo", "adversarial_probe_run"):
        value = document.get(field)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"missing {field}")
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision) or document.get("commit_sha") != revision:
        problems.append("review revision does not match the requested version")
    verdict = document.get("verdict")
    issues = document.get("blocking_findings")
    if verdict not in ("ACCEPTED", "REJECTED") or not isinstance(issues, list):
        problems.append("invalid verdict or blocking findings")
    elif verdict == "ACCEPTED" and issues:
        problems.append("accepted review may not contain unresolved blocking findings")
    elif verdict == "REJECTED" and not issues:
        problems.append("rejected review must identify a blocking finding")
    hashes = document.get("file_sha256", {})
    if not isinstance(hashes, dict):
        return (*problems, "file_sha256 must be an object")
    if root is not None:
        root = root.resolve()
    for path, expected in hashes.items():
        if not isinstance(path, str) or not path or not isinstance(expected, str) or not _DIGEST.fullmatch(expected):
            problems.append("invalid file digest entry")
            continue
        if root is None:
            continue
        file = (root / path).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            problems.append("hashed file is missing or outside the requested root")
        else:
            with file.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != expected:
                problems.append(f"file digest mismatch: {file.relative_to(root).as_posix()}")
    if gate_evidence is not None:
        problems.extend(gate_evidence_errors(gate_evidence, document, revision))
        if gate_ledger is not None:
            problems.extend(gate_ledger_errors(gate_ledger, gate_evidence))
    elif gate_ledger is not None:
        problems.append("whole-card comparison requires --gate-evidence")
    return tuple(problems)
