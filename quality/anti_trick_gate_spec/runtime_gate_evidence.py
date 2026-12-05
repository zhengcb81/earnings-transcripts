"""Validate the development evidence for a module's runtime-gate decisions."""
from __future__ import annotations

import re
from collections import Counter

SCHEMA = "s6-runtime-gate-evidence/1"
_COUNT_FIELDS = {"REMOVE": "removed", "RELAX": "relaxed", "KEEP": "kept"}
_KEEP_CATEGORIES = ("a_financial_budget", "b_security_integrity", "c_physical_invariant")


def _has_text(value):
    return isinstance(value, str) and bool(value.strip())


def _row_errors(gate, label):
    errors = []
    verdict = gate.get("verdict")
    if verdict not in ("REMOVE", "RELAX", "KEEP"):
        return [f"{label}: unknown gate decision"]
    if gate.get("status") != "PASS":
        errors.append(f"{label}: missing successful observation")
    if verdict == "KEEP":
        required = ("keep_justification", "negative_test_nodeid")
        if gate.get("keep_category") not in _KEEP_CATEGORIES:
            errors.append(f"{label}: unknown retention category")
    else:
        required = ("red_observed_error", "green_test_nodeid")
    for field in required:
        if not _has_text(gate.get(field)):
            errors.append(f"{label}: missing {field}")
    return errors


def gate_evidence_errors(document, receipt, revision):
    """Check per-gate observations against the independent review and its source."""
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        return ["unrecognized runtime gate evidence"]
    if not isinstance(receipt, dict):
        return ["runtime gate evidence requires a review receipt"]
    errors = []
    if receipt.get("verdict") != "ACCEPTED":
        errors.append("runtime gate changes require an accepted review")
    for field in ("repo", "card_id"):
        if not _has_text(document.get(field)) or document[field] != receipt.get(field):
            errors.append(f"runtime gate evidence does not match review {field}")
    if document.get("source_sha") != revision:
        errors.append("runtime gate evidence does not match reviewed source")
    base = document.get("base_sha")
    if not isinstance(base, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base):
        errors.append("invalid runtime gate baseline revision")

    gates = document.get("gates")
    if not isinstance(gates, list) or not gates:
        return errors + ["missing runtime gate inventory"]
    counted = Counter()
    seen = set()
    for position, gate in enumerate(gates, 1):
        if not isinstance(gate, dict):
            errors.append(f"gate {position}: expected an object")
            continue
        gate_id = gate.get("gate_id")
        if not _has_text(gate_id):
            errors.append(f"gate {position}: missing gate_id")
            continue
        if gate_id in seen:
            errors.append(f"{gate_id}: duplicate gate_id")
        seen.add(gate_id)
        verdict = gate.get("verdict")
        if isinstance(verdict, str) and verdict in _COUNT_FIELDS:
            counted[_COUNT_FIELDS[verdict]] += 1
        errors.extend(_row_errors(gate, gate_id))

    counts = document.get("counts")
    if not isinstance(counts, dict):
        errors.append("missing runtime gate counts")
    else:
        for field in (*_COUNT_FIELDS.values(), "new_unjustified_runtime_gates"):
            value = counts.get(field)
            if type(value) is not int or value != counted[field]:
                errors.append(f"runtime gate count does not match evidence: {field}")

    checks = document.get("zero_residual_checks")
    if not isinstance(checks, list) or (counted["removed"] and not checks):
        errors.append("missing removal residual checks")
    else:
        for position, check in enumerate(checks, 1):
            if (not isinstance(check, dict) or not _has_text(check.get("pattern"))
                    or not _has_text(check.get("scope")) or type(check.get("matches")) is not int
                    or check["matches"] != 0):
                errors.append(f"residual check {position}: expected a scoped zero-match observation")
    return errors


_LEDGER_HEADING = re.compile(r"^###\s+M\d+\s+\x60([^\x60]+)\x60")
_LEDGER_ROW = re.compile(
    r"^\|\s*\x60([A-Z]+)-G(\d+)(?:\.\.G(\d+))?\x60\s*\|\s*\*\*(REMOVE|RELAX|KEEP)\b"
)


def gate_ledger_errors(text, document):
    """Compare a complete review to the separately frozen module table."""
    if not isinstance(document, dict) or not isinstance(document.get("gates"), list):
        return ["missing gate observations for whole-card comparison"]
    expected = {}
    in_owner = False
    for line in text.splitlines():
        if line.startswith("#"):
            heading = _LEDGER_HEADING.match(line)
            in_owner = bool(heading and heading[1] == document.get("repo"))
        elif in_owner and (row := _LEDGER_ROW.match(line)):
            prefix, start, end, verdict = row.groups()
            first, last = int(start), int(end or start)
            if last < first:
                return ["invalid gate range in frozen ledger"]
            for number in range(first, last + 1):
                key = f"{prefix}-G{number:0{len(start)}d}"
                if key in expected:
                    return [f"repeated gate in frozen ledger: {key}"]
                expected[key] = verdict
    if not expected:
        return ["module has no entries in frozen gate ledger"]
    observed = {
        row["gate_id"]: row.get("verdict")
        for row in document["gates"]
        if isinstance(row, dict) and isinstance(row.get("gate_id"), str)
    }
    return [
        f"{key}: expected {expected.get(key)!r} from frozen ledger, observed {observed.get(key)!r}"
        for key in sorted(expected.keys() | observed.keys())
        if expected.get(key) != observed.get(key)
    ]
