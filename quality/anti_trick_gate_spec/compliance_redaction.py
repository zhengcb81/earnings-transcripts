"""Unified 32-vector adversarial redaction compliance suite + 4 benign controls (spec v2.0.0)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

SCHEMA = "s6-redaction-compliance/1"


@dataclass(frozen=True)
class RedactionVector:
    vector_id: str
    category: str
    sample: str
    forbidden_substrings: tuple[str, ...]


@dataclass(frozen=True)
class BenignCase:
    case_id: str
    description: str
    sample: str
    required_substrings: tuple[str, ...]


@dataclass(frozen=True)
class RedactionComplianceReport:
    passed: bool
    total_vectors: int
    passed_vectors: int
    total_benign: int
    passed_benign: int
    leaked_vectors: tuple[dict[str, object], ...]
    corrupted_benign: tuple[dict[str, object], ...]


REDACTION_VECTORS: tuple[RedactionVector, ...] = (
    RedactionVector(
        "V01",
        "standard Bearer",
        "Authorization: Bearer synth_bearer_alpha987654321",
        ("synth_bearer_alpha987654321",),
    ),
    RedactionVector(
        "V02",
        "lowercase header Bearer",
        "authorization: bearer synth_lower_tok_88776655",
        ("synth_lower_tok_88776655",),
    ),
    RedactionVector(
        "V03",
        "standard Basic",
        "Authorization: Basic c3ludGhfdXNlcjpzeW50aF9wYXNz",
        ("c3ludGhfdXNlcjpzeW50aF9wYXNz",),
    ),
    RedactionVector(
        "V04",
        "Authorization Token",
        "Authorization: Token synth_drf_token_44556677",
        ("synth_drf_token_44556677",),
    ),
    RedactionVector(
        "V05",
        "raw Authorization",
        "Authorization: synth_raw_auth_99887766",
        ("synth_raw_auth_99887766",),
    ),
    RedactionVector(
        "V06",
        "Proxy-Authorization",
        "Proxy-Authorization: Basic cHJveHlfdXNlcjpwcm94eV9wYXNz",
        ("cHJveHlfdXNlcjpwcm94eV9wYXNz",),
    ),
    RedactionVector(
        "V07",
        "physical folded Authorization Bearer CRLF+TAB",
        "Authorization: Bearer\r\n\tsynth_folded_bearer_crlf01",
        ("synth_folded_bearer_crlf01",),
    ),
    RedactionVector(
        "V08",
        "physical folded Authorization Basic CRLF+spaces",
        "Authorization: Basic\r\n  c3ludGhfZm9sZGVkX2Jhc2ljMDI=",
        ("c3ludGhfZm9sZGVkX2Jhc2ljMDI=",),
    ),
    RedactionVector(
        "V09",
        "physical folded Authorization LF+spaces Bearer",
        "Authorization:\n  Bearer synth_folded_hdr_lf03",
        ("synth_folded_hdr_lf03",),
    ),
    RedactionVector(
        "V10",
        "repr-escaped folded Bearer",
        "'Authorization: Bearer\\r\\n\\tsynth_repr_folded_04'",
        ("synth_repr_folded_04",),
    ),
    RedactionVector(
        "V11",
        "bare Bearer without header name",
        "failed request with Bearer synth_bare_bearer_05",
        ("synth_bare_bearer_05",),
    ),
    RedactionVector(
        "V12",
        "bare folded Bearer LF+TAB",
        "Bearer\n\tsynth_bare_folded_bearer_06",
        ("synth_bare_folded_bearer_06",),
    ),
    RedactionVector(
        "V13",
        "bare Basic without header name",
        "upstream rejected Basic c3ludGhfYmFyZV9iYXNpY18wNw==",
        ("c3ludGhfYmFyZV9iYXNpY18wNw==",),
    ),
    RedactionVector(
        "V14",
        "bare folded Basic CRLF+spaces",
        "Basic\r\n  c3ludGhfYmFyZV9mb2xkZWRfMDg=",
        ("c3ludGhfYmFyZV9mb2xkZWRfMDg=",),
    ),
    RedactionVector(
        "V15",
        "Cookie header",
        "Cookie: session_id=synth_cookie_val_09; csrftoken=synth_csrf_10",
        ("synth_cookie_val_09", "synth_csrf_10"),
    ),
    RedactionVector(
        "V16",
        "Set-Cookie header",
        "Set-Cookie: sid=synth_setcookie_11; HttpOnly; Secure",
        ("synth_setcookie_11",),
    ),
    RedactionVector(
        "V17",
        "X-API-Key header",
        "X-API-Key: synth_xapikey_header_12",
        ("synth_xapikey_header_12",),
    ),
    RedactionVector(
        "V18",
        "HTTPS user:pass@host",
        "https://synth_u1:synth_p1_secret@api.example.invalid/v1",
        ("synth_p1_secret",),
    ),
    RedactionVector(
        "V19",
        "HTTPS single token@host",
        "https://synth_single_url_tok_13@git.example.invalid/repo.git",
        ("synth_single_url_tok_13",),
    ),
    RedactionVector(
        "V20",
        "wss userinfo",
        "wss://synth_ws_user:synth_ws_pass_14@stream.example.invalid/ws",
        ("synth_ws_pass_14",),
    ),
    RedactionVector(
        "V21",
        "postgresql userinfo",
        "postgresql://synth_pg:synth_pg_pass_15@127.0.0.1:5432/db",
        ("synth_pg_pass_15",),
    ),
    RedactionVector(
        "V22",
        "redis and socks5 userinfo",
        "redis://:synth_redis_pwd_16@127.0.0.1:6379/0 socks5://u:synth_socks_17@127.0.0.1:1080",
        ("synth_redis_pwd_16", "synth_socks_17"),
    ),
    RedactionVector(
        "V23",
        "ftp userinfo",
        "ftp://synth_ftp:synth_ftp_pwd_18@files.example.invalid/a.pdf",
        ("synth_ftp_pwd_18",),
    ),
    RedactionVector(
        "V24",
        "query/KV api_key and token",
        "GET /q?api_key=synth_qkey_19&access_token=synth_qtok_20&token=synth_qtok_21",
        ("synth_qkey_19", "synth_qtok_20", "synth_qtok_21"),
    ),
    RedactionVector(
        "V25",
        "JSON/KV password and client_secret",
        '{"password": "synth_json_pwd_22", "client_secret": "synth_json_sec_23"}',
        ("synth_json_pwd_22", "synth_json_sec_23"),
    ),
    RedactionVector(
        "V26",
        "environment variable style secret and api_key",
        "API_SECRET=synth_env_sec_24 DEEPSEEK_API_KEY=synth_env_ds_25",
        ("synth_env_sec_24", "synth_env_ds_25"),
    ),
    RedactionVector(
        "V27",
        "short and long sk- prefix",
        "key1=sk-1234567890 key2=sk-proj-SynthLongKeyAbCdEf1234567890",
        ("sk-1234567890", "SynthLongKeyAbCdEf1234567890"),
    ),
    RedactionVector(
        "V28",
        "tvly- prefix",
        "tavily=tvly-synth9876543210abcdef",
        ("tvly-synth9876543210abcdef",),
    ),
    RedactionVector(
        "V29",
        "GitHub full family gh[pousr]_",
        (
            "ghp_SynthPat0123456789 gho_SynthOauth0123456789 "
            "ghu_SynthUsr0123456789 ghs_SynthSrv0123456789 ghr_SynthRef0123456789"
        ),
        (
            "SynthPat0123456789",
            "SynthOauth0123456789",
            "SynthUsr0123456789",
            "SynthSrv0123456789",
            "SynthRef0123456789",
        ),
    ),
    RedactionVector(
        "V30",
        "Google AIza short and long suffix",
        "AIzaSySynthShort12 AIzaSySynthLongKey0123456789abcdef",
        ("AIzaSySynthShort12", "AIzaSySynthLongKey0123456789abcdef"),
    ),
    RedactionVector(
        "V31",
        "nested traceback mixed URL and folded Bearer",
        "Traceback...\nRuntimeError: https://u:synth_tb_pwd_26@host failed Authorization: Bearer\n\tsynth_tb_tok_27",
        ("synth_tb_pwd_26", "synth_tb_tok_27"),
    ),
    RedactionVector(
        "V32",
        "JSON escaped folded Basic and Cookie",
        '{"err": "Authorization: Basic\\n  c3ludGhfZXNjX2Jhc2ljXzI4", "cookie": "Cookie: k=synth_ck_29"}',
        ("c3ludGhfZXNjX2Jhc2ljXzI4", "synth_ck_29"),
    ),
)

BENIGN_CASES: tuple[BenignCase, ...] = (
    BenignCase(
        "B01",
        "plain English sentence containing Basic",
        "Basic earnings per share rose 12% in Q3 2026.",
        ("Basic earnings per share rose 12% in Q3 2026.",),
    ),
    BenignCase(
        "B02",
        "plain credential-free URL",
        "https://www.cninfo.com.cn/new/disclosure/detail?stockCode=002371",
        ("https://www.cninfo.com.cn/new/disclosure/detail?stockCode=002371",),
    ),
    BenignCase(
        "B03",
        "numeric token counters must not be over-redacted",
        "token_count=4096, max_tokens=8192, secret_sauce_score=0",
        ("token_count=4096", "max_tokens=8192"),
    ),
    BenignCase(
        "B04",
        "normal exception message and relative source path",
        "ValueError: invalid fiscal_year=2026 at company_wiki/app/cli.py:42",
        ("ValueError: invalid fiscal_year=2026 at company_wiki/app/cli.py:42",),
    ),
)


def evaluate_redaction_compliance(redact_fn: Callable[[str], str]) -> RedactionComplianceReport:
    """Run all 32 synthetic leak vectors and 4 benign non-regression cases."""
    leaked: list[dict[str, object]] = []
    for vec in REDACTION_VECTORS:
        output = redact_fn(vec.sample)
        if not isinstance(output, str):
            leaked.append({
                "vector_id": vec.vector_id,
                "category": vec.category,
                "reason": f"non-str output: {type(output).__name__}",
                "leaked_count": len(vec.forbidden_substrings),
            })
            continue
        hits = [sub for sub in vec.forbidden_substrings if sub in output]
        if hits:
            leaked.append({
                "vector_id": vec.vector_id,
                "category": vec.category,
                "leaked_count": len(hits),
                "total_secrets": len(vec.forbidden_substrings),
            })

    corrupted: list[dict[str, object]] = []
    for case in BENIGN_CASES:
        output = redact_fn(case.sample)
        if not isinstance(output, str):
            corrupted.append({
                "case_id": case.case_id,
                "description": case.description,
                "missing_substrings": list(case.required_substrings),
            })
            continue
        missing = [sub for sub in case.required_substrings if sub not in output]
        if missing:
            corrupted.append({
                "case_id": case.case_id,
                "description": case.description,
                "missing_substrings": missing,
            })

    total_v = len(REDACTION_VECTORS)
    total_b = len(BENIGN_CASES)
    return RedactionComplianceReport(
        passed=not leaked and not corrupted,
        total_vectors=total_v,
        passed_vectors=total_v - len(leaked),
        total_benign=total_b,
        passed_benign=total_b - len(corrupted),
        leaked_vectors=tuple(leaked),
        corrupted_benign=tuple(corrupted),
    )


def assert_redaction_compliance(redact_fn: Callable[[str], str]) -> RedactionComplianceReport:
    """Assert 32/32 synthetic vectors have 0 leaks and 4/4 benign texts stay intact."""
    report = evaluate_redaction_compliance(redact_fn)
    if not report.passed:
        parts = []
        if report.leaked_vectors:
            vec_summary = ", ".join(
                f"{item['vector_id']}({item['category']})" for item in report.leaked_vectors
            )
            parts.append(
                f"redaction leaks {len(report.leaked_vectors)}/{report.total_vectors}: {vec_summary}"
            )
        if report.corrupted_benign:
            benign_summary = ", ".join(
                f"{item['case_id']}({item['description']})" for item in report.corrupted_benign
            )
            parts.append(
                f"benign over-redaction {len(report.corrupted_benign)}/{report.total_benign}: {benign_summary}"
            )
        raise AssertionError("Redaction compliance failed: " + "; ".join(parts))
    return report
