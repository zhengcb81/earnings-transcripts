"""Map each measured action or refusal onto owner observation records."""

from __future__ import annotations

from .retrieval_diagnostics import exception_trace
from .runtime_logging import EntryDiagnostics, record_local_failure
from .runtime_scope import step_id as _step_id, run_identity, safe_public_word
from .transcript_feedback_checks import (
    evaluate_content_reference,
    evaluate_outcome_naming,
    evaluate_period_ownership,
    evaluate_usage,
)
from .transcript_feedback_contract import (
    AUDIT_OUTCOME_VOCABULARY,
    CHECK_ACTION_STARTED,
    CHECK_INVOCATION_REFUSAL,
    CHECK_STORED_ORIGINAL,
    ISSUE_AUDIT_OUTCOME,
    is_text,
    refusal_step,
)
from .transcript_feedback_detail import build_details, now
from .transcript_feedback_store import FeedbackRecorder
from collections.abc import Mapping, Sequence
from typing import Any


def begin_step(
    recorder: FeedbackRecorder | None,
    *,
    request: Any,
    operation: str,
    branch: str | None = None,
    evidence_ref: str | None = None,
    parent_step_id: str | None = None,
    terminal_check_id: str | None = None,
    failure_prefix: str = "feedback_write_failed",
) -> dict[str, Any] | None:
    """Record that the action started, before it can reach a terminal state.

    A run that is interrupted after this record and before its result leaves
    a started observation with no result: the final state is unknown, and an
    unknown is reconciled rather than retried. ``terminal_check_id`` names
    the check that ends this step, so a consumer can pair the two rows.
    """
    if recorder is None:
        return None
    try:
        started_at = now()
        details = build_details(
            request=request,
            result={},
            operation=operation,
            native_receipt=None,
            published_receipt=None,
            phase="started",
            branch=branch,
            started_at=started_at,
        )
        reference = safe_public_word(evidence_ref, fallback="evidence")
        if not is_text(reference) and isinstance(request, Mapping):
            reference = safe_public_word(request.get("request_id"), fallback="request")
        recorder.record(
            step_id=_step_id(request, operation),
            check_id=CHECK_ACTION_STARTED,
            expected="started",
            actual="started",
            disposition="expected",
            evidence_ref=reference,
            details=details,
            parent_step_id=parent_step_id,
            terminal_check_id=terminal_check_id,
        )
        return details
    except Exception:  # pragma: no cover - defensive, never a crash
        recorder.note_failure(f"{failure_prefix}:projection_error")
        return None


def emit_observations(
    recorder: FeedbackRecorder | None,
    *,
    request: Any,
    result: Any,
    operation: str,
    native_receipt: Any,
    published_receipt: Any,
    receipt_required: bool,
    evidence_ref: str | None = None,
    branch: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    worker_diagnostics: Any = None,
) -> list[dict[str, Any]]:
    """Project this run's native facts into the cross-repository observation.

    One observation per check, one independent object each. The projection
    never touches stdout or stderr and never raises. ``evidence_ref`` is the
    public evidence of this run — an opaque repository-local identifier the
    host or the controlled replay entry already owns; the redacted detail
    record is referenced separately through ``details_ref``. The child
    occurrence is merged once, into the single detail record the owning
    parent process writes, so a sibling success never masks this failure.
    """
    if recorder is None:
        return []
    try:
        step_id = _step_id(request, operation)
        details = build_details(
            request=request,
            result=result,
            operation=operation,
            native_receipt=native_receipt,
            published_receipt=published_receipt,
            phase="finished",
            branch=branch,
            started_at=started_at,
            finished_at=finished_at,
            attempted=branch == "provider",
            worker=worker_diagnostics,
        )
        checks = (
            evaluate_outcome_naming(result),
            evaluate_period_ownership(request, result),
            evaluate_content_reference(result),
            evaluate_usage(
                native_receipt, published_receipt, receipt_required=receipt_required
            ),
        )
        emitted: list[dict[str, Any]] = []
        # Without a host-supplied reference the native request id is this run's
        # public evidence: an opaque identifier of the native receipt, with no
        # credential, path or command in it. A host-supplied reference is
        # published under the same rule, so an unsafe value can never carry a
        # URL query or forged text into a public artifact.
        reference = safe_public_word(evidence_ref, fallback="evidence")
        if not is_text(reference) and isinstance(request, Mapping):
            reference = safe_public_word(request.get("request_id"), fallback="request")
        for check in checks:
            recorder.record(
                step_id=step_id,
                check_id=check["check_id"],
                expected=check["expected"],
                actual=check["actual"],
                disposition=check["disposition"],
                issue_key=check.get("issue_key"),
                evidence_ref=reference,
                details=details,
            )
            emitted.append(check)
        return emitted
    except Exception:  # pragma: no cover - defensive, never a crash
        recorder.note_failure("feedback_write_failed:projection_error")
        return []


def emit_invocation_refusal(
    recorder: FeedbackRecorder | None,
    *,
    entry: str,
    stage: str,
    refusal_code: str,
    location: str,
    argument: str | None = None,
    runtime: EntryDiagnostics | None = None,
    error: BaseException | None = None,
) -> None:
    """Record one refused ordinary invocation: reason and place, honestly.

    A normal refusal is kept as a fact with ``expected`` disposition — it
    needs no repair. The sanitized reason words, the stage and the
    repository-relative location live in the detail record; raw argv never
    does.
    """
    refusal: dict[str, Any] = {
        "entry": entry,
        "refusal_code": refusal_code,
        "stage": stage,
        "location": location,
        "argument": argument,
    }
    if error is not None:
        refusal["exception_trace"] = exception_trace(error)
    if runtime is not None:
        refusal = runtime.record("invocation_refusal", refusal)
    else:
        identity = (recorder.run_id, recorder.attempt_id) if recorder is not None else run_identity()
        record_local_failure("invocation_refusal", refusal, identity=identity)
    if recorder is None:
        return
    details = build_details(
        request={},
        result={},
        operation="cli",
        native_receipt=None,
        published_receipt=None,
        phase="refused",
        branch="refusal",
        extra=refusal,
    )
    recorder.record(
        step_id=refusal_step(details),
        check_id=CHECK_INVOCATION_REFUSAL,
        expected="refusal_recorded",
        actual="refusal_recorded",
        disposition="expected",
        details=details,
    )


def emit_stored_original_audit(
    recorder: FeedbackRecorder | None, records: Sequence[Mapping[str, Any]]
) -> None:
    """One observation per audited stored original, located by its relative file
    reference from the native report. The transcript body never enters feedback.

    The outcome word is the documented vocabulary of the audit; a documented
    outcome (including ``corrupt``) is a fact with ``expected`` disposition —
    the audit did its job. Every file in the batch is emitted, so a successful
    sibling never masks a failed or unknown one.
    """
    if recorder is None:
        return
    for record in records:
        outcome = record.get("outcome")
        documented = outcome in AUDIT_OUTCOME_VOCABULARY
        extra = {
            name: record.get(name)
            for name in (
                "file",
                "outcome",
                "error_code",
                "ticker",
                "quarter",
                "file_sha256",
                "file_bytes",
                "body_bytes",
                "receipt_kind",
            )
            if record.get(name) is not None
        }
        diagnostics = record.get("diagnostics")
        if diagnostics:
            extra["diagnostics"] = list(diagnostics)
        details = build_details(
            request={},
            result={},
            operation="audit",
            native_receipt=None,
            published_receipt=None,
            phase="finished",
            branch="audit",
            extra=extra,
        )
        recorder.record(
            step_id=str(record.get("file", "")),
            check_id=CHECK_STORED_ORIGINAL,
            expected=str(outcome),
            actual=str(outcome),
            disposition="expected" if documented else "deviation",
            issue_key=None if documented else ISSUE_AUDIT_OUTCOME,
            details=details,
        )
