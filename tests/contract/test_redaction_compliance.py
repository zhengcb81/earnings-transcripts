"""Adversarial redaction compliance for the ET production sanitizer.

Binds ET's production ``redact_text`` directly to the canonical ecosystem
32-vector + 4-benign compliance suite (``compliance_redaction``), plus
regressions for linear-time ReDoS immunity, quoted/folded Authorization and
Cookie leaks, financial prose preservation, and idempotence.
"""

from __future__ import annotations

import json
import time

import pytest

from quality.anti_trick_gate_spec.compliance_redaction import (
    BENIGN_CASES,
    REDACTION_VECTORS,
    assert_redaction_compliance,
)
from src.earnings_transcripts.observability.runtime_scope import redact_text


def test_canonical_32_vector_and_4_benign_redaction_compliance() -> None:
    report = assert_redaction_compliance(redact_text)
    assert report.passed is True
    assert report.total_vectors == 32
    assert report.passed_vectors == 32
    assert report.total_benign == 4
    assert report.passed_benign == 4
    assert report.leaked_vectors == ()
    assert report.corrupted_benign == ()


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("hyphenated-run", "a-" * 4000 + "x"),
        ("quoted-hyphenated-run", '"' + "a-" * 4000 + 'x"'),
        ("cli-hyphenated-run", "--" + "a-" * 4000 + "x"),
        ("cookie-spaces", "Cookie:" + " " * 4000 + "x"),
        ("bearer-long-alpha", "Bearer " + "a" * 4000),
        ("basic-spaces", "Basic " + " " * 4000 + "x"),
    ],
)
def test_redaction_is_linear_time_without_redos(label: str, payload: str) -> None:
    started = time.perf_counter()
    redact_text(payload)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert elapsed_ms < 50.0, f"ReDoS regression on {label}: {elapsed_ms:.2f} ms"


@pytest.mark.parametrize(
    ("payload", "secret"),
    [
        ('{"Authorization": "synth_raw_json_tok_99"}', "synth_raw_json_tok_99"),
        ("{'Authorization': 'synth_raw_py_tok_98'}", "synth_raw_py_tok_98"),
        ('{"Proxy-Authorization": "synth_raw_proxy_97"}', "synth_raw_proxy_97"),
        ("Authorization:\r\n  synth_raw_folded_88", "synth_raw_folded_88"),
        ("'Authorization:\r\n  synth_raw_repr_77'", "synth_raw_repr_77"),
        (r"'Authorization:\r\n  synth_raw_repr_77'", "synth_raw_repr_77"),
        ("Authorization: Bearer a1b2c3d", "a1b2c3d"),
        ("Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop"),
    ],
)
def test_live_secret_variants_never_leak(payload: str, secret: str) -> None:
    redacted = redact_text(payload)
    assert secret not in redacted, f"leaked {secret!r} in {redacted!r}"
    assert "[REDACTED]" in redacted
    assert redact_text(redacted) == redacted


@pytest.mark.parametrize(
    "prose",
    [
        "Basic Understanding",
        "Basic Authentication failed",
        "Basic EPS_2026",
        "Bearer shares",
        "bearer bond",
    ],
)
def test_financial_and_english_prose_survives_untouched(prose: str) -> None:
    assert redact_text(prose) == prose


def test_cookie_and_auth_in_json_preserve_sibling_fields_and_valid_json() -> None:
    cookie_sample = '{"Cookie": "session_id=synth_ck_01", "keep": "visible_field"}'
    cookie_out = redact_text(cookie_sample)
    assert "synth_ck_01" not in cookie_out
    assert json.loads(cookie_out) == {"Cookie": "[REDACTED]", "keep": "visible_field"}
    assert redact_text(cookie_out) == cookie_out

    auth_sample = '{"Authorization": "synth_raw_json_tok_99", "keep": "visible_field"}'
    auth_out = redact_text(auth_sample)
    assert "synth_raw_json_tok_99" not in auth_out
    assert json.loads(auth_out) == {"Authorization": "[REDACTED]", "keep": "visible_field"}
    assert redact_text(auth_out) == auth_out


def test_redaction_is_idempotent_across_all_vectors_and_json_shapes() -> None:
    for vector in REDACTION_VECTORS:
        once = redact_text(vector.sample)
        twice = redact_text(once)
        assert twice == once, f"{vector.vector_id} not idempotent: {once!r} -> {twice!r}"
        assert "[REDACTED]]" not in once

    for benign in BENIGN_CASES:
        once = redact_text(benign.sample)
        assert redact_text(once) == once

    json_pwd = '{"password": "synth_json_pwd_22"}'
    redacted_pwd = redact_text(json_pwd)
    assert json.loads(redacted_pwd) == {"password": "[REDACTED]"}
    assert redact_text(redacted_pwd) == redacted_pwd
    assert "[REDACTED]]" not in redacted_pwd

    for unquoted_edge in (
        '{"password": [REDACTED]}',
        "{password: synth_unquoted_01}",
        "[token=synth_unquoted_02]",
        '{"err": "token=synth_unquoted_03"}',
    ):
        once = redact_text(unquoted_edge)
        twice = redact_text(once)
        assert twice == once, f"edge not idempotent: {once!r} -> {twice!r}"
        if not unquoted_edge.startswith("["):
            assert "[REDACTED]]" not in once
