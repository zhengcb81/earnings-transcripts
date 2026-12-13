"""ET feedback wire vocabulary and stable occurrence identities."""

from __future__ import annotations

import hashlib
import json

from typing import Any, Mapping, TypeGuard


OBSERVATION_SCHEMA = "feedback-observation/1"
DETAIL_SCHEMA = "earnings-transcripts-feedback-detail/1"
ADAPTER_VERSION = "earnings-transcripts-feedback/1.0.0"

DISPOSITIONS = ("expected", "deviation", "unknown")

#: The published status vocabulary of the two result contracts. The
#: transcript result (``earnings-transcript-result/1`` and ``/2``) and the
#: discovery result (``earnings-transcript-discovery-result/1``) share every
#: failure status and differ in their success status: ``fetched`` for a
#: document, ``discovered`` for a candidate. A status outside this vocabulary
#: is an undocumented status word.
STATUS_VOCABULARY = frozenset(
    {
        "fetched",
        "discovered",
        "not_found",
        "ambiguous",
        "unsupported",
        "unavailable",
        "not_authorized",
        "rate_limited",
        "provider_error",
        "deadline_exceeded",
        "content_too_large",
        "provenance_rejected",
        "invalid_request",
    }
)

#: The published mapping from one named reason to its mandated status word.
#: A named reason that is absent here is an undocumented reason word.
REASON_STATUS = {
    # request and contract
    "request_schema": "invalid_request",
    "invalid_json": "invalid_request",
    "request_too_large": "invalid_request",
    "source_payload_flag": "invalid_request",
    "source_payload_not_valid_for_discovery": "invalid_request",
    "candidate_request_schema_or_identity": "invalid_request",
    # provider availability
    "provider_unavailable": "unsupported",
    "provider_disabled": "unavailable",
    "provider_cost_unknown": "unavailable",
    "provider_cost_budget_exceeded": "unavailable",
    "candidate_discovery_unavailable": "unsupported",
    "candidate_fetch_unavailable": "unsupported",
    "unsupported_market": "unsupported",
    "unsupported_exchange": "unsupported",
    # credentials and entitlement
    "provider_credentials_missing": "unavailable",
    "provider_credentials_file_unavailable": "unavailable",
    "provider_credentials_file_invalid": "unavailable",
    "provider_credentials_file_empty": "unavailable",
    "provider_credentials_rejected": "unavailable",
    "provider_entitlement_required": "unavailable",
    "provider_entitlement_denied": "unavailable",
    # provenance and identity
    "provider_identity_or_host": "provenance_rejected",
    "candidate_effective_url_or_mime": "provenance_rejected",
    # throttling and failure
    "provider_http_429": "rate_limited",
    "provider_response": "provider_error",
    "provider_credentials_leaked": "provider_error",
    "unexpected_provider_failure": "provider_error",
    "retrieval_worker_failure": "provider_error",
    "provider_deadline": "deadline_exceeded",
    # content limits
    "byte_limit": "content_too_large",
    # period and cutoff
    "call_after_as_of": "not_found",
    "selected_record_not_found": "not_found",
    "publication_after_as_of": "not_found",
    # batch-only period resolution
    "need_explicit_periods": "period_unresolved",
    # batch-only target lock (ET-G06): another writer owns this exact target,
    # so this item obtained no source material from any provider in this run.
    "target_lock_held": "unavailable",
}

#: Issue keys are the owner-approved rule signatures of a deviation.
ISSUE_OUTCOME_NAMING = "transcript-outcome-naming"
ISSUE_PERIOD_ATTRIBUTION = "transcript-period-attribution"
ISSUE_CONTENT_REFERENCE = "transcript-content-reference"
ISSUE_USAGE_RECEIPT = "transcript-usage-receipt"
ISSUE_AUDIT_OUTCOME = "transcript-audit-outcome"

#: The stable names of the checks this projection emits. Every check carries
#: its own name; nothing infers a name from the result words, because two
#: different checks can produce the same words.
CHECK_OUTCOME_NAMING = "outcome-naming"
CHECK_PERIOD_OWNERSHIP = "exact-period-ownership"
CHECK_CONTENT_REFERENCE = "content-reference"
CHECK_USAGE_ACCOUNTING = "usage-accounting"
CHECK_ACTION_STARTED = "action-started"
CHECK_INVOCATION_REFUSAL = "invocation-refusal"
CHECK_STORED_ORIGINAL = "stored-original-audit"
#: The stable check of one batch item's own terminal outcome: its stage, its
#: result, whether it was dispatched and its original metering state.
CHECK_BATCH_ITEM = "batch-item"
#: The stable check of the whole batch's own terminal outcome: its real exit
#: code, its manifest and its measured budget.
CHECK_BATCH_OUTCOME = "batch-outcome"

#: The stable step id of the whole batch. Every item names it as its parent
#: step, so one run's items stay together without sharing an identity.
BATCH_STEP_ID = "batch"

#: The owner-approved rule signature of an undocumented batch item status.
ISSUE_BATCH_ITEM = "transcript-batch-item"

#: The documented terminal outcomes of one batch item. A status outside this
#: vocabulary is an undocumented outcome word.
BATCH_ITEM_STATUSES = frozenset(
    {
        "fetched",
        "discovered",
        "reused",
        "legacy_unverified",
        "unknown",
        "output_conflict",
        "not_found",
        "ambiguous",
        "not_dispatched",
        "provider_error",
        "unavailable",
        "not_authorized",
        "rate_limited",
        "unsupported",
        "deadline_exceeded",
        "content_too_large",
        "provenance_rejected",
        "invalid_request",
        "period_unresolved",
        "output_limit",
    }
)

#: The batch item outcomes that are legitimate empty results: the period has
#: no call, so the run did its job and nothing is missing.
BATCH_ITEM_EMPTY_STATUSES = frozenset({"not_found", "ambiguous"})

#: The batch item outcomes that mean the item did not obtain its document.
#: A legal empty result (``not_found``/``ambiguous``) is not one of them.
BATCH_ITEM_FAILURE_STATUSES = frozenset(
    {
        "provider_error",
        "unavailable",
        "not_authorized",
        "rate_limited",
        "unsupported",
        "deadline_exceeded",
        "content_too_large",
        "provenance_rejected",
        "invalid_request",
        "period_unresolved",
        "output_conflict",
        "output_limit",
        "unknown",
    }
)

#: The batch item outcomes that completed their work: the document is in
#: hand, whether it was fetched or an original was reused.
BATCH_ITEM_SUCCESS_STATUSES = frozenset(
    {"fetched", "discovered", "reused", "legacy_unverified"}
)

#: The stable step id of one refused ordinary invocation; the owning entry is
#: a word inside the detail record, never a path or command.
REFUSAL_STEP_ID = "cli-refusal"

#: The documented per-file outcomes of the local stored-original audit. An
#: outcome outside this vocabulary is an undocumented outcome word.
AUDIT_OUTCOME_VOCABULARY = frozenset(
    {
        "verified",
        "legacy_unverified",
        "identity_missing",
        "identity_mismatch",
        "period_mismatch",
        "corrupt",
        "receipt_invalid",
        "receipt_mismatch",
    }
)

#: The documented failure outcomes of the local stored-original audit,
#: matching ``transcript_artifact.FAILURE_OUTCOMES``.
AUDIT_FAILURE_OUTCOMES = frozenset(
    {
        "identity_mismatch",
        "period_mismatch",
        "corrupt",
        "receipt_invalid",
        "receipt_mismatch",
    }
)

#: Result statuses that mean the requested source material was not obtained,
#: with the refusal documented. A status outside success/refusal is unknown.
SOURCE_UNAVAILABLE_STATUSES = frozenset(
    {
        "not_found",
        "ambiguous",
        "unsupported",
        "unavailable",
        "not_authorized",
        "rate_limited",
        "invalid_request",
        "content_too_large",
        "provenance_rejected",
    }
)
COMPLETION_SUCCESS_STATUSES = frozenset({"fetched", "discovered"})

#: The same-identity writer lock: how long a process waits for a busy lock
#: before it defers the delivery to the next attempt, and how long a lock
#: untouched by its owner survives before it is treated as abandoned.


def is_text(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and value != ""


def observation_id(
    *, owner: str, run_id: str, attempt_id: str, step_id: str, check_id: str
) -> str:
    """The stable identity of one observation: a replay reuses the same id."""
    raw = "|".join((owner, run_id, attempt_id, step_id, check_id))
    return "fb-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def details_id(details: Mapping[str, Any]) -> str:
    """A content-derived id for one detail record."""
    raw = json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "fb-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def refusal_step(detail: Mapping[str, Any]) -> str:
    """Retries share a site, independent entry points keep their own occurrence."""
    site = {
        key: detail.get(key)
        for key in ("entry", "stage", "refusal_code", "location", "argument")
    }
    return f"{REFUSAL_STEP_ID}-{details_id(site)}"
