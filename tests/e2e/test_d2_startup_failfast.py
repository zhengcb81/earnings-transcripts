"""D2 — startup and bad-configuration failures happen before the first request.

Each case launches the shipped retrieval command as a real subprocess with a
broken configuration and a real loopback provider mounted behind the worker, so
"no external request happened" is an observed fact (zero HTTP requests reached
the real server) rather than an assumption. Every case must also

* keep its own named exit code,
* persist a record in the owner's rotated runtime log,
* leave the real ``Path.home()`` state tree untouched.
"""

from __future__ import annotations

import json

import yaml

from tests.e2e import support
from tests.e2e.payloads import transcript_url
from tests.e2e.world import World

TICKER = "ACME"
YEAR, QUARTER = 2026, 1


def _events(records: list[dict]) -> list[str]:
    return [record.get("event", "") for record in records]


def _stage(record: dict) -> str | None:
    facts = record.get("facts")
    return facts.get("stage") if isinstance(facts, dict) else None


def _assert_failed_before_egress(world: World, result, *, before_home) -> None:
    """The shared invariants of a pre-request startup failure."""
    assert result.returncode == 1, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert world.provider.requests == [], (
        f"an external provider request escaped a startup failure: {world.provider.requests}"
    )
    assert list(world.worker_root.iterdir()) == [], (
        f"a retrieval worker workspace was created before fail-fast: {list(world.worker_root.iterdir())}"
    )
    assert not world.original(TICKER, YEAR, QUARTER).exists()
    support.assert_home_untouched(before_home)


def test_d2_missing_config_fails_before_the_first_request(world: World) -> None:
    before_home = support.home_state()
    missing = world.root / "absent-config.yaml"
    env = support.base_env(world.state, ET_CONFIG_PATH=str(missing))

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}", env=env)
    _assert_failed_before_egress(world, result, before_home=before_home)
    assert "error: Config not found" in result.stderr, result.stderr

    records = support.runtime_error_records(world.state)
    assert "invocation_refusal" in _events(records), records
    refusal = next(record for record in records if record["event"] == "invocation_refusal")
    assert refusal["facts"]["refusal_code"] == "config_unavailable"
    assert refusal["facts"]["stage"] == "config-load"
    assert _stage(refusal) == "config-load"


def test_d2_config_path_that_is_a_directory_fails_before_the_first_request(world: World) -> None:
    before_home = support.home_state()
    directory = world.root / "config-directory"
    directory.mkdir()
    env = support.base_env(world.state, ET_CONFIG_PATH=str(directory))

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}", env=env)
    _assert_failed_before_egress(world, result, before_home=before_home)
    # Opening a directory as a file is an OSError on every platform; Windows
    # reports WinError 5 (PermissionError) and POSIX reports IsADirectoryError.
    assert "config-load" in result.stderr and "scraper" in result.stderr, result.stderr
    assert any(
        name in result.stderr for name in ("IsADirectoryError", "PermissionError")
    ), result.stderr

    records = support.runtime_error_records(world.state)
    failure = next(record for record in records if record["event"] == "invocation_failure")
    assert _stage(failure) == "config-load"
    assert support.exception_types(failure) & {"IsADirectoryError", "PermissionError"}, failure


def test_d2_malformed_config_fails_before_the_first_request(world: World) -> None:
    before_home = support.home_state()
    broken = world.root / "broken-config.yaml"
    broken.write_text('{"paths" 1}\n', encoding="utf-8")
    env = support.base_env(world.state, ET_CONFIG_PATH=str(broken))

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}", env=env)
    _assert_failed_before_egress(world, result, before_home=before_home)
    assert "ParserError" in result.stderr, result.stderr

    records = support.runtime_error_records(world.state)
    failure = next(record for record in records if record["event"] == "invocation_failure")
    assert _stage(failure) == "config-load"
    assert "ParserError" in support.exception_types(failure), failure


def test_d2_empty_config_fails_before_the_first_request(world: World) -> None:
    before_home = support.home_state()
    hollow = world.root / "empty-config.yaml"
    hollow.write_text("", encoding="utf-8")
    env = support.base_env(world.state, ET_CONFIG_PATH=str(hollow))

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}", env=env)
    _assert_failed_before_egress(world, result, before_home=before_home)
    assert "TypeError" in result.stderr, result.stderr


def test_d2_unparsable_provider_env_word_never_enables_a_disabled_provider(world: World) -> None:
    """A word the provider flag grammar does not know must not flip availability.

    The configuration file disables the free source and the environment carries a
    word outside the documented on/off grammar. The run must stay offline with a
    named disabled-provider outcome instead of being silently enabled by the
    unparsable environment value.
    """
    before_home = support.home_state()
    config = yaml.safe_load(world.config_path.read_text(encoding="utf-8"))
    config["providers"] = {"motley_fool": {"enabled": False}, "fmp": {"enabled": False}}
    world.config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    url = transcript_url(TICKER, YEAR, QUARTER)
    world.serve_transcripts(TICKER, [(YEAR, QUARTER)])

    env = support.base_env(
        world.state,
        ET_CONFIG_PATH=str(world.config_path),
        ET_MOTLEY_FOOL_ENABLED="definitely-not-a-boolean-word",
        ET_FMP_ENABLED="also-not-a-boolean-word",
    )
    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}", env=env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert world.provider.requests == [], (
        f"an unparsable provider word enabled egress: {world.provider.requests}"
    )
    assert url not in result.stdout
    assert "unavailable" in result.stdout or "provider_disabled" in result.stdout, result.stdout
    assert not world.original(TICKER, YEAR, QUARTER).exists()
    support.assert_home_untouched(before_home)


#: The shipped owner log rotates past 2 MiB (``runtime_logging._ROTATION_BYTES``).
ROTATION_FLOOR = 2 * 1024 * 1024


def test_d2_failure_record_lands_in_the_rotated_owner_log(world: World) -> None:
    """A startup failure still records itself across a real rollover.

    The owner diagnostic channel is a rotating family (2 MiB, two archives).
    This case fills the active segment past that threshold with valid JSONL and
    then drives a real pre-request failure, so the rollover is genuinely
    triggered rather than merely tolerated: the archive must exist, the new
    record must sit in the fresh active segment, and the rotation-aware family
    reader must still surface it.
    """
    logs = world.state / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    active = logs / "runtime_errors.log"
    filler_line = b'{"event":"filler","facts":{}}\n'
    active.write_bytes(filler_line * ((ROTATION_FLOOR // len(filler_line)) + 256))
    assert active.stat().st_size > ROTATION_FLOOR

    before_home = support.home_state()
    missing = world.root / "absent-config-rotation.yaml"
    env = support.base_env(world.state, ET_CONFIG_PATH=str(missing))

    result = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}", env=env)
    _assert_failed_before_egress(world, result, before_home=before_home)

    archive = active.with_name(active.name + ".1")
    assert archive.is_file(), f"no rollover happened: {sorted(p.name for p in logs.iterdir())}"
    assert archive.stat().st_size > ROTATION_FLOOR * 0.9, archive.stat().st_size

    fresh = [
        json.loads(line)
        for line in active.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert fresh, "the fresh active segment is empty; the new record went nowhere"

    family = support.log_family_records(logs)
    refusals = [record for record in family if record.get("event") == "invocation_refusal"]
    assert refusals, "the rotated family reader did not surface the new refusal"
    assert refusals[-1]["facts"]["refusal_code"] == "config_unavailable"
