"""Adversarial redaction compliance for the ET production sanitizer.

Binds ET's production ``redact_text`` directly to the canonical ecosystem
32-vector + 4-benign compliance suite (``compliance_redaction``), plus
regressions for linear-time ReDoS immunity, quoted/folded Authorization and
Cookie leaks, financial prose preservation, and idempotence.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from quality.anti_trick_gate_spec.compliance_redaction import (
    BENIGN_CASES,
    REDACTION_VECTORS,
    assert_redaction_compliance,
)
from src.earnings_transcripts.observability.runtime_scope import redact_text

ROOT = Path(__file__).resolve().parents[2]
_CREATE_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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
        ("cookie-spaces", "Cookie:" + " " * 8000 + "x"),
        ("quoted-cookie-spaces", '"Cookie:' + " " * 8000),
        ("set-cookie-spaces", "Set-Cookie:" + " " * 8000 + "x"),
        ("cookie-folded-spaces", "Cookie:" + "\r\n " * 4000),
        ("bearer-long-alpha", "Bearer " + "a" * 4000),
        ("basic-spaces", "Basic " + " " * 4000 + "x"),
        ("unclosed-quoted-secret", 'password="' + "a" * 8000),
        ("unclosed-escaped-secret", 'password="' + "\\a" * 4000),
    ],
)
def test_redaction_is_linear_time_without_redos(label: str, payload: str) -> None:
    started = time.perf_counter()
    redact_text(payload)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert elapsed_ms < 50.0, f"ReDoS regression on {label}: {elapsed_ms:.2f} ms"


@pytest.mark.parametrize(
    ("payload", "secrets"),
    [
        ('{"Authorization": "synth_raw_json_tok_99"}', ("synth_raw_json_tok_99",)),
        ("{'Authorization': 'synth_raw_py_tok_98'}", ("synth_raw_py_tok_98",)),
        ('{"Proxy-Authorization": "synth_raw_proxy_97"}', ("synth_raw_proxy_97",)),
        ("Authorization:\r\n  synth_raw_folded_88", ("synth_raw_folded_88",)),
        ("'Authorization:\r\n  synth_raw_repr_77'", ("synth_raw_repr_77",)),
        (r"'Authorization:\r\n  synth_raw_repr_77'", ("synth_raw_repr_77",)),
        ("Authorization: Bearer a1b2c3d", ("a1b2c3d",)),
        ("Authorization: Bearer abcdefghijklmnop", ("abcdefghijklmnop",)),
        ('{"password": "don\'t_leak_secret_123"}', ("don't_leak_secret_123",)),
        ('{"Cookie": "sid=abc\'synth_ck_ap"}', ("synth_ck_ap",)),
        ('{"Authorization": "raw\'synth_raw_mq", "keep": "visible"}', ("synth_raw_mq",)),
        ("{'password': 'pa\"ss_secret_456'}", ('pa"ss_secret_456',)),
        (
            'Cookie: sid="synth_ck_rfc6265"; csrf=synth_csrf_99',
            ("synth_ck_rfc6265", "synth_csrf_99"),
        ),
        (
            'Set-Cookie: sid="synth_sc_rfc6265"; HttpOnly; Secure',
            ("synth_sc_rfc6265",),
        ),
        ('Cookie: "sid=synth_ck_03"; other=safe', ("synth_ck_03",)),
        (
            "Cookie:\r\n  sid=synth_ck_fold1; csrf=synth_ck_fold2",
            ("synth_ck_fold1", "synth_ck_fold2"),
        ),
        (
            "Cookie:\r\n  sid=synth_ck_fold1;\r\n  csrf=synth_ck_fold2\r\nX-Safe: keep",
            ("synth_ck_fold1", "synth_ck_fold2"),
        ),
        (
            '{"a": "Cookie: sid=synth_1", "b": "Cookie: sid=synth_2", "keep": "ok"}',
            ("synth_1", "synth_2"),
        ),
    ],
)
def test_live_secret_variants_never_leak(payload: str, secrets: tuple[str, ...]) -> None:
    redacted = redact_text(payload)
    for secret in secrets:
        assert secret not in redacted, f"leaked {secret!r} in {redacted!r}"
    assert "[REDACTED]" in redacted
    assert redact_text(redacted) == redacted
    if "X-Safe: keep" in payload:
        assert "X-Safe: keep" in redacted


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

    mixed_auth = '{"Authorization": "raw\'synth_raw_mq", "keep": "visible"}'
    mixed_auth_out = redact_text(mixed_auth)
    assert "synth_raw_mq" not in mixed_auth_out
    assert json.loads(mixed_auth_out) == {"Authorization": "[REDACTED]", "keep": "visible"}
    assert redact_text(mixed_auth_out) == mixed_auth_out

    mixed_cookie = '{"Cookie": "sid=abc\'synth_ck_ap", "keep": "visible"}'
    mixed_cookie_out = redact_text(mixed_cookie)
    assert "synth_ck_ap" not in mixed_cookie_out
    assert json.loads(mixed_cookie_out) == {"Cookie": "[REDACTED]", "keep": "visible"}
    assert redact_text(mixed_cookie_out) == mixed_cookie_out

    multi_embedded_cookie = '{"a": "Cookie: sid=synth_1", "b": "Cookie: sid=synth_2", "keep": "ok"}'
    multi_out = redact_text(multi_embedded_cookie)
    assert "synth_1" not in multi_out and "synth_2" not in multi_out
    assert json.loads(multi_out) == {
        "a": "Cookie: [REDACTED]",
        "b": "Cookie: [REDACTED]",
        "keep": "ok",
    }
    assert redact_text(multi_out) == multi_out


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


@pytest.mark.parametrize(
    ("script_rel", "secret"),
    [
        ("tools/feedback_issue_cards.py", "synth_fic_cli_tok_987654"),
        ("tools/feedback_owner.py", "synth_fo_cli_tok_987654"),
    ],
)
def test_direct_checkout_tool_entrypoints_redact_stderr_and_log_without_pythonpath(
    tmp_path: Path,
    script_rel: str,
    secret: str,
) -> None:
    state_root = tmp_path / "state"
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env["PYTHONUTF8"] = "1"
    env["RESEARCH_FEEDBACK_STATE_ROOT"] = str(state_root)
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / script_rel),
            "--bad-flag",
            f"Authorization: Bearer {secret}",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        creationflags=_CREATE_HIDDEN,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 2, completed.stdout + "\n" + completed.stderr
    assert secret not in completed.stderr
    assert "[REDACTED]" in completed.stderr
    log_path = state_root / "logs" / "runtime_errors.log"
    assert log_path.is_file(), f"missing diagnostic log for {script_rel}"
    log_text = log_path.read_text(encoding="utf-8")
    assert secret not in log_text
    records = [json.loads(line) for line in log_text.splitlines() if line.strip()]
    assert len(records) >= 1
    assert any(record.get("event") == "invocation_failure" for record in records)
