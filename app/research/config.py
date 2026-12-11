"""Research Engine configuration: the [research] section of search_config.toml (M5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.config import ConfigError
from app.providers import PROVIDER_NAMES

READ_ORDERS = ("by_query", "round_robin")
# Never allowed in the topic fan-out, even in a hand-written config (owner ruling 2026-11-17).
TOPIC_EXCLUDED = frozenset({"deepseek"})


@dataclass(frozen=True)
class ResearchConfig:
    # Scheduling (work order round 5: <= 2 research jobs at once, the rest queue).
    max_running_jobs: int = 2
    job_concurrency: int = 4  # queries / reads in flight inside one job (a fan-out query counts once)
    # Per-job hard caps (defaults from the work order) and the most a client may ask for.
    default_max_calls: int = 40
    default_max_reads: int = 20
    default_max_credits: float = 60.0
    cap_max_calls: int = 120
    cap_max_reads: int = 60
    cap_max_credits: float = 200.0
    max_seconds: int = 900  # wall-clock cap per job; no new call starts after it
    # Shape of a job.
    max_queries: int = 12
    default_read_top: int = 3  # results read per query (queries mode)
    max_read_top: int = 10
    default_max_chars_per_source: int = 20000
    max_package_chars: int = 600_000  # all read content of one job together
    page_chars: int = 100_000  # research_result: content characters per page
    # Round 9 (owner ruling 2026-11-17): DeepSeek is out of the topic fan-out --
    # it stays a last resort (search cascade) and a Web Reader tier only.
    topic_providers: tuple[str, ...] = ("tavily", "anysearch", "bocha")
    read_order: str = "by_query"
    # Not crowding out the ordinary tools: research jobs may use each provider
    # budget window only up to (1 - reserve) of its limit, and only take a QPS
    # slot when no ordinary call is waiting for one.
    provider_budget_reserve_ratio: float = 0.2
    background_max_wait_seconds: float = 60.0
    retention_days: int = 7


def _num(section: dict[str, Any], key: str, default: Any, kind: type, *, minimum: float = 0) -> Any:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < minimum:
        raise ConfigError(f"research.{key} must be a number >= {minimum:g}")
    return kind(value)


def parse_research_config(section: dict[str, Any]) -> ResearchConfig:
    d = ResearchConfig()
    providers = section.get("topic_providers", list(d.topic_providers))
    if not isinstance(providers, list) or not providers or any(p not in PROVIDER_NAMES for p in providers):
        raise ConfigError(f"research.topic_providers must be a non-empty list of {PROVIDER_NAMES}")
    if len(set(providers)) != len(providers):
        raise ConfigError("research.topic_providers has duplicates")
    if any(p in TOPIC_EXCLUDED for p in providers):
        raise ConfigError(
            "research.topic_providers must not include deepseek: topic mode does not use DeepSeek "
            "(owner ruling 2026-11-17; DeepSeek stays the search last resort and a read_url tier)"
        )
    read_order = section.get("read_order", d.read_order)
    if read_order not in READ_ORDERS:
        raise ConfigError(f"research.read_order must be one of {READ_ORDERS}")
    cfg = ResearchConfig(
        max_running_jobs=_num(section, "max_running_jobs", d.max_running_jobs, int, minimum=1),
        job_concurrency=_num(section, "job_concurrency", d.job_concurrency, int, minimum=1),
        default_max_calls=_num(section, "default_max_calls", d.default_max_calls, int, minimum=1),
        default_max_reads=_num(section, "default_max_reads", d.default_max_reads, int),
        default_max_credits=_num(section, "default_max_credits", d.default_max_credits, float),
        cap_max_calls=_num(section, "cap_max_calls", d.cap_max_calls, int, minimum=1),
        cap_max_reads=_num(section, "cap_max_reads", d.cap_max_reads, int),
        cap_max_credits=_num(section, "cap_max_credits", d.cap_max_credits, float),
        max_seconds=_num(section, "max_seconds", d.max_seconds, int, minimum=1),
        max_queries=_num(section, "max_queries", d.max_queries, int, minimum=1),
        default_read_top=_num(section, "default_read_top", d.default_read_top, int),
        max_read_top=_num(section, "max_read_top", d.max_read_top, int),
        default_max_chars_per_source=_num(
            section, "default_max_chars_per_source", d.default_max_chars_per_source, int, minimum=1
        ),
        max_package_chars=_num(section, "max_package_chars", d.max_package_chars, int, minimum=1),
        page_chars=_num(section, "page_chars", d.page_chars, int, minimum=1000),
        topic_providers=tuple(providers),
        read_order=read_order,
        provider_budget_reserve_ratio=_num(
            section, "provider_budget_reserve_ratio", d.provider_budget_reserve_ratio, float
        ),
        background_max_wait_seconds=_num(
            section, "background_max_wait_seconds", d.background_max_wait_seconds, float
        ),
        retention_days=_num(section, "retention_days", d.retention_days, int, minimum=1),
    )
    if cfg.provider_budget_reserve_ratio >= 1:
        raise ConfigError("research.provider_budget_reserve_ratio must be below 1")
    if cfg.default_max_calls > cfg.cap_max_calls:
        raise ConfigError("research.default_max_calls exceeds research.cap_max_calls")
    if cfg.default_max_reads > cfg.cap_max_reads:
        raise ConfigError("research.default_max_reads exceeds research.cap_max_reads")
    if cfg.default_max_credits > cfg.cap_max_credits:
        raise ConfigError("research.default_max_credits exceeds research.cap_max_credits")
    if cfg.default_read_top > cfg.max_read_top:
        raise ConfigError("research.default_read_top exceeds research.max_read_top")
    return cfg
