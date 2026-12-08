"""翻译体系：OpenAI 兼容 API 基类、子类、工厂、Google 兜底。"""

from collections.abc import Mapping
import hashlib
import json
import logging
import re
import time
from typing import Any

from ..contracts.config_schema import (
    DEFAULT_DEEPSEEK_SETTINGS,
    DEFAULT_MIMO_SETTINGS,
    DEFAULT_MINIMAX_SETTINGS,
    ETSettings,
    GoogleTranslateSettings,
    LLMBackendSettings,
    TranslateSettings,
)
from ..storage.config import get_path
from ..storage.cache import JsonCache
from ..observability.retrieval_diagnostics import exception_trace, log_exception_trace
from ..observability.runtime_logging import EntryDiagnostics, record_local_failure


class OpenAITranslator:
    """OpenAI 兼容 API 翻译基类（MiMo / MiniMax / DeepSeek 共用）。"""

    # 子类需覆盖
    _backend_name: str = ""
    _config_key: str = ""
    _json_key_prefix: str = ""
    _default_base_url: str = ""
    _default_model: str = ""
    _default_settings: LLMBackendSettings | None = None

    def __init__(self, cfg: dict):
        section = cfg.get(self._config_key, {})
        # 兼容 config.json 格式
        json_cfg: dict[str, Any] = {}
        json_path = get_path(cfg, "config_json")
        if json_path.exists():
            try:
                loaded = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    json_cfg = loaded
            except (json.JSONDecodeError, OSError):
                pass

        prefix = self._json_key_prefix
        self.api_key = json_cfg.get(f"{prefix}_api_key", "")
        merged = dict(section) if isinstance(section, Mapping) else {}
        if f"{prefix}_base_url" in json_cfg:
            merged["base_url"] = json_cfg[f"{prefix}_base_url"]
        if f"{prefix}_model" in json_cfg:
            merged["model"] = json_cfg[f"{prefix}_model"]

        defaults = self._default_settings
        if defaults is None:
            defaults = LLMBackendSettings(
                name=self._backend_name or self._config_key or "llm",
                base_url=self._default_base_url,
                model=self._default_model,
            )
        settings = LLMBackendSettings.from_mapping(merged, defaults=defaults)
        translate_section = cfg.get("translate", {})
        fallback_prompt = (
            translate_section.get("system_prompt", "")
            if isinstance(translate_section, Mapping)
            else ""
        )

        self.base_url = settings.base_url
        self.model = settings.model
        self.max_tokens = settings.max_tokens
        self.temperature = settings.temperature
        self.system_prompt = settings.system_prompt or fallback_prompt
        if not self.system_prompt:
            raise ValueError(f"system_prompt 未配置：请在 config.yaml 的 {self._config_key} 或 translate 段落中设置")
        self.user_prompt_tpl = settings.user_prompt_template
        self.availability_prompt = settings.availability_prompt
        self.test_tokens = settings.availability_test_tokens
        self._client = None

    @property
    def client(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        return self._client

    def available(self) -> bool:
        """测试 API 是否可用（发送一条最短请求）。"""
        if not self.api_key:
            return False
        try:
            r = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": self.availability_prompt}],
                max_tokens=self.test_tokens,
            )
            return r.choices is not None and len(r.choices) > 0
        except Exception as error:
            record_local_failure("translation_failure", {"entry": "translation", "stage": "translation-availability",
                                                           "backend": self.name, "exception_trace": exception_trace(error)})
            return False

    def _postprocess(self, text: str) -> str:
        """子类可覆盖，对翻译结果做后处理。"""
        return text

    def translate(self, text: str) -> str:
        """翻译单段文本，返回译文。"""
        r = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": self.user_prompt_tpl.format(text=text)},
            ],
            max_tokens=self.max_tokens,
            temperature=self.temperature,
        )
        return self._postprocess(r.choices[0].message.content.strip())

    @property
    def name(self) -> str:
        return self._backend_name


_OpenAITranslator = OpenAITranslator  # Compatibility for existing callers of the facade.


class MiMoTranslator(OpenAITranslator):
    """小米 MiMo LLM 翻译。"""
    _backend_name = DEFAULT_MIMO_SETTINGS.name
    _config_key = DEFAULT_MIMO_SETTINGS.name
    _json_key_prefix = DEFAULT_MIMO_SETTINGS.name
    _default_base_url = DEFAULT_MIMO_SETTINGS.base_url
    _default_model = DEFAULT_MIMO_SETTINGS.model
    _default_settings = DEFAULT_MIMO_SETTINGS


class MiniMaxTranslator(OpenAITranslator):
    """MiniMax LLM 翻译。"""
    _backend_name = DEFAULT_MINIMAX_SETTINGS.name
    _config_key = DEFAULT_MINIMAX_SETTINGS.name
    _json_key_prefix = DEFAULT_MINIMAX_SETTINGS.name
    _default_base_url = DEFAULT_MINIMAX_SETTINGS.base_url
    _default_model = DEFAULT_MINIMAX_SETTINGS.model
    _default_settings = DEFAULT_MINIMAX_SETTINGS

    def _postprocess(self, text: str) -> str:
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        return text


class DeepSeekTranslator(OpenAITranslator):
    """DeepSeek LLM 翻译。"""
    _backend_name = DEFAULT_DEEPSEEK_SETTINGS.name
    _config_key = DEFAULT_DEEPSEEK_SETTINGS.name
    _json_key_prefix = DEFAULT_DEEPSEEK_SETTINGS.name
    _default_base_url = DEFAULT_DEEPSEEK_SETTINGS.base_url
    _default_model = DEFAULT_DEEPSEEK_SETTINGS.model
    _default_settings = DEFAULT_DEEPSEEK_SETTINGS


class TranslatorFactory:
    """翻译后端工厂。"""

    _BACKEND_PRIORITY = ["minimax", "mimo", "deepseek"]
    _BACKEND_CLASSES = {
        "mimo": MiMoTranslator,
        "minimax": MiniMaxTranslator,
        "deepseek": DeepSeekTranslator,
    }

    @staticmethod
    def create(cfg: dict, backend: str = "auto"):
        """
        创建翻译后端。
        backend: "mimo" / "minimax" / "deepseek" / "google" / "auto"
        auto 模式优先级: minimax → mimo → deepseek → google
        """
        if backend == "auto":
            for name in TranslatorFactory._BACKEND_PRIORITY:
                cls = TranslatorFactory._BACKEND_CLASSES[name]
                translator = cls(cfg)
                if translator.available():
                    return translator
            logging.warning("All LLM backends unavailable, falling back to Google")
            return GoogleTranslator(cfg)

        if backend in TranslatorFactory._BACKEND_CLASSES:
            translator = TranslatorFactory._BACKEND_CLASSES[backend](cfg)
            if translator.available():
                return translator
            logging.warning(f"{backend} unavailable, falling back to Google")
            return GoogleTranslator(cfg)

        if backend == "google":
            return GoogleTranslator(cfg)

        raise ValueError(f"Unknown backend: {backend}")


class GoogleTranslator:
    """Google Translate 翻译。"""

    def __init__(self, cfg: dict):
        from translatepy import Translator
        g = cfg.get("google", {})
        settings = GoogleTranslateSettings.from_mapping(g if isinstance(g, Mapping) else {})
        self.translator = Translator()
        self.target = settings.target_language
        self.test_text = settings.availability_test_text

    def available(self) -> bool:
        try:
            r = self.translator.translate(self.test_text, self.target)
            return bool(r.result)
        except Exception as error:
            record_local_failure("translation_failure", {"entry": "translation", "stage": "translation-availability",
                                                           "backend": self.name, "exception_trace": exception_trace(error)})
            return False

    def translate(self, text: str) -> str:
        r = self.translator.translate(text, self.target)
        return r.result

    @property
    def name(self) -> str:
        return "google"


def text_hash(text: str, length: int = 16) -> str:
    """SHA-256 哈希，截取前 N 位。"""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:length]


def legacy_md5_text_hash(text: str, length: int = 16) -> str:
    """历史 MD5 缓存键（仅用于既有 .translate_cache.json 透明只读兜底）。"""
    return hashlib.md5(text.strip().encode("utf-8"), usedforsecurity=False).hexdigest()[:length]


def translate_paragraphs(
    paragraphs: list[str],
    cache: JsonCache,
    translator,
    cfg: Mapping[str, Any] | ETSettings,
    logger: logging.Logger | None = None,
    *, runtime: EntryDiagnostics | None = None,
) -> list[str]:
    """
    翻译段落列表，带缓存（SHA-256 主键，对历史 MD5 缓存键透明只读回退）。
    返回翻译后的列表（与输入等长）。
    """
    t_settings = (
        cfg.translate
        if isinstance(cfg, ETSettings)
        else TranslateSettings.from_mapping(cfg)
    )
    hash_len = t_settings.hash_length
    min_len = t_settings.min_paragraph_length
    if translator.name == "google":
        save_interval = t_settings.deepseek.cache_save_interval
        sleep = t_settings.google.sleep_between_calls
    elif translator.name in ("mimo", "minimax", "deepseek"):
        backend_settings = t_settings.backend(translator.name)
        save_interval = backend_settings.cache_save_interval
        sleep = backend_settings.sleep_between_calls
    else:
        raw_backend = cfg.get(translator.name, {}) if isinstance(cfg, Mapping) else {}
        backend_map = raw_backend if isinstance(raw_backend, Mapping) else {}
        save_interval = backend_map.get(
            "cache_save_interval", t_settings.deepseek.cache_save_interval
        )
        sleep = backend_map.get("sleep_between_calls", t_settings.deepseek.sleep_between_calls)

    log = logger or logging.getLogger()
    results = []
    total = len(paragraphs)
    errors = []

    for i, p in enumerate(paragraphs):
        h = text_hash(p, hash_len)
        if h in cache:
            results.append(cache[h])
            continue
        legacy_h = legacy_md5_text_hash(p, hash_len)
        if legacy_h in cache:
            results.append(cache[legacy_h])
            continue

        if len(p.strip()) < min_len:
            results.append(p)
            continue

        try:
            result = translator.translate(p)
            cache.set(h, result)
            results.append(result)
        except Exception as error:
            trace = log_exception_trace(log, logging.WARNING, "  Translate error [%s]", error, i)
            facts = {"entry": "translation", "stage": "translation-provider", "backend": translator.name,
                     "paragraph": i, "exception_trace": trace}
            if runtime is not None:
                runtime.record("translation_failure", facts)
            else:
                record_local_failure("translation_failure", facts)
            results.append(p)
            errors.append(i)

        if (i + 1) % save_interval == 0:
            log.info(f"  Translation progress: {i+1}/{total}")
            cache.save()

        time.sleep(sleep)

    cache.save()
    if errors:
        log.warning(f"  {len(errors)}/{total} paragraphs failed (using original text): indices {errors[:10]}{'...' if len(errors) > 10 else ''}")
    return results
