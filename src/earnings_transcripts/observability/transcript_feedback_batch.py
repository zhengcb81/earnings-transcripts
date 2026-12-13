"""Track durable per-item and terminal facts of a single bounded batch."""

from __future__ import annotations

from .runtime_scope import step_id as _step_id, safe_public_word
from .transcript_feedback_checks import evaluate_batch_item, evaluate_published_checks
from .transcript_feedback_contract import (
    BATCH_ITEM_FAILURE_STATUSES,
    BATCH_STEP_ID,
    CHECK_BATCH_ITEM,
    CHECK_BATCH_OUTCOME,
    CHECK_USAGE_ACCOUNTING,
    is_text,
)
from .transcript_feedback_detail import build_details, now
from .transcript_feedback_publish import begin_step, emit_invocation_refusal
from .transcript_feedback_store import FeedbackRecorder
from collections.abc import Mapping, Sequence
from typing import Any, Callable


_ITEM_FAILURE_RESULT_STATUSES = frozenset(
    {
        "provider_error",
        "deadline_exceeded",
        "rate_limited",
        "content_too_large",
        "provenance_rejected",
        "not_authorized",
        "unavailable",
    }
)


def _item_triggers_error_recording(
    *,
    request: Any,
    result: Any,
    usage: Any,
    worker: Any,
    item: Mapping[str, Any],
) -> bool:
    if worker is not None:
        return True
    status = item.get("status")
    if isinstance(status, str) and status in BATCH_ITEM_FAILURE_STATUSES:
        return True
    if evaluate_batch_item(status)["disposition"] != "expected":
        return True
    if item.get("dispatched") and isinstance(result, Mapping) and result.get("status"):
        if result.get("status") in _ITEM_FAILURE_RESULT_STATUSES:
            return True
        native_receipt = _usage_receipt(request, usage)
        if any(
            check["disposition"] == "deviation"
            or (
                check.get("check_id") == CHECK_USAGE_ACCOUNTING
                and check["disposition"] == "unknown"
            )
            for check in evaluate_published_checks(
                request, result, native_receipt, None, receipt_required=False
            )
        ):
            return True
    return False


class BatchJournal:
    """The batch path's per-item observation writer.

    One batch item is one company and period. Its native request ID is its
    step identity: the started row is written before the item may reach the
    provider, and the terminal rows when the item ends. A sibling item can
    never overwrite a finished one, because every step identity is distinct
    and every occurrence is registered exactly once.

    The journal never raises and never changes the business contract: a
    refused sidecar is reported as an incomplete diagnostic on the recorder,
    and the batch keeps its own stdout, exit code, manifest and originals.
    """

    def __init__(
        self,
        recorder: FeedbackRecorder | None,
        *,
        on_error_recorder: Callable[[], FeedbackRecorder | None] | None = None,
    ) -> None:
        self.recorder = recorder
        self._on_error_recorder = on_error_recorder
        self._error_activation_attempted = False
        self._buffered: list[tuple[str, dict[str, Any]]] = []
        self._items: list[dict[str, Any]] = []
        self._planned: list[dict[str, Any]] = []
        self._run: dict[str, Any] = {}
        self._started: dict[str, str] = {}

    def _activate_on_error(self) -> FeedbackRecorder | None:
        if self.recorder is not None:
            return self.recorder
        if self._error_activation_attempted or self._on_error_recorder is None:
            return None
        self._error_activation_attempted = True
        activated = self._on_error_recorder()
        if activated is None:
            self._buffered.clear()
            return None
        self.recorder = activated
        buffered = list(self._buffered)
        self._buffered.clear()
        for kind, args in buffered:
            if kind == "begin":
                self._write_begin(**args)
            elif kind == "complete":
                self._write_complete(**args)
        return self.recorder

    # ── a gate that refused ──────────────────────────────────────────
    def refusal(
        self,
        *,
        entry: str,
        stage: str,
        refusal_code: str,
        location: str,
        argument: str | None = None,
    ) -> None:
        """Record a gate that refused, with the code the gate itself named.

        The refusal is a fact of the run: it keeps the gate's own code and
        never changes the business return.
        """
        recorder = self.recorder or self._activate_on_error()
        emit_invocation_refusal(
            recorder,
            entry=entry,
            stage=stage,
            refusal_code=refusal_code,
            location=location,
            argument=argument,
        )

    # ── planning ────────────────────────────────────────────────────
    def plan(self, item: dict[str, Any]) -> None:
        """Record one item the batch intends to process."""
        self._planned.append(
            {"ticker": item.get("ticker"), "fiscal_period": item.get("fiscal_period")}
        )

    # ── one item ─────────────────────────────────────────────────────
    def _write_begin(self, *, operation: str, request: Any) -> None:
        if self.recorder is None:
            return
        try:
            details = begin_step(
                self.recorder,
                request=request,
                operation=operation,
                branch="batch-item",
                parent_step_id=BATCH_STEP_ID,
                terminal_check_id=CHECK_BATCH_ITEM,
                failure_prefix="batch_feedback_failed",
            )
            if details is not None:
                started_at = details.get("started_at")
                request_id = request.get("request_id") if isinstance(request, Mapping) else None
                if is_text(request_id) and is_text(started_at):
                    self._started.setdefault(request_id, started_at)
        except Exception as exc:  # pragma: no cover - defensive, never a crash
            self.recorder.note_failure(f"batch_feedback_failed:{type(exc).__name__}")

    def begin(
        self,
        *,
        operation: str,
        request: Any,
    ) -> None:
        """Write the started row of one item, before it may reach a provider."""
        if self.recorder is None:
            if self._on_error_recorder is not None and not self._error_activation_attempted:
                request_id = request.get("request_id") if isinstance(request, Mapping) else None
                if is_text(request_id):
                    self._started.setdefault(request_id, now())
                self._buffered.append(("begin", {"operation": operation, "request": request}))
            return
        self._write_begin(operation=operation, request=request)

    def _write_complete(
        self,
        *,
        operation: str,
        request: Any,
        result: Any,
        usage: Any,
        worker: Any,
        item: dict[str, Any],
        branch: str = "batch-item",
    ) -> None:
        if self.recorder is None:
            return
        try:
            facts = dict(item)
            self._items.append(facts)
            facts.setdefault("item_index", len(self._items))
            if facts.get("answer_bytes") is None and isinstance(usage, Mapping):
                facts["answer_bytes"] = usage.get("response_bytes_used")
            is_dispatched = bool(facts.get("dispatched"))
            native_receipt = _usage_receipt(request, usage)
            request_id = request.get("request_id") if isinstance(request, Mapping) else None
            details = build_details(
                request=request,
                result=result,
                operation=operation,
                native_receipt=native_receipt,
                published_receipt=None,
                phase="finished",
                branch=branch,
                started_at=self._started.get(request_id) if is_text(request_id) else None,
                finished_at=now(),
                attempted=is_dispatched,
                worker=worker,
                extra={"batch_item": facts},
            )
            step = _step_id(request, operation)
            reference = safe_public_word(facts.get("request_id"), fallback="request")
            recorder = self.recorder
            if is_dispatched and isinstance(result, Mapping) and result.get("status"):
                for check in evaluate_published_checks(
                    request, result, native_receipt, None, receipt_required=False
                ):
                    recorder.record(
                        step_id=step,
                        check_id=check["check_id"],
                        expected=check["expected"],
                        actual=check["actual"],
                        disposition=check["disposition"],
                        issue_key=check.get("issue_key"),
                        evidence_ref=reference,
                        details=details,
                        parent_step_id=BATCH_STEP_ID,
                    )
            check = evaluate_batch_item(facts.get("status"))
            recorder.record(
                step_id=step,
                check_id=CHECK_BATCH_ITEM,
                expected=check["expected"],
                actual=check["actual"],
                disposition=check["disposition"],
                issue_key=check.get("issue_key"),
                evidence_ref=reference,
                details=details,
                parent_step_id=BATCH_STEP_ID,
            )
        except Exception as exc:  # pragma: no cover - defensive, never a crash
            self.recorder.note_failure(f"batch_feedback_failed:{type(exc).__name__}")

    def complete(
        self,
        *,
        operation: str,
        request: Any,
        result: Any,
        usage: Any,
        worker: Any,
        item: dict[str, Any],
        branch: str = "batch-item",
    ) -> None:
        """Write one item's terminal rows: its own outcome and its details.

        Every terminal row of the item shares one detail record, so a later
        process reads the item's stage, result, reason chain, dispatch fact
        and metering state from a single reference. A dispatched item also
        carries the four published provider checks of the same attempt; an
        item that never reached the provider carries none, because there is
        no provider result to judge.
        """
        if self.recorder is None:
            if self._on_error_recorder is not None and not self._error_activation_attempted:
                self._buffered.append(
                    (
                        "complete",
                        {
                            "operation": operation,
                            "request": request,
                            "result": result,
                            "usage": usage,
                            "worker": worker,
                            "item": dict(item),
                            "branch": branch,
                        },
                    )
                )
                if _item_triggers_error_recording(
                    request=request, result=result, usage=usage, worker=worker, item=item
                ):
                    self._activate_on_error()
            return
        self._write_complete(
            operation=operation,
            request=request,
            result=result,
            usage=usage,
            worker=worker,
            item=item,
            branch=branch,
        )

    # ── the whole batch ──────────────────────────────────────────────
    def note_run(
        self,
        *,
        mode: str,
        source: str,
        periods: Any,
        companies: int,
        manifest: Any = None,
        budget: Any = None,
        exhausted: str | None = None,
        publication_failure: str | None = None,
        execution_failure: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        """Record the run facts the whole-batch outcome is judged against."""
        self._run = {
            "mode": mode,
            "source": source,
            "periods": list(periods or []),
            "companies": companies,
            "manifest": manifest,
            "budget": budget,
            "exhausted": exhausted,
        }
        if publication_failure is not None:
            self._run["publication_failure"] = {
                "code": "manifest_write_failed", "exception_type": publication_failure,
            }
        if execution_failure is not None:
            self._run["execution_failure"] = {
                "code": "unexpected_batch_failure", "trace": execution_failure,
            }

    def summary(self, exit_code: int) -> None:
        """Write the whole batch's own outcome: its real exit code and ledger."""
        if self.recorder is None:
            if (
                exit_code != 0
                or "publication_failure" in self._run
                or "execution_failure" in self._run
                or self._run.get("exhausted") is not None
            ):
                self._activate_on_error()
        if self.recorder is None:
            return
        try:
            by_status: dict[str, int] = {}
            for item in self._items:
                status = str(item.get("status") or "unknown")
                by_status[status] = by_status.get(status, 0) + 1
            reached = {
                (item.get("ticker"), item.get("fiscal_period")) for item in self._items
            }
            not_reached = [
                item
                for item in self._planned
                if (item.get("ticker"), item.get("fiscal_period")) not in reached
            ]
            batch = dict(self._run)
            batch.update(
                {
                    "exit_code": exit_code,
                    "items": {"total": len(self._items), "by_status": by_status},
                    "not_reached": not_reached,
                }
            )
            details = build_details(
                request={},
                result={},
                operation="batch",
                native_receipt=None,
                published_receipt=None,
                phase="finished",
                branch="batch",
                extra={"batch": batch},
            )
            if "publication_failure" in batch:
                details["error_type"] = "manifest_write_failed"
                details["reason_chain"] = ["manifest_write_failed"]
            if "execution_failure" in batch:
                details["error_type"] = details["error_type"] or "unexpected_batch_failure"
                details["reason_chain"].append("unexpected_batch_failure")
            self.recorder.record(
                step_id=BATCH_STEP_ID,
                check_id=CHECK_BATCH_OUTCOME,
                expected="exit:0",
                actual=f"exit:{exit_code}",
                disposition="expected" if exit_code == 0 else "deviation",
                evidence_ref=BATCH_STEP_ID,
                details=details,
            )
        except Exception as exc:  # pragma: no cover - defensive, never a crash
            self.recorder.note_failure(f"batch_feedback_failed:{type(exc).__name__}")


def _usage_receipt(request: Any, usage: Any) -> dict[str, Any]:
    """The native usage receipt of one item, in the published shape.

    ``usage_complete`` says whether the measurement is known. An item whose
    worker ended without a usage report keeps the receipt with an unknown
    usage: zero is never substituted for an unmeasured request.
    """
    request_id = request.get("request_id") if isinstance(request, Mapping) else None
    return {
        "schema_version": "earnings-retrieval-usage/1",
        "request_id": request_id,
        "usage_complete": isinstance(usage, Mapping),
        "usage": usage if isinstance(usage, Mapping) else None,
    }
