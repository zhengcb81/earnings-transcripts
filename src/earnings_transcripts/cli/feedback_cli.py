"""Public offline control port for ET retrieval usage publications."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..observability.feedback_owner_contract import (
    ACTIONS,
    GENERATION,
    IDENTITY,
    OWNER,
    PUBLICATION,
    TERMINAL_CHECKS,
    canonical_json,
    digest,
    native_usage,
    is_digest,
    occurrence_id,
    publication_version,
    terminal_detail,
    unique_object,
    validate_action,
)
from ..observability import transcript_feedback as feedback
from ..runtime.retrieval_lifecycle import read_history
from ..observability.runtime_logging import DiagnosticArgumentParser, EntryDiagnostics
from ..observability.runtime_scope import state_root


def _rows(path):
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line, object_pairs_hook=unique_object)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict):
                    yield row
    except FileNotFoundError:
        return


def _finished_detail(path, reference):
    for detail in _rows(path.with_name(path.name + ".details.jsonl")):
        if (
            detail.get("details_id") == reference
            and detail.get("phase") == "finished"
            and detail.get("schema_version") == feedback.DETAIL_SCHEMA
        ):
            original = {
                key: value for key, value in detail.items() if key != "details_id"
            }
            if feedback.details_id(original) == reference:
                return detail
    return None


class OwnerRuntime:
    def __init__(self, db, sidecars, sidecar_dir=None, *, sidecar_dirs=()):
        self.db = feedback.storage_path(db)
        self.sidecars = [feedback.storage_path(path) for path in sidecars]
        directories = (sidecar_dir, *sidecar_dirs) if sidecar_dir else sidecar_dirs
        self.sidecar_dirs = tuple(dict.fromkeys(feedback.storage_path(path) for path in directories))

    def _original(self, row):
        """Bind the exact immutable observation to its native terminal detail."""
        scope = tuple(row[field] for field in IDENTITY[:-1])
        paths = list(self.sidecars)
        paths.extend(
            path
            for directory in self.sidecar_dirs
            for path in sorted(directory.glob("*.jsonl"))
            if not path.name.endswith((".details.jsonl", ".diagnostics.jsonl"))
        )
        checks, terminal_paths = {}, []
        for path in dict.fromkeys(paths):
            for saved in _rows(path):
                saved.setdefault("origin_owner", saved.get("owner"))
                check = saved.get("check_id")
                if (
                    not isinstance(check, str)
                    or tuple(saved.get(field) for field in IDENTITY[:-1]) != scope
                ):
                    continue
                prior = checks.setdefault(check, saved)
                if prior != saved:
                    return None, None
                if check in TERMINAL_CHECKS:
                    terminal_paths.append(path)
        original = checks.get(row["check_id"])
        if original != row:
            return None, None
        terminal = None
        for candidate in TERMINAL_CHECKS:
            if candidate in checks:
                terminal = checks[candidate]
                break
        if terminal is None or not isinstance(terminal.get("details_ref"), str):
            return original, None
        for field in ("schema_version", "version", "evidence_ref"):
            if terminal.get(field) != original.get(field):
                return original, None
        if (
            original["check_id"] != feedback.CHECK_ACTION_STARTED
            and original.get("details_ref") != terminal["details_ref"]
        ):
            return original, None
        for path in dict.fromkeys(terminal_paths):
            detail = _finished_detail(path, terminal["details_ref"])
            if detail is not None:
                return original, detail
        return original, None

    @staticmethod
    def _get(connection, key):
        row = connection.execute(
            "SELECT receipt FROM actions WHERE action_id = ?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def read(self, key):
        if not is_digest(key) or not self.db.is_file():
            return None
        # Quote the native filename as URI data, including Windows UNC or
        # extended-path markers. Read-only lookup must never create a database.
        uri = "file:" + quote(str(self.db.absolute()), safe="/") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            return self._get(connection, key)

    @staticmethod
    def _batch_outcome_status(batch):
        """The job status of the whole batch, from its own exit code.

        A batch that finished with no failure succeeded; one that a limit cut
        short was interrupted; every other exit is a failure.
        """
        exit_code = batch.get("exit_code")
        if exit_code == 0:
            return "succeeded"
        if exit_code == 3:
            return "interrupted"
        return "failed"

    @staticmethod
    def _batch_job_status(item):
        """The job status of one batch item, from its own outcome word.

        A batch item that obtained its document succeeded; one that was
        explicitly not dispatched was interrupted; every other documented
        outcome failed. An undocumented outcome word stays unconfirmed.
        """
        status = item.get("status")
        if status in feedback.BATCH_ITEM_SUCCESS_STATUSES:
            return "succeeded"
        if status == "not_dispatched":
            return "interrupted"
        if status in feedback.BATCH_ITEM_STATUSES:
            return "failed"
        return "unconfirmed"

    def reconcile(self, body):
        row = body.get("observation")
        occurrence = occurrence_id(row)
        if occurrence is None or occurrence != body.get("occurrence_id"):
            return {"state": "unknown"}
        original, detail = self._original(row)
        if original is None:
            return {"state": "unknown"}
        item = detail.get("batch_item") if isinstance(detail, dict) else None
        batch = detail.get("batch") if isinstance(detail, dict) else None
        result = detail.get("result") if isinstance(detail, dict) else None
        status = result.get("status") if isinstance(result, dict) else None
        if isinstance(batch, dict):
            job = self._batch_outcome_status(batch)
        elif isinstance(item, dict):
            job = self._batch_job_status(item)
        else:
            job = "unconfirmed"
            if isinstance(status, str) and status in feedback.STATUS_VOCABULARY:
                job = "succeeded" if status in ("fetched", "discovered") else "failed"
            elif original.get("check_id") == feedback.CHECK_ACTION_STARTED:
                history = read_history(original["run_id"], original["attempt_id"], original["step_id"])
                if history["events"] and history["events"][-1].get("phase") == "supervisor_disconnected":
                    job = "interrupted"
        native = (
            terminal_detail(detail, original["step_id"]) if detail else None
        )
        no_provider = native is not None and (
            native["usage"]["requests_used"]
            == native["usage"]["response_bytes_used"]
            == 0
        )
        known = job != "unconfirmed" and no_provider
        return {
            "state": "done",
            "result": {
                "status": "known" if known else "cost_unknown",
                "job_status": job,
                "cost_state": "not_applicable" if known else "unknown",
                "evidence_ref": original.get(
                    "evidence_ref", f"et-occurrence/{occurrence}"
                ),
            },
        }

    def _triage(self, body):
        row = body.get("observation")
        occurrence = occurrence_id(row)
        if occurrence is None or occurrence != body.get("occurrence_id"):
            return {"decision": "needs_evidence"}, None
        original, detail = self._original(row)
        if original is None:
            return {"decision": "needs_evidence"}, None
        if original.get("disposition") == "expected":
            return {"decision": "expected"}, None
        if (
            original.get("disposition") != "deviation"
            or original.get("issue_key") != feedback.ISSUE_USAGE_RECEIPT
            or original["check_id"] != feedback.CHECK_USAGE_ACCOUNTING
            or original.get("expected") != "usage_known"
            or original.get("actual") != "usage_missing"
            or detail is None
        ):
            return {"decision": "needs_evidence"}, None
        native = native_usage(detail, original["step_id"])
        if native is None or detail["usage"].get("published_receipt") is not None:
            return {"decision": "needs_evidence"}, None
        publication = {
            "schema_version": PUBLICATION,
            "occurrence_id": occurrence,
            "run_id": original["run_id"],
            "attempt_id": original["attempt_id"],
            "step_id": original["step_id"],
            "observed_version": original.get("version"),
            "original_evidence_ref": original.get("evidence_ref"),
            "native_details_id": detail["details_id"],
            "usage_receipt": native,
        }
        return {
            "decision": "repair",
            "issue_ref": f"{PUBLICATION}/{occurrence}",
            "generation": GENERATION,
        }, publication

    def _repair(self, connection, key, body):
        issue = body.get("issue_ref")
        prefix = PUBLICATION + "/"
        occurrence = (
            issue[len(prefix) :]
            if isinstance(issue, str) and issue.startswith(prefix)
            else None
        )
        if not is_digest(occurrence) or body.get("generation") != GENERATION:
            return None, None
        triage = self._get(connection, digest(["triage", OWNER, occurrence]))
        if triage is None or triage["result"].get("issue_ref") != issue:
            return None, None
        publication = triage["publication"]
        return {
            "fixed_version": publication_version(publication),
            "evidence_ref": f"{PUBLICATION}/{key}",
        }, publication

    def _replay(self, connection, body):
        row = body.get("observation")
        occurrence = occurrence_id(row)
        issue, version = body.get("issue_ref"), body.get("fixed_version")
        if (
            occurrence is None
            or occurrence != body.get("occurrence_id")
            or issue != f"{PUBLICATION}/{occurrence}"
            or body.get("issue_owner") != OWNER
            or body.get("acquisition") != "reuse_only"
            or body.get("original_occurrence_id")
            != row.get("original_occurrence_id", occurrence)
        ):
            return None
        triage = self._get(connection, digest(["triage", OWNER, occurrence]))
        repaired = self._get(connection, digest(["repair", OWNER, issue, GENERATION]))
        if (
            triage is None
            or repaired is None
            or repaired["result"].get("fixed_version") != version
            or triage["request"]["payload"]["observation"] != row
        ):
            return {"verdict": "unknown"}
        publication = repaired["publication"]
        check = feedback.evaluate_usage(
            triage["publication"]["usage_receipt"],
            publication["usage_receipt"],
            receipt_required=True,
        )
        verified = (
            check["actual"] == row["expected"]
            and publication == triage["publication"]
            and publication_version(publication) == version
        )
        return {
            "verdict": "verified" if verified else "regressed",
            "verified_version": version,
            "evidence_ref": repaired["result"]["evidence_ref"],
        }

    def _report(self, connection, body):
        occurrence = body.get("occurrence_id")
        issue, version = body.get("issue_ref"), body.get("fixed_version")
        prior = self._get(
            connection, digest(["replay", OWNER, occurrence, OWNER, issue, version])
        )
        if (
            prior is None
            or body.get("origin_owner") != OWNER
            or body.get("verdict") not in ("verified", "regressed")
        ):
            return None
        result = prior["result"]
        if (
            result.get("verified_version") != version
            or result.get("verdict") != body["verdict"]
            or result.get("evidence_ref") != body.get("evidence_ref")
            or prior["request"]["payload"].get("original_occurrence_id")
            != body.get("original_occurrence_id")
        ):
            return None
        return {"recorded": True}

    def dispatch(self, action, request):
        key, body = validate_action(action, request)
        if action == "reconcile":
            return self.reconcile(body)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db, timeout=20)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS actions (action_id TEXT PRIMARY KEY, receipt TEXT NOT NULL)"
            )
            connection.execute("BEGIN IMMEDIATE")
            saved = self._get(connection, key)
            if saved is not None:
                if digest(saved["request"]) != digest(request):
                    raise ValueError("conflicting action request")
                return {"result": saved["result"]}

            publication = None
            if action == "triage":
                result, publication = self._triage(body)
            elif action == "repair":
                result, publication = self._repair(connection, key, body)
            elif action == "replay":
                result = self._replay(connection, body)
            else:
                result = self._report(connection, body)
            if result is None:
                return {"state": "unknown"}
            receipt = {"request": request, "result": result}
            if publication is not None:
                receipt["publication"] = publication
            connection.execute(
                "INSERT INTO actions VALUES (?, ?)", (key, canonical_json(receipt))
            )
            return {"result": result}


@feedback.observed_entry("feedback_owner", owner=True)
def main(argv=None, *, runtime: EntryDiagnostics):
    parser = DiagnosticArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--sidecar", action="append", type=Path, default=[])
    parser.add_argument(
        "--sidecar-dir", action="append", type=Path, default=[],
        help="read original observations from this directory; may be repeated",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for action in (*ACTIONS, "reconcile"):
        commands.add_parser(action)
    for action in ("get-action", "get-usage"):
        commands.add_parser(action).add_argument("action_id")
    history = commands.add_parser("runtime-history", help="cold read of a native retrieval attempt")
    history.add_argument("--run-id", required=True)
    history.add_argument("--attempt-id", required=True)
    history.add_argument("--step-id")
    args = parser.parse_args(argv)
    runtime.begin(args.action, persist=args.action in ACTIONS and state_root() is not None)
    if args.action == "runtime-history":
        print(canonical_json(read_history(args.run_id, args.attempt_id, args.step_id)))  # protocol-stdout: runtime-history machine reply
        return 0
    if args.db is None:
        parser.error("--db is required for feedback actions")
    owner = OwnerRuntime(args.db, args.sidecar, sidecar_dirs=args.sidecar_dir)
    exit_code = 0
    payload: dict[str, Any] = {}
    try:
        if args.action in ("get-action", "get-usage"):
            receipt = owner.read(args.action_id)
            if receipt is not None:
                if args.action == "get-action":
                    payload = {
                        "receipt": {
                            name: receipt[name] for name in ("request", "result")
                        }
                    }
                elif receipt["request"]["kind"] == "repair":
                    publication = receipt.get("publication")
                    if publication is not None and publication_version(publication) == receipt[
                        "result"
                    ].get("fixed_version"):
                        payload = {"publication": publication}
        else:
            payload = owner.dispatch(
                args.action, json.load(sys.stdin, object_pairs_hook=unique_object)
            )
    except (ValueError, OSError, sqlite3.Error, RecursionError) as error:
        feedback.report_entry_failure("feedback_owner", args.action, error, publish=False, runtime=runtime)
        payload = {"state": "unknown", "error_type": type(error).__name__}
        exit_code = 2
    print(canonical_json(payload))  # protocol-stdout: action result machine reply
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
