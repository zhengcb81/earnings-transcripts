"""Validate ET feedback action identity and derive native usage values."""
from __future__ import annotations

import hashlib
import json
import re

from ..contracts.retrieval_protocol import parse_usage
from .transcript_feedback_contract import (
    CHECK_BATCH_ITEM,
    CHECK_BATCH_OUTCOME,
    CHECK_OUTCOME_NAMING,
    OBSERVATION_SCHEMA,
)
from .runtime_scope import OWNER as OWNER


ACTIONS = ("triage", "repair", "replay", "report")
IDENTITY = ("owner", "origin_owner", "run_id", "attempt_id", "step_id", "check_id")


#: The checks that can end one step: the transcript result, one batch item and
#: the whole batch.
TERMINAL_CHECKS = (
    CHECK_OUTCOME_NAMING,
    CHECK_BATCH_ITEM,
    CHECK_BATCH_OUTCOME,
)
PUBLICATION = "et-usage-publication/1"
GENERATION = "usage-recovery-v1"
HEX = re.compile(r"[a-f0-9]{64}")


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def is_digest(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def occurrence_id(row):
    if (
        isinstance(row, dict)
        and row.get("schema_version") == OBSERVATION_SCHEMA
        and row.get("owner") == row.get("origin_owner") == OWNER
        and all(isinstance(row.get(key), str) and row[key].strip() for key in IDENTITY)
    ):
        return digest([row[key] for key in IDENTITY])
    return None


def validate_action(action, request):
    if not isinstance(request, dict):
        raise ValueError("expected a feedback action")
    key, body = request.get("action_id"), request.get("payload")
    if (
        request.get("schema_version") != "feedback-action/1"
        or request.get("owner") != OWNER
        or request.get("kind") != action
        or request.get("method") != ("lookup" if action == "reconcile" else "submit")
        or not is_digest(key)
        or not isinstance(body, dict)
        or request.get("request_digest") != digest([OWNER, action, key, body])
    ):
        raise ValueError("invalid action envelope")
    occurrence = body.get("occurrence_id")
    if action in ("triage", "reconcile"):
        scope = [occurrence]
    elif action == "repair":
        scope = [body.get("issue_ref"), body.get("generation")]
    else:
        scope = [occurrence, OWNER, body.get("issue_ref"), body.get("fixed_version")]
        if action == "report":
            scope.append(body.get("verdict"))
    if key != digest([action, OWNER, *scope]):
        raise ValueError("invalid action scope")
    return key, body


def terminal_detail(detail, step_id):
    """The native usage receipt of one step, whatever its terminal check is.

    A transcript step reports the receipt of its own request; a batch item
    reports the receipt of the one request that item dispatched. A receipt
    whose usage is unknown stays unknown: zero is never substituted.
    """
    stored = detail.get("usage")
    request = detail.get("request")
    if not isinstance(stored, dict) or not isinstance(request, dict):
        return None
    receipt = stored.get("native_receipt")
    if not isinstance(receipt, dict):
        return None
    usage = parse_usage(receipt.get("usage"))
    request_id = request.get("request_id")
    if (
        (request_id is not None and not isinstance(request_id, str))
        or step_id != (request_id or f"{detail.get('operation')}-without-request-id")
        or receipt.get("schema_version") != "earnings-retrieval-usage/1"
        or receipt.get("request_id") != request_id
        or receipt.get("usage_complete") is not True
        or usage is None
    ):
        return None
    return {
        "schema_version": receipt["schema_version"],
        "request_id": request_id,
        "usage_complete": True,
        "usage": usage,
    }


def native_usage(detail, step_id):
    stored = detail.get("usage")
    request = detail.get("request")
    if not isinstance(stored, dict) or not isinstance(request, dict):
        return None
    receipt = stored.get("native_receipt")
    if not isinstance(receipt, dict):
        return None
    usage = parse_usage(receipt.get("usage"))
    operation = detail.get("operation")
    request_id = request.get("request_id")
    if (
        operation not in ("discover", "fetch", "fetch-candidate")
        or (request_id is not None and not isinstance(request_id, str))
        or step_id != (request_id or f"{operation}-without-request-id")
        or receipt.get("schema_version") != "earnings-retrieval-usage/1"
        or receipt.get("request_id") != request_id
        or receipt.get("usage_complete") is not True
        or usage is None
    ):
        return None
    # Project only the native wire fields. Additional local diagnostics do not
    # become a consumer gate or enter the recovered publication.
    return {
        "schema_version": receipt["schema_version"],
        "request_id": request_id,
        "usage_complete": True,
        "usage": usage,
    }


def publication_version(publication):
    return f"{PUBLICATION}/{digest(publication)}"
