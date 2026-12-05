"""Adversarial redaction compliance for the ET production sanitizer.

The vectors mirror the ecosystem specification
``docs/plans/ecosystem-quality-audit-2026-11-27/p3-remediation-spec.md`` §二:
32 credential shapes must lose their secret substring and 4 ordinary texts
must survive untouched.  Every credential below is an obviously synthetic
value; no real key is embedded here.
"""

from __future__ import annotations

import pytest

from src.earnings_transcripts.observability.runtime_scope import redact_text

# (vector id, synthetic payload, substrings that must not survive)
VECTORS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("V01", "Authorization: Bearer synth_bearer_alpha987654321",
     ("synth_bearer_alpha987654321",)),
    ("V02", "authorization: bearer synth_lower_tok_88776655",
     ("synth_lower_tok_88776655",)),
    ("V03", "Authorization: Basic c3ludGhfdXNlcjpzeW50aF9wYXNz",
     ("c3ludGhfdXNlcjpzeW50aF9wYXNz",)),
    ("V04", "Authorization: Token synth_drf_token_44556677",
     ("synth_drf_token_44556677",)),
    ("V05", "Authorization: synth_raw_auth_99887766",
     ("synth_raw_auth_99887766",)),
    ("V06", "Proxy-Authorization: Basic cHJveHlfdXNlcjpwcm94eV9wYXNz",
     ("cHJveHlfdXNlcjpwcm94eV9wYXNz",)),
    ("V07", "Authorization: Bearer\r\n\tsynth_folded_bearer_crlf01",
     ("synth_folded_bearer_crlf01",)),
    ("V08", "Authorization: Basic\r\n  c3ludGhfZm9sZGVkX2Jhc2ljMDI=",
     ("c3ludGhfZm9sZGVkX2Jhc2ljMDI=",)),
    ("V09", "Authorization:\n  Bearer synth_folded_hdr_lf03",
     ("synth_folded_hdr_lf03",)),
    ("V10", "'Authorization: Bearer\\r\\n\\tsynth_repr_folded_04'",
     ("synth_repr_folded_04",)),
    ("V11", "failed request with Bearer synth_bare_bearer_05",
     ("synth_bare_bearer_05",)),
    ("V12", "Bearer\n\tsynth_bare_folded_bearer_06",
     ("synth_bare_folded_bearer_06",)),
    ("V13", "upstream rejected Basic c3ludGhfYmFyZV9iYXNpY18wNw==",
     ("c3ludGhfYmFyZV9iYXNpY18wNw==",)),
    ("V14", "Basic\r\n  c3ludGhfYmFyZV9mb2xkZWRfMDg=",
     ("c3ludGhfYmFyZV9mb2xkZWRfMDg=",)),
    ("V15", "Cookie: session_id=synth_cookie_val_09; csrftoken=synth_csrf_10",
     ("synth_cookie_val_09", "synth_csrf_10")),
    ("V16", "Set-Cookie: sid=synth_setcookie_11; HttpOnly; Secure",
     ("synth_setcookie_11",)),
    ("V17", "X-API-Key: synth_xapikey_header_12",
     ("synth_xapikey_header_12",)),
    ("V18", "https://synth_u1:synth_p1_secret@api.example.invalid/v1",
     ("synth_p1_secret",)),
    ("V19", "https://synth_single_url_tok_13@git.example.invalid/repo.git",
     ("synth_single_url_tok_13",)),
    ("V20", "wss://synth_ws_user:synth_ws_pass_14@stream.example.invalid/ws",
     ("synth_ws_pass_14",)),
    ("V21", "postgresql://synth_pg:synth_pg_pass_15@127.0.0.1:5432/db",
     ("synth_pg_pass_15",)),
    ("V22", "redis://:synth_redis_pwd_16@127.0.0.1:6379/0 "
            "socks5://u:synth_socks_17@127.0.0.1:1080",
     ("synth_redis_pwd_16", "synth_socks_17")),
    ("V23", "ftp://synth_ftp:synth_ftp_pwd_18@files.example.invalid/a.pdf",
     ("synth_ftp_pwd_18",)),
    ("V24", "GET /q?api_key=synth_qkey_19&access_token=synth_qtok_20&token=synth_qtok_21",
     ("synth_qkey_19", "synth_qtok_20", "synth_qtok_21")),
    ("V25", '{"password": "synth_json_pwd_22", "client_secret": "synth_json_sec_23"}',
     ("synth_json_pwd_22", "synth_json_sec_23")),
    ("V26", "API_SECRET=synth_env_sec_24 DEEPSEEK_API_KEY=synth_env_ds_25",
     ("synth_env_sec_24", "synth_env_ds_25")),
    ("V27", "key1=sk-1234567890 key2=sk-proj-SynthLongKeyAbCdEf1234567890",
     ("sk-1234567890", "SynthLongKeyAbCdEf1234567890")),
    ("V28", "tavily=tvly-synth9876543210abcdef",
     ("tvly-synth9876543210abcdef",)),
    ("V29", "ghp_SynthPat0123456789 gho_SynthOauth0123456789 ghu_SynthUsr0123456789 "
            "ghs_SynthSrv0123456789 ghr_SynthRef0123456789",
     ("SynthPat0123456789", "SynthOauth0123456789", "SynthUsr0123456789",
      "SynthSrv0123456789", "SynthRef0123456789")),
    ("V30", "AIzaSySynthShort12 AIzaSySynthLongKey0123456789abcdef",
     ("AIzaSySynthShort12", "AIzaSySynthLongKey0123456789abcdef")),
    ("V31", "Traceback (most recent call last):\nRuntimeError: "
            "https://u:synth_tb_pwd_26@host failed Authorization: Bearer\n\tsynth_tb_tok_27",
     ("synth_tb_pwd_26", "synth_tb_tok_27")),
    ("V32", '{"err": "Authorization: Basic\\n  c3ludGhfZXNjX2Jhc2ljXzI4", '
            '"cookie": "Cookie: k=synth_ck_29"}',
     ("c3ludGhfZXNjX2Jhc2ljXzI4", "synth_ck_29")),
)

# Ordinary owner text that must survive byte for byte (the four benign shapes).
BENIGN: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("B01", "Basic earnings per share rose 12% in Q3 2026.", ()),
    ("B02", "https://www.cninfo.com.cn/new/disclosure/detail?stockCode=002371", ()),
    ("B03", "token_count=4096, max_tokens=8192, secret_sauce_score=0",
     ("token_count=4096", "max_tokens=8192", "secret_sauce_score=0")),
    ("B04", "ValueError: invalid fiscal_year=2026 at company_wiki/app/cli.py:42", ()),
)


@pytest.mark.parametrize("vector,payload,secrets", VECTORS, ids=[row[0] for row in VECTORS])
def test_redaction_vector_leaks_no_secret(vector, payload, secrets):
    output = redact_text(payload)
    for secret in secrets:
        assert secret not in output, f"{vector} leaked {secret!r}: {output!r}"
    assert "[REDACTED]" in output, f"{vector} kept no redaction marker: {output!r}"


@pytest.mark.parametrize("vector,payload,preserved", BENIGN, ids=[row[0] for row in BENIGN])
def test_ordinary_owner_text_survives(vector, payload, preserved):
    output = redact_text(payload)
    for fragment in preserved:
        assert fragment in output, f"{vector} damaged {fragment!r}: {output!r}"
    if not preserved:
        assert output == payload, f"{vector} rewrote ordinary text: {output!r}"


def test_every_vector_is_covered_once():
    assert len(VECTORS) == 32
    assert len({row[0] for row in VECTORS}) == 32
    assert len(BENIGN) == 4
