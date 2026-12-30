"""Research Engine (M5, work order round 5): planning, the two-phase job,
de-duplication, hard budgets (partial delivery), ledger reconciliation with
the calls actually sent, cancellation, ownership, scheduling, restart
recovery, retention, paging, and not crowding out the ordinary tools.
Hermetic: fake provider APIs, fake DNS and fake web only."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import timedelta

import anyio
import httpx2
import pytest
from mcp import Client

from app.main import build_mcp
from app.research.budget import JobBudget, JobBudgetRefused, bind_budget
from app.research.engine import ResearchInvalid, plan_job
from app.search.gateway import RateLimiter
from app.services.container import build_services
from tests.conftest import WEB_DATA, make_search_config

pytestmark = pytest.mark.anyio

ARTICLE = (WEB_DATA / "article.html").read_text(encoding="utf-8")
EXTRACT_TEXT = "# Page\n\n" + " ".join(["Deterministic evidence text for the research engine tests."] * 20)
PROVIDER_HOSTS = {"api.tavily.com", "api.anysearch.com", "api.bocha.cn", "api.deepseek.com"}


def slug(query: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")


def result_urls(query: str, n: int = 3) -> list[str]:
    return [f"https://{slug(query)}.example.org/p{i}" for i in range(1, n + 1)]


def tavily_by_query(_request, body):
    q = body["query"]
    return {
        "results": [
            {"title": f"{q} result {i}", "url": url, "content": f"{q} snippet {i}", "score": 1 - i / 10}
            for i, url in enumerate(result_urls(q), start=1)
        ]
    }


def tavily_extract(_request, body):
    return {"results": [{"url": body["urls"], "raw_content": EXTRACT_TEXT}], "failed_results": []}


@pytest.fixture
def research_web(upstream, web):
    """Tavily answers every query with three pages of its own; Tavily Extract reads any page."""
    upstream.on_search("tavily", tavily_by_query)
    upstream.on("tavily", "/extract", tavily_extract)

    def pages(*queries: str) -> None:
        for q in queries:
            for url in result_urls(q):
                web.html(url, ARTICLE)

    return pages


def provider_calls(upstream) -> list[tuple[str, str]]:
    return [(p, path) for p, path, _b, _r in upstream.requests]


def upstream_rows(services, usage_id):
    with services.db.connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM usage_upstream WHERE usage_id = ?", (usage_id,))]


def plan(services, **kwargs):
    kwargs.setdefault("queries", None)
    kwargs.setdefault("topic", None)
    return plan_job(services.research.config, tuple(services.search.providers), 20, **kwargs)


async def start(services, client_id="c1", **kwargs) -> str:
    mode, plans, limits, options = plan(services, **kwargs)
    out = await services.research.submit(client_id, mode, plans, limits, options)
    return out["job_id"]


async def run(services, client_id="c1", **kwargs):
    job_id = await start(services, client_id, **kwargs)
    await services.research.wait_idle()
    return await services.research.result(client_id, job_id)


# ---- planning -------------------------------------------------------------------------

def test_plan_validation(services):
    with pytest.raises(ResearchInvalid, match="exactly one"):
        plan(services)
    with pytest.raises(ResearchInvalid, match="exactly one"):
        plan(services, queries=["a"], topic="b")
    with pytest.raises(ResearchInvalid, match="at most 12"):
        plan(services, queries=[f"q{i}" for i in range(13)])
    with pytest.raises(ResearchInvalid, match="providers"):
        plan(services, queries=[{"query": "a", "providers": ["google"]}])
    with pytest.raises(ResearchInvalid, match="max_calls"):
        plan(services, queries=["a"], budget={"max_calls": 10_000})
    with pytest.raises(ResearchInvalid, match="disagree"):
        plan(services, queries=["a"], max_reads=3, budget={"max_reads": 4})
    with pytest.raises(ResearchInvalid, match="unknown fields"):
        plan(services, queries=[{"query": "a", "rewrite": True}])


def test_plan_defaults_and_duplicates(services):
    mode, plans, limits, options = plan(services, queries=["  rust  async ", "rust async", {"query": "b", "read": "none"}])
    assert mode == "queries" and [p.query for p in plans] == ["rust async", "b"]  # exact duplicate dropped
    assert [p.index for p in plans] == [0, 1] and plans[1].read == "none" and plans[0].read_top == 3
    assert (limits["max_calls"], limits["max_reads"], limits["max_credits"]) == (40, 20, 60.0)
    assert options["read_order"] == "by_query"
    mode, [topic], limits, _ = plan(services, topic="pgvector vs qdrant", max_reads=5)
    # Round 9 (owner ruling 2026-11-17): topic fan-out is exactly three, DeepSeek excluded.
    assert mode == "topic" and topic.providers == ["tavily", "anysearch", "bocha"]
    assert "deepseek" not in topic.providers
    assert topic.read_top == 5 and limits["max_reads"] == 5


def test_research_config_section():
    from app.config import ConfigError
    from app.research.config import ResearchConfig, parse_research_config

    assert make_search_config().research == ResearchConfig()  # the shipped TOML spells out the defaults
    with pytest.raises(ConfigError):
        parse_research_config({"topic_providers": ["google"]})
    with pytest.raises(ConfigError):
        parse_research_config({"provider_budget_reserve_ratio": 1})
    with pytest.raises(ConfigError):
        parse_research_config({"default_max_calls": 500})
    assert parse_research_config({"max_running_jobs": 1}).max_running_jobs == 1


def test_topic_providers_with_deepseek_is_refused():
    """Round 9 addendum (owner ruling 2026-11-17): a hand-written
    topic_providers naming DeepSeek is refused, not silently honoured."""
    from app.config import ConfigError
    from app.research.config import parse_research_config

    for bad in (["tavily", "anysearch", "bocha", "deepseek"], ["deepseek"], ["bocha", "deepseek"]):
        with pytest.raises(ConfigError, match="topic mode does not use DeepSeek"):
            parse_research_config({"topic_providers": bad})
    # Through the whole search config too (what SEARCH_CONFIG_PATH would load).
    with pytest.raises(ConfigError, match="topic mode does not use DeepSeek"):
        make_search_config(mutate=lambda raw: raw["research"].update(
            topic_providers=["tavily", "anysearch", "bocha", "deepseek"]))
    # The three-provider default and legal custom lists still pass.
    assert parse_research_config({}).topic_providers == ("tavily", "anysearch", "bocha")
    assert make_search_config().research.topic_providers == ("tavily", "anysearch", "bocha")
    assert parse_research_config({"topic_providers": ["bocha", "tavily"]}).topic_providers == ("bocha", "tavily")
    assert parse_research_config({"topic_providers": ["tavily", "exa"]}).topic_providers == ("tavily", "exa")


# ---- a full job -------------------------------------------------------------------------

async def test_queries_job_searches_reads_and_records_sources(services, upstream, research_web):
    research_web("alpha topic", "beta topic")
    out = await run(services, queries=["alpha topic", {"query": "beta topic", "read_top": 1}])
    assert out["ready"] and out["status"] == "done" and out["stop_reason"] == "completed"
    assert out["partial"] is False
    assert [q["status"] for q in out["queries"]] == ["ok", "ok"]
    assert out["queries"][0]["providers_called"][0]["provider"] == "tavily"
    sources = out["sources"]
    assert [s["seq"] for s in sources] == list(range(6))
    assert [s["url"] for s in sources] == result_urls("alpha topic") + result_urls("beta topic")
    first = sources[0]
    assert (first["query"], first["query_index"], first["provider"], first["rank"]) == ("alpha topic", 0, "tavily", 1)
    assert first["title"] == "alpha topic result 1" and first["retrieved_at"]
    read = first["read"]
    assert read["status"] == "ok" and read["content"] == EXTRACT_TEXT and read["chars"] == len(EXTRACT_TEXT)
    assert read["extraction"]["method"] == "tavily_extract" and read["fetched_at"] and read["truncated"] is False
    # alpha: top 3 read; beta: read_top=1 -> one read, two left unread (never candidates).
    assert [s["read"]["status"] if s["read"] else None for s in sources] == ["ok", "ok", "ok", "ok", None, None]
    assert out["progress"] == {"queries_total": 2, "queries_done": 2, "reads_done": 4, "sources": 6}
    # Ledger = what was actually sent: 2 searches + 4 extracts, all Tavily, 1 credit each.
    sent = [c for c in provider_calls(upstream)]
    assert sorted(sent) == sorted([("tavily", "/search")] * 2 + [("tavily", "/extract")] * 4)
    ledger = out["ledger"]
    assert ledger["calls_total"] == len(sent) == out["budget"]["calls_used"] == 6
    assert ledger["providers"]["tavily"]["by_operation"] == {"search": 2, "extract": 4}
    assert ledger["credits_booked"] == 6.0 == out["budget"]["credits_used"]
    assert ledger["used"] == {"calls": 6, "reads": 4, "credits": 6.0, "package_chars": 4 * len(EXTRACT_TEXT)}
    assert ledger["stop_reason"] == "completed" and ledger["budget_limit"] is None


async def test_job_usage_rows_and_ledger_reconcile_with_usage_upstream(services, upstream, research_web):
    research_web("gamma")
    out = await run(services, queries=["gamma"])
    job = services.research.store.get(out["job_id"])
    rows = upstream_rows(services, job["usage_id"])
    sent = [r for r in rows if not r["cache_hit"]]
    assert len(sent) == len(upstream.requests) == out["ledger"]["calls_total"] == 4
    [usage] = [r for r in services.usage.recent() if r["id"] == job["usage_id"]]
    assert usage["tool"] == "research_job" and usage["status"] == "ok" and usage["quota_units"] == 0
    assert usage["providers"] == "tavily"


async def test_topic_fans_out_to_exactly_three_without_deepseek_and_dedupes(services, upstream, web):
    out = await run(services, topic="python asyncio taskgroup", read="none")
    assert out["status"] == "done" and out["stop_reason"] == "completed"
    # Round 9 (owner ruling 2026-11-17): Tavily / AnySearch / Bocha only; DeepSeek is never called.
    assert sorted(p for p, _ in provider_calls(upstream)) == ["anysearch", "bocha", "tavily"]
    assert upstream.calls("deepseek") == []
    [q] = out["queries"]
    assert q["providers"] == ["tavily", "anysearch", "bocha"]
    assert [a["role"] for a in q["providers_called"]] == ["fanout"] * 3
    assert "deepseek" not in [a["provider"] for a in q["providers_called"]]
    urls = [s["url"] for s in out["sources"]]
    from app.search.normalize import normalize_url

    assert len({normalize_url(u) for u in urls}) == len(urls)  # no duplicate pages
    # docs.python.org asyncio-task came back from several providers: kept once, the others noted.
    [doc] = [s for s in out["sources"] if "asyncio-task.html" in s["url"]]
    assert doc["also_returned_by"]
    assert all(s["read"] is None for s in out["sources"])
    assert out["ledger"]["calls_total"] == 3 and set(out["ledger"]["providers"]) == {"tavily", "anysearch", "bocha"}
    # Nothing reserved for or booked against DeepSeek: no usage_upstream row, not on the job's usage row.
    job = services.research.store.get(out["job_id"])
    rows = upstream_rows(services, job["usage_id"])
    assert len(rows) == 3 and {r["provider"] for r in rows} == {"tavily", "anysearch", "bocha"}
    [usage] = [r for r in services.usage.recent() if r["id"] == job["usage_id"]]
    assert "deepseek" not in usage["providers"].split(",")


async def test_deepseek_kept_outside_topic_mode(services, upstream):
    """Round 9 only touches the topic fan-out: DeepSeek stays the search
    last resort, a Web Reader tier, and callable when a client names it."""
    cfg = services.search.config
    assert cfg.cascade.last_resort == "deepseek"
    assert "deepseek" in services.reader.config.chain
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("search_web", {"query": "python taskgroup", "preferred_provider": "deepseek"})
    assert not res.is_error
    assert len(upstream.calls("deepseek")) == 1
    [row] = services.usage.recent()
    assert row["providers"] == "deepseek"


async def test_explicit_providers_per_query(services, upstream, research_web):
    research_web("delta")
    out = await run(services, queries=[{"query": "delta", "providers": ["bocha", "deepseek"], "read": "none"}])
    assert sorted(p for p, _ in provider_calls(upstream)) == ["bocha", "deepseek"]
    assert out["queries"][0]["providers"] == ["bocha", "deepseek"]


async def test_duplicate_urls_across_queries_read_once(services, upstream, web, research_web):
    def same_pages(_request, body):
        return {"results": [{"title": f"{body['query']} {i}", "url": f"https://shared.example.org/p{i}",
                             "content": body["query"], "score": 0.5} for i in (1, 2, 3)]}

    upstream.on_search("tavily", same_pages)
    for i in (1, 2, 3):
        web.html(f"https://shared.example.org/p{i}", ARTICLE)
    out = await run(services, queries=["shared one", "shared two"])
    assert len(out["sources"]) == 3
    assert [h["query_index"] for h in out["sources"][0]["seen_in"]] == [1]
    assert len(upstream.calls("tavily", "/extract")) == 3


async def test_round_robin_read_order(services, upstream, research_web):
    research_web("one", "two")
    out = await run(services, queries=["one", "two"], read_order="round_robin", max_reads=2)
    read = [s["url"] for s in out["sources"] if s["read"] and s["read"]["status"] == "ok"]
    assert read == [result_urls("one")[0], result_urls("two")[0]]


# ---- hard budgets: partial delivery -------------------------------------------------------

async def test_max_calls_is_a_hard_cap(services, upstream, research_web):
    research_web("a1", "a2", "a3")
    out = await run(services, queries=["a1", "a2", "a3"], read="none", budget={"max_calls": 2})
    assert out["status"] == "done" and out["stop_reason"] == "budget" and out["partial"] is True
    assert out["budget_limit"] == "max_calls"
    assert len(upstream.requests) == 2 == out["ledger"]["calls_total"] == out["budget"]["calls_used"]
    statuses = sorted(q["status"] for q in out["queries"])
    assert statuses.count("ok") == 2 and len(statuses) == 3


async def test_max_calls_stops_reads_too(services, upstream, research_web):
    research_web("b1")
    out = await run(services, queries=["b1"], budget={"max_calls": 2})
    assert out["budget_limit"] == "max_calls" and len(upstream.requests) == 2
    reads = [s["read"] for s in out["sources"]]
    assert reads[0]["status"] == "ok"
    # Later reads were refused at the gateway (no provider call) or skipped; none was sent.
    assert out["ledger"]["providers"]["tavily"]["by_operation"] == {"search": 1, "extract": 1}


async def test_max_reads_cap(services, upstream, research_web):
    research_web("c1", "c2")
    out = await run(services, queries=["c1", "c2"], max_reads=2)
    assert out["stop_reason"] == "budget" and out["budget_limit"] == "max_reads"
    reads = [s["read"]["status"] if s["read"] else None for s in out["sources"]]
    assert reads == ["ok", "ok", "skipped", "skipped", "skipped", "skipped"]
    assert len(upstream.calls("tavily", "/extract")) == 2 and out["budget"]["reads_used"] == 2
    # Reaching the cap does not take the provider tiers away from reads already in
    # flight (it did: they silently fell back to the local tier, or failed).
    assert [s["read"]["extraction"]["tier"] for s in out["sources"][:2]] == ["tavily", "tavily"]


def test_reads_cap_stops_the_job_only_after_the_reads_in_flight():
    b = JobBudget(max_calls=10, max_reads=1, max_credits=10, max_seconds=60)
    assert b.reserve_read() and not b.reserve_read()
    assert b.active and b.stopped is None and b.reserve_call("tavily", 1, "credit")  # the read in flight may call
    b.finish_reads()
    assert b.stopped == "max_reads" and not b.active


async def test_reads_exactly_at_cap_is_complete(services, upstream, research_web):
    research_web("d1")
    out = await run(services, queries=["d1"], max_reads=3)
    assert out["stop_reason"] == "completed" and out["budget"]["reads_used"] == 3


async def test_max_credits_counts_tavily_search_and_extract(services, upstream, research_web):
    research_web("e1")
    out = await run(services, queries=["e1"], budget={"max_credits": 2})
    assert out["stop_reason"] == "budget" and out["budget_limit"] == "max_credits"
    assert out["ledger"]["credits_booked"] == 2.0 <= 2
    assert [c for c in provider_calls(upstream) if c[0] == "tavily"] == [("tavily", "/search"), ("tavily", "/extract")]


async def test_advanced_reads_cost_two_credits(services, upstream, research_web):
    research_web("f1")
    out = await run(services, queries=[{"query": "f1", "read": "advanced", "read_top": 2}])
    assert out["ledger"]["credits_booked"] == 1.0 + 2 * 2.0
    assert {b["extract_depth"] for b in upstream.calls("tavily", "/extract")} == {"advanced"}


async def test_failed_calls_are_booked_but_free(services, upstream, research_web):
    research_web("g1")
    upstream.on("tavily", "/extract", httpx2.Response(500, json={}))
    upstream.on("deepseek", "/v1/tools/fetch", httpx2.Response(500, json={}))
    upstream.on("anysearch", "/v1/extract", httpx2.Response(500, json={}))
    out = await run(services, queries=[{"query": "g1", "read_top": 1}])
    ledger = out["ledger"]
    # Every extract tier was tried (retry on 5xx included) and failed; the local tier read the page.
    assert out["sources"][0]["read"]["extraction"]["method"] == "local"
    assert ledger["calls_total"] == len(upstream.requests) == out["budget"]["calls_used"]
    assert ledger["credits_booked"] == 1.0  # only the search was billed
    assert ledger["providers"]["tavily"]["errors"] == 1


async def test_package_limit_truncates_and_stops(make_services, upstream, research_web):
    services = make_services(mutate=lambda raw: raw.setdefault("research", {}).update(max_package_chars=1500))
    research_web("h1")
    out = await run(services, queries=["h1"])
    assert out["stop_reason"] == "budget" and out["budget_limit"] == "max_package_chars"
    reads = [s["read"] for s in out["sources"] if s["read"] and s["read"]["status"] == "ok"]
    assert sum(r["chars"] for r in reads) == 1500
    # Reads run two at a time: whichever finishes once the package is full is cut
    # (a third read already in flight then keeps nothing, and says so).
    assert [r["truncated_by"] for r in reads].count("max_package_chars") >= 1
    assert all(r["chars"] == len(EXTRACT_TEXT) for r in reads if r["truncated_by"] is None)


async def test_per_source_content_cap(services, upstream, research_web):
    research_web("i1")
    out = await run(services, queries=[{"query": "i1", "read_top": 1}], max_chars_per_source=100)
    read = out["sources"][0]["read"]
    assert read["chars"] == 100 and read["truncated"] is True and read["truncated_by"] == "max_chars_per_source"
    assert read["original_length"] == len(EXTRACT_TEXT)


async def test_all_queries_failed_is_failed(make_services, upstream, research_web):
    services = make_services(keys={})
    out = await run(services, queries=["nothing"])
    assert out["status"] == "failed" and out["stop_reason"] == "error"
    assert out["error"]["error"] == "SEARCH_FAILED" and upstream.requests == []


async def test_blocked_urls_are_recorded_not_sent(services, upstream, web):
    upstream.on_search("tavily", {"results": [
        {"title": "internal", "url": "http://10.20.30.40:8001/", "content": "x", "score": 0.9},
        {"title": "meta", "url": "http://169.254.169.254/latest", "content": "x", "score": 0.8},
        {"title": "ok", "url": "https://public.example.org/a", "content": "internal meta ok", "score": 0.7},
    ]})
    upstream.on("tavily", "/extract", tavily_extract)
    web.html("https://public.example.org/a", ARTICLE)
    out = await run(services, queries=[{"query": "internal meta ok", "providers": ["tavily"]}])
    reads = {s["url"]: s["read"] for s in out["sources"]}
    for url in ("http://10.20.30.40:8001/", "http://169.254.169.254/latest"):
        assert reads[url]["status"] == "error" and reads[url]["error"]["error"] == "URL_BLOCKED"
    assert reads["https://public.example.org/a"]["status"] == "ok"
    assert [b["urls"] for b in upstream.calls("tavily", "/extract")] == ["https://public.example.org/a"]


# ---- budget unit behaviour ------------------------------------------------------------------

def test_job_budget_first_refusal_stops_everything():
    t = [0.0]
    b = JobBudget(max_calls=3, max_reads=1, max_credits=2, max_seconds=10, clock=lambda: t[0])
    ticket = b.reserve_call("tavily", 1, "credit")
    b.settle(ticket, 1, "credit")
    with pytest.raises(JobBudgetRefused) as exc:
        b.reserve_call("tavily", 2, "credit")  # 1 + 2 > 2
    assert exc.value.limit == "max_credits" and b.stopped == "max_credits"
    with pytest.raises(JobBudgetRefused):
        b.reserve_call("bocha", 1, "request")  # stopped: no other provider either
    assert b.calls == 1 and not b.reserve_read()


def test_job_budget_deadline_and_check_without_claim():
    t = [0.0]
    b = JobBudget(max_calls=5, max_reads=5, max_credits=5, max_seconds=10, clock=lambda: t[0])
    assert b.check_call(2, "credit") == 2.0 and (b.calls, b.credits) == (0, 0.0)  # looked, nothing claimed
    assert b.check_call(1, "request") == 0.0
    t[0] = 11
    with pytest.raises(JobBudgetRefused) as exc:
        b.reserve_call("anysearch", 1, "request")
    assert exc.value.limit == "max_seconds"


async def test_budget_does_not_leak_into_ordinary_calls(services, upstream, research_web):
    research_web("j1")
    await run(services, queries=["j1"], budget={"max_calls": 1})
    # After the job: an ordinary search is not limited by any job budget.
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("search_web", {"query": "j1"})
    assert not res.is_error


# ---- not crowding out ordinary tools -------------------------------------------------------

async def test_research_keeps_provider_budget_headroom(make_services, upstream, research_web):
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "requests", "window": "day", "limit": 5}]

    services = make_services(mutate=tight)
    research_web("k1", "k2", "k3", "k4", "k5")
    out = await run(services, queries=["k1", "k2", "k3", "k4", "k5"], read="none")
    # 80 % of 5 = 4 Tavily calls for the job; the 5th query fell back to AnySearch.
    assert len(upstream.calls("tavily", "/search")) == 4
    assert out["status"] == "done"
    async with Client(build_mcp(services)) as client:  # the ordinary tool still gets the reserved slot
        res = await client.call_tool("search_web", {"query": "k1 fresh", "preferred_provider": "tavily"})
    assert not res.is_error and len(upstream.calls("tavily", "/search")) == 5


async def test_background_limiter_never_queues_ahead():
    t = [100.0]
    lim = RateLimiter("bocha", qps=2, max_wait=5, clock=lambda: t[0])  # 0.5 s interval
    await lim.acquire_background(1)  # idle: takes a slot at once
    assert lim.next_free == 100.5
    # An ordinary call arriving now waits at most one interval behind it.
    assert lim.reserve() == pytest.approx(0.5)
    # The next background call finds the limiter busy and gives up (fake clock never advances).
    from app.providers.base import ProviderError

    with pytest.raises(ProviderError) as exc:
        await lim.acquire_background(0)
    assert exc.value.code == "RATE_LIMITED" and "yields to ordinary calls" in exc.value.message


# ---- lifecycle ----------------------------------------------------------------------------

class GatedTransport(httpx2.AsyncBaseTransport):
    """Holds every request (or those whose body contains `needle`) until `open()`."""

    def __init__(self, inner, needle: str | None = None):
        self.inner = inner
        self.needle = needle.encode() if needle else None
        self.gate = anyio.Event()
        self.waiting = 0

    def open(self):
        self.gate.set()

    async def handle_async_request(self, request):
        if self.needle is None or self.needle in request.content:
            self.waiting += 1
            await self.gate.wait()
        return await self.inner.handle_async_request(request)


@pytest.fixture
def gated(settings, upstream, clock, web, research_web):
    transport = GatedTransport(upstream.transport)
    services = build_services(settings, search_config=make_search_config(), transport=transport, clock=clock,
                              web_transport=web.transport, resolver=web.resolve)
    return services, transport


async def wait_for(predicate, timeout=5.0):
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.01)


async def test_at_most_two_jobs_run_and_the_rest_queue(gated, research_web):
    services, transport = gated
    research_web("m1", "m2", "m3")
    ids = [await start(services, queries=[q], read="none") for q in ("m1", "m2", "m3")]
    await wait_for(lambda: transport.waiting == 2)
    states = [await services.research.status("c1", i) for i in ids]
    assert [s["status"] for s in states] == ["running", "running", "queued"]
    assert states[2]["queue_position"] == 1
    transport.open()
    await services.research.wait_idle()
    assert [(await services.research.status("c1", i))["status"] for i in ids] == ["done"] * 3


async def test_cancel_queued_and_running(gated, upstream, research_web):
    services, transport = gated
    research_web("n1", "n2", "n3")
    running = await start(services, queries=["n1", "n2"])
    other = await start(services, queries=["n3"])
    queued = await start(services, queries=["n3"])
    await wait_for(lambda: transport.waiting >= 2)
    q = await services.research.cancel("c1", queued)
    assert q["status"] == "cancelled" and q["stop_reason"] == "cancelled"
    r = await services.research.cancel("c1", running)
    assert r["status"] == "running" and r["cancel_requested"] and "in flight" in r["message"]
    transport.open()
    await services.research.wait_idle()
    final = await services.research.result("c1", running)
    assert final["status"] == "cancelled" and final["stop_reason"] == "cancelled" and final["partial"]
    # The in-flight searches finished and were booked; nothing new was sent after the cancel.
    assert final["ledger"]["calls_total"] == 2
    assert final["ledger"]["providers"]["tavily"]["by_operation"] == {"search": 2}
    assert (await services.research.status("c1", other))["status"] == "done"
    again = await services.research.cancel("c1", running)
    assert again["status"] == "cancelled" and "already finished" in again["message"]


async def test_cancel_between_claim_and_task_start_is_not_lost(services, upstream, research_web):
    """Round 7 (the round 5 review): a cancel that lands after `kick` has
    claimed the job (DB status running) but before its task has started (no
    budget registered yet) must still stop the job. Before the fix `_run` only
    looked at the snapshot taken at claim time, so the job ran to completion."""
    research_web("w1")
    engine = services.research
    real_run = engine._run
    gate = asyncio.Event()

    async def held_run(job):  # the task exists but has not reached `_run` yet
        await gate.wait()
        await real_run(job)

    engine._run = held_run
    job_id = await start(services, queries=["w1"])
    assert engine._tasks and not engine._budgets
    assert (await engine.status("c1", job_id))["status"] == "running"
    out = await engine.cancel("c1", job_id)
    assert out["cancel_requested"] and out["status"] == "running"
    gate.set()
    await engine.wait_idle()
    final = await engine.result("c1", job_id)
    assert final["status"] == "cancelled" and final["stop_reason"] == "cancelled"
    assert final["ledger"]["calls_total"] == 0 and provider_calls(upstream) == []


async def test_jobs_are_private_to_their_client(services, research_web):
    research_web("o1")
    job_id = await start(services, "alice", queries=["o1"], read="none")
    await services.research.wait_idle()
    from app.research.engine import JobNotFound

    for call in (services.research.status, services.research.result, services.research.cancel):
        with pytest.raises(JobNotFound):
            await call("bob", job_id)
    assert (await services.research.status("alice", job_id))["status"] == "done"


async def test_restart_fails_running_and_resumes_queued(gated, settings, clock, upstream, web, research_web):
    services, transport = gated
    research_web("p1", "p2", "p3")
    a = await start(services, queries=["p1"])
    b = await start(services, queries=["p2"])
    c = await start(services, queries=["p3"])
    await wait_for(lambda: transport.waiting == 2)
    # Simulate a crash: the old process's tasks vanish without finishing (and start nothing new).
    services.research._closing = True
    for task in list(services.research._tasks.values()):
        task.cancel()
    await anyio.sleep(0.05)
    with services.db.connection() as conn:  # a hard crash would have left them running
        conn.execute("UPDATE research_jobs SET status = 'running', finished_at = NULL WHERE job_id IN (?, ?)", (a, b))
    fresh = build_services(settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                           web_transport=web.transport, resolver=web.resolve)
    assert fresh.research.recover() == 2
    for job_id in (a, b):
        st = await fresh.research.result("c1", job_id)
        assert st["status"] == "failed" and st["error"]["error"] == "INTERRUPTED" and st["ready"]
    assert (await fresh.research.status("c1", c))["status"] == "queued"
    fresh.research.kick()
    await fresh.research.wait_idle()
    assert (await fresh.research.status("c1", c))["status"] == "done"


async def test_retention_purges_after_seven_days(services, clock, research_web):
    research_web("q1")
    out = await run(services, queries=["q1"])
    assert out["expires_at"] == (clock.now + timedelta(days=7)).isoformat(timespec="seconds")
    clock.advance(days=7, seconds=1)
    assert services.research.store.purge_expired(clock.now) == 1
    with services.db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_sources").fetchone()[0] == 0
    from app.research.engine import JobNotFound

    with pytest.raises(JobNotFound):
        await services.research.status("c1", out["job_id"])


async def test_result_is_paged_by_content_size(make_services, upstream, research_web):
    services = make_services(mutate=lambda raw: raw.setdefault("research", {}).update(page_chars=1000))
    research_web("r1")
    job_id = await start(services, queries=["r1"])
    await services.research.wait_idle()
    pages, cursor = [], None
    while True:
        page = await services.research.result("c1", job_id, cursor=cursor)
        pages.append(page)
        cursor = page["page"]["next_cursor"]
        if cursor is None:
            break
    assert [len(p["sources"]) for p in pages] == [1, 1, 1]  # each page ~1,160 chars > 1,000 alone
    assert [p["sources"][0]["seq"] for p in pages] == [0, 1, 2]
    lean = await services.research.result("c1", job_id, include_content=False)
    assert len(lean["sources"]) == 3 and "content" not in lean["sources"][0]["read"]
    with pytest.raises(ResearchInvalid):
        await services.research.result("c1", job_id, cursor="abc")


async def test_result_before_done_is_not_an_error(gated, research_web):
    services, transport = gated
    research_web("s1")
    job_id = await start(services, queries=["s1"])
    await wait_for(lambda: transport.waiting == 1)
    out = await services.research.result("c1", job_id)
    assert out["ready"] is False and out["status"] == "running"
    transport.open()
    await services.research.wait_idle()


async def test_shutdown_stops_running_jobs(gated, research_web):
    services, transport = gated
    research_web("t1", "t2")
    job_id = await start(services, queries=["t1", "t2", "t3"])
    await wait_for(lambda: transport.waiting == 3)  # job_concurrency 4: all three queries in flight
    transport.open()
    await services.research.shutdown(grace=5)
    st = await services.research.status("c1", job_id)
    assert st["status"] in ("failed", "done")
    if st["status"] == "failed":
        assert st["error"]["error"] == "SERVER_SHUTDOWN"


# ---- the MCP tools ----------------------------------------------------------------------------

def _payload(result):
    text = result.content[0].text
    return json.loads(text[text.index("{"):])


async def test_tools_end_to_end(services, upstream, research_web):
    research_web("u1", "u2")
    async with Client(build_mcp(services)) as client:
        started = _payload(await client.call_tool(
            "research_start", {"queries": ["u1", {"query": "u2", "read": "none"}], "budget": {"max_calls": 10}}))
        assert started["status"] in ("queued", "running") and started["job_id"].startswith("rj_")
        await services.research.wait_idle()
        status = _payload(await client.call_tool("research_status", {"job_id": started["job_id"]}))
        assert status["status"] == "done" and status["budget"]["max_calls"] == 10
        result = _payload(await client.call_tool("research_result", {"job_id": started["job_id"]}))
        assert result["tool"] == "research_result" and len(result["sources"]) == 6
        cancel = _payload(await client.call_tool("research_cancel", {"job_id": started["job_id"]}))
        assert "already finished" in cancel["message"]
        bad = await client.call_tool("research_start", {"queries": ["a"], "topic": "b"})
        assert bad.is_error and _payload(bad)["error"] == "INVALID_ARGUMENT"
    rows = services.usage.recent(limit=20)
    starts = [r["quota_units"] for r in rows if r["tool"] == "research_start"]
    assert starts == [1, 22]  # newest first: the invalid call, then 2 queries + max_reads 20
    assert {r["quota_units"] for r in rows if r["tool"] in ("research_status", "research_result")} == {0}
    assert [r["status"] for r in rows if r["tool"] == "research_job"] == ["ok"]


async def test_start_respects_token_quota(services, registry, upstream, research_web):
    registry.create("unknown", owner_name="o", device_label="d", daily_quota=10)
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("research_start", {"queries": ["v1"]})  # 1 + 20 > 10
        assert res.is_error and _payload(res)["error"] == "QUOTA_EXCEEDED"
        ok = await client.call_tool("research_start", {"queries": ["v1"], "max_reads": 3})
        assert not ok.is_error
    await services.research.wait_idle()


def test_engine_has_no_model_client():
    """Work order: no server-side LLM. No module of the app imports a model SDK."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "app"
    pattern = re.compile(r"^\s*(?:import|from)\s+(openai|anthropic|google\.generativeai|litellm|langchain\w*|"
                         r"transformers|ollama|mistralai|cohere)\b", re.MULTILINE)
    hits = [str(p) for p in root.rglob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
    assert hits == []


def test_bind_budget_is_task_local():
    bind_budget(None)
    from app.research.budget import active_budget

    assert active_budget() is None


async def test_cli_research_list_and_purge(services, settings, clock, research_web, monkeypatch, capsys):
    research_web("w1")
    out = await run(services, queries=["w1"], read="none")
    from app import cli

    monkeypatch.setattr(cli, "_services", lambda: services)
    assert cli.main(["research", "list"]) == 0
    listed = capsys.readouterr().out
    assert out["job_id"] in listed and "done" in listed and "completed" in listed
    clock.advance(days=8)
    assert cli.main(["research", "purge"]) == 0
    assert "deleted 1" in capsys.readouterr().out


async def test_metadata_only_result_does_not_read_content_columns(services, research_web, monkeypatch):
    research_web("lean-results")
    completed = await run(services, queries=[{"query": "lean-results", "providers": ["tavily"]}])
    assert completed["status"] == "done" and len(completed["sources"]) == 3
    job_id = completed["job_id"]
    connection = services.db.connection
    watched = []

    def authorize(action, table, column, *_):
        if action == sqlite3.SQLITE_READ and table == "research_sources" and column in ("content", "content_chars"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    @contextmanager
    def metadata_connection():
        # Each thread keeps its connection: the guard goes on for one use of it
        # and comes off again on the same thread.
        with connection() as conn:
            conn.set_authorizer(authorize)
            watched.append(conn)
            try:
                yield conn
            finally:
                conn.set_authorizer(None)

    monkeypatch.setattr(services.db, "connection", metadata_connection)
    lean = await services.research.result("c1", job_id, include_content=False)
    assert watched
    assert lean["page"]["next_cursor"] is None
    assert len(lean["sources"]) == len(completed["sources"])
    assert all("content" not in source.get("read", {}) for source in lean["sources"])
    with pytest.raises(sqlite3.DatabaseError):  # the guard works: reading content is refused
        await services.research.result("c1", job_id, include_content=True)
    monkeypatch.setattr(services.db, "connection", connection)
    full = await services.research.result("c1", job_id, include_content=True)
    assert [source["read"]["content"] for source in full["sources"]] == [
        source["read"]["content"] for source in completed["sources"]
    ]


# ---- 0.12.0 --------------------------------------------------------------------------------

def test_only_true_duplicates_are_dropped(services):
    """Two queries differing in time_range or max_results are different provider
    requests; they used to be dropped as duplicates of the first, silently."""
    _mode, plans, _limits, _options = plan(services, queries=[
        {"query": "llm news", "time_range": "day"},
        {"query": "llm news", "time_range": "year"},
        {"query": "llm news", "max_results": 20},
        {"query": "llm news", "time_range": "day", "read": "advanced", "read_top": 5},  # same search as the first
        {"query": "llm news", "time_range": "day", "read": "none"},
    ])
    assert [(p.index, p.time_range, p.max_results) for p in plans] == [(0, "day", 10), (1, "year", 10), (2, None, 20)]
    assert (plans[0].read, plans[0].read_top) == ("advanced", 5)  # the stronger read setting of the two


def half_emoji(_request, body):
    if body["query"] == "bad":  # valid JSON; the snippet ends in a lone UTF-16 high surrogate
        raw = ('{"results": [{"title": "emoji cut", "url": "https://bad.example.org/p1", '
               '"content": "great news \\ud83d", "score": 0.8}]}')
        return httpx2.Response(200, content=raw.encode(), headers={"content-type": "application/json"})
    return tavily_by_query(_request, body)


async def test_half_an_emoji_in_one_answer_does_not_fail_the_job(services, upstream):
    upstream.on_search("tavily", half_emoji)
    out = await run(services, queries=["good1", "good2", "bad"], read="none")
    assert out["status"] == "done" and [q["status"] for q in out["queries"]] == ["ok"] * 3
    assert "great news \ufffd" in [s["snippet"] for s in out["sources"]]
    assert {s["query"] for s in out["sources"]} == {"good1", "good2", "bad"}


async def test_one_query_failing_unexpectedly_is_that_querys_error(services, upstream, monkeypatch):
    upstream.on_search("tavily", tavily_by_query)
    real = services.search.router.search

    async def search(route, req, **kwargs):
        if req.query == "boom":
            raise RuntimeError("adapter bug")
        return await real(route, req, **kwargs)

    monkeypatch.setattr(services.search.router, "search", search)
    out = await run(services, queries=["fine1", "boom", "fine2"], read="none")
    assert out["status"] == "done" and len(out["sources"]) == 6
    assert [q["status"] for q in out["queries"]] == ["ok", "error", "ok"]
    assert out["queries"][1]["error"]["error"] == "INTERNAL_ERROR"


async def test_a_call_refused_locally_does_not_use_up_the_job(make_services, upstream, monkeypatch):
    """The job's ticket was taken before the provider's own budget was checked
    (a thread hop). While that check ran, the ticket counted: a second call of
    the job met "max_calls reached" and stopped the job -- with nothing sent."""
    import time

    from app.providers.base import SearchRequest

    def tight(raw):  # research may use 80 % of 1 request a day = none
        raw["providers"]["tavily"]["budgets"] = [{"metric": "requests", "window": "day", "limit": 1}]

    services = make_services(mutate=tight)
    real = services.usage.reserve_upstream

    def slow_reserve(**kw):  # widen the window that exists anyway
        if kw["provider"] == "tavily":
            time.sleep(0.2)
        return real(**kw)

    monkeypatch.setattr(services.usage, "reserve_upstream", slow_reserve)
    budget = JobBudget(max_calls=1, max_reads=5, max_credits=10, max_seconds=60, provider_budget_factor=0.8)
    bind_budget(budget)
    outcome = {}

    async def call(name, delay):
        await anyio.sleep(delay)
        try:
            await services.search.gateway.search(name, SearchRequest(query="pgvector"), usage_id=None, client_id="c1")
            outcome[name] = "ok"
        except Exception as exc:
            outcome[name] = exc.code

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(call, "tavily", 0)
            tg.start_soon(call, "anysearch", 0.05)
    finally:
        bind_budget(None)
    assert outcome == {"tavily": "BUDGET_EXHAUSTED", "anysearch": "ok"}
    assert budget.calls == 1 and budget.stopped is None
    assert [p for p, *_ in upstream.requests] == ["anysearch"]


async def test_a_job_refusal_takes_its_budget_row_back(services, upstream):
    """The provider's budget row is written first now; when the job then refuses
    the call, the row goes -- nothing was sent, nothing may stay counted."""
    from app.providers.base import ProviderError, SearchRequest

    budget = JobBudget(max_calls=1, max_reads=5, max_credits=10, max_seconds=60)
    bind_budget(budget)
    try:
        await services.search.gateway.search("tavily", SearchRequest(query="one"), usage_id=None, client_id="c1")
        with pytest.raises(ProviderError) as e:
            await services.search.gateway.search("tavily", SearchRequest(query="two"), usage_id=None, client_id="c1")
    finally:
        bind_budget(None)
    assert e.value.code == "BUDGET_EXHAUSTED" and budget.stopped == "max_calls"
    with services.db.connection() as conn:
        rows = [tuple(r) for r in conn.execute("SELECT status, billed_units FROM usage_upstream")]
    assert rows == [("ok", 1.0)] and len(upstream.requests) == 1


async def test_retried_requests_count_as_calls_of_the_job(services, upstream):
    """max_calls and the ledger are about requests really sent; the retry on 503
    was made inside the adapter, where neither saw it (max_calls 2, 4 requests)."""
    def busy(_request, _body):
        return httpx2.Response(503, json={}, headers={"retry-after": "0"})

    upstream.on_search("tavily", busy)
    upstream.on_search("anysearch", busy)
    out = await run(services, queries=["r1"], read="none", budget={"max_calls": 2})
    assert len(upstream.requests) == 2 == out["budget"]["calls_used"] == out["ledger"]["calls_total"]
    assert out["budget_limit"] == "max_calls"


async def test_max_credits_zero_means_no_credit_billed_calls(services, upstream, research_web):
    """It used to stop the job at the first Tavily attempt: nothing sent, quota charged."""
    research_web("z1")
    out = await run(services, queries=["z1"], budget={"max_credits": 0})
    assert out["status"] == "done" and out["stop_reason"] == "completed" and out["sources"]
    assert "tavily" not in {p for p, *_ in upstream.requests} and upstream.requests
    assert out["budget"]["credits_used"] == 0
    assert out["queries"][0]["providers_called"][0]["error"]["code"] == "BUDGET_EXHAUSTED"


async def test_results_of_finished_queries_survive_a_cut_in_the_search_phase(settings, upstream, clock, web, research_web):
    research_web("fast1", "fast2", "slowq")
    transport = GatedTransport(upstream.transport, "slowq")
    services = build_services(settings, search_config=make_search_config(), transport=transport, clock=clock,
                              web_transport=web.transport, resolver=web.resolve)
    job = await start(services, queries=["fast1", "fast2", "slowq"])
    await wait_for(lambda: transport.waiting == 1)
    await wait_for(lambda: len(upstream.calls("tavily", "/search")) == 2)  # fast1 / fast2 answered
    await anyio.sleep(0.1)
    await services.research.shutdown(grace=0.2)  # the slow call outlives the grace period
    out = await services.research.result("c1", job)
    assert out["status"] == "failed" and out["error"]["error"] == "SERVER_SHUTDOWN"
    assert [(q["status"], q["result_count"]) for q in out["queries"]] == [("ok", 3), ("ok", 3), ("error", 0)]
    assert out["queries"][2]["error"]["error"] == "INTERRUPTED"
    assert len(out["sources"]) == 6 == out["page"]["total_sources"]  # "evidence gathered so far is kept"


async def test_copies_read_after_a_job_stop_are_not_shared(settings, upstream, clock, web, research_web):
    """A stopped job's reads fall to the local tier (its provider calls are
    refused). Those copies were cached: for an hour every client got the
    local-tier text and the job's refusals for that URL."""
    research_web("d1")
    webgate = GatedTransport(web.transport)  # holds the local probe of every page
    services = build_services(settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                              web_transport=webgate, resolver=web.resolve)
    job = await start(services, "alice", queries=["d1"])
    await wait_for(lambda: webgate.waiting == 3)  # three reads started; none has asked a provider yet
    await services.research.cancel("alice", job)
    webgate.open()
    await services.research.wait_idle()
    out = await services.research.result("alice", job)
    assert out["status"] == "cancelled"
    assert {s["read"]["extraction"]["tier"] for s in out["sources"] if s["read"]} <= {"local"}
    other = await services.reader.read(result_urls("d1")[0], usage_id=None, client_id="bob")
    assert other.payload["cache_hit"] is False and other.payload["extraction"]["tier"] == "tavily"


async def test_cancel_wins_over_a_limit_the_job_already_stopped_on(gated, research_web):
    services, transport = gated
    research_web("c1q", "c2q")
    job = await start(services, queries=["c1q", "c2q"], read="none", budget={"max_calls": 1})
    await wait_for(lambda: transport.waiting == 1)  # query 1 in flight; query 2 refused: stopped on max_calls
    await anyio.sleep(0.05)
    reply = await services.research.cancel("c1", job)
    assert "status becomes cancelled" in reply["message"]
    transport.open()
    await services.research.wait_idle()
    out = await services.research.status("c1", job)
    assert (out["status"], out["stop_reason"]) == ("cancelled", "cancelled")


async def test_live_reads_done_counts_finished_reads(settings, upstream, clock, web, research_web):
    research_web("n1")
    transport = GatedTransport(upstream.transport, "extract_depth")  # holds Tavily Extract only
    services = build_services(settings, search_config=make_search_config(), transport=transport, clock=clock,
                              web_transport=web.transport, resolver=web.resolve)
    job = await start(services, queries=["n1"])
    await wait_for(lambda: transport.waiting == 3)
    live = await services.research.status("c1", job)
    assert live["progress"]["reads_done"] == 0 and live["budget"]["reads_used"] == 3  # claimed, none finished
    transport.open()
    await services.research.wait_idle()
    assert (await services.research.status("c1", job))["progress"]["reads_done"] == 3


async def test_housekeeping_removes_expired_jobs_on_a_quiet_server(services, clock, research_web):
    """Expired jobs were only purged when another job was submitted or finished."""
    from app.research.engine import JobNotFound

    research_web("q1")
    out = await run(services, queries=["q1"])
    clock.advance(days=30)
    assert services.maintenance.run_once()["research"] == {"removed": 1}
    with pytest.raises(JobNotFound):
        await services.research.result("c1", out["job_id"])
