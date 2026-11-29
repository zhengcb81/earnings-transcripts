"""Apply one shared batch budget to the real worker supervisor."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from ..contracts.retrieval_budget import BatchBudget, BatchBudgetExceeded
from .retrieval_process import WorkerLaunch
from ..contracts.retrieval_protocol import RetrievalOutcome
from .retrieval_runtime import default_worker_launch, run_retrieval
from ..contracts.transcript_provider_settings import ProviderSettings
from typing import Any


@dataclass(frozen=True)
class RetrievalContext:
    """Supervisor wiring and diagnostic ownership for one batch run."""

    launch_worker: WorkerLaunch = default_worker_launch
    temp_root: Path | None = None
    api_key: str | None = None
    diagnostic_identity: tuple[str, str] | None = None


def supervise(
    budget: BatchBudget,
    ctx: RetrievalContext,
    provider_settings: ProviderSettings,
    operation: str,
    payload: dict[str, Any],
) -> RetrievalOutcome | None:
    """Budget-checked hard-deadline retrieval; ``None`` means stop the batch.

    The shared batch quota is checked before any worker is spawned, the
    worker receives only the remaining float seconds/request/byte budget, and
    its reported usage is folded back. A deadline or an unknown usage marks
    the batch terminal without restoring any budget.
    """
    try:
        budget.check_request()
    except BatchBudgetExceeded:
        return None
    outcome = run_retrieval(
        operation,
        payload,
        remaining_seconds=budget.remaining_seconds(),
        requests_left=budget.requests_left,
        response_bytes_left=budget.response_bytes_left,
        provider_settings=provider_settings,
        fmp_api_key=ctx.api_key,
        launch_worker=ctx.launch_worker,
        temp_root=ctx.temp_root,
        diagnostic_identity=ctx.diagnostic_identity,
    )
    budget.apply_usage(outcome.usage)
    if outcome.reason == "deadline":
        budget.stop_with("batch_deadline")
    if outcome.usage is None:
        budget.mark_usage_unknown()
    return outcome
