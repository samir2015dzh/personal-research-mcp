"""Provider gateway: the only path from the router to a provider.

Per call: local cache -> QPS limiter -> budget check-and-reserve (DB) ->
provider call -> usage_upstream row finalised with billed units and estimated
cost -> cache store. Providers without an API key are refused before any of
this (NOT_CONFIGURED), so nothing is reserved or billed for them.

Extract / fetch calls (M3 Web Reader) take the same path without the search
cache (read_url caches whole pages itself). Provider budgets are account-wide,
so extract calls count against the same budgets as searches. QPS: a provider
whose extract endpoint has its own account limit (DeepSeek Fetch, 25 QPS) gets
its own limiter via `extract_qps`; others share the provider's search limiter.

Research jobs (M5) run with a per-job budget bound to their task
(app.research.budget). For those calls the gateway also: claims the call from
the job's hard budget before anything is reserved (refusal = BUDGET_EXHAUSTED,
nothing sent); takes a QPS slot only when no ordinary call is waiting for one
(`RateLimiter.acquire_background`); and may use each provider budget window
only up to `provider_budget_factor` of its limit, so ordinary tools keep the rest.

Identical searches in flight at the same time (same provider, same request
fingerprint -- e.g. two devices asking the same thing, or a client retrying
while its first call is still running) are merged: the first one calls the
provider, the others wait for it and are answered from its result, booked as
cache hits. If the first one fails or finds nothing, one of the waiters makes
its own call (as each would have without the merge), so an error is never
handed to a caller that did not cause it. An ordinary call never waits on a
research job's call (that one yields its QPS slot to ordinary calls and may
wait up to a minute for it); a research job may wait on any.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anyio

from app.providers.base import (
    BaseSearchProvider,
    ErrorCode,
    ExtractResult,
    ProviderError,
    ProviderResult,
    SearchRequest,
    SearchResult,
)
from app.research.budget import JobBudgetRefused, active_budget
from app.search.config import ProviderConfig
from app.services.cache import SearchCache, request_hash
from app.services.usage import (
    UP_CANCELLED,
    UP_ERROR,
    UP_OK,
    BudgetExhausted,
    UpstreamOutcome,
    UsageService,
)

logger = logging.getLogger("app.search.gateway")


class RateLimiter:
    """Spaces calls at >= 1/qps seconds. Waits at most `max_wait` seconds for a
    slot; beyond that it fails fast so the router can fall back instead."""

    def __init__(
        self,
        provider: str,
        qps: float,
        max_wait: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.provider = provider
        self.interval = 1.0 / qps
        self.max_wait = max_wait
        self.clock = clock
        self.next_free = 0.0
        self._queued: list[float] = []  # slots of callers still waiting for theirs
        self._last_used = float("-inf")  # latest slot that was (or is being) used

    def reserve(self) -> float:
        """Claim the next slot; return seconds to wait. No await inside, so this is
        atomic within the event loop."""
        now = self.clock()
        slot = max(now, self.next_free)
        wait = slot - now
        if wait > self.max_wait:
            raise ProviderError(
                self.provider, ErrorCode.RATE_LIMITED, f"local QPS limit for {self.provider} saturated"
            )
        self.next_free = slot + self.interval
        if wait <= 0:
            self._last_used = slot
        return wait

    async def acquire(self) -> None:
        wait = self.reserve()
        if wait <= 0:
            return
        slot = self.next_free - self.interval
        self._queued.append(slot)
        try:
            await anyio.sleep(wait)
        except anyio.get_cancelled_exc_class():
            # The slot is not going to be used. If it was the last one queued, the
            # queue now ends earlier: without this, a burst of callers that all
            # went away left the limiter "saturated" for seconds with nothing in
            # flight (and the router paying for fallbacks).
            self._queued.remove(slot)
            self.next_free = min(self.next_free, max(self._queued, default=self._last_used) + self.interval)
            raise
        self._queued.remove(slot)
        self._last_used = max(self._last_used, slot)

    async def acquire_background(self, max_wait: float) -> None:
        """Low-priority slot for research jobs: never queues ahead of anyone.
        Takes a slot only when the limiter is idle (no ordinary call holds a
        future slot), so an ordinary call arriving later waits at most one
        interval behind it. Gives up after `max_wait` seconds."""
        deadline = self.clock() + max_wait
        while True:
            now = self.clock()
            if self.next_free <= now:
                self.next_free = now + self.interval
                self._last_used = now
                return
            if now >= deadline:
                raise ProviderError(
                    self.provider, ErrorCode.RATE_LIMITED,
                    f"local QPS limit for {self.provider} stayed busy; research job yields to ordinary calls",
                )
            await anyio.sleep(min(self.next_free - now, deadline - now) + 0.001)


@dataclass
class _Flight:
    """One search call in progress that identical callers wait for."""

    done: anyio.Event
    background: bool  # started by a research job (low-priority QPS slot)
    value: dict[str, Any] | None = None  # the cacheable result, when the call found results


@dataclass
class GatewayResult:
    result: ProviderResult
    cache_hit: bool
    latency_ms: int
    billed_units: float
    estimated_cost: float | None
    currency: str | None


@dataclass
class GatewayExtract:
    result: ExtractResult
    latency_ms: int
    billed_units: float
    estimated_cost: float | None
    currency: str | None


class ProviderGateway:
    def __init__(
        self,
        providers: dict[str, BaseSearchProvider],
        configs: dict[str, ProviderConfig],
        usage: UsageService,
        cache: SearchCache,
        rate_limit_max_wait: float = 5.0,
        extract_qps: dict[str, float] | None = None,
    ):
        self.providers = providers
        self.configs = configs
        self.usage = usage
        self.cache = cache
        self.limiters = {
            name: RateLimiter(name, cfg.max_qps, rate_limit_max_wait)
            for name, cfg in configs.items()
            if cfg.max_qps
        }
        self.extract_limiters = {
            name: RateLimiter(name, qps, rate_limit_max_wait)
            for name, qps in (extract_qps or {}).items()
            if qps
        }
        self._flights: dict[str, _Flight] = {}

    def configured(self, name: str) -> bool:
        return self.providers[name].configured()

    async def search(
        self, name: str, request: SearchRequest, *, usage_id: int | None, client_id: str
    ) -> GatewayResult:
        provider = self.providers[name]
        cfg = self.configs[name]
        if not provider.configured():
            raise ProviderError(name, ErrorCode.NOT_CONFIGURED, f"{name} API key is not configured")
        key = request_hash(name, "search", request.fingerprint())
        started = time.monotonic()

        background = active_budget() is not None
        cached = await anyio.to_thread.run_sync(self.cache.get, key)
        while cached is None:
            flight = self._flights.get(key)
            if flight is None or (flight.background and not background):
                break
            # The same search is already on its way to the provider: wait for it.
            await flight.done.wait()
            cached = flight.value  # None: it failed or found nothing -- loop, maybe call ourselves
        if cached is not None:
            return await self._cache_hit(name, cfg, key, cached, started, usage_id, client_id)

        flight = _Flight(anyio.Event(), background)
        # An ordinary call passing a job's flight takes its place, so later identical
        # ordinary calls wait on this one; the job's waiters keep waiting on theirs.
        self._flights[key] = flight
        try:
            result, latency_ms, billed, cost = await self._metered(
                name,
                "search",
                key,
                provider.estimate_units(request),
                lambda: provider.search(request),
                lambda r: provider.billed_units(request, r),
                lambda r: len(r.results),
                r_http_status=lambda r: r.http_status,
                limiter=self.limiters.get(name),
                usage_id=usage_id,
                client_id=client_id,
            )
            if result.results:
                value = {
                    "results": [r.to_dict() for r in result.results],
                    "notes": result.notes,
                    "request_id": result.request_id,
                    "raw_count": result.raw_count,
                }
                flight.value = value
                try:
                    await anyio.to_thread.run_sync(lambda: self.cache.put(key, name, request.query, value))
                except Exception:  # the answer is paid for: a cache that cannot store it must not lose it
                    logger.exception("cache: could not store the result of a %s search", name)
        finally:
            if self._flights.get(key) is flight:
                del self._flights[key]
            flight.done.set()
        logger.info(
            "upstream call: provider=%s results=%d billed=%g latency_ms=%d request_id=%s",
            name, len(result.results), billed, latency_ms, result.request_id or "-",
        )
        return GatewayResult(result, False, latency_ms, billed, cost, cfg.billing.currency)

    async def _cache_hit(
        self, name: str, cfg: ProviderConfig, key: str, cached: dict[str, Any], started: float,
        usage_id: int | None, client_id: str,
    ) -> GatewayResult:
        """Answer from a stored result (the cache, or an identical call that just
        finished). Fresh objects every time: callers may annotate their results."""
        result = ProviderResult(
            provider=name,
            results=[SearchResult.from_dict(r) for r in cached.get("results", [])],
            notes=list(cached.get("notes", [])),
            request_id=cached.get("request_id"),
            raw_count=cached.get("raw_count"),
        )
        await anyio.to_thread.run_sync(
            lambda: self.usage.record_cache_hit(
                usage_id=usage_id,
                client_id=client_id,
                provider=name,
                operation="search",
                request_hash=key,
                result_count=len(result.results),
            )
        )
        return GatewayResult(result, True, int((time.monotonic() - started) * 1000), 0.0, 0.0, cfg.billing.currency)

    async def extract(
        self,
        name: str,
        url: str,
        *,
        depth: str = "basic",
        timeout: float | None = None,
        usage_id: int | None,
        client_id: str,
    ) -> GatewayExtract:
        provider = self.providers[name]
        cfg = self.configs[name]
        if not provider.configured():
            raise ProviderError(name, ErrorCode.NOT_CONFIGURED, f"{name} API key is not configured")
        key = request_hash(name, "extract", {"url": url, "depth": depth})
        units = provider.extract_units(depth)
        result, latency_ms, billed, cost = await self._metered(
            name,
            "extract",
            key,
            units,
            lambda: provider.extract(url, depth=depth, timeout=timeout),
            lambda _r: units,  # billed only on success with content (all three providers)
            lambda _r: 1,
            r_http_status=lambda r: r.http_status,
            limiter=self.extract_limiters.get(name, self.limiters.get(name)),
            usage_id=usage_id,
            client_id=client_id,
        )
        logger.info(
            "upstream extract: provider=%s chars=%d billed=%g latency_ms=%d request_id=%s",
            name, len(result.content), billed, latency_ms, result.request_id or "-",
        )
        return GatewayExtract(result, latency_ms, billed, cost, cfg.billing.currency)

    async def _metered(self, name: str, *args: Any, **kwargs: Any) -> tuple[Any, int, float, float | None]:
        """One provider call, retried when the provider says it is worth it (429 /
        502 / 503 / 504 with no or a short Retry-After; `retries` extra attempts).
        Each attempt is metered on its own: a QPS slot, a budget row, a call of
        the research job's budget. (The retry used to live inside the adapter,
        where it was invisible to all three.)"""
        attempts = 1 + max(0, self.providers[name].settings.retries)
        answered: ProviderError | None = None
        for attempt in range(attempts):
            try:
                return await self._metered_once(name, *args, **kwargs)
            except ProviderError as exc:
                if answered is not None and exc.http_status is None and exc.code in (
                    ErrorCode.BUDGET_EXHAUSTED, ErrorCode.RATE_LIMITED
                ):
                    raise answered from None  # the retry was not sent: what the provider said stands
                if exc.retry_after is None or attempt + 1 >= attempts:
                    raise
                answered = exc
                await anyio.sleep(exc.retry_after)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _metered_once(
        self,
        name: str,
        operation: str,
        key: str,
        units: float,
        call: Callable[[], Awaitable[Any]],
        billed_fn: Callable[[Any], float],
        count_fn: Callable[[Any], int],
        *,
        r_http_status: Callable[[Any], int | None],
        limiter: RateLimiter | None,
        usage_id: int | None,
        client_id: str,
    ) -> tuple[Any, int, float, float | None]:
        cfg = self.configs[name]
        job = active_budget()
        if job is not None:
            try:
                job.check_call(units, cfg.billing.unit)  # refused before anything is queued or booked
            except JobBudgetRefused as exc:
                raise ProviderError(name, ErrorCode.BUDGET_EXHAUSTED, exc.message) from None
        if limiter is not None:
            if job is None:
                await limiter.acquire()
            else:
                await limiter.acquire_background(job.background_max_wait)
        ticket = None
        factor = job.provider_budget_factor if job is not None else 1.0
        try:
            upstream_id = await anyio.to_thread.run_sync(
                lambda: self.usage.reserve_upstream(
                    usage_id=usage_id,
                    client_id=client_id,
                    provider=name,
                    operation=operation,
                    request_hash=key,
                    units=units,
                    unit=cfg.billing.unit,
                    currency=cfg.billing.currency,
                    budgets=cfg.budgets,
                    limit_factor=factor,
                )
            )
        except BudgetExhausted as exc:
            logger.warning("provider budget exhausted: %s", exc)
            share = (
                f"; research jobs may use only {factor:.0%} of it, the rest is kept for ordinary tools"
                if factor < 1.0 else ""
            )
            raise ProviderError(
                name, ErrorCode.BUDGET_EXHAUSTED, f"internal budget for {name} is used up ({exc.budget}){share}"
            ) from exc
        if job is not None:
            # The job's ticket is claimed only now, with nothing awaited before the
            # call: a ticket held across the provider-budget check above counted
            # against the job while that check was still deciding, and a call that
            # was then refused locally could stop the whole job at "max_calls
            # reached" with nothing sent. (It can still be refused here when two
            # calls of the job passed check_call together; the row then goes.)
            try:
                ticket = job.reserve_call(name, units, cfg.billing.unit)
            except JobBudgetRefused as exc:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(self.usage.discard_upstream, upstream_id)
                raise ProviderError(name, ErrorCode.BUDGET_EXHAUSTED, exc.message) from None

        call_started = time.monotonic()
        try:
            result = await call()
        except ProviderError as exc:
            # No answer after the request went out (read timeout, connection lost):
            # whether the provider billed it is unknown, so -- as for a cancelled
            # call below -- the reservation stays booked. Budgets never under-count.
            kept = units if exc.maybe_billed else 0.0
            if job is not None and ticket is not None:
                job.settle(ticket, kept, cfg.billing.unit)
            await self._finish(
                upstream_id,
                UpstreamOutcome(
                    status=UP_ERROR,
                    http_status=exc.http_status,
                    error_code=exc.code,
                    billed_units=kept,
                    latency_ms=int((time.monotonic() - call_started) * 1000),
                ),
            )
            raise
        except Exception as exc:  # adapter bug: never let it take the tool call down silently
            logger.exception("provider %s raised unexpectedly", name)
            if job is not None and ticket is not None:
                job.settle(ticket, 0.0, cfg.billing.unit)
            await self._finish(
                upstream_id,
                UpstreamOutcome(status=UP_ERROR, error_code="INTERNAL_ERROR",
                                latency_ms=int((time.monotonic() - call_started) * 1000)),
            )
            raise ProviderError(name, "INTERNAL_ERROR", f"{name} adapter failed: {type(exc).__name__}") from exc
        except anyio.get_cancelled_exc_class():
            # The caller went away mid-request. Whether the provider billed it is
            # unknown, so the reservation is kept as booked (budgets never
            # under-count) and the row is closed instead of staying pending.
            if job is not None and ticket is not None:
                job.settle(ticket, units, cfg.billing.unit)
            await self._finish(
                upstream_id,
                UpstreamOutcome(status=UP_CANCELLED, error_code="CANCELLED", billed_units=units,
                                latency_ms=int((time.monotonic() - call_started) * 1000)),
            )
            raise

        latency_ms = int((time.monotonic() - call_started) * 1000)
        billed = billed_fn(result)
        if job is not None and ticket is not None:
            job.settle(ticket, billed, cfg.billing.unit)
        price = cfg.billing.price_per_unit
        reported = getattr(result, "cost", None)  # provider's own figure for this call (Exa)
        cost = reported if reported is not None else (billed * price if price is not None else None)
        await self._finish(
            upstream_id,
            UpstreamOutcome(
                status=UP_OK,
                http_status=r_http_status(result),
                latency_ms=latency_ms,
                result_count=count_fn(result),
                billed_units=billed,
                estimated_cost=cost,
            ),
        )
        return result, latency_ms, billed, cost

    async def _finish(self, upstream_id: int, outcome: UpstreamOutcome) -> None:
        # Shielded on every path: a caller that goes away in the very turn the
        # provider answers must not leave the row pending (to_thread.run_sync
        # starts with a checkpoint, so the UPDATE never ran).
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(lambda: self.usage.finish_upstream(upstream_id, outcome))
