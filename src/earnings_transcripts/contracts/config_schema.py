"""Typed, validated configuration schema for earnings-transcripts.

Pure stdlib-only contract definitions consolidating FMP API endpoints/timeouts,
LLM translator URLs/models/parameters, Motley Fool settings, and parser/format
settings. ``storage.config.load_config()`` stays backward-compatible (returning
a raw ``dict``), while callers that want typed validation consume ``ETSettings``
or ``storage.config.load_settings()``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from typing import Any
from urllib.parse import urlparse

from .transcript_contracts import (
    ALLOWED_HOST,
    FMP_ALLOWED_HOST,
    FMP_TRANSCRIPT_ENDPOINT,
)
from .transcript_provider_settings import (
    DEFAULT_PROVIDER_SETTINGS,
    EXCHANGES,
    ProviderSettings,
    provider_settings_from_sources,
)


def _mapping_section(cfg: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = cfg.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"config section '{key}' must be a mapping")
    return raw


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_int(value: Any, name: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _require_finite_float(
    value: Any,
    name: str,
    *,
    minimum: float = 0.0,
    strictly_positive: bool = False,
    maximum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if strictly_positive and result <= 0.0:
        raise ValueError(f"{name} must be > 0")
    if not strictly_positive and result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return result


def _validate_http_url(value: str, name: str, *, require_https: bool = False) -> str:
    cleaned = _require_non_empty_str(value, name)
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{name} has an invalid URL or port") from exc
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if parsed.scheme.lower() not in allowed_schemes or not parsed.hostname:
        scheme_msg = "https" if require_https else "http/https"
        raise ValueError(f"{name} must be a valid {scheme_msg} URL")
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError(f"{name} must not contain credentials or URL fragments")
    return cleaned


@dataclass(frozen=True)
class FMPSettings:
    """Validated Financial Modeling Prep stable transcript endpoint settings."""

    base_url: str = f"https://{FMP_ALLOWED_HOST}"
    endpoint: str = FMP_TRANSCRIPT_ENDPOINT
    request_timeout: float = 15.0
    min_content_length: int = 200

    def __post_init__(self) -> None:
        base = _validate_http_url(self.base_url, "fmp.base_url", require_https=True)
        parsed = urlparse(base)
        if parsed.hostname != FMP_ALLOWED_HOST or parsed.port not in (None, 443):
            raise ValueError(f"fmp.base_url host must be {FMP_ALLOWED_HOST}")
        if parsed.query or parsed.params or ".." in parsed.path:
            raise ValueError("fmp.base_url must not contain query, params, or '..'")
        if "/api/v3" in parsed.path.lower():
            raise ValueError("fmp.base_url must not use obsolete /api/v3")
        endpoint = _require_str(self.endpoint, "fmp.endpoint").strip()
        if endpoint:
            if not endpoint.startswith("/"):
                raise ValueError("fmp.endpoint must start with '/'")
            if "/api/v3" in endpoint.lower() or "?" in endpoint or "#" in endpoint or ".." in endpoint:
                raise ValueError("fmp.endpoint is invalid or obsolete")
        elif not parsed.path or parsed.path == "/":
            raise ValueError("fmp.endpoint or fmp.base_url path must specify transcript endpoint")
        timeout = _require_finite_float(
            self.request_timeout, "fmp.request_timeout", strictly_positive=True
        )
        min_len = _require_int(self.min_content_length, "fmp.min_content_length", minimum=0)
        object.__setattr__(self, "base_url", base.rstrip("/"))
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "request_timeout", timeout)
        object.__setattr__(self, "min_content_length", min_len)

    @property
    def transcript_url(self) -> str:
        """Canonical HTTPS URL for exact-period FMP transcript fetches."""
        if not self.endpoint:
            return self.base_url
        if self.base_url.endswith(self.endpoint):
            return self.base_url
        return f"{self.base_url}{self.endpoint}"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> FMPSettings:
        defaults = cls()
        return cls(
            base_url=data.get("base_url", defaults.base_url),
            endpoint=data.get("endpoint", defaults.endpoint),
            request_timeout=data.get("request_timeout", defaults.request_timeout),
            min_content_length=data.get("min_content_length", defaults.min_content_length),
        )


@dataclass(frozen=True)
class FoolSettings:
    """Validated Motley Fool listing/download settings."""

    quote_url: str = f"https://{ALLOWED_HOST}/quote/{{exchange}}/{{ticker}}/"
    exchanges: tuple[str, ...] = EXCHANGES
    request_timeout: float = 15.0
    download_timeout: float = 20.0
    min_content_length: int = 500
    min_paragraph_length: int = 5
    min_header_length: int = 15
    sleep_between_downloads: float = 2.0

    def __post_init__(self) -> None:
        url = _validate_http_url(self.quote_url, "fool.quote_url", require_https=True)
        parsed = urlparse(url)
        if (
            parsed.hostname is None
            or parsed.hostname.lower() != ALLOWED_HOST
            or parsed.port not in (None, 443)
        ):
            raise ValueError(f"fool.quote_url host must be {ALLOWED_HOST}")
        if isinstance(self.exchanges, (str, bytes)) or not isinstance(
            self.exchanges, (tuple, list)
        ):
            raise ValueError("fool.exchanges must be a sequence of exchange names")
        normalized_exchanges = tuple(
            _require_non_empty_str(item, "fool.exchanges[]").lower()
            for item in self.exchanges
        )
        if not normalized_exchanges:
            raise ValueError("fool.exchanges must not be empty")
        req_timeout = _require_finite_float(
            self.request_timeout, "fool.request_timeout", strictly_positive=True
        )
        dl_timeout = _require_finite_float(
            self.download_timeout, "fool.download_timeout", strictly_positive=True
        )
        min_content = _require_int(self.min_content_length, "fool.min_content_length", minimum=0)
        min_para = _require_int(self.min_paragraph_length, "fool.min_paragraph_length", minimum=0)
        min_hdr = _require_int(self.min_header_length, "fool.min_header_length", minimum=0)
        sleep_s = _require_finite_float(
            self.sleep_between_downloads, "fool.sleep_between_downloads", minimum=0.0
        )
        object.__setattr__(self, "quote_url", url)
        object.__setattr__(self, "exchanges", normalized_exchanges)
        object.__setattr__(self, "request_timeout", req_timeout)
        object.__setattr__(self, "download_timeout", dl_timeout)
        object.__setattr__(self, "min_content_length", min_content)
        object.__setattr__(self, "min_paragraph_length", min_para)
        object.__setattr__(self, "min_header_length", min_hdr)
        object.__setattr__(self, "sleep_between_downloads", sleep_s)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> FoolSettings:
        defaults = cls()
        raw_exchanges = data.get("exchanges", defaults.exchanges)
        exchanges = tuple(raw_exchanges) if isinstance(raw_exchanges, list) else raw_exchanges
        return cls(
            quote_url=data.get("quote_url", defaults.quote_url),
            exchanges=exchanges,
            request_timeout=data.get("request_timeout", defaults.request_timeout),
            download_timeout=data.get("download_timeout", defaults.download_timeout),
            min_content_length=data.get("min_content_length", defaults.min_content_length),
            min_paragraph_length=data.get("min_paragraph_length", defaults.min_paragraph_length),
            min_header_length=data.get("min_header_length", defaults.min_header_length),
            sleep_between_downloads=data.get(
                "sleep_between_downloads", defaults.sleep_between_downloads
            ),
        )


@dataclass(frozen=True)
class LLMBackendSettings:
    """Validated OpenAI-compatible translation backend configuration."""

    name: str
    base_url: str
    model: str
    max_tokens: int = 4000
    temperature: float = 0.1
    availability_test_tokens: int = 5
    user_prompt_template: str = "翻译为中文，翻译后换行附原文：\n\n{text}"
    availability_prompt: str = "Say OK"
    sleep_between_calls: float = 0.3
    cache_save_interval: int = 10
    system_prompt: str = ""

    def __post_init__(self) -> None:
        name = _require_non_empty_str(self.name, "llm.name")
        base_url = _validate_http_url(self.base_url, f"{name}.base_url")
        model = _require_non_empty_str(self.model, f"{name}.model")
        max_tokens = _require_int(self.max_tokens, f"{name}.max_tokens", minimum=1)
        temperature = _require_finite_float(
            self.temperature, f"{name}.temperature", minimum=0.0, maximum=2.0
        )
        test_tokens = _require_int(
            self.availability_test_tokens, f"{name}.availability_test_tokens", minimum=1
        )
        user_tpl = _require_non_empty_str(
            self.user_prompt_template, f"{name}.user_prompt_template"
        )
        if "{text}" not in user_tpl:
            raise ValueError(f"{name}.user_prompt_template must contain '{{text}}'")
        avail_prompt = _require_non_empty_str(
            self.availability_prompt, f"{name}.availability_prompt"
        )
        sleep_s = _require_finite_float(
            self.sleep_between_calls, f"{name}.sleep_between_calls", minimum=0.0
        )
        save_interval = _require_int(
            self.cache_save_interval, f"{name}.cache_save_interval", minimum=1
        )
        sys_prompt = _require_str(self.system_prompt, f"{name}.system_prompt")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "max_tokens", max_tokens)
        object.__setattr__(self, "temperature", temperature)
        object.__setattr__(self, "availability_test_tokens", test_tokens)
        object.__setattr__(self, "user_prompt_template", user_tpl)
        object.__setattr__(self, "availability_prompt", avail_prompt)
        object.__setattr__(self, "sleep_between_calls", sleep_s)
        object.__setattr__(self, "cache_save_interval", save_interval)
        object.__setattr__(self, "system_prompt", sys_prompt)

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        defaults: LLMBackendSettings,
    ) -> LLMBackendSettings:
        return cls(
            name=defaults.name,
            base_url=data.get("base_url", defaults.base_url),
            model=data.get("model", defaults.model),
            max_tokens=data.get("max_tokens", defaults.max_tokens),
            temperature=data.get("temperature", defaults.temperature),
            availability_test_tokens=data.get(
                "availability_test_tokens", defaults.availability_test_tokens
            ),
            user_prompt_template=data.get(
                "user_prompt_template", defaults.user_prompt_template
            ),
            availability_prompt=data.get(
                "availability_prompt", defaults.availability_prompt
            ),
            sleep_between_calls=data.get(
                "sleep_between_calls", defaults.sleep_between_calls
            ),
            cache_save_interval=data.get(
                "cache_save_interval", defaults.cache_save_interval
            ),
            system_prompt=data.get("system_prompt", defaults.system_prompt),
        )


DEFAULT_MIMO_SETTINGS = LLMBackendSettings(
    name="mimo",
    base_url="https://token-plan-cn.xiaomimimo.com/v1",
    model="mimo-v2.5-pro",
)
DEFAULT_MINIMAX_SETTINGS = LLMBackendSettings(
    name="minimax",
    base_url="https://api.minimaxi.com/v1",
    model="MiniMax-M3",
)
DEFAULT_DEEPSEEK_SETTINGS = LLMBackendSettings(
    name="deepseek",
    base_url="https://api.deepseek.com",
    model="deepseek-v4-flash",
)


@dataclass(frozen=True)
class GoogleTranslateSettings:
    """Validated Google Translate fallback settings."""

    target_language: str = "Chinese"
    availability_test_text: str = "test"
    sleep_between_calls: float = 0.5

    def __post_init__(self) -> None:
        target = _require_non_empty_str(self.target_language, "google.target_language")
        test_text = _require_non_empty_str(
            self.availability_test_text, "google.availability_test_text"
        )
        sleep_s = _require_finite_float(
            self.sleep_between_calls, "google.sleep_between_calls", minimum=0.0
        )
        object.__setattr__(self, "target_language", target)
        object.__setattr__(self, "availability_test_text", test_text)
        object.__setattr__(self, "sleep_between_calls", sleep_s)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> GoogleTranslateSettings:
        defaults = cls()
        return cls(
            target_language=data.get("target_language", defaults.target_language),
            availability_test_text=data.get(
                "availability_test_text", defaults.availability_test_text
            ),
            sleep_between_calls=data.get(
                "sleep_between_calls", defaults.sleep_between_calls
            ),
        )


@dataclass(frozen=True)
class TranslateSettings:
    """Validated translation pipeline and backend settings."""

    hash_length: int = 16
    min_paragraph_length: int = 5
    system_prompt: str = ""
    mimo: LLMBackendSettings = DEFAULT_MIMO_SETTINGS
    minimax: LLMBackendSettings = DEFAULT_MINIMAX_SETTINGS
    deepseek: LLMBackendSettings = DEFAULT_DEEPSEEK_SETTINGS
    google: GoogleTranslateSettings = field(default_factory=GoogleTranslateSettings)

    def __post_init__(self) -> None:
        hash_len = _require_int(self.hash_length, "translate.hash_length", minimum=1, maximum=64)
        min_para = _require_int(
            self.min_paragraph_length, "translate.min_paragraph_length", minimum=0
        )
        prompt = _require_str(self.system_prompt, "translate.system_prompt")
        object.__setattr__(self, "hash_length", hash_len)
        object.__setattr__(self, "min_paragraph_length", min_para)
        object.__setattr__(self, "system_prompt", prompt)

    def backend(self, name: str) -> LLMBackendSettings:
        """Return validated settings for a named OpenAI-compatible backend."""
        mapping = {
            "mimo": self.mimo,
            "minimax": self.minimax,
            "deepseek": self.deepseek,
        }
        if name not in mapping:
            raise ValueError(f"unknown LLM translation backend: {name!r}")
        return mapping[name]

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any]) -> TranslateSettings:
        defaults = cls()
        section = _mapping_section(cfg, "translate")
        return cls(
            hash_length=section.get("hash_length", defaults.hash_length),
            min_paragraph_length=section.get(
                "min_paragraph_length", defaults.min_paragraph_length
            ),
            system_prompt=section.get("system_prompt", defaults.system_prompt),
            mimo=LLMBackendSettings.from_mapping(
                _mapping_section(cfg, "mimo"), defaults=DEFAULT_MIMO_SETTINGS
            ),
            minimax=LLMBackendSettings.from_mapping(
                _mapping_section(cfg, "minimax"), defaults=DEFAULT_MINIMAX_SETTINGS
            ),
            deepseek=LLMBackendSettings.from_mapping(
                _mapping_section(cfg, "deepseek"), defaults=DEFAULT_DEEPSEEK_SETTINGS
            ),
            google=GoogleTranslateSettings.from_mapping(_mapping_section(cfg, "google")),
        )


@dataclass(frozen=True)
class ParserSettings:
    """Validated line classification and transcript header/separator settings."""

    max_participant_length: int = 120
    max_header_length: int = 100
    header_keywords: tuple[str, ...] = ()
    separator_width: int = 70
    separator_char: str = "="
    datetime_separator_width: int = 50
    datetime_separator_char: str = "─"

    def __post_init__(self) -> None:
        max_part = _require_int(
            self.max_participant_length, "line_classification.max_participant_length", minimum=1
        )
        max_hdr = _require_int(
            self.max_header_length, "line_classification.max_header_length", minimum=1
        )
        if isinstance(self.header_keywords, (str, bytes)) or not isinstance(
            self.header_keywords, (tuple, list)
        ):
            raise ValueError("line_classification.header_keywords must be a sequence of strings")
        keywords = tuple(
            _require_non_empty_str(item, "line_classification.header_keywords[]")
            for item in self.header_keywords
        )
        sep_width = _require_int(self.separator_width, "format.separator_width", minimum=1)
        sep_char = _require_str(self.separator_char, "format.separator_char")
        if len(sep_char) != 1:
            raise ValueError("format.separator_char must be a single character")
        dt_width = _require_int(
            self.datetime_separator_width, "format.datetime_separator_width", minimum=1
        )
        dt_char = _require_str(self.datetime_separator_char, "format.datetime_separator_char")
        if len(dt_char) != 1:
            raise ValueError("format.datetime_separator_char must be a single character")
        object.__setattr__(self, "max_participant_length", max_part)
        object.__setattr__(self, "max_header_length", max_hdr)
        object.__setattr__(self, "header_keywords", keywords)
        object.__setattr__(self, "separator_width", sep_width)
        object.__setattr__(self, "separator_char", sep_char)
        object.__setattr__(self, "datetime_separator_width", dt_width)
        object.__setattr__(self, "datetime_separator_char", dt_char)

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any]) -> ParserSettings:
        defaults = cls()
        lc = _mapping_section(cfg, "line_classification")
        fmt = _mapping_section(cfg, "format")
        raw_keywords = lc.get("header_keywords", defaults.header_keywords)
        keywords = tuple(raw_keywords) if isinstance(raw_keywords, list) else raw_keywords
        return cls(
            max_participant_length=lc.get(
                "max_participant_length", defaults.max_participant_length
            ),
            max_header_length=lc.get("max_header_length", defaults.max_header_length),
            header_keywords=keywords,
            separator_width=fmt.get("separator_width", defaults.separator_width),
            separator_char=fmt.get("separator_char", defaults.separator_char),
            datetime_separator_width=fmt.get(
                "datetime_separator_width", defaults.datetime_separator_width
            ),
            datetime_separator_char=fmt.get(
                "datetime_separator_char", defaults.datetime_separator_char
            ),
        )


@dataclass(frozen=True)
class ETSettings:
    """Top-level typed, validated runtime settings for earnings-transcripts."""

    fmp: FMPSettings = field(default_factory=FMPSettings)
    fool: FoolSettings = field(default_factory=FoolSettings)
    translate: TranslateSettings = field(default_factory=TranslateSettings)
    parser: ParserSettings = field(default_factory=ParserSettings)
    providers: ProviderSettings = DEFAULT_PROVIDER_SETTINGS

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> ETSettings:
        """Build and validate ``ETSettings`` from a raw config dictionary."""
        if cfg is None:
            return cls()
        if not isinstance(cfg, Mapping):
            raise ValueError("config root must be a mapping")
        return cls(
            fmp=FMPSettings.from_mapping(_mapping_section(cfg, "fmp")),
            fool=FoolSettings.from_mapping(_mapping_section(cfg, "fool")),
            translate=TranslateSettings.from_mapping(cfg),
            parser=ParserSettings.from_mapping(cfg),
            providers=provider_settings_from_sources(env={}, config=cfg),
        )


DEFAULT_ET_SETTINGS = ETSettings()
