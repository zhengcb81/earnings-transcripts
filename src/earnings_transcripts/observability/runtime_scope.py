"""Credential-free owner identity and file locations shared by runtime ports."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import Mapping, Any

OWNER = "earnings-transcripts"
FEEDBACK_OUT_ENV = "RESEARCH_FEEDBACK_OUT"
FEEDBACK_RUN_ID_ENV = "RESEARCH_FEEDBACK_RUN_ID"
FEEDBACK_ATTEMPT_ID_ENV = "RESEARCH_FEEDBACK_ATTEMPT_ID"
FEEDBACK_DIR_ENV = "RESEARCH_FEEDBACK_DIR"
FEEDBACK_DISABLED_ENV = "RESEARCH_FEEDBACK_DISABLED"
FEEDBACK_STATE_ROOT_ENV = "RESEARCH_FEEDBACK_STATE_ROOT"
FEEDBACK_ENABLE_ENV = "ET_ENABLE_FEEDBACK"

_UNSAFE_PUBLIC_WORD = re.compile(r"[\s/?#&=\\]")
# A scheme is followed by its credential, and a credential wraps either by a
# real newline or by the repr of that newline: an upstream header copied
# through ``repr()`` still names a live secret.
_AUTH_SCHEMES = "bearer|basic|token|digest|negotiate|ntlm|apikey|api-key"
_AUTH_SCHEME_SET = frozenset(_AUTH_SCHEMES.split("|"))
# Disjoint branches guarantee linear matching with zero catastrophic backtracking:
# horizontal whitespace, escaped repr/JSON fold tokens, or an indented newline.
_FOLD = r"(?:[ \t]|\\[rnt]|\r?\n(?=[ \t]))+"
_FOLD_OPT = r"(?:[ \t]|\\[rnt]|\r?\n(?=[ \t]))*"
# Continuation lines of a folded HTTP header value (unindented lines stop).
_CONTINUATION = r"(?:[ \t]*\r?\n[ \t]+[^\r\n\"'<>}]*(?:\r?\n[ \t]+[^\r\n\"'<>}]*)*)?"
# Split double-quoted and single-quoted branches so mixed-quote values (e.g.
# "don't_leak" or 'pa"ss') match cleanly without backtracking.
_QUOTED_VALUE = r'(?:"(?P<dqval>(?:\\.|[^"\\])*)"|\'(?P<sqval>(?:\\.|[^\'\\])*)\')'
_QUOTED_INLINE = r'(?:"(?P<dqval>(?:\\.|[^"\\\r\n])*)"|\'(?P<sqval>(?:\\.|[^\'\\\r\n])*)\')'
_REDACTED_LITERAL = r"\[REDACTED\](?=$|[\s&,;<>\"'\}\]])"

# Explicit Authorization / Proxy-Authorization headers (quoted JSON/dict or raw/folded header).
_AUTH_HEADER_QUOTED = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<head>(?:proxy-)?authorization[\"'][ \t\r\n]*:[ \t\r\n]*)"
    + _QUOTED_VALUE
)
_AUTH_HEADER = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<hdr>(?:proxy-)?authorization)[ \t]*:"
    r"(?P<sep>%s)"
    r"(?:(?P<scheme>%s)(?P<sep2>%s))?"
    r"(?:%s"
    r"|(?P<secret>%s|[^\s,;\"'<>}\]]+))"
    r"(?P<tail>%s)"
    % (_FOLD_OPT, _AUTH_SCHEMES, _FOLD, _QUOTED_INLINE, _REDACTED_LITERAL, _CONTINUATION)
)
# Bare scheme credentials (without an Authorization: header); filtered by shape
# so ordinary English prose like "Basic Understanding" or "Basic EPS_2026" survives.
_BARE_AUTH = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<scheme>%s)(?![A-Za-z0-9_-])"
    r"(?P<fold>%s)"
    r"(?P<secret>%s|[^\s,;\"'<>}\]]{8,})"
    r"(?P<tail>%s)"
    % (_AUTH_SCHEMES, _FOLD, _REDACTED_LITERAL, _CONTINUATION)
)
_COOKIE_QUOTED = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<head>(?:set-cookie|cookie)[\"'][ \t\r\n]*:[ \t\r\n]*)"
    + _QUOTED_VALUE
)
# Linear-time Cookie/Set-Cookie header prefix matcher: matches only the header
# name, colon, and optional HTTP/repr fold whitespace so `_redact_cookie_headers`
# can scan the header body in a single O(N) pass, bounding JSON/Python embedded
# cookies at their closing quote while redacting RFC 6265 quoted & folded raw
# HTTP cookie headers without backtracking.
_COOKIE_HEADER = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?:set-cookie|cookie)[ \t]*:" + _FOLD_OPT
)
_USERINFO = re.compile(
    r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{0,15}://)([^/@\s\"'<>]+)@"
)
_CREDENTIAL = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<head>(?:[A-Za-z0-9_-]*[-_])?"
    r"(?:api[-_]?key|token|password|secret|credential)(?![A-Za-z0-9_-])"
    r"[\"']?[ \t]*[:=][ \t]*)"
    r"(?:%s|(?P<uval>%s|[^\s&,;<>\"'\}\]]+))"
    % (_QUOTED_VALUE, _REDACTED_LITERAL)
)
_CLI_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?P<head>--(?:[A-Za-z0-9_-]*[-_])?"
    r"(?:api[-_]?key|token|password|secret|credential)(?![A-Za-z0-9_-])"
    r"(?:[ \t]*=[ \t]*|[ \t]+))"
    r"(?:%s|(?P<uval>%s|[^\s,;<>\"'\}\]]+))"
    % (_QUOTED_VALUE, _REDACTED_LITERAL)
)
_PREFIX = re.compile(r"(?<![\w])(?:sk-|tvly-|gh[pousr]_|AIza)[A-Za-z0-9_-]{8,}")

# Characters that make a run of text credential-shaped rather than prose.
_SHAPED = frozenset("_-+=/.:~@$%")
_TITLE_WORD = re.compile(r"^[A-Z][a-z]+$")
_METRIC_YEAR = re.compile(r"^[A-Z]{2,10}_(?:19|20)\d{2}(?:Q[1-4])?$")


def _case_transitions(token: str) -> int:
    transitions = 0
    prev_upper: bool | None = None
    for character in token:
        if not character.isalpha():
            continue
        is_upper = character.isupper()
        if prev_upper is not None and is_upper != prev_upper:
            transitions += 1
        prev_upper = is_upper
    return transitions


def _credential_shaped(token: str, *, scheme: str = "") -> bool:
    """Tell a bare secret apart from ordinary prose following a scheme word.

    ``Basic earnings per share``, ``Basic Understanding``, ``Basic EPS_2026``
    and ``Bearer shares`` are prose and must survive; base64, hex or
    snake-case tokens never are.
    """
    if token == "[REDACTED]":
        return False
    min_len = 12 if scheme.lower() == "basic" else 8
    if len(token) < min_len:
        return False
    if _METRIC_YEAR.fullmatch(token):
        return False
    if token.isalpha() and (token.islower() or token.isupper() or _TITLE_WORD.fullmatch(token)):
        return False
    if any(character.isdigit() for character in token):
        return True
    if any(character in _SHAPED for character in token):
        return True
    return _case_transitions(token) >= 2


def _matched_quoted(match: re.Match[str]) -> tuple[str, str] | None:
    dqval = match.group("dqval")
    if dqval is not None:
        return '"', dqval
    sqval = match.group("sqval")
    if sqval is not None:
        return "'", sqval
    return None


def _redact_quoted_mapping(match: re.Match[str]) -> str:
    quoted = _matched_quoted(match)
    if quoted is None:
        return match.group(0)
    quote, val = quoted
    if not val.strip():
        return match.group(0)
    return f"{match.group('head')}{quote}[REDACTED]{quote}"


def _redact_auth_header(match: re.Match[str]) -> str:
    head = f"{match.group('hdr')}:{match.group('sep')}"
    scheme = match.group("scheme")
    if scheme is not None:
        head = f"{head}{scheme}{match.group('sep2')}"
    quoted = _matched_quoted(match)
    if quoted is not None:
        quote, qval = quoted
        if not qval.strip():
            return match.group(0)
        return f"{head}{quote}[REDACTED]{quote}"
    secret = match.group("secret")
    if scheme is None and secret.lower() in _AUTH_SCHEME_SET:
        return match.group(0)
    return f"{head}[REDACTED]"


def _redact_bare_auth(match: re.Match[str]) -> str:
    scheme = match.group("scheme")
    secret = match.group("secret")
    if not _credential_shaped(secret, scheme=scheme):
        return match.group(0)
    return f"{scheme}{match.group('fold')}[REDACTED]"


def _scan_cookie_body_end(value: str, start: int, enclosing_quote: str | None) -> int:
    """Return the exclusive end index of a Cookie/Set-Cookie header body."""
    length = len(value)
    idx = start
    while idx < length:
        ch = value[idx]
        if enclosing_quote is not None:
            if ch == "\\" and idx + 1 < length:
                idx += 2
                continue
            if ch == enclosing_quote:
                break
        if ch in ("\r", "\n"):
            next_idx = (
                idx + 2
                if ch == "\r" and idx + 1 < length and value[idx + 1] == "\n"
                else idx + 1
            )
            if next_idx < length and value[next_idx] in (" ", "\t"):
                idx = next_idx + 1
                continue
            break
        idx += 1
    return idx


def _redact_cookie_headers(value: str) -> str:
    """Redact raw/folded HTTP Cookie headers (including RFC 6265 quoted values)
    while respecting enclosing JSON/Python string quote boundaries in O(N) time."""
    match = _COOKIE_HEADER.search(value)
    if match is None:
        return value
    out: list[str] = []
    last_end = 0
    cursor = 0
    in_quote: str | None = None

    def _advance_quote_state(target: int) -> None:
        nonlocal cursor, in_quote
        while cursor < target:
            ch = value[cursor]
            if ch in ("\r", "\n"):
                in_quote = None
                cursor += 1
            elif in_quote is None:
                if ch == '"':
                    in_quote = '"'
                elif ch == "'" and (cursor == 0 or not value[cursor - 1].isalnum()):
                    in_quote = "'"
                cursor += 1
            else:
                if ch == "\\" and cursor + 1 < target:
                    cursor += 2
                elif ch == in_quote:
                    in_quote = None
                    cursor += 1
                else:
                    cursor += 1

    while match is not None:
        start = match.start()
        body_start = match.end()
        _advance_quote_state(start)
        body_end = _scan_cookie_body_end(value, body_start, in_quote)
        out.append(value[last_end:body_start])
        if body_end > body_start:
            out.append("[REDACTED]")
        last_end = body_end
        cursor = body_end
        match = _COOKIE_HEADER.search(value, body_end)
    out.append(value[last_end:])
    return "".join(out)


def _redact_kv(match: re.Match[str]) -> str:
    quoted = _matched_quoted(match)
    if quoted is not None:
        quote, qval = quoted
        if not qval:
            return match.group(0)
        return f"{match.group('head')}{quote}[REDACTED]{quote}"
    return f"{match.group('head')}[REDACTED]"


def redact_text(value: str) -> str:
    value = _AUTH_HEADER_QUOTED.sub(_redact_quoted_mapping, value)
    value = _AUTH_HEADER.sub(_redact_auth_header, value)
    value = _BARE_AUTH.sub(_redact_bare_auth, value)
    value = _COOKIE_QUOTED.sub(_redact_quoted_mapping, value)
    value = _redact_cookie_headers(value)
    value = _USERINFO.sub(r"\1[REDACTED]@", value)
    value = _CREDENTIAL.sub(_redact_kv, value)
    value = _CLI_SECRET.sub(_redact_kv, value)
    return _PREFIX.sub("[REDACTED]", value)


def safe_public_word(value: Any, *, fallback: str) -> str | None:
    """Keep an opaque word or hash an arbitrary value without publishing it."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) <= 128 and not _UNSAFE_PUBLIC_WORD.search(value) and redact_text(value) == value:
        return value
    return f"{fallback}-{hashlib.sha256(value.encode('utf-8', errors='surrogatepass')).hexdigest()[:16]}"


def step_id(request: Any, operation: str) -> str:
    if isinstance(request, Mapping):
        request_id = safe_public_word(request.get("request_id"), fallback="request")
        if request_id is not None:
            return request_id
    return f"{operation}-without-request-id"


def public_request(request: Any) -> dict[str, Any]:
    """Return only typed request fields sufficient to reproduce its selection and budget.

    ET-G01: the removed download field is not projected — a legacy request may
    still carry it, but it names nothing and never belongs to an observation.
    """
    if not isinstance(request, Mapping):
        return {}
    result = {}
    for name in ("request_id", "ticker", "exchange", "provider", "as_of_date", "candidate_id"):
        value = safe_public_word(request.get(name), fallback="redacted")
        if value is not None:
            result[name] = value
    for name in ("fiscal_year", "fiscal_quarter", "timeout_seconds", "max_body_bytes", "max_response_bytes"):
        if type(request.get(name)) is int:
            result[name] = request[name]
    return result


def storage_path(value: str | os.PathLike[str]) -> Path:
    """Normalize long Windows paths for files, siblings, locks and SQLite."""
    path = Path(value)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def source_fingerprint(source: str) -> str | None:
    """Report the actual entry bytes when source is available in this installation."""
    try:
        return hashlib.sha256(storage_path(source).read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def default_state_root() -> Path:
    return Path.home() / ".earnings-transcripts" / "feedback"


def redact_diagnostic_tree(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {redact_text(key) if isinstance(key, str) else key: redact_diagnostic_tree(item)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_diagnostic_tree(item) for item in value]
    return value


def protected_reference(value: str, *, kind: str) -> str:
    """Keep opaque IDs stable unless they contain a credential-shaped value."""
    if redact_text(value) == value:
        return value
    return f"{kind}-{hashlib.sha256(value.encode('utf-8', errors='surrogatepass')).hexdigest()[:16]}"


def run_identity(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    env = os.environ if environ is None else environ
    run = env.get(FEEDBACK_RUN_ID_ENV) or "run-" + uuid.uuid4().hex[:12]
    attempt = env.get(FEEDBACK_ATTEMPT_ID_ENV) or "attempt-1"
    return protected_reference(run, kind="run"), protected_reference(attempt, kind="attempt")


def state_root(environ: Mapping[str, str] | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    raw = env.get(FEEDBACK_STATE_ROOT_ENV)
    if raw and raw.strip():
        return Path(raw.strip())
    try:
        return default_state_root()
    except (RuntimeError, OSError):
        return None
