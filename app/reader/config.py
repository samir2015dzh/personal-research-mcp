"""Web Reader configuration: the [reader] section of search_config.toml."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.config import ConfigError

# Tiers allowed in reader.chain / as preferred_extractor. The default chain is
# DEFAULT_CHAIN; "exa" (round 8, Exa /contents) is on demand only.
TIERS = ("tavily", "deepseek", "anysearch", "local", "exa")
DEFAULT_CHAIN = ("tavily", "deepseek", "anysearch", "local")
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; PersonalResearchMCP/0.3; +reader)"


@dataclass(frozen=True)
class ReaderConfig:
    # Extraction order (adapted plan §6: Tavily Extract -> DeepSeek Fetch ->
    # AnySearch Extract -> local; final order to be set from measured success).
    chain: tuple[str, ...] = DEFAULT_CHAIN
    default_max_content_length: int = 20000
    max_content_length_cap: int = 100000
    fetch_timeout_seconds: float = 15.0  # local fetch: per socket operation, per hop
    # Local fetch, connection set-up only: a host that does not answer should
    # not hold up the provider tiers for the whole fetch timeout.
    fetch_connect_timeout_seconds: float = 5.0
    # Local fetch, wall clock for the whole probe (every redirect hop and the
    # body): the per-operation timeout alone lets a slowly dripping response
    # run on indefinitely. 0 = no total limit.
    fetch_total_timeout_seconds: float = 30.0
    provider_timeout_seconds: float = 35.0
    max_download_bytes: int = 5_000_000
    max_redirects: int = 5
    cache_ttl_seconds: int = 3600
    # A read that failed after every provider tier of the chain was actually
    # called is remembered this long, so a retry of the same URL does not walk
    # (and wait for) every tier again. 0 = off.
    failure_cache_ttl_seconds: int = 300
    min_content_chars: int = 80
    user_agent: str = DEFAULT_USER_AGENT
    # Extract endpoints with their own account QPS (DeepSeek Fetch: 25 QPS).
    extract_qps: dict[str, float] = field(default_factory=lambda: {"deepseek": 20.0})


def _pos(section: dict[str, Any], key: str, default: Any, kind: type) -> Any:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ConfigError(f"reader.{key} must be a non-negative number")
    return kind(value)


def parse_reader_config(section: dict[str, Any]) -> ReaderConfig:
    d = ReaderConfig()
    chain = section.get("chain", list(d.chain))
    if not isinstance(chain, list) or not chain or any(t not in TIERS for t in chain):
        raise ConfigError(f"reader.chain must be a non-empty list of {TIERS}")
    if len(set(chain)) != len(chain):
        raise ConfigError("reader.chain has duplicates")
    qps_raw = section.get("extract_qps", d.extract_qps)
    if not isinstance(qps_raw, dict):
        raise ConfigError("reader.extract_qps must be a table")
    qps = {str(k): _pos(qps_raw, k, 0, float) for k in qps_raw}
    cfg = ReaderConfig(
        chain=tuple(chain),
        default_max_content_length=_pos(section, "default_max_content_length", d.default_max_content_length, int),
        max_content_length_cap=_pos(section, "max_content_length_cap", d.max_content_length_cap, int),
        fetch_timeout_seconds=_pos(section, "fetch_timeout_seconds", d.fetch_timeout_seconds, float),
        fetch_connect_timeout_seconds=_pos(
            section, "fetch_connect_timeout_seconds", d.fetch_connect_timeout_seconds, float
        ),
        fetch_total_timeout_seconds=_pos(section, "fetch_total_timeout_seconds", d.fetch_total_timeout_seconds, float),
        provider_timeout_seconds=_pos(section, "provider_timeout_seconds", d.provider_timeout_seconds, float),
        max_download_bytes=_pos(section, "max_download_bytes", d.max_download_bytes, int),
        max_redirects=_pos(section, "max_redirects", d.max_redirects, int),
        cache_ttl_seconds=_pos(section, "cache_ttl_seconds", d.cache_ttl_seconds, int),
        failure_cache_ttl_seconds=_pos(section, "failure_cache_ttl_seconds", d.failure_cache_ttl_seconds, int),
        min_content_chars=_pos(section, "min_content_chars", d.min_content_chars, int),
        user_agent=str(section.get("user_agent") or d.user_agent),
        extract_qps=qps,
    )
    if cfg.fetch_timeout_seconds <= 0 or cfg.fetch_connect_timeout_seconds <= 0:
        raise ConfigError("reader.fetch_timeout_seconds and reader.fetch_connect_timeout_seconds must be positive")
    if not 1 <= cfg.default_max_content_length <= cfg.max_content_length_cap:
        raise ConfigError("reader.default_max_content_length must be between 1 and max_content_length_cap")
    return cfg
