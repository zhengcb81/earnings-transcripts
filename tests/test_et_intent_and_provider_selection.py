"""ET-G01/ET-G02: the command is the collection intent; the free source is on.

ET-G01 removed the per-request ``download_authorized`` gate. The request may
omit it or still carry the legacy value; neither is a decision any more. The
calling command expresses the collection intent.

ET-G02 makes the public free source (Motley Fool) available in the default
settings and keeps one place that resolves provider availability: the command's
own switch, then the environment, then the configuration file, then the
default. The same resolved pair answers the capability description, the
preflight gate and the worker, so the described source and the executed source
can never disagree.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.earnings_transcripts.contracts.transcript_contracts import (  # noqa: E402
    RESULT_SCHEMA,
)
from src.earnings_transcripts.contracts.transcript_preflight import (  # noqa: E402
    InvalidRequest,
    preflight_transcript_fetch,
    validate_request,
)
from src.earnings_transcripts.contracts.transcript_provider_settings import (  # noqa: E402
    DEFAULT_PROVIDER_SETTINGS,
    ENV_MOTLEY_FOOL_ENABLED,
    ProviderSettings,
    parse_provider_flag,
    provider_operation_capability,
    provider_settings_from_sources,
)
from src.earnings_transcripts.providers.transcript_fool import (  # noqa: E402
    validate_candidate_fetch_request,
)
from src.earnings_transcripts.runtime import worker  # noqa: E402
from tests.test_transcript_api import (  # noqa: E402
    Q2_URL,
    QUOTE_URL,
    FakeResponse,
    FakeSession,
    make_candidate_request,
    make_legacy_request,
    make_request,
    quote_html,
    transcript_html,
)

DISABLED = ProviderSettings(motley_fool_enabled=False)

#: A placeholder credential for the environment. It is never a real key, and
#: the cases below assert that it never reaches an output surface.
FAKE_CREDENTIAL = "fake-credential-never-a-real-key"


# ── ET-G01: the request no longer carries the gate ─────────────────


def test_request_without_the_removed_field_passes_the_preflight_gate():
    for provider in ("motley_fool", "fmp"):
        request = make_request(provider=provider)
        assert "download_authorized" not in request
        assert preflight_transcript_fetch(
            request, result_schema=RESULT_SCHEMA, settings=DEFAULT_PROVIDER_SETTINGS
        ) is None


@pytest.mark.parametrize("legacy_value", [True, False])
def test_legacy_values_are_accepted_and_ignored(legacy_value):
    """The legacy field may be true or false: both mean the same as omitting it."""
    legacy = make_legacy_request(download_authorized=legacy_value)
    assert preflight_transcript_fetch(
        legacy, result_schema=RESULT_SCHEMA, settings=DEFAULT_PROVIDER_SETTINGS
    ) is None
    # The same request without the field is admitted identically.
    assert preflight_transcript_fetch(
        make_request(), result_schema=RESULT_SCHEMA, settings=DEFAULT_PROVIDER_SETTINGS
    ) is None


def test_legacy_field_is_never_a_schema_error():
    assert validate_request(make_legacy_request())["ticker"] == "ACME"
    # ET-G03: an unknown extension key is carried, not turned into a schema error.
    assert validate_request(make_request(unreviewed_option=True))["ticker"] == "ACME"
    # A missing required field is still refused.
    broken = make_request()
    broken.pop("ticker")
    with pytest.raises(InvalidRequest):
        validate_request(broken)


def test_candidate_request_keeps_working_with_the_legacy_field():
    request = make_candidate_request()
    request["download_authorized"] = True
    normalized, candidate = validate_candidate_fetch_request(request)
    assert normalized["provider"] == "motley_fool"
    assert candidate["source_url"] == Q2_URL


def test_fetch_reaches_the_provider_without_the_removed_field():
    from src.earnings_transcripts.providers.transcript_api import fetch_transcript

    session = FakeSession({
        QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
        Q2_URL: FakeResponse(Q2_URL, transcript_html()),
    })
    result = fetch_transcript(
        make_request(), session_factory=lambda: session,
        provider_settings=DEFAULT_PROVIDER_SETTINGS,
    )
    assert result["status"] == "fetched"
    assert [url for url, _ in session.calls] == [QUOTE_URL, Q2_URL]


def test_discover_reaches_the_provider_without_the_removed_field():
    from src.earnings_transcripts.providers.transcript_api import discover_transcripts

    session = FakeSession({QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL))})
    result = discover_transcripts(
        make_request(), session_factory=lambda: session,
        provider_settings=DEFAULT_PROVIDER_SETTINGS,
    )
    assert result["status"] == "discovered"
    assert len(session.calls) == 1


def test_candidate_fetch_reaches_the_provider_without_the_removed_field():
    from src.earnings_transcripts.providers.transcript_api import (
        fetch_transcript_candidate,
    )

    session = FakeSession({Q2_URL: FakeResponse(Q2_URL, transcript_html())})
    result = fetch_transcript_candidate(
        make_candidate_request(), session_factory=lambda: session,
        provider_settings=DEFAULT_PROVIDER_SETTINGS,
    )
    assert result["status"] == "fetched"
    assert len(session.calls) == 1


def test_no_public_entry_returns_the_removed_status():
    """The removed gate's status is no longer a published outcome anywhere."""
    from src.earnings_transcripts.providers.transcript_api import (
        discover_transcripts,
        fetch_transcript,
        fetch_transcript_candidate,
    )

    cases = (
        (fetch_transcript, make_request()),
        (discover_transcripts, make_request()),
        (fetch_transcript_candidate, make_candidate_request()),
    )
    for function, request in cases:
        for extra in ({}, {"download_authorized": True}, {"download_authorized": False}):
            payload = dict(request)
            payload.update(extra)
            session = FakeSession({
                QUOTE_URL: FakeResponse(QUOTE_URL, quote_html(Q2_URL)),
                Q2_URL: FakeResponse(Q2_URL, transcript_html()),
            })
            result = function(
                payload, session_factory=lambda: session,
                provider_settings=DEFAULT_PROVIDER_SETTINGS,
            )
            assert result["status"] != "not_authorized"


# ── ET-G02: one resolver, one availability pair ─────────────────────


def test_the_free_source_is_available_in_the_default_settings():
    assert DEFAULT_PROVIDER_SETTINGS.motley_fool_enabled is True
    for operation in ("fetch", "discover", "fetch-candidate"):
        capability = provider_operation_capability(
            "motley_fool", operation, settings=DEFAULT_PROVIDER_SETTINGS
        )
        assert capability["enabled"] is True
        assert capability["supported"] is True
        assert capability["incremental_cost_usd"] == "0"


@pytest.mark.parametrize(
    "word,expected",
    [
        ("1", True), ("true", True), ("YES", True), ("on", True), ("enabled", True),
        ("0", False), ("false", False), ("no", False), ("off", False),
        ("disabled", False), ("", None), ("maybe", None), (None, None),
    ],
)
def test_one_explicit_word_states_one_switch(word, expected):
    assert parse_provider_flag(word) is expected


def test_the_command_switch_wins_over_environment_and_configuration():
    settings = provider_settings_from_sources(
        env={ENV_MOTLEY_FOOL_ENABLED: "1"},
        config={"providers": {"motley_fool": {"enabled": True}}},
        disable_motley_fool=True,
    )
    assert settings.motley_fool_enabled is False


def test_the_environment_wins_over_the_configuration():
    settings = provider_settings_from_sources(
        env={ENV_MOTLEY_FOOL_ENABLED: "0"},
        config={"providers": {"motley_fool": {"enabled": True}}},
    )
    assert settings.motley_fool_enabled is False
    settings = provider_settings_from_sources(
        env={ENV_MOTLEY_FOOL_ENABLED: "1"},
        config={"providers": {"motley_fool": {"enabled": False}}},
    )
    assert settings.motley_fool_enabled is True


def test_the_configuration_switch_is_used_when_nothing_else_says_otherwise():
    settings = provider_settings_from_sources(
        env={}, config={"providers": {"motley_fool": {"enabled": False}}}
    )
    assert settings.motley_fool_enabled is False
    settings = provider_settings_from_sources(
        env={}, config={"providers": {"motley_fool": False}}
    )
    assert settings.motley_fool_enabled is False


def test_a_pinned_instance_owns_its_availability_over_the_configuration():
    """A composed application that pins a pair is not overridden by a file."""
    settings = provider_settings_from_sources(
        env={},
        config={"providers": {"motley_fool": {"enabled": True}}},
        base=ProviderSettings(motley_fool_enabled=False),
    )
    assert settings.motley_fool_enabled is False
    settings = provider_settings_from_sources(
        env={},
        config={"providers": {"motley_fool": {"enabled": False}}},
        base=ProviderSettings(motley_fool_enabled=True),
    )
    assert settings.motley_fool_enabled is True
    # The environment and the command switch still speak above the pin.
    settings = provider_settings_from_sources(
        env={ENV_MOTLEY_FOOL_ENABLED: "0"},
        config={},
        base=ProviderSettings(motley_fool_enabled=True),
    )
    assert settings.motley_fool_enabled is False


def test_an_absent_configuration_keeps_the_default():
    settings = provider_settings_from_sources(env={}, config={})
    assert settings == DEFAULT_PROVIDER_SETTINGS


def test_the_capability_description_and_the_preflight_gate_agree():
    """The described source and the admitted source are the same source."""
    for enabled in (True, False):
        settings = ProviderSettings(motley_fool_enabled=enabled)
        capability = provider_operation_capability(
            "motley_fool", "fetch", settings=settings
        )
        gate = preflight_transcript_fetch(
            make_request(), result_schema=RESULT_SCHEMA, settings=settings
        )
        if enabled:
            assert capability["enabled"] is True
            assert gate is None
        else:
            assert capability["enabled"] is False
            assert gate is not None
            assert gate["error_code"] == "provider_disabled"
            assert gate["status"] == "unavailable"


def test_the_worker_understands_an_envelope_with_an_unknown_key():
    """A future parent may add a key; the known keys still decide."""
    envelope = {
        "provider_settings": {
            "motley_fool_enabled": True,
            "fmp_enabled": False,
            "future_switch": "ignored",
        }
    }
    settings = worker._provider_settings(envelope)
    assert settings == ProviderSettings(motley_fool_enabled=True, fmp_enabled=False)


def test_the_worker_refuses_an_envelope_without_the_known_keys():
    assert worker._provider_settings({}) is None
    assert worker._provider_settings({"provider_settings": {"fmp_enabled": True}}) is None
    assert worker._provider_settings(
        {"provider_settings": {"motley_fool_enabled": "yes", "fmp_enabled": True}}
    ) is None


def test_the_offline_request_samples_stay_accepted_by_the_public_entry():
    """The samples a downstream caller replays must never drift."""
    fixture_dir = Path(__file__).parent / "fixtures" / "et_intent"
    samples = sorted(fixture_dir.glob("*.request.json"))
    assert samples, "the offline request samples are missing"
    for path in samples:
        request = json.loads(path.read_text(encoding="utf-8"))
        assert "download_authorized" not in request, path.name
        if request["schema_version"] == "earnings-transcript-request/1":
            assert preflight_transcript_fetch(
                request, result_schema=RESULT_SCHEMA, settings=DEFAULT_PROVIDER_SETTINGS
            ) is None, path.name
        else:
            normalized, _ = validate_candidate_fetch_request(request)
            assert normalized["provider"] == "motley_fool", path.name


# ── the real command ───────────────────────────────────────────────


def test_capabilities_describe_the_free_source_as_available(monkeypatch):
    from src.earnings_transcripts.cli import tool_cli as transcript_tool

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.delenv(ENV_MOTLEY_FOOL_ENABLED, raising=False)
    assert transcript_tool.main(["--capabilities"]) == 0
    result = json.loads(output.getvalue())
    for operation in ("fetch", "discover", "fetch-candidate"):
        assert result["providers"]["motley_fool"][operation]["enabled"] is True
        assert result["providers"]["motley_fool"][operation]["supported"] is True
    assert result["providers"]["fmp"]["fetch"]["enabled"] is True
    assert result["providers"]["fmp"]["discover"]["supported"] is False


def test_the_capability_description_follows_the_environment_switch(monkeypatch):
    from src.earnings_transcripts.cli import tool_cli as transcript_tool

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setenv(ENV_MOTLEY_FOOL_ENABLED, "0")
    assert transcript_tool.main(["--capabilities"]) == 0
    result = json.loads(output.getvalue())
    assert result["providers"]["motley_fool"]["fetch"]["enabled"] is False


def test_the_command_switch_follows_the_capability_description(monkeypatch):
    from src.earnings_transcripts.cli import tool_cli as transcript_tool

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setenv(ENV_MOTLEY_FOOL_ENABLED, "1")
    assert transcript_tool.main(["--capabilities", "--no-motley-fool"]) == 0
    result = json.loads(output.getvalue())
    assert result["providers"]["motley_fool"]["fetch"]["enabled"] is False


def test_the_paid_source_without_its_key_is_a_named_zero_request_failure(monkeypatch):
    from src.earnings_transcripts.cli import tool_cli as transcript_tool

    # The worker starts a real process here; its budget must cover the
    # provider import on a slow machine, not just the provider call.
    request = make_request(provider="fmp", timeout_seconds=30)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.delenv("FMP_API_KEY_FILE", raising=False)
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    assert transcript_tool.main(["--request-stdin"]) == 0
    result = json.loads(output.getvalue())
    assert (result["status"], result["error_code"]) == (
        "unavailable", "provider_credentials_missing",
    )
    assert result["provider"] == "fmp"


def test_the_capability_description_never_reads_the_key(monkeypatch):
    from src.earnings_transcripts.cli import tool_cli as transcript_tool

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setenv("FMP_API_KEY", FAKE_CREDENTIAL)
    assert transcript_tool.main(["--capabilities"]) == 0
    assert "fake-credential" not in output.getvalue()


def test_the_scraper_command_switch_turns_the_free_source_off(monkeypatch, tmp_path):
    """The batch entry takes the same explicit switch."""
    from src.earnings_transcripts.cli import scraper_cli

    captured: dict[str, object] = {}

    def read_config() -> dict:
        return {
            "paths": {
                "base_dir": str(tmp_path),
                "companies_file": "companies.txt",
                "transcripts_dir": "transcripts",
                "logs_dir": "logs",
                "lock_file": ".instance.lock",
                "cache_file": ".cache.json",
                "translate_cache": ".translate_cache.json",
            },
            "format": {},
        }

    app = scraper_cli.BatchApplication(
        read_config,
        lambda cfg, filter_ticker=None: [
            {"ticker": "ACME", "name_en": "Acme", "name_cn": "亚克力", "exchange": "nyse"}
        ],
    )
    monkeypatch.setattr(
        scraper_cli, "run_list",
        lambda args, companies, periods, ctx, provider_settings, journal=None: (
            captured.update(settings=provider_settings) or 0
        ),
    )
    monkeypatch.setattr(
        scraper_cli, "run_batch",
        lambda *args, **kwargs: (
            captured.update(settings=args[5]) or 0
        ),
    )
    monkeypatch.delenv(ENV_MOTLEY_FOOL_ENABLED, raising=False)
    assert scraper_cli.run_scraper(
        ["--list", "--periods", "2026Q2"], app
    ) == 0
    assert captured["settings"].motley_fool_enabled is True

    captured.clear()
    assert scraper_cli.run_scraper(
        ["--list", "--periods", "2026Q2", "--no-motley-fool"], app
    ) == 0
    assert captured["settings"].motley_fool_enabled is False


def test_the_scraper_configuration_switch_turns_the_free_source_off(monkeypatch, tmp_path):
    from src.earnings_transcripts.cli import scraper_cli

    captured: dict[str, object] = {}

    def read_config() -> dict:
        return {
            "paths": {
                "base_dir": str(tmp_path),
                "companies_file": "companies.txt",
                "transcripts_dir": "transcripts",
                "logs_dir": "logs",
                "lock_file": ".instance.lock",
                "cache_file": ".cache.json",
                "translate_cache": ".translate_cache.json",
            },
            "format": {},
            "providers": {"motley_fool": {"enabled": False}},
        }

    app = scraper_cli.BatchApplication(
        read_config,
        lambda cfg, filter_ticker=None: [
            {"ticker": "ACME", "name_en": "Acme", "name_cn": "亚克力", "exchange": "nyse"}
        ],
    )
    monkeypatch.setattr(
        scraper_cli, "run_list",
        lambda args, companies, periods, ctx, provider_settings, journal=None: (
            captured.update(settings=provider_settings) or 0
        ),
    )
    monkeypatch.delenv(ENV_MOTLEY_FOOL_ENABLED, raising=False)
    assert scraper_cli.run_scraper(["--list", "--periods", "2026Q2"], app) == 0
    assert captured["settings"].motley_fool_enabled is False
