"""Provider availability settings and the local capability descriptor.

This module is intentionally stdlib-only: the supervisor, the protocol layer and
the CLI's ``--capabilities`` path must describe what a provider can do without
importing requests, BeautifulSoup, the extractor, or any provider
implementation. ``transcript_api`` re-exports these names, so
``transcript_api.ProviderSettings`` and ``transcript_api.DEFAULT_PROVIDER_SETTINGS``
stay the same objects for existing callers.

ET-G02: the public free source is available by default. A caller that does not
want network work asks for a different operation or a different provider; it
does not have to switch a provider off. The one place that decides which
sources are available is :func:`provider_settings_from_sources` — the command's
own explicit switch wins, then the environment, then the application instance's
pinned pair, then the configuration file, and finally the built-in default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

EXCHANGES = ("nasdaq", "nyse")

#: ET-G03: an open dimension. FMP's request carries no exchange and it serves
#: listings far beyond the free source's own US pages, so its descriptor states
#: an open reach instead of a closed whitelist that would refuse real tickers.
OPEN_DIMENSION = "*"

#: The public, key-free source. It needs no credential and no paid plan.
FREE_PROVIDER = "motley_fool"

#: The subscription source. Its credential stays owned by the process
#: environment (``FMP_API_KEY`` / ``FMP_API_KEY_FILE``), never by this module.
PAID_PROVIDER = "fmp"

#: One environment word per provider switches that provider's availability.
ENV_MOTLEY_FOOL_ENABLED = "ET_MOTLEY_FOOL_ENABLED"
ENV_FMP_ENABLED = "ET_FMP_ENABLED"

#: The configuration section that carries the same two switches.
CONFIG_PROVIDERS_KEY = "providers"

_TRUE_WORDS = frozenset({"1", "true", "yes", "on", "enabled"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off", "disabled"})


@dataclass(frozen=True)
class ProviderSettings:
    """Reviewed runtime availability; a request can never enable a provider."""

    motley_fool_enabled: bool = True
    fmp_enabled: bool = True


DEFAULT_PROVIDER_SETTINGS = ProviderSettings()


def parse_provider_flag(value: Any) -> bool | None:
    """One explicit on/off word; ``None`` when the value says nothing at all."""
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    word = value.strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    return None


def _config_flag(providers: Mapping[str, Any], name: str) -> Any:
    """The configuration word for one provider, if the file states one."""
    section = providers.get(name)
    if isinstance(section, bool):
        return section
    if isinstance(section, Mapping):
        return section.get("enabled")
    return None


def provider_settings_from_sources(
    *,
    env: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    disable_motley_fool: bool = False,
    base: ProviderSettings | None = None,
) -> ProviderSettings:
    """Resolve the one provider availability pair of a run.

    Precedence: the command's own explicit switch, then the environment, then
    the application instance's pinned pair when it pins one, then the
    configuration file, then the built-in default (the free public source is
    on, the paid source is on and still needs its own credential). A composed
    application that pins a pair owns its availability and its configuration
    file does not override it; the public commands leave the pin unset, so
    their users' configuration file decides between the environment and the
    default.
    """
    environment = os.environ if env is None else env
    configuration = config if isinstance(config, Mapping) else {}
    section = configuration.get(CONFIG_PROVIDERS_KEY)
    providers = section if isinstance(section, Mapping) else {}
    pinned = base if base is not None else DEFAULT_PROVIDER_SETTINGS

    fool_env = parse_provider_flag(environment.get(ENV_MOTLEY_FOOL_ENABLED))
    fool_config = parse_provider_flag(_config_flag(providers, FREE_PROVIDER))
    fmp_env = parse_provider_flag(environment.get(ENV_FMP_ENABLED))
    fmp_config = parse_provider_flag(_config_flag(providers, PAID_PROVIDER))

    motley_fool = pinned.motley_fool_enabled
    if base is None and fool_config is not None:
        motley_fool = fool_config
    if fool_env is not None:
        motley_fool = fool_env
    if disable_motley_fool:
        motley_fool = False

    fmp = pinned.fmp_enabled
    if base is None and fmp_config is not None:
        fmp = fmp_config
    if fmp_env is not None:
        fmp = fmp_env

    return ProviderSettings(motley_fool_enabled=motley_fool, fmp_enabled=fmp)


def provider_operation_capability(
    provider: str,
    operation: str,
    *,
    settings: ProviderSettings = DEFAULT_PROVIDER_SETTINGS,
) -> dict[str, Any]:
    """Local operation/pricing metadata; account entitlement remains unknown.

    FMP uses the existing account subscription/rate/bandwidth quota. A GET
    neither purchases nor upgrades a plan, and has zero incremental request
    charge: https://site.financialmodelingprep.com/pricing-plans . A provider
    rejection must still be reported from the actual request.

    The same resolved settings answer here, in the preflight gate and in the
    worker, so the capability description and the executed source can never
    disagree about which source is available.
    """
    supported = (provider == "fmp" and operation == "fetch") or (
        provider == "motley_fool"
        and operation in {"fetch", "discover", "fetch-candidate"}
    )
    enabled = {
        "fmp": settings.fmp_enabled,
        "motley_fool": settings.motley_fool_enabled,
    }.get(provider, False)
    # ET-G03: only the free source's own quote pages are limited to the US
    # exchange names it publishes. The paid source serves every listing its
    # subscription covers, so its reach is stated as open rather than narrower
    # than the request the caller may send.
    if not supported:
        markets: list[str] = []
        exchange_names: list[str] = []
    elif provider == PAID_PROVIDER:
        markets = [OPEN_DIMENSION]
        exchange_names = [OPEN_DIMENSION]
    else:
        markets = ["US"]
        exchange_names = ["auto", *EXCHANGES]
    return {
        "provider": provider,
        "operation": operation,
        "enabled": enabled,
        "supported": supported,
        "incremental_cost_usd": "0" if supported else None,
        "billing_model": "subscription_quota" if provider == "fmp" else "public_http",
        "entitlement": "runtime_unknown",
        "supported_markets": markets,
        "supported_exchanges": exchange_names,
    }
