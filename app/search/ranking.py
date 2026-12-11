"""Deterministic result processing (plan-original 3.8): de-duplication,
merging, local quality signals and the fallback triggers of 3.4.

Local scores are used only for routing decisions and for ordering merged
results. They are never written into a result's `score` (the provider's own).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from app.providers.base import SearchRequest, SearchResult
from app.search.config import FallbackConfig, Route
from app.search.normalize import (
    domain_matches,
    normalize_url,
    parse_utc,
    source_domain,
    time_range_start,
)

_OPERATOR = re.compile(r'(?i)(?:^|\s)-?(?:site|lang|after|before):\S+')
_WORD = re.compile(r"[a-z0-9][a-z0-9+#._-]*", re.IGNORECASE)
_CJK_RUN = re.compile(r"[㐀-鿿豈-﫿]+")
_STOPWORDS = frozenset(
    "a an and are as at be by for from how in is it of on or that the to what when where which who why with "
    "vs does do did can".split()
)

# Trigger names (returned to clients so they can see why a second provider was used).
INSUFFICIENT = "insufficient_results"
LOW_RELEVANCE = "low_relevance"
TOO_MANY_DUPLICATES = "too_many_duplicates"
NO_AUTHORITATIVE_SOURCE = "no_authoritative_source"
STALE = "stale_results"
PROVIDER_FAILED = "provider_failed"


def query_terms(query: str) -> set[str]:
    text = _OPERATOR.sub(" ", query).lower()
    terms = {w.strip("._-") for w in _WORD.findall(text)}
    terms = {t for t in terms if len(t) >= 2 and t not in _STOPWORDS}
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            terms.add(run)
        else:
            terms.update(run[i : i + 2] for i in range(len(run) - 1))
    return terms


def relevance(terms: set[str], result: SearchResult) -> float:
    if not terms:
        return 1.0
    haystack = f"{result.title} {result.snippet or ''}".lower()
    return sum(1 for t in terms if t in haystack) / len(terms)


def is_authoritative(result: SearchResult, domains: tuple[str, ...]) -> bool:
    return domain_matches(source_domain(result.url), domains)


def dedupe(results: list[SearchResult]) -> tuple[list[SearchResult], int]:
    """Drop repeated pages (same normalised URL), keeping the first. When the
    duplicate came from another provider, record that on the kept result."""
    seen: dict[str, SearchResult] = {}
    out: list[SearchResult] = []
    dropped = 0
    for r in results:
        key = normalize_url(r.url)
        kept = seen.get(key)
        if kept is None:
            seen[key] = r
            out.append(r)
            continue
        dropped += 1
        if r.provider != kept.provider:
            also = kept.metadata.setdefault("also_returned_by", [])
            if r.provider not in also:
                also.append(r.provider)
    return out, dropped


@dataclass
class Assessment:
    reasons: list[str] = field(default_factory=list)
    unique_count: int = 0
    duplicate_ratio: float = 0.0
    relevant_ratio: float | None = None
    authoritative_count: int = 0
    stale_ratio: float | None = None


def assess(
    results: list[SearchResult],
    request: SearchRequest,
    route: Route,
    cfg: FallbackConfig,
    now: datetime | None = None,
) -> Assessment:
    a = Assessment()
    unique, dropped = dedupe(list(results))
    a.unique_count = len(unique)
    a.duplicate_ratio = dropped / len(results) if results else 0.0
    if a.unique_count < min(cfg.min_results, request.max_results):
        a.reasons.append(INSUFFICIENT)
    terms = query_terms(request.query)
    if unique and terms:
        relevant = sum(1 for r in unique if relevance(terms, r) >= cfg.relevance_token_ratio)
        a.relevant_ratio = relevant / len(unique)
        if a.relevant_ratio < cfg.min_relevant_ratio:
            a.reasons.append(LOW_RELEVANCE)
    if results and a.duplicate_ratio > cfg.max_duplicate_ratio:
        a.reasons.append(TOO_MANY_DUPLICATES)
    a.authoritative_count = sum(1 for r in unique if is_authoritative(r, cfg.authoritative_domains))
    if route.require_authoritative_source and unique and a.authoritative_count == 0:
        a.reasons.append(NO_AUTHORITATIVE_SOURCE)
    if request.time_range:
        dated = [d for d in (parse_utc(r.published_at) for r in unique) if d is not None]
        if dated:
            start = time_range_start(request.time_range, now)
            a.stale_ratio = sum(1 for d in dated if d < start) / len(dated)
            if a.stale_ratio > cfg.max_stale_ratio:
                a.reasons.append(STALE)
    return a


def merge(
    primary: list[SearchResult], secondary: list[SearchResult], request: SearchRequest, cfg: FallbackConfig
) -> list[SearchResult]:
    """Merge two providers' results: de-duplicate, then order by a local score
    (query-term overlap + authority bonus), stable on the original order."""
    return merge_many([primary, secondary], request, cfg)[: request.max_results]


def merge_many(
    lists: list[list[SearchResult]], request: SearchRequest, cfg: FallbackConfig
) -> list[SearchResult]:
    """`merge` for any number of providers, without the max_results cut: the
    lists are concatenated in the given (provider) order, de-duplicated, and
    ordered by the same local score, stable on that order."""
    combined, _ = dedupe([r for results in lists for r in results])
    terms = query_terms(request.query)
    scored = []
    for index, r in enumerate(combined):
        local = relevance(terms, r) + (0.25 if is_authoritative(r, cfg.authoritative_domains) else 0.0)
        r.metadata["local_score"] = round(local, 3)
        scored.append((-local, index, r))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in scored]
