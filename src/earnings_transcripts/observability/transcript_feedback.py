"""ET command feedback integration and the published observation interfaces."""

from __future__ import annotations

import argparse
import sys

from functools import wraps
from .retrieval_diagnostics import exception_trace
from .runtime_logging import (
    EntryDiagnostics,
    record_local_failure as record_local_failure,
    track_entry,
)
from .runtime_scope import (
    FEEDBACK_ATTEMPT_ID_ENV as FEEDBACK_ATTEMPT_ID_ENV,
    FEEDBACK_DIR_ENV as FEEDBACK_DIR_ENV,
    FEEDBACK_DISABLED_ENV as FEEDBACK_DISABLED_ENV,
    FEEDBACK_ENABLE_ENV as FEEDBACK_ENABLE_ENV,
    FEEDBACK_OUT_ENV as FEEDBACK_OUT_ENV,
    FEEDBACK_RUN_ID_ENV as FEEDBACK_RUN_ID_ENV,
    FEEDBACK_STATE_ROOT_ENV as FEEDBACK_STATE_ROOT_ENV,
    OWNER as OWNER,
    default_state_root as default_state_root,
    redact_text,
    run_identity as run_identity,
    safe_public_word as safe_public_word,
    state_root as state_root,
    storage_path as storage_path,
)
from .transcript_feedback_batch import BatchJournal as BatchJournal
from .transcript_feedback_checks import (
    completion_state as completion_state,
    content_reference_state as content_reference_state,
    evaluate_batch_item as evaluate_batch_item,
    evaluate_content_reference as evaluate_content_reference,
    evaluate_outcome_naming as evaluate_outcome_naming,
    evaluate_period_ownership as evaluate_period_ownership,
    evaluate_published_checks as evaluate_published_checks,
    evaluate_usage as evaluate_usage,
    native_payload_bytes as native_payload_bytes,
    native_period as native_period,
    reason_status as reason_status,
    requested_period as requested_period,
    source_availability_state as source_availability_state,
)
from .transcript_feedback_contract import (
    ADAPTER_VERSION as ADAPTER_VERSION,
    AUDIT_FAILURE_OUTCOMES as AUDIT_FAILURE_OUTCOMES,
    AUDIT_OUTCOME_VOCABULARY as AUDIT_OUTCOME_VOCABULARY,
    BATCH_ITEM_EMPTY_STATUSES as BATCH_ITEM_EMPTY_STATUSES,
    BATCH_ITEM_FAILURE_STATUSES as BATCH_ITEM_FAILURE_STATUSES,
    BATCH_ITEM_STATUSES as BATCH_ITEM_STATUSES,
    BATCH_ITEM_SUCCESS_STATUSES as BATCH_ITEM_SUCCESS_STATUSES,
    BATCH_STEP_ID as BATCH_STEP_ID,
    CHECK_ACTION_STARTED as CHECK_ACTION_STARTED,
    CHECK_BATCH_ITEM as CHECK_BATCH_ITEM,
    CHECK_BATCH_OUTCOME as CHECK_BATCH_OUTCOME,
    CHECK_CONTENT_REFERENCE as CHECK_CONTENT_REFERENCE,
    CHECK_INVOCATION_REFUSAL as CHECK_INVOCATION_REFUSAL,
    CHECK_OUTCOME_NAMING as CHECK_OUTCOME_NAMING,
    CHECK_PERIOD_OWNERSHIP as CHECK_PERIOD_OWNERSHIP,
    CHECK_STORED_ORIGINAL as CHECK_STORED_ORIGINAL,
    CHECK_USAGE_ACCOUNTING as CHECK_USAGE_ACCOUNTING,
    COMPLETION_SUCCESS_STATUSES as COMPLETION_SUCCESS_STATUSES,
    DETAIL_SCHEMA as DETAIL_SCHEMA,
    DISPOSITIONS as DISPOSITIONS,
    ISSUE_AUDIT_OUTCOME as ISSUE_AUDIT_OUTCOME,
    ISSUE_BATCH_ITEM as ISSUE_BATCH_ITEM,
    ISSUE_CONTENT_REFERENCE as ISSUE_CONTENT_REFERENCE,
    ISSUE_OUTCOME_NAMING as ISSUE_OUTCOME_NAMING,
    ISSUE_PERIOD_ATTRIBUTION as ISSUE_PERIOD_ATTRIBUTION,
    ISSUE_USAGE_RECEIPT as ISSUE_USAGE_RECEIPT,
    OBSERVATION_SCHEMA as OBSERVATION_SCHEMA,
    REASON_STATUS as REASON_STATUS,
    REFUSAL_STEP_ID as REFUSAL_STEP_ID,
    SOURCE_UNAVAILABLE_STATUSES as SOURCE_UNAVAILABLE_STATUSES,
    STATUS_VOCABULARY as STATUS_VOCABULARY,
    details_id as details_id,
    observation_id as observation_id,
    refusal_step,
)
from .transcript_feedback_delivery import (
    DeliveryRecorder as DeliveryRecorder,
    active_diagnostics as active_diagnostics,
    active_recorder,
    finalize_delivery as finalize_delivery,
    recorder_from_env as recorder_from_env,
    set_active_recorder as set_active_recorder,
    warn_incomplete_feedback as warn_incomplete_feedback,
)
from .transcript_feedback_detail import build_details as build_details, now as now
from .transcript_feedback_io import inbox_path as inbox_path, pending_paths as pending_paths
from .transcript_feedback_publish import (
    begin_step as begin_step,
    emit_invocation_refusal as emit_invocation_refusal,
    emit_observations as emit_observations,
    emit_stored_original_audit as emit_stored_original_audit,
)
from .transcript_feedback_store import (
    FeedbackRecorder as FeedbackRecorder,
    IDENTITY_LOCK_ATTEMPTS as IDENTITY_LOCK_ATTEMPTS,
    IDENTITY_LOCK_SLEEP_SECONDS as IDENTITY_LOCK_SLEEP_SECONDS,
    IDENTITY_LOCK_STALE_SECONDS as IDENTITY_LOCK_STALE_SECONDS,
)
from typing import Any, NoReturn


class InvocationRefusal(Exception):
    """One refused ordinary invocation, raised before argparse exits."""
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class RefusalCapturingParser(argparse.ArgumentParser):
    """ArgumentParser that hands its refusal to the entry instead of exiting.

    The entry prints exactly argparse's native usage and error text to stderr
    and keeps argparse's exit code, so the native CLI contract is unchanged —
    only the missing observation is added.
    """

    def error(self, message: str) -> NoReturn:  # noqa: D401 - argparse contract
        raise InvocationRefusal(message)


def refuse_invocation(
    parser: argparse.ArgumentParser,
    refusal: InvocationRefusal,
    recorder: FeedbackRecorder | None,
    *,
    entry: str,
    stage: str,
    refusal_code: str,
    location: str,
    argument: str | None = None,
    runtime: EntryDiagnostics | None = None,
) -> int:
    """Emit argparse's native refusal output plus the missing observation.

    Returns the exit code argparse would have used, so callers can return it
    without raising.
    """
    parser.print_usage(sys.stderr)
    sys.stderr.write(f"{parser.prog}: error: {redact_text(refusal.message)}\n")
    emit_invocation_refusal(
        recorder,
        entry=entry,
        stage=stage,
        refusal_code=refusal_code,
        location=location,
        argument=argument,
        runtime=runtime,
        error=refusal,
    )
    return 2


def report_entry_failure(
    entry: str, stage: str, error: BaseException, *,
    expected: bool = False, publish: bool = True, runtime: EntryDiagnostics | None = None,
    **evidence: Any,
) -> None:
    """Record an actual entry failure without reissuing an operation."""
    trace = exception_trace(error)
    identity = runtime.identity if runtime is not None else run_identity()
    facts = {
        "entry": entry, "stage": stage,
        "refusal_code": "invalid_cli_arguments" if expected and stage == "argument-parsing" else "runtime_failure",
        "location": entry + "#entry", "exception_trace": trace, **evidence,
    }
    if runtime is not None:
        facts = runtime.record("invocation_failure", facts)
    else:
        record_local_failure("invocation_failure", facts, identity=identity)
    if not publish:
        return
    try:
        recorder = active_recorder()
        if recorder is None or (recorder.run_id, recorder.attempt_id) != identity:
            recorder = recorder_from_env(identity=identity, on_error=not expected)
    except (OSError, RuntimeError, ValueError) as delivery_error:
        record_local_failure("entry_delivery_failure", {
            "entry": entry, "stage": "feedback-open", "exception_trace": exception_trace(delivery_error),
        }, identity=identity)
        return
    if recorder is None:
        return
    details = build_details(
        request={}, result={}, operation="cli", native_receipt=None,
        published_receipt=None, phase="failed", branch="invocation", extra=facts,
    )
    recorder.record(
        step_id=refusal_step(details), check_id=CHECK_INVOCATION_REFUSAL,
        expected="completed", actual="refused" if expected else "failed",
        disposition="expected" if expected else "deviation", details=details,
    )
    finalize_delivery(recorder)


def observed_entry(entry: str, *, owner: bool = False):
    """Share startup identity, exception projection and the human fallback."""
    def decorate(main):
        @wraps(main)
        def run(*args, **kwargs):
            with track_entry(entry, main.__code__.co_filename) as diagnostics:
                try:
                    return main(*args, **kwargs, runtime=diagnostics)
                except SystemExit as error:
                    if error.code:
                        report_entry_failure(entry, diagnostics.stage, error,
                                             expected=error.code == 2, publish=not owner, runtime=diagnostics)
                    raise
                except KeyboardInterrupt as error:
                    report_entry_failure(entry, diagnostics.stage, error, publish=not owner, runtime=diagnostics)
                    raise
                except Exception as error:
                    report_entry_failure(entry, diagnostics.stage, error, publish=not owner, runtime=diagnostics)
                    if not diagnostics.machine_stderr and sys.stderr is not None:
                        sys.stderr.write(f"error: {entry}: {type(error).__name__} ({diagnostics.stage})\n")
                    return 1
                finally:
                    if not diagnostics.machine_stderr:
                        diagnostics.flush_warnings()
        return run
    return decorate
