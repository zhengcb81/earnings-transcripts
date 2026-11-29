"""Pure interpretation of the provider result, period, content and usage facts."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json

from .transcript_feedback_contract import (
    BATCH_ITEM_STATUSES,
    CHECK_BATCH_ITEM,
    CHECK_CONTENT_REFERENCE,
    CHECK_OUTCOME_NAMING,
    CHECK_PERIOD_OWNERSHIP,
    CHECK_USAGE_ACCOUNTING,
    COMPLETION_SUCCESS_STATUSES,
    ISSUE_BATCH_ITEM,
    ISSUE_CONTENT_REFERENCE,
    ISSUE_OUTCOME_NAMING,
    ISSUE_PERIOD_ATTRIBUTION,
    ISSUE_USAGE_RECEIPT,
    REASON_STATUS,
    SOURCE_UNAVAILABLE_STATUSES,
    STATUS_VOCABULARY,
    is_text,
)
from typing import Any, Mapping


def requested_period(request: Any) -> str | None:
    """The exact fiscal period one request binds, as ``YYYY-Qn``."""
    if not isinstance(request, Mapping):
        return None
    year = request.get("fiscal_year")
    quarter = request.get("fiscal_quarter")
    if type(year) is not int or type(quarter) is not int:
        return None
    if not 1990 <= year <= 2100 or not 1 <= quarter <= 4:
        return None
    return f"{year}-Q{quarter}"


def _item_period(item: Mapping[str, Any]) -> str | None:
    year = item.get("year")
    if isinstance(year, str) and year.isdigit():
        year = int(year)
    if type(year) is not int:
        return None
    quarter = item.get("period", item.get("quarter"))
    if isinstance(quarter, str):
        stripped = quarter.strip().upper()
        if stripped.startswith("Q") and stripped[1:].isdigit():
            quarter = int(stripped[1:])
    if type(quarter) is not int:
        return None
    if not 1990 <= year <= 2100 or not 1 <= quarter <= 4:
        return None
    return f"{year}-Q{quarter}"


def native_payload_bytes(result: Any) -> bytes | None:
    """The original provider response bytes, when the result carries them."""
    if not isinstance(result, Mapping):
        return None
    payload = result.get("provider_payload_base64")
    if not isinstance(payload, str) or not payload:
        return None
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None


def native_period(result: Any) -> str | None:
    """Re-derive the provider document's period from the original bytes.

    Only the FMP JSON envelope is independently readable here. Any other
    payload shape stays ``None``: the native truth is unknown, never guessed.
    """
    raw = native_payload_bytes(result)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, list):
        return None
    periods = {
        period
        for item in data
        if isinstance(item, Mapping)
        for period in [_item_period(item)]
        if period is not None
    }
    if len(periods) != 1:
        return None
    return periods.pop()


def content_reference_state(result: Any) -> str:
    """Compare the declared provider-payload reference with the returned bytes.

    ``reference_matches_bytes`` — the declared digest is the digest of the
    returned original response. ``reference_mismatch`` — the digest does not
    describe those bytes. ``reference_absent`` — the result declares no
    digest. ``reference_unverifiable`` — a digest is declared but the result
    carries no original bytes to check it against.
    """
    if not isinstance(result, Mapping):
        return "reference_absent"
    declared = result.get("provider_payload_sha256")
    if not is_text(declared):
        return "reference_absent"
    raw = native_payload_bytes(result)
    if raw is None:
        return "reference_unverifiable"
    if hashlib.sha256(raw).hexdigest() != declared:
        return "reference_mismatch"
    return "reference_matches_bytes"


def reason_status(reason: Any) -> str | None:
    """The mandated status word of one named reason, or ``None``."""
    if not is_text(reason):
        return None
    if reason in REASON_STATUS:
        return REASON_STATUS[reason]
    if reason.startswith("provider_http_"):
        return "provider_error"
    return None


def evaluate_batch_item(status: Any) -> dict[str, str]:
    """Check one batch item's own outcome word against the documented set.

    A documented word is a fact: the item ended in a state the batch
    vocabulary names, whether that state is a success, a legal empty result
    or a named failure. An undocumented word is a deviation.
    """
    word = status if is_text(status) else "unknown"
    if word in BATCH_ITEM_STATUSES:
        return {
            "check_id": CHECK_BATCH_ITEM,
            "expected": word,
            "actual": word,
            "disposition": "expected",
        }
    return {
        "check_id": CHECK_BATCH_ITEM,
        "expected": "documented_status",
        "actual": word,
        "disposition": "deviation",
        "issue_key": ISSUE_BATCH_ITEM,
    }


def evaluate_published_checks(
    request: Any,
    result: Any,
    native_receipt: Any,
    published_receipt: Any,
    *,
    receipt_required: bool,
) -> tuple[dict[str, str], ...]:
    """The four published checks of one retrieval step, in their frozen order."""
    return (
        evaluate_outcome_naming(result),
        evaluate_period_ownership(request, result),
        evaluate_content_reference(result),
        evaluate_usage(
            native_receipt, published_receipt, receipt_required=receipt_required
        ),
    )


def evaluate_outcome_naming(result: Any) -> dict[str, str]:
    """Check the business status word against the published named reasons."""
    status = result.get("status") if isinstance(result, Mapping) else None
    if not is_text(status):
        return {
            "check_id": CHECK_OUTCOME_NAMING,
            "expected": "documented_status",
            "actual": "undocumented_status",
            "disposition": "deviation",
            "issue_key": ISSUE_OUTCOME_NAMING,
        }
    reason = result.get("error_code") if isinstance(result, Mapping) else None
    if is_text(reason):
        mandated = reason_status(reason)
        if mandated is None:
            return {
                "check_id": CHECK_OUTCOME_NAMING,
                "expected": "documented_status",
                "actual": "undocumented_status",
                "disposition": "deviation",
                "issue_key": ISSUE_OUTCOME_NAMING,
            }
        expected = mandated
    else:
        expected = status if status in STATUS_VOCABULARY else "documented_status"
        if expected == "documented_status":
            return {
                "check_id": CHECK_OUTCOME_NAMING,
                "expected": "documented_status",
                "actual": "undocumented_status",
                "disposition": "deviation",
                "issue_key": ISSUE_OUTCOME_NAMING,
            }
    if expected == status:
        return {
            "check_id": CHECK_OUTCOME_NAMING,
            "expected": expected,
            "actual": status,
            "disposition": "expected",
        }
    return {
        "check_id": CHECK_OUTCOME_NAMING,
        "expected": expected,
        "actual": status,
        "disposition": "deviation",
        "issue_key": ISSUE_OUTCOME_NAMING,
    }


def evaluate_period_ownership(request: Any, result: Any) -> dict[str, str]:
    """Check that a claimed document really is the requested period.

    The requirement is one-directional: the run may attribute the requested
    period to a document only when the original provider response itself
    proves that period. A run that attributes nothing is never a deviation,
    and a run whose native proof is unavailable stays ``unknown`` instead of
    being called wrong.
    """
    status = result.get("status") if isinstance(result, Mapping) else None
    if status != "fetched":
        return {
            "check_id": CHECK_PERIOD_OWNERSHIP,
            "expected": "not_attributed",
            "actual": "not_attributed",
            "disposition": "expected",
        }
    period = native_period(result)
    if period is None:
        return {
            "check_id": CHECK_PERIOD_OWNERSHIP,
            "expected": "unknown",
            "actual": "requested_period_attributed",
            "disposition": "unknown",
        }
    wanted = requested_period(request)
    if wanted is None or period != wanted:
        return {
            "check_id": CHECK_PERIOD_OWNERSHIP,
            "expected": "not_attributed",
            "actual": "requested_period_attributed",
            "disposition": "deviation",
            "issue_key": ISSUE_PERIOD_ATTRIBUTION,
        }
    return {
        "check_id": CHECK_PERIOD_OWNERSHIP,
        "expected": "requested_period_attributed",
        "actual": "requested_period_attributed",
        "disposition": "expected",
    }


def evaluate_content_reference(result: Any) -> dict[str, str]:
    """Check the declared content reference against the returned original bytes."""
    state = content_reference_state(result)
    if state == "reference_mismatch":
        return {
            "check_id": CHECK_CONTENT_REFERENCE,
            "expected": "reference_matches_bytes",
            "actual": state,
            "disposition": "deviation",
            "issue_key": ISSUE_CONTENT_REFERENCE,
        }
    return {
        "check_id": CHECK_CONTENT_REFERENCE,
        "expected": state,
        "actual": state,
        "disposition": "expected",
    }


def evaluate_usage(
    native_receipt: Any, published_receipt: Any, *, receipt_required: bool
) -> dict[str, str]:
    """Check the native usage fact against what the run actually published.

    ``native_receipt`` is the supervisor's final usage receipt, or ``None``
    when this run had no supervisor (the cooperative test seam), in which case
    the final usage of the operation is unknown by construction. A receipt
    that ``--report-usage`` promised but never published is a deviation: a
    consumer that reconciles cost from the receipt must not have to guess
    whether the provider was called.
    """
    if not isinstance(native_receipt, Mapping):
        return {
            "check_id": CHECK_USAGE_ACCOUNTING,
            "expected": "usage_unknown",
            "actual": "usage_unknown",
            "disposition": "unknown",
        }
    complete = (
        native_receipt.get("usage_complete") is True
        and isinstance(native_receipt.get("usage"), Mapping)
    )
    expected = "usage_known" if complete else "usage_unknown"
    if receipt_required and not isinstance(published_receipt, Mapping):
        actual = "usage_missing"
    elif isinstance(published_receipt, Mapping):
        published_complete = (
            published_receipt.get("usage_complete") is True
            and isinstance(published_receipt.get("usage"), Mapping)
        )
        actual = "usage_known" if published_complete else "usage_unknown"
    else:
        actual = expected
    if actual == expected:
        disposition = "expected" if expected == "usage_known" else "unknown"
        return {
            "check_id": CHECK_USAGE_ACCOUNTING,
            "expected": expected,
            "actual": actual,
            "disposition": disposition,
        }
    return {
        "check_id": CHECK_USAGE_ACCOUNTING,
        "expected": expected,
        "actual": actual,
        "disposition": "deviation",
        "issue_key": ISSUE_USAGE_RECEIPT,
    }


def completion_state(result: Any, *, attempted: bool | None) -> dict[str, Any]:
    """Whether the operation actually completed, kept apart from the status word.

    ``attempted`` is ``True`` when the run reached the provider path, ``False``
    when it was refused before any provider work, and ``None`` when the fact is
    unknown (a started record that has not reached a terminal state).
    """
    status = result.get("status") if isinstance(result, Mapping) else None
    completed = is_text(status) and status in COMPLETION_SUCCESS_STATUSES
    return {"operation_completed": completed, "attempted": attempted}


def source_availability_state(result: Any) -> str | None:
    """Whether the requested source material is available after this run.

    ``source_delivered`` — the document body was fetched. ``source_located`` —
    a candidate was discovered without the body. ``source_unavailable`` — the
    refusal that denied the material is documented. ``source_unknown`` — the
    run failed after attempting, so availability is unknown. ``None`` — no
    terminal result exists yet.
    """
    status = result.get("status") if isinstance(result, Mapping) else None
    if not is_text(status):
        return None
    if status == "fetched":
        return "source_delivered"
    if status == "discovered":
        return "source_located"
    if status in SOURCE_UNAVAILABLE_STATUSES:
        return "source_unavailable"
    return "source_unknown"
