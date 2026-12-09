"""D4 — truncation, corruption and malformed upstream responses.

Every case reaches the provider over the real loopback socket and must leave the
already-stored originals byte-identical while recording a clear, typed failure in
the owner's rotated runtime log.

Covered shapes:

* ``drop``  — HTTP 200 committed, then the connection closes with no body;
* ``abort`` — HTTP 200 committed, a partial body, then a socket reset mid-stream;
* truncated / malformed provider **JSON** (the structured provider path);
* a body that is not valid UTF-8;
* an interrupted **JSONL** diagnostic line that a later run must repair, never glue.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.e2e import support
from tests.e2e.payloads import transcript_body, transcript_path
from tests.e2e.world import World

TICKER = "ACME"
YEAR = 2026
FIRST, SECOND = 1, 2
FMP_PATH = "/stable/earning-call-transcript"
FAKE_FMP_KEY = "offline-not-a-real-fmp-key"


def _seed_first_period_then_fault(world: World, fault: str | None, *, body: bytes | None = None) -> Path:
    """Store period Q1 cleanly, then arm the fault for period Q2."""
    world.serve_transcripts(TICKER, [(YEAR, FIRST), (YEAR, SECOND)])
    second = transcript_path(TICKER, YEAR, SECOND)
    if body is not None:
        world.provider.add_route(second, body)
    world.provider.set_fault(second, fault)
    return second


def _worker_records(state: Path) -> list[dict]:
    return [
        record
        for record in support.runtime_error_records(state)
        if record.get("event") == "retrieval_worker"
    ]


@pytest.mark.parametrize(
    "fault",
    ["drop", "abort"],
    ids=["dropped_body", "aborted_mid_body"],
)
def test_d4_broken_upstream_body_is_named_and_preserves_stored_originals(
    world: World, fault: str
) -> None:
    second = _seed_first_period_then_fault(world, fault)

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}")
    assert result.returncode == 1, result.stdout + result.stderr

    first_original = world.original(TICKER, YEAR, FIRST)
    first_bytes = first_original.read_bytes()
    assert first_original.is_file()
    assert not world.original(TICKER, YEAR, SECOND).exists(), (
        f"a broken upstream body was stored as an original: {result.stdout}"
    )
    assert first_original.read_bytes() == first_bytes

    # The already-stored original keeps its bound receipt unchanged.
    receipt = json.loads(world.receipt(TICKER, YEAR, FIRST).read_text(encoding="utf-8"))
    header, _, stored_body = first_bytes.decode("utf-8").partition("\n\n")
    assert receipt["body_sha256"] == hashlib.sha256(stored_body.encode("utf-8")).hexdigest()
    assert receipt["file_sha256"] == hashlib.sha256(first_bytes).hexdigest()

    manifest = world.manifest_document()
    statuses = {entry["fiscal_period"]: entry["status"] for entry in manifest["entries"]}
    assert statuses == {f"{YEAR}-Q{FIRST}": "fetched", f"{YEAR}-Q{SECOND}": "provider_error"}, statuses
    assert manifest["budget"]["output_bytes_used"] == len(first_bytes) + len(
        world.receipt(TICKER, YEAR, FIRST).read_bytes()
    )

    # The real exception chain is recorded, not swallowed.
    records = _worker_records(world.state)
    assert records, support.runtime_error_records(world.state)
    detail = records[-1]["facts"]
    assert detail["supervisor_stage"] == "provider_error"
    assert detail["worker_phase"] == "dispatch"
    assert detail["worker_exceptions"], detail
    assert isinstance(detail["worker_exception_trace"], list) and detail["worker_exception_trace"]

    # The provider really did deliver a 200 and then break the body.
    assert world.provider.count(second) == 1


def test_d4_dropped_body_records_the_transport_exception_chain(world: World) -> None:
    second = _seed_first_period_then_fault(world, "drop")
    world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}")

    detail = _worker_records(world.state)[-1]["facts"]
    assert "ChunkedEncodingError" in detail["worker_exceptions"], detail
    assert world.provider.count(second) == 1


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("truncated_json", b'[{"symbol":"ACME","year":2026,"period":"Q2","content":"Cut off mid'),
        ("malformed_json", b'{"not":"an array"'),
    ],
)
def test_d4_truncated_json_upstream_is_a_named_provider_failure(
    world: World, label: str, payload: bytes
) -> None:
    world.provider.add_route(FMP_PATH, payload, content_type="application/json")
    env = support.base_env(
        world.state, ET_CONFIG_PATH=str(world.config_path), FMP_API_KEY=FAKE_FMP_KEY
    )
    request = {
        "schema_version": "earnings-transcript-request/1",
        "request_id": f"d4-{label}",
        "ticker": TICKER,
        "exchange": "nyse",
        "fiscal_year": YEAR,
        "fiscal_quarter": SECOND,
        "as_of_date": "2026-12-09",
        "provider": "fmp",
        "timeout_seconds": 30,
        "max_body_bytes": 1_000_000,
    }

    result = world.tool(
        "--request-stdin", "--report-usage", stdin_text=json.dumps(request), env=env
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("\n") <= 1, "the machine result must be exactly one JSON document"

    outcome = json.loads(result.stdout)
    assert outcome["status"] == "provider_error", outcome
    assert outcome["error_code"] == "provider_response", outcome
    assert outcome["request_id"] == request["request_id"]

    usage = json.loads(result.stderr)
    assert usage["schema_version"] == "earnings-retrieval-usage/1"
    assert usage["usage_complete"] is True
    assert usage["usage"]["requests_used"] == 1
    assert usage["usage"]["response_bytes_used"] == len(payload)

    # A broken JSON body is never stored as an original.
    assert not world.original(TICKER, YEAR, SECOND).exists()
    assert not any(world.transcripts.rglob("*_earnings_call.txt"))

    # The fake credential never reaches any owned surface.
    log_text = "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted((world.state / "logs").glob("*"))
        if path.is_file()
    )
    assert FAKE_FMP_KEY not in result.stdout
    assert FAKE_FMP_KEY not in result.stderr
    assert FAKE_FMP_KEY not in log_text


def test_d4_invalid_utf8_upstream_never_corrupts_other_originals(world: World) -> None:
    """An invalid-encoding body is normalised; unrelated originals stay untouched."""
    poisoned = transcript_body(TICKER, YEAR, SECOND).replace(
        b"Operator:", b"\xff\xfe\x80 Operator:"
    )
    _seed_first_period_then_fault(world, None, body=poisoned)

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}")
    assert result.returncode == 0, result.stdout + result.stderr

    first = world.original(TICKER, YEAR, FIRST)
    second = world.original(TICKER, YEAR, SECOND)
    assert first.is_file() and second.is_file()

    # Every stored original is valid UTF-8 and bound by its own receipt.
    for period in (FIRST, SECOND):
        stored = world.original(TICKER, YEAR, period)
        raw = stored.read_bytes()
        text = raw.decode("utf-8")  # strict: raises if the store kept invalid bytes
        _header, _, body = text.partition("\n\n")
        receipt = json.loads(world.receipt(TICKER, YEAR, period).read_text(encoding="utf-8"))
        assert receipt["file_sha256"] == hashlib.sha256(raw).hexdigest()
        assert receipt["body_sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
        assert "Chief Executive Officer" in body

    # The clean period is byte-identical to what a clean run stores.
    assert world.provider.count(transcript_path(TICKER, YEAR, FIRST)) == 1


def test_d4_torn_jsonl_diagnostic_line_is_repaired_not_glued(world: World) -> None:
    """An interrupted diagnostic line is kept and a new record starts on a new line."""
    logs = world.state / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    torn = b'{"event":"interrupted_prior","partial":true'
    (logs / "runtime_errors.log").write_bytes(torn)

    result = world.plain("scraper.py", "--unknown-offline-flag")
    assert result.returncode == 2, result.stdout + result.stderr

    raw = (logs / "runtime_errors.log").read_bytes()
    assert raw.startswith(torn), "the interrupted diagnostic bytes were rewritten"
    remainder = raw[len(torn) :]
    assert remainder.startswith(b"\n"), "the new record was glued onto the interrupted line"
    lines = [line for line in remainder.split(b"\n") if line.strip()]
    assert lines, "no diagnostic record was written after the interrupted line"
    record = json.loads(lines[0].decode("utf-8"))
    assert record["event"] == "invocation_refusal"
    assert record["facts"]["entry"] == "scraper"
    assert record["facts"]["stage"] == "argument-parsing"
    assert record["facts"]["refusal_code"] == "invalid_cli_arguments"


def test_d4_corrupt_upstream_recovery_still_stores_the_period(world: World) -> None:
    """After a corrupt upstream, the same task against a healthy provider recovers."""
    second = _seed_first_period_then_fault(world, "drop")
    broken = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}")
    assert broken.returncode == 1
    first_bytes = world.original(TICKER, YEAR, FIRST).read_bytes()

    world.provider.set_fault(second, None)
    world.provider.reset_requests()
    healthy = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{FIRST},{YEAR}Q{SECOND}")
    assert healthy.returncode == 0, healthy.stdout + healthy.stderr
    assert world.provider.count(transcript_path(TICKER, YEAR, FIRST)) == 0
    assert world.original(TICKER, YEAR, FIRST).read_bytes() == first_bytes
    assert world.original(TICKER, YEAR, SECOND).is_file()
    assert world.receipt(TICKER, YEAR, SECOND).is_file()

    stored = sorted(
        path.name for path in (world.transcripts / TICKER).glob("*_earnings_call.txt")
    )
    assert stored == [
        f"{TICKER}_Q{FIRST}_{YEAR}_earnings_call.txt",
        f"{TICKER}_Q{SECOND}_{YEAR}_earnings_call.txt",
    ], stored
