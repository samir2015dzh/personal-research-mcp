"""Search configuration: the TOML file (routing, triggers, limits, prices) plus
secrets and base-URL overrides from the environment."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import ConfigError, outbound_proxy_env
from app.providers import PROVIDER_NAMES, WEBUI_ONLY_KEYS
from app.providers.base import ProviderSettings
from app.reader.config import ReaderConfig, parse_reader_config
from app.research.config import ResearchConfig, parse_research_config

DEFAULT_CONFIG_PATH = Path(__file__).with_name("search_config.toml")
ROUTE_NAMES = ("general", "english", "tech_docs", "simple", "chinese", "academic", "medical")
WINDOWS = ("rolling", "hour", "day", "month")
METRICS = ("requests", "units")
# Provider-specific search modes ([providers.<name>] search_type). Exa: only the
# plain modes; its deep types synthesise answers with a model on Exa's side.
SEARCH_TYPES = {"exa": ("auto", "lite")}


@dataclass(frozen=True)
class Route:
    name: str
    primary: str
    fallback: str | None
    language: str | None = None
    vertical: str | None = None
    require_authoritative_source: bool = False


@dataclass(frozen=True)
class Budget:
    metric: str
    window: str
    limit: float
    seconds: int | None = None
    utc_offset_hours: float = 0.0

    def describe(self) -> str:
        span = f"rolling {self.seconds}s" if self.window == "rolling" else self.window
        unit = "requests" if self.metric == "requests" else "units"
        return f"{self.limit:g} {unit} / {span}"


@dataclass(frozen=True)
class Billing:
    unit: str = "request"
    price_per_unit: float | None = None
    currency: str | None = None


@dataclass(frozen=True)
class ProviderConfig:
    settings: ProviderSettings
    max_qps: float | None = None
    billing: Billing = Billing()
    budgets: tuple[Budget, ...] = ()


@dataclass(frozen=True)
class FallbackConfig:
    min_results: int = 3
    relevance_token_ratio: float = 0.3
    min_relevant_ratio: float = 0.4
    max_duplicate_ratio: float = 0.4
    max_stale_ratio: float = 0.5
    authoritative_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class CascadeConfig:
    """Hard-failure cascade (owner ruling 2026-11-14: DeepSeek is last resort).

    Only when a route's primary *and* fallback both hard-fail (error, no key,
    budget / quota / rate limit -- the call itself did not succeed) are the
    remaining `order` providers tried, one at a time. Only when every one of
    them hard-failed too is `last_resort` called. Quality triggers never reach
    the cascade."""

    enabled: bool = True
    order: tuple[str, ...] = ("tavily", "anysearch", "bocha")
    last_resort: str | None = "deepseek"


@dataclass(frozen=True)
class SearchConfig:
    routes: dict[str, Route]
    providers: dict[str, ProviderConfig]
    fallback: FallbackConfig
    cascade: CascadeConfig = CascadeConfig()
    reader: ReaderConfig = ReaderConfig()
    research: ResearchConfig = ResearchConfig()
    default_max_results: int = 10
    max_results_cap: int = 20
    timeout_seconds: float = 15.0
    retries: int = 1
    cache_ttl_seconds: int = 600
    cache_max_entries: int = 20000
    cache_max_mb: int = 2048  # adapted plan §三: search / page cache <= 2 GB, oldest pruned first
    rate_limit_max_wait_seconds: float = 5.0
    multi_max_queries: int = 5
    multi_concurrency: int = 5
    source: str = field(default="", compare=False)


def _num(section: dict[str, Any], key: str, default: Any, *, kind: type = float, where: str) -> Any:
    value = section.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{where}.{key} must be a number")
    if value < 0:
        raise ConfigError(f"{where}.{key} must be >= 0")
    return kind(value)


def load_search_config(env: dict[str, str] | None = None, path: Path | None = None) -> SearchConfig:
    env = dict(os.environ if env is None else env)
    path = path or Path(env.get("SEARCH_CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"search config not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"search config {path} is not valid TOML: {exc}") from exc
    return parse_search_config(raw, env, source=str(path))


def parse_search_config(raw: dict[str, Any], env: dict[str, str], source: str = "") -> SearchConfig:
    search = raw.get("search") or {}
    multi = search.get("multi") or {}
    timeout = _num(search, "timeout_seconds", 15.0, where="search")
    if env.get("SEARCH_TIMEOUT"):
        try:
            timeout = float(env["SEARCH_TIMEOUT"])
        except ValueError as exc:
            raise ConfigError("SEARCH_TIMEOUT must be a number") from exc
    retries = _num(search, "retries", 1, kind=int, where="search")
    proxy = outbound_proxy_env(env)

    providers: dict[str, ProviderConfig] = {}
    for name in PROVIDER_NAMES:
        section = (raw.get("providers") or {}).get(name) or {}
        prefix = name.upper()
        base_url = env.get(f"{prefix}_BASE_URL") or section.get("base_url") or ""
        if not base_url.startswith("https://") and not base_url.startswith("http://"):
            raise ConfigError(f"providers.{name}.base_url must be an http(s) URL")
        billing_raw = section.get("billing") or {}
        billing = Billing(
            unit=str(billing_raw.get("unit") or "request"),
            price_per_unit=_num(billing_raw, "price_per_unit", None, where=f"providers.{name}.billing"),
            currency=billing_raw.get("currency"),
        )
        budgets: list[Budget] = []
        for i, b in enumerate(section.get("budgets") or []):
            where = f"providers.{name}.budgets[{i}]"
            metric, window = b.get("metric"), b.get("window")
            if metric not in METRICS:
                raise ConfigError(f"{where}.metric must be one of {METRICS}")
            if window not in WINDOWS:
                raise ConfigError(f"{where}.window must be one of {WINDOWS}")
            seconds = _num(b, "seconds", None, kind=int, where=where)
            if window == "rolling" and not seconds:
                raise ConfigError(f"{where}: rolling window needs seconds")
            limit = _num(b, "limit", None, where=where)
            if limit is None:
                raise ConfigError(f"{where}.limit is required")
            offset = b.get("utc_offset_hours", 0)
            if isinstance(offset, bool) or not isinstance(offset, int | float) or not -12 <= offset <= 14:
                raise ConfigError(f"{where}.utc_offset_hours must be between -12 and 14")
            budgets.append(Budget(metric, window, limit, seconds, float(offset)))
        # Monthly call soft cap (round 8, Exa: default 2000 / month, 0 = off): a
        # requests-per-calendar-month (UTC) budget; reaching it refuses further
        # calls with BUDGET_EXHAUSTED before anything is sent.
        cap = _monthly_cap(section, env, name, prefix)
        if cap:
            budgets.append(Budget("requests", "month", float(cap), None, 0.0))
        search_type = str(section.get("search_type") or "")
        allowed = SEARCH_TYPES.get(name, ())
        if search_type and search_type not in allowed:
            raise ConfigError(
                f"providers.{name}.search_type must be one of {allowed}" if allowed
                else f"providers.{name}.search_type is not supported for {name}"
            )
        providers[name] = ProviderConfig(
            settings=ProviderSettings(
                name=name,
                # WebUI-only providers (Exa) never take a key from the environment.
                api_key="" if name in WEBUI_ONLY_KEYS else (env.get(f"{prefix}_API_KEY") or "").strip(),
                base_url=base_url,
                timeout_seconds=timeout,
                retries=retries,
                proxy=proxy,
                search_type=search_type,
            ),
            max_qps=_num(section, "max_qps", None, where=f"providers.{name}"),
            billing=billing,
            budgets=tuple(budgets),
        )

    routes: dict[str, Route] = {}
    raw_routes = raw.get("routes") or {}
    for name in ROUTE_NAMES:
        r = raw_routes.get(name)
        if not r:
            raise ConfigError(f"routes.{name} is missing")
        primary, fallback = r.get("primary"), r.get("fallback") or None
        if primary not in PROVIDER_NAMES:
            raise ConfigError(f"routes.{name}.primary must be one of {PROVIDER_NAMES}")
        if fallback is not None and fallback not in PROVIDER_NAMES:
            raise ConfigError(f"routes.{name}.fallback must be one of {PROVIDER_NAMES}")
        if fallback == primary:
            raise ConfigError(f"routes.{name}: fallback equals primary")
        routes[name] = Route(
            name=name,
            primary=primary,
            fallback=fallback,
            language=r.get("language") or None,
            vertical=r.get("vertical") or None,
            require_authoritative_source=bool(r.get("require_authoritative_source", False)),
        )
    unknown = set(raw_routes) - set(ROUTE_NAMES)
    if unknown:
        raise ConfigError(f"unknown routes: {sorted(unknown)}")

    cascade = _parse_cascade(search.get("cascade") or {})
    if cascade.last_resort:
        for r in routes.values():
            if cascade.last_resort in (r.primary, r.fallback):
                raise ConfigError(
                    f"routes.{r.name}: {cascade.last_resort} is the last-resort provider "
                    "(search.cascade.last_resort) and may not be a route's primary or fallback"
                )

    fb = raw.get("fallback") or {}
    fallback_cfg = FallbackConfig(
        min_results=_num(fb, "min_results", 3, kind=int, where="fallback"),
        relevance_token_ratio=_num(fb, "relevance_token_ratio", 0.3, where="fallback"),
        min_relevant_ratio=_num(fb, "min_relevant_ratio", 0.4, where="fallback"),
        max_duplicate_ratio=_num(fb, "max_duplicate_ratio", 0.4, where="fallback"),
        max_stale_ratio=_num(fb, "max_stale_ratio", 0.5, where="fallback"),
        authoritative_domains=tuple(str(d) for d in fb.get("authoritative_domains") or ()),
    )
    cfg = SearchConfig(
        routes=routes,
        providers=providers,
        fallback=fallback_cfg,
        cascade=cascade,
        reader=parse_reader_config(raw.get("reader") or {}),
        research=parse_research_config(raw.get("research") or {}),
        default_max_results=_num(search, "default_max_results", 10, kind=int, where="search"),
        max_results_cap=_num(search, "max_results_cap", 20, kind=int, where="search"),
        timeout_seconds=timeout,
        retries=retries,
        cache_ttl_seconds=_num(search, "cache_ttl_seconds", 600, kind=int, where="search"),
        cache_max_entries=_num(search, "cache_max_entries", 20000, kind=int, where="search"),
        cache_max_mb=_num(search, "cache_max_mb", 2048, kind=int, where="search"),
        rate_limit_max_wait_seconds=_num(search, "rate_limit_max_wait_seconds", 5.0, where="search"),
        multi_max_queries=_num(multi, "max_queries", 5, kind=int, where="search.multi"),
        multi_concurrency=max(1, _num(multi, "concurrency", 5, kind=int, where="search.multi")),
        source=source,
    )
    if not 1 <= cfg.default_max_results <= cfg.max_results_cap:
        raise ConfigError("search.default_max_results must be between 1 and max_results_cap")
    return cfg


def _monthly_cap(section: dict[str, Any], env: dict[str, str], name: str, prefix: str) -> int:
    raw_env = (env.get(f"{prefix}_MONTHLY_CALL_CAP") or "").strip()
    if raw_env:
        try:
            value = int(raw_env)
        except ValueError as exc:
            raise ConfigError(f"{prefix}_MONTHLY_CALL_CAP must be an integer") from exc
        if value < 0:
            raise ConfigError(f"{prefix}_MONTHLY_CALL_CAP must be >= 0 (0 = off)")
        return value
    return _num(section, "monthly_call_cap", 0, kind=int, where=f"providers.{name}") or 0


def _parse_cascade(section: dict[str, Any]) -> CascadeConfig:
    enabled = section.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("search.cascade.enabled must be true or false")
    order = section.get("order", ["tavily", "anysearch", "bocha"])
    if not isinstance(order, list) or any(p not in PROVIDER_NAMES for p in order):
        raise ConfigError(f"search.cascade.order must be a list of {PROVIDER_NAMES}")
    if len(set(order)) != len(order):
        raise ConfigError("search.cascade.order has duplicates")
    last = section.get("last_resort", "deepseek") or None
    if last is not None and last not in PROVIDER_NAMES:
        raise ConfigError(f"search.cascade.last_resort must be one of {PROVIDER_NAMES} or empty")
    if last is not None and last in order:
        raise ConfigError("search.cascade.last_resort may not also appear in search.cascade.order")
    return CascadeConfig(enabled=enabled, order=tuple(order), last_resort=last)
