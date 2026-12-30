"""Router + gateway against the fake upstream: routing table, fallback
triggers, the two-provider ceiling, cache, budgets and accounting."""

from __future__ import annotations

import httpx2
import pytest

from app.providers.base import ErrorCode, ProviderError, SearchRequest
from app.search.gateway import RateLimiter
from app.search.ranking import INSUFFICIENT, NO_AUTHORITATIVE_SOURCE, PROVIDER_FAILED
from app.search.router import SearchFailed
from tests.conftest import DEFAULT_RESPONSES, SEARCH_PATHS, TEST_KEYS

pytestmark = pytest.mark.anyio

Q = SearchRequest("python asyncio taskgroup", max_results=10)


def upstream_rows(services):
    with services.db.connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM usage_upstream ORDER BY id")]


async def test_general_route_calls_only_tavily(services, upstream):
    out = await services.search.search("general", Q)
    assert [p for p, *_ in upstream.requests] == ["tavily"]
    assert out.fallback_used is False and out.fallback_reasons == []
    assert len(out.results) == 5 and {x.provider for x in out.results} == {"tavily"}
    d = out.to_dict()
    assert d["providers"][0]["status"] == "ok" and d["providers"][0]["billed"] == "1 credit"
    assert d["estimated_cost"] == {}  # Tavily via gateway: credits counted, no price configured


@pytest.mark.parametrize(
    ("route", "primary"),
    [("general", "tavily"), ("english", "tavily"), ("tech_docs", "tavily"), ("simple", "tavily"),
     ("chinese", "bocha"), ("academic", "anysearch"), ("medical", "anysearch")],
)
async def test_initial_routing_table(services, upstream, route, primary):
    await services.search.search(route, Q, allow_fallback=False)
    assert [p for p, path, *_ in upstream.requests if path != "/v1/sub-domains"] == [primary]


async def test_route_language_applied(services, upstream):
    await services.search.search("english", Q)
    assert upstream.calls("tavily")[0]["language"] == "en"


async def test_fallback_when_primary_fails(services, upstream):
    upstream.on_search("tavily", httpx2.Response(500))
    out = await services.search.search("general", Q)
    assert [p for p, *_ in upstream.requests] == ["tavily", "anysearch"]  # 500 is not retried (only 429/502/503/504)
    assert out.fallback_used and out.fallback_reasons == [PROVIDER_FAILED]
    assert out.attempts[0].error["code"] == ErrorCode.UPSTREAM_ERROR
    assert {x.provider for x in out.results} == {"anysearch"}


async def test_fallback_when_results_insufficient_and_merge(services, upstream):
    upstream.on_search("tavily", {"results": [{"title": "python asyncio taskgroup", "url": "https://docs.python.org/3/library/asyncio-task.html", "content": "python asyncio taskgroup"}]})
    out = await services.search.search("general", Q)
    assert out.fallback_used and INSUFFICIENT in out.fallback_reasons
    urls = [x.url for x in out.results]
    # the docs.python.org page came back from both providers and appears once
    assert len(urls) == 3
    kept = [x for x in out.results if "docs.python.org" in x.url][0]
    assert kept.metadata["also_returned_by"] == ["anysearch"]
    assert any("merged" in n for n in out.notes)


async def test_allow_fallback_false_reports_but_does_not_call(services, upstream):
    upstream.on_search("tavily", {"results": []})
    out = await services.search.search("general", Q, allow_fallback=False)
    assert [p for p, *_ in upstream.requests] == ["tavily"]
    assert out.results == [] and not out.fallback_used
    assert any("allow_fallback is false" in n for n in out.notes)


async def test_quality_fallback_never_more_than_two_providers(services, upstream):
    # both succeed but are thin: quality triggers stop at the route's fallback
    thin = {"results": [{"title": "x", "url": "https://a.example.com/x", "content": "unrelated"}]}
    upstream.on_search("tavily", thin)
    upstream.on_search("anysearch", {"code": 0, "data": {"results": [{"title": "y", "url": "https://b.example.com/y"}]}})
    out = await services.search.search("general", Q)
    assert [p for p, *_ in upstream.requests] == ["tavily", "anysearch"]
    assert out.fallback_used and upstream.calls("deepseek") == []


async def test_quality_trigger_with_failed_fallback_does_not_cascade(services, upstream):
    upstream.on_search("tavily", {"results": []})
    upstream.on_search("anysearch", httpx2.Response(500))
    out = await services.search.search("general", Q)
    assert [p for p, *_ in upstream.requests] == ["tavily", "anysearch"]
    assert out.results == [] and upstream.calls("deepseek") == [] and upstream.calls("bocha") == []


async def test_cascade_to_third_provider_on_hard_failure(services, upstream):
    for p in ("tavily", "anysearch"):
        upstream.on_search(p, httpx2.Response(500))
    out = await services.search.search("general", Q)
    assert [p for p, *_ in upstream.requests] == ["tavily", "anysearch", "bocha"]
    assert [(a.provider, a.role, a.ok) for a in out.attempts] == [
        ("tavily", "primary", False), ("anysearch", "fallback", False), ("bocha", "cascade", True)]
    assert {x.provider for x in out.results} == {"bocha"} and out.fallback_used
    assert upstream.calls("deepseek") == []
    assert any("cascade provider bocha" in n for n in out.notes)


@pytest.mark.parametrize("route", ["general", "english", "tech_docs", "simple", "chinese", "academic", "medical"])
async def test_deepseek_untouched_while_any_of_three_succeeds(services, upstream, route):
    # Whichever single one of the three is healthy, DeepSeek is never called.
    for healthy in ("tavily", "anysearch", "bocha"):
        upstream.requests.clear()
        for p in ("tavily", "anysearch", "bocha"):
            path = SEARCH_PATHS[p]
            upstream.on(p, path, DEFAULT_RESPONSES[(p, path)] if p == healthy else httpx2.Response(500))
        out = await services.search.search(route, SearchRequest(f"q {route} {healthy}"))
        assert upstream.calls("deepseek") == [] and any(a.ok and a.provider == healthy for a in out.attempts)


async def test_last_resort_deepseek_after_all_three_hard_fail(services, upstream):
    upstream.on_search("tavily", httpx2.Response(500))
    upstream.on_search("anysearch", httpx2.Response(429))
    upstream.on_search("bocha", httpx2.Response(403))  # insufficient balance
    out = await services.search.search("chinese", SearchRequest("个人所得税 专项附加扣除"))
    assert [(a.provider, a.role, a.ok) for a in out.attempts] == [
        ("bocha", "primary", False), ("anysearch", "fallback", False),
        ("tavily", "cascade", False), ("deepseek", "last_resort", True)]
    assert {x.provider for x in out.results} == {"deepseek"}
    assert [a["role"] for a in out.to_dict()["providers"]] == ["primary", "fallback", "cascade", "last_resort"]
    assert any("last-resort provider deepseek" in n for n in out.notes)


async def test_missing_keys_and_budgets_count_as_hard_failures(make_services, upstream):
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "units", "window": "day", "limit": 0}]
    keys = {k: v for k, v in TEST_KEYS.items() if k not in ("ANYSEARCH_API_KEY", "BOCHA_API_KEY")}
    services = make_services(keys=keys, mutate=tight)
    out = await services.search.search("general", Q)
    assert [(a.provider, a.ok) for a in out.attempts] == [
        ("tavily", False), ("anysearch", False), ("bocha", False), ("deepseek", True)]
    assert [a.error["code"] for a in out.attempts[:3]] == [
        ErrorCode.BUDGET_EXHAUSTED, ErrorCode.NOT_CONFIGURED, ErrorCode.NOT_CONFIGURED]
    assert [p for p, *_ in upstream.requests] == ["deepseek"]


async def test_cascade_respects_allow_fallback_false(services, upstream):
    upstream.on_search("tavily", httpx2.Response(500))
    with pytest.raises(SearchFailed) as e:
        await services.search.search("general", Q, allow_fallback=False)
    assert [a.provider for a in e.value.attempts] == ["tavily"]


async def test_cascade_disabled(make_services, upstream):
    services = make_services(mutate=lambda raw: raw["search"]["cascade"].update(enabled=False))
    for p in ("tavily", "anysearch"):
        upstream.on_search(p, httpx2.Response(500))
    with pytest.raises(SearchFailed) as e:
        await services.search.search("general", Q)
    assert [a.provider for a in e.value.attempts] == ["tavily", "anysearch"]


async def test_preferred_provider(services, upstream):
    # An explicit provider=deepseek is a client choice, not routing: honoured.
    await services.search.search("general", Q, preferred_provider="deepseek")
    assert [p for p, *_ in upstream.requests] == ["deepseek"]
    upstream.on_search("deepseek", httpx2.Response(500))
    out = await services.search.search("general", SearchRequest("other query"), preferred_provider="deepseek")
    assert [a.provider for a in out.attempts] == ["deepseek", "tavily"]


async def test_preferred_deepseek_not_retried_as_last_resort(services, upstream):
    for p in ("deepseek", "tavily", "anysearch", "bocha"):
        upstream.on_search(p, httpx2.Response(500))
    with pytest.raises(SearchFailed) as e:
        await services.search.search("general", Q, preferred_provider="deepseek")
    assert [a.provider for a in e.value.attempts] == ["deepseek", "tavily", "anysearch", "bocha"]


async def test_missing_key_falls_back_without_calling(make_services, upstream):
    keys = {k: v for k, v in TEST_KEYS.items() if k != "BOCHA_API_KEY"}
    services = make_services(keys=keys)
    out = await services.search.search("chinese", SearchRequest("个人所得税 专项附加扣除"))
    assert [p for p, *_ in upstream.requests] == ["anysearch"]
    assert out.attempts[0].error["code"] == ErrorCode.NOT_CONFIGURED
    assert out.providers_called == ["anysearch"]


async def test_academic_vertical_only_sent_to_anysearch(services, upstream):
    upstream.on_search("anysearch", {"code": 0, "data": {"results": [{"title": "protein folding", "url": "https://blog.example.com/p"}]}})
    out = await services.search.search("academic", SearchRequest("protein folding"))
    assert upstream.calls("anysearch", "/v1/search")[0]["tag"] == "academic.paper"
    assert "tag" not in upstream.calls("tavily")[0] and "vertical" not in str(upstream.calls("tavily")[0])
    assert NO_AUTHORITATIVE_SOURCE in out.fallback_reasons and out.fallback_used


async def test_cache_hit_skips_upstream_and_is_recorded(services, upstream):
    await services.search.search("general", Q, usage_id=None, client_id="c1")
    out = await services.search.search("general", Q, usage_id=None, client_id="c2")
    assert len(upstream.requests) == 1
    assert out.cache_hit and out.attempts[0].cache_hit
    rows = upstream_rows(services)
    assert [(r["status"], r["cache_hit"], r["billed_units"]) for r in rows] == [("ok", 0, 1.0), ("cache_hit", 1, 0.0)]


async def test_cache_expires(services, upstream, clock):
    await services.search.search("general", Q)
    clock.advance(seconds=601)
    await services.search.search("general", Q)
    assert len(upstream.requests) == 2


async def test_different_parameters_do_not_share_cache(services, upstream):
    await services.search.search("general", Q)
    await services.search.search("general", SearchRequest(Q.query, max_results=5))
    assert len(upstream.requests) == 2


async def test_tavily_credit_budget_blocks_before_upstream(make_services, upstream):
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "units", "window": "day", "limit": 3}]
    services = make_services(mutate=tight)
    await services.search.search("general", SearchRequest("q1"), allow_fallback=False)
    await services.search.search("general", SearchRequest("q2", search_depth="advanced"), allow_fallback=False)
    assert len(upstream.calls("tavily")) == 2  # 1 + 2 credits = 3 used
    out = await services.search.search("general", SearchRequest("q3"))
    assert len(upstream.calls("tavily")) == 2  # third call refused locally
    assert out.attempts[0].error["code"] == ErrorCode.BUDGET_EXHAUSTED
    assert out.attempts[1].provider == "anysearch" and out.attempts[1].ok
    status = services.usage.budget_status("tavily", services.search.config.providers["tavily"].budgets)
    assert status[0]["used"] == 3 and status[0]["limit"] == 3


async def test_request_budget_rolling_window(make_services, upstream, clock):
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "requests", "window": "rolling", "seconds": 300, "limit": 2}]
    services = make_services(mutate=tight)
    for i in range(2):
        await services.search.search("general", SearchRequest(f"q{i}"), allow_fallback=False)
    with pytest.raises(SearchFailed):
        await services.search.search("general", SearchRequest("q2"), allow_fallback=False)
    clock.advance(seconds=301)
    await services.search.search("general", SearchRequest("q3"), allow_fallback=False)
    assert len(upstream.calls("tavily")) == 3


async def test_failed_call_counts_as_request_but_not_units(make_services, upstream):
    services = make_services()
    upstream.on_search("deepseek", httpx2.Response(400))
    with pytest.raises(SearchFailed):
        await services.search.search("simple", Q, preferred_provider="deepseek", allow_fallback=False)
    [row] = upstream_rows(services)
    assert row["status"] == "error" and row["error_code"] == ErrorCode.BAD_REQUEST
    assert row["billed_units"] == 0 and row["http_status"] == 400


async def test_cost_estimates_from_config(services, upstream):
    out = await services.search.search("chinese", SearchRequest("个人所得税 专项附加扣除"))
    assert out.estimated_cost() == {"CNY": 0.036}
    out = await services.search.search("simple", Q, preferred_provider="deepseek")
    assert out.estimated_cost() == {"CNY": 0.005}
    rows = upstream_rows(services)
    assert [(r["provider"], r["unit"], r["currency"], r["estimated_cost"]) for r in rows] == [
        ("bocha", "request", "CNY", 0.036), ("deepseek", "request", "CNY", 0.005)]


def test_rate_limiter_spacing_and_fail_fast():
    t = [100.0]
    lim = RateLimiter("bocha", qps=4, max_wait=0.5, clock=lambda: t[0])
    assert lim.reserve() == 0
    assert lim.reserve() == pytest.approx(0.25)
    assert lim.reserve() == pytest.approx(0.5)
    with pytest.raises(Exception) as e:
        lim.reserve()
    assert getattr(e.value, "code", None) == ErrorCode.RATE_LIMITED
    t[0] += 10
    assert lim.reserve() == 0


async def test_rate_limit_saturation_falls_back(make_services, upstream):
    def slow(raw):
        raw["providers"]["bocha"]["max_qps"] = 0.001  # one call per ~17 minutes
        raw["search"]["rate_limit_max_wait_seconds"] = 0
    services = make_services(mutate=slow)
    await services.search.search("chinese", SearchRequest("个人所得税 专项附加扣除"))
    out = await services.search.search("chinese", SearchRequest("个人所得税 另一个"))
    assert out.attempts[0].error["code"] == ErrorCode.RATE_LIMITED
    assert len(upstream.calls("bocha")) == 1


# ---- 0.8.1 -------------------------------------------------------------------------

async def test_cancelled_upstream_call_closes_its_row_and_stays_booked(services, upstream):
    """The caller went away mid-request: the usage_upstream row is closed as
    cancelled (it used to stay pending until the next restart), and the
    reserved units stay booked -- the provider may have billed the request."""
    import anyio

    async def never(_request):
        await anyio.sleep(60)

    services.search.providers["tavily"].search = never
    with anyio.move_on_after(0.1) as scope:
        await services.search.search("general", Q)
    assert scope.cancelled_caught
    [row] = upstream_rows(services)
    assert (row["provider"], row["status"], row["error_code"], row["billed_units"]) == (
        "tavily", "cancelled", "CANCELLED", 1.0)


async def test_provider_calls_share_one_pooled_http_client(services, upstream):
    """One client per adapter for its lifetime (connection reuse), still built
    by _client(): trust_env=False, no ambient proxy."""
    tavily = services.search.providers["tavily"]
    built = []
    make = tavily._client
    tavily._pool._factory = lambda: built.append(1) or make()
    await services.search.search("general", Q)
    await services.search.search("general", SearchRequest("another query", max_results=10))
    assert len(upstream.calls("tavily")) == 2 and len(built) == 1
    client = tavily._pool.get()
    assert client._trust_env is False and client._mounts == {}

    # a key change in the admin WebUI swaps the adapter but keeps its connections
    services.search.apply_override("tavily", api_key="tvly-rotated-key-0000", base_url=None)
    replaced = services.search.providers["tavily"]
    assert replaced is not tavily and replaced._pool.get() is client
    await services.search.search("general", SearchRequest("third query", max_results=10))
    request = [r for provider, *_, r in upstream.requests if provider == "tavily"][-1]
    assert request.headers["authorization"] == "Bearer tvly-rotated-key-0000"

    await services.search.aclose()
    assert client.is_closed
    # closed at shutdown, rebuilt on demand
    await services.search.search("general", SearchRequest("fourth query", max_results=10))
    assert replaced._pool.get() is not client


def test_pooled_client_is_not_reused_across_event_loops(services):
    """CLI commands run several short event loops: sockets of a finished loop
    must not be handed to the next one."""
    import anyio

    tavily = services.search.providers["tavily"]

    async def grab():
        return tavily._pool.get()

    first, second = anyio.run(grab), anyio.run(grab)
    assert first is not second


def test_route_plan_preserves_default_equal_and_other_preference_cases(services):
    router = services.search.router
    for route in services.search.config.routes.values():
        assert router.plan(route, None) == (route.primary, route.fallback)
        assert router.plan(route, route.primary) == (route.primary, route.fallback)
        for provider in services.search.providers:
            if provider != route.primary:
                assert router.plan(route, provider) == (provider, route.primary)


# ---- 0.12.0 ------------------------------------------------------------------------

async def test_a_retry_is_a_metered_call_of_its_own(make_services, upstream, monkeypatch):
    """The retry on 429 / 502 / 503 / 504 lived inside the adapter, invisible to
    the request budget and the QPS limiter: a budget of 3 let 6 requests out."""
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "requests", "window": "rolling", "seconds": 60, "limit": 3}]
    services = make_services(mutate=tight)
    upstream.on_search("tavily", httpx2.Response(503, headers={"retry-after": "0"}))
    errors = []
    for i in range(3):
        with pytest.raises(ProviderError) as e:
            await services.search.gateway.search("tavily", SearchRequest(f"query {i}"), usage_id=None, client_id="c1")
        errors.append(e.value.code)
    assert len(upstream.calls("tavily")) == 3
    # call 2: its retry was refused by the budget, so the provider's answer is what is reported
    assert errors == [ErrorCode.UPSTREAM_ERROR, ErrorCode.UPSTREAM_ERROR, ErrorCode.BUDGET_EXHAUSTED]
    assert [(r["status"], r["http_status"]) for r in upstream_rows(services)] == [("error", 503)] * 3


async def test_retry_then_success(services, upstream):
    seen = []

    def flaky(_request, _body):
        seen.append(1)
        return httpx2.Response(503, headers={"retry-after": "0"}) if len(seen) == 1 else DEFAULT_RESPONSES[("tavily", "/search")]

    upstream.on_search("tavily", flaky)
    out = await services.search.search("general", Q)
    assert len(seen) == 2 and out.fallback_used is False and len(out.results) == 5
    assert [(r["status"], r["billed_units"]) for r in upstream_rows(services)] == [("error", 0.0), ("ok", 1.0)]


async def test_a_caller_leaving_as_the_answer_arrives_does_not_leave_the_row_pending(make_services, upstream):
    import anyio

    class CancelAsResponseArrives(httpx2.AsyncBaseTransport):
        def __init__(self, inner):
            self.inner, self.scope = inner, None

        async def handle_async_request(self, request):
            response = await self.inner.handle_async_request(request)
            self.scope.cancel()
            return response

    for answer, expected in ((None, ("ok", 1.0)), (httpx2.Response(500), ("error", 0.0))):
        if answer is not None:
            upstream.on_search("tavily", answer)
        services = make_services()
        transport = CancelAsResponseArrives(upstream.transport)
        services.search.providers["tavily"].transport = transport
        with anyio.CancelScope() as transport.scope:
            try:
                await services.search.gateway.search(
                    "tavily", SearchRequest(f"q {expected[0]}"), usage_id=None, client_id="c1")
            except ProviderError:
                pass
        assert transport.scope.cancel_called
        rows = [(r["status"], r["billed_units"]) for r in upstream_rows(services)]
        assert rows[-1] == expected, rows


async def test_no_answer_after_the_request_went_out_stays_booked(make_services, upstream):
    """Cancelled calls were already kept as booked ("budgets never under-count");
    a read timeout is the same uncertainty and was booked as free."""
    def fail_with(exc):
        def handler(_request, _body):
            raise exc
        return handler

    services = make_services()
    for query, failure in (("a", httpx2.ReadTimeout("x")), ("b", httpx2.ConnectError("x"))):
        upstream.on_search("tavily", fail_with(failure))
        with pytest.raises(ProviderError):
            await services.search.gateway.search(
                "tavily", SearchRequest(query, search_depth="advanced"), usage_id=None, client_id="c1")
    assert [(r["error_code"], r["billed_units"]) for r in upstream_rows(services)] == [
        (ErrorCode.TIMEOUT, 2.0), (ErrorCode.NETWORK_ERROR, 0.0)]


async def test_callers_that_went_away_give_their_qps_slots_back():
    """21 cancelled waiters at 4 QPS left the limiter "saturated" for 5 seconds
    with nothing in flight, so the next search paid for a fallback."""
    import anyio

    lim = RateLimiter("bocha", qps=4, max_wait=10)
    await lim.acquire()
    with anyio.move_on_after(0.05):
        async with anyio.create_task_group() as tg:
            for _ in range(20):
                tg.start_soon(lim.acquire)
    assert lim.reserve() <= 0.25  # behind the one call that was really made, not behind 20 ghosts

    lim = RateLimiter("bocha", qps=4, max_wait=10)
    await lim.acquire()
    async with anyio.create_task_group() as tg:
        tg.start_soon(lim.acquire)  # the slot at +0.25 s: stays
        with anyio.move_on_after(0.05):
            await lim.acquire()  # the slot at +0.50 s: given back
    assert 0.2 < lim.reserve() <= 0.25


async def test_a_cache_that_cannot_store_does_not_lose_the_answer(services, upstream, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(services.search.gateway.cache, "put", broken)
    out = await services.search.search("general", Q)
    assert len(out.results) == 5 and out.attempts[0].error is None


async def test_a_failed_catalog_lookup_is_not_repeated_before_every_search(services, upstream):
    upstream.on("anysearch", "/v1/sub-domains", httpx2.Response(429, headers={"retry-after": "0"}))
    for i in range(3):
        out = await services.search.search("academic", SearchRequest(f"graph neural networks {i}"), allow_fallback=False)
        assert out.results
    assert len(upstream.calls("anysearch", "/v1/sub-domains")) == 2  # one more try, then remembered
    assert len(upstream.calls("anysearch", "/v1/search")) == 3
