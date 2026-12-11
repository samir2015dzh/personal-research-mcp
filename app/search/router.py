"""Search Router (plan-original 3.3 / 3.4).

One provider by default. A second provider is called only when the first one
fails, or one of the fallback triggers fires (too few results, low relevance,
too many duplicates, no authoritative source where the route requires one,
stale results for a time-ranged query). Never more than two providers per
query, never all four at once. Routing comes from the search config.

Hard-failure cascade (owner ruling 2026-11-14): only when the primary and the
fallback both hard-failed (no result at all) are the remaining cascade
providers tried one by one, and only when all of them failed too is the
last-resort provider (DeepSeek) called. Results are never merged across the
cascade: the first provider that succeeds answers.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any

import anyio

from app.providers.base import ErrorCode, ProviderError, SearchRequest, SearchResult
from app.search.config import Route, SearchConfig
from app.search.gateway import GatewayResult, ProviderGateway
from app.search.ranking import PROVIDER_FAILED, assess, dedupe, merge, merge_many

logger = logging.getLogger("app.search.router")


@dataclass
class Attempt:
    provider: str
    role: str  # primary | fallback | cascade | last_resort
    ok: bool
    result_count: int = 0
    cache_hit: bool = False
    latency_ms: int | None = None
    billed_units: float = 0.0
    unit: str | None = None
    estimated_cost: float | None = None
    currency: str | None = None
    error: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
            "role": self.role,
            "status": "ok" if self.ok else "error",
        }
        if self.ok:
            out.update(
                result_count=self.result_count,
                cache_hit=self.cache_hit,
                latency_ms=self.latency_ms,
                billed=f"{self.billed_units:g} {self.unit}" if self.unit else self.billed_units,
            )
        else:
            out["error"] = self.error
        return out


@dataclass
class RoutedSearch:
    route: str
    request: SearchRequest
    results: list[SearchResult]
    attempts: list[Attempt]
    fallback_reasons: list[str]
    fallback_used: bool
    notes: list[str] = field(default_factory=list)

    @property
    def providers_called(self) -> list[str]:
        return called_providers(self.attempts)

    @property
    def cache_hit(self) -> bool:
        ok = [a for a in self.attempts if a.ok]
        return bool(ok) and all(a.cache_hit for a in ok)

    def estimated_cost(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for a in self.attempts:
            if a.ok and a.estimated_cost is not None and a.currency:
                totals[a.currency] = round(totals.get(a.currency, 0.0) + a.estimated_cost, 6)
        return totals

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.request.query,
            "route": self.route,
            "result_count": len(self.results),
            "results": [r.to_dict() for r in self.results],
            "providers": [a.to_dict() for a in self.attempts],
            "fallback": {"used": self.fallback_used, "reasons": self.fallback_reasons},
            "estimated_cost": self.estimated_cost(),
            "notes": self.notes,
        }


@dataclass
class FanoutSearch:
    """One query sent to each of a fixed list of providers once (research
    engine, M5): no fallback, no cascade -- the caller chose the providers."""

    route: str
    request: SearchRequest
    results: list[SearchResult]
    attempts: list[Attempt]
    notes: list[str] = field(default_factory=list)

    @property
    def providers_called(self) -> list[str]:
        return called_providers(self.attempts)

    def estimated_cost(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for a in self.attempts:
            if a.ok and a.estimated_cost is not None and a.currency:
                totals[a.currency] = round(totals.get(a.currency, 0.0) + a.estimated_cost, 6)
        return totals


# Errors raised before anything was sent upstream. (A provider's own HTTP 429
# carries an http_status; our local QPS refusal does not.)
_NOT_CALLED = {ErrorCode.NOT_CONFIGURED, ErrorCode.BUDGET_EXHAUSTED}


def called_providers(attempts: list[Attempt]) -> list[str]:
    """Providers that were actually contacted (or served from cache)."""
    out = []
    for a in attempts:
        err = a.error or {}
        local_refusal = err.get("code") in _NOT_CALLED or (
            err.get("code") == ErrorCode.RATE_LIMITED and "http_status" not in err
        )
        if (a.ok or not local_refusal) and a.provider not in out:
            out.append(a.provider)
    return out


class SearchFailed(Exception):
    def __init__(self, route: str, attempts: list[Attempt]):
        self.route = route
        self.attempts = attempts
        super().__init__(f"all providers failed for route {route}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": "SEARCH_FAILED",
            "route": self.route,
            "message": "no provider returned results for this query",
            "providers": [a.to_dict() for a in self.attempts],
        }


class SearchRouter:
    def __init__(self, config: SearchConfig, gateway: ProviderGateway):
        self.config = config
        self.gateway = gateway

    def plan(self, route: Route, preferred_provider: str | None) -> tuple[str, str | None]:
        if preferred_provider is None or preferred_provider == route.primary:
            return route.primary, route.fallback
        # The preferred provider differs from the primary (the equal case returned above).
        return preferred_provider, route.primary

    async def search(
        self,
        route_name: str,
        request: SearchRequest,
        *,
        preferred_provider: str | None = None,
        allow_fallback: bool = True,
        usage_id: int | None = None,
        client_id: str = "unknown",
    ) -> RoutedSearch:
        route = self.config.routes[route_name]
        if route.language and request.language is None:
            request = replace(request, language=route.language)
        primary, fallback = self.plan(route, preferred_provider)
        attempts: list[Attempt] = []
        notes: list[str] = []

        first_ok = await self._attempt(primary, "primary", request, route, attempts, usage_id, client_id)
        reasons: list[str] = []
        if first_ok is None:
            reasons.append(PROVIDER_FAILED)
        else:
            notes.extend(first_ok.result.notes)
            reasons.extend(assess(first_ok.result.results, request, route, self.config.fallback).reasons)

        second_ok: GatewayResult | None = None
        fallback_used = False
        if reasons and fallback is not None:
            if allow_fallback:
                fallback_used = True
                second_ok = await self._attempt(fallback, "fallback", request, route, attempts, usage_id, client_id)
                if second_ok is not None:
                    notes.extend(second_ok.result.notes)
            else:
                notes.append(
                    f"fallback to {fallback} suggested ({', '.join(reasons)}) but allow_fallback is false"
                )
        elif reasons and fallback is None:
            notes.append("no fallback provider configured for this route")

        if first_ok is None and second_ok is None and allow_fallback:
            tried = {primary} | ({fallback} if fallback else set())
            second_ok = await self._cascade(tried, request, route, attempts, usage_id, client_id, notes)
            if second_ok is not None:
                fallback_used = True
                notes.extend(second_ok.result.notes)

        if first_ok is None and second_ok is None:
            raise SearchFailed(route_name, attempts)

        if first_ok is not None and second_ok is not None:
            results = merge(first_ok.result.results, second_ok.result.results, request, self.config.fallback)
            notes.append(
                "results from two providers merged, de-duplicated and ordered by metadata.local_score "
                "(local query-term overlap + authority bonus; not a provider score)"
            )
        else:
            only = first_ok or second_ok
            assert only is not None
            results, _ = dedupe(list(only.result.results))
            results = results[: request.max_results]
        return RoutedSearch(
            route=route_name,
            request=request,
            results=results,
            attempts=attempts,
            fallback_reasons=reasons,
            fallback_used=fallback_used,
            notes=_unique(notes),
        )

    async def fanout(
        self,
        providers: list[str],
        request: SearchRequest,
        *,
        route_name: str = "general",
        usage_id: int | None = None,
        client_id: str = "unknown",
    ) -> FanoutSearch:
        """Send the query to every listed provider once, all at the same time
        (each provider keeps its own QPS limiter and budgets), then merge:
        concatenated in list order, de-duplicated (duplicates noted in
        `metadata.also_returned_by`) and ordered by the local score used for
        merged results. Attempts and notes are reported in list order too,
        whichever provider answers first. Raises SearchFailed when no provider
        answered."""
        route = self.config.routes[route_name]
        if route.language and request.language is None:
            request = replace(request, language=route.language)
        per_provider: list[list[Attempt]] = [[] for _ in providers]
        answers: list[GatewayResult | None] = [None] * len(providers)

        async def one(i: int, provider: str) -> None:
            # _attempt turns every provider failure into a failed Attempt; it
            # raises only on cancellation, which the task group passes on.
            answers[i] = await self._attempt(provider, "fanout", request, route, per_provider[i], usage_id, client_id)

        async with anyio.create_task_group() as tg:
            for i, provider in enumerate(providers):
                tg.start_soon(one, i, provider)
        attempts = [a for group in per_provider for a in group]
        lists: list[list[SearchResult]] = []
        notes: list[str] = []
        for out in answers:
            if out is not None:
                lists.append(list(out.result.results))
                notes.extend(out.result.notes)
        if not lists:
            raise SearchFailed(route_name, attempts)
        results = merge_many(lists, request, self.config.fallback)
        notes.append(
            "results from several providers merged, de-duplicated and ordered by metadata.local_score "
            "(local query-term overlap + authority bonus; not a provider score)"
        )
        return FanoutSearch(route_name, request, results, attempts, _unique(notes))

    async def _cascade(
        self,
        tried: set[str],
        request: SearchRequest,
        route: Route,
        attempts: list[Attempt],
        usage_id: int | None,
        client_id: str,
        notes: list[str],
    ) -> GatewayResult | None:
        cascade = self.config.cascade
        if not cascade.enabled:
            return None
        for provider in cascade.order:
            if provider in tried:
                continue
            tried.add(provider)
            out = await self._attempt(provider, "cascade", request, route, attempts, usage_id, client_id)
            if out is not None:
                notes.append(
                    f"primary and fallback both failed; answered by cascade provider {provider}"
                )
                return out
        last = cascade.last_resort
        if last and last not in tried:
            out = await self._attempt(last, "last_resort", request, route, attempts, usage_id, client_id)
            if out is not None:
                notes.append(
                    f"every other provider failed; answered by last-resort provider {last}"
                )
                return out
        return None

    async def _attempt(
        self,
        provider: str,
        role: str,
        request: SearchRequest,
        route: Route,
        attempts: list[Attempt],
        usage_id: int | None,
        client_id: str,
    ) -> GatewayResult | None:
        if route.vertical and provider == "anysearch" and request.vertical is None:
            request = replace(request, vertical=route.vertical)
        try:
            out = await self.gateway.search(provider, request, usage_id=usage_id, client_id=client_id)
        except ProviderError as exc:
            attempts.append(Attempt(provider, role, ok=False, error=exc.to_dict()))
            logger.info("route=%s provider=%s role=%s failed: %s", route.name, provider, role, exc.code)
            return None
        cfg = self.config.providers[provider]
        attempts.append(
            Attempt(
                provider,
                role,
                ok=True,
                result_count=len(out.result.results),
                cache_hit=out.cache_hit,
                latency_ms=out.latency_ms,
                billed_units=out.billed_units,
                unit=cfg.billing.unit,
                estimated_cost=out.estimated_cost,
                currency=out.currency,
            )
        )
        return out


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
