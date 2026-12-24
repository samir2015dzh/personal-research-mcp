"""Concurrency round (0.10.0): what runs at the same time, and what is merged.

- research fan-out (topic mode, or `providers` listed): the providers are asked
  at the same time; attempts, notes and merge order stay in list order;
- search_multi: all five queries in flight at once (concurrency 5);
- identical searches in flight together are merged into one upstream call;
- SQLite write transactions of one process take turns on one lock per file;
- GitHub: independent requests of one tool call run a few at a time;
- read_url: page metadata comes from a metadata-only pass, run while the
  provider tiers work.
"""

from __future__ import annotations

import dataclasses
import threading
from pathlib import Path

import anyio
import httpx2
import pytest

from app.github.service import gather_limited
from app.providers.base import SearchRequest
from app.reader import extract as ex
from app.research.budget import JobBudget, bind_budget
from app.services.database import Database
from tests.conftest import HOSTS, WEB_DATA
from tests.unit.test_research import run as run_job

pytestmark = pytest.mark.anyio


class SlowUpstream(httpx2.AsyncBaseTransport):
    """Delays each provider request (per provider) and records how many were in flight."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, delays: dict[str, float], default: float = 0.0):
        self.inner = inner
        self.delays = delays
        self.default = default
        self.in_flight = 0
        self.peak = 0
        self.finished: list[str] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        provider = HOSTS.get(request.url.host, request.url.host)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await anyio.sleep(self.delays.get(provider, self.default))
            return await self.inner.handle_async_request(request)
        finally:
            self.in_flight -= 1
            self.finished.append(provider)


@pytest.fixture
def slow(upstream):
    def install(delays: dict[str, float] | None = None, default: float = 0.0) -> SlowUpstream:
        transport = SlowUpstream(upstream.transport, delays or {}, default)
        upstream.transport = transport  # make_services reads it when it builds the services
        return transport

    return install


def upstream_rows(services):
    with services.db.connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM usage_upstream ORDER BY id")]


# ---- research fan-out ---------------------------------------------------------------------

async def test_fanout_asks_every_provider_at_once_and_reports_in_list_order(make_services, upstream, slow):
    # Finishing order is the reverse of the list: bocha first, tavily last.
    transport = slow({"tavily": 0.3, "anysearch": 0.2, "bocha": 0.05})
    services = make_services()
    started = anyio.current_time()
    out = await services.search.router.fanout(["tavily", "anysearch", "bocha"], SearchRequest("python asyncio"))
    elapsed = anyio.current_time() - started
    assert transport.peak == 3 and transport.finished == ["bocha", "anysearch", "tavily"]
    assert elapsed < 0.3 + 0.2  # at the same time, not 0.55 s one after another
    assert [a.provider for a in out.attempts] == ["tavily", "anysearch", "bocha"]
    assert all(a.role == "fanout" and a.ok for a in out.attempts)
    assert {r.provider for r in out.results} == {"tavily", "anysearch", "bocha"}


async def test_fanout_failures_stay_per_provider(make_services, upstream, slow):
    slow({"tavily": 0.05})
    upstream.on_search("anysearch", httpx2.Response(500, json={"error": "boom"}))
    services = make_services()
    out = await services.search.router.fanout(["tavily", "anysearch", "bocha"], SearchRequest("python asyncio"))
    assert [(a.provider, a.ok) for a in out.attempts] == [("tavily", True), ("anysearch", False), ("bocha", True)]
    assert {r.provider for r in out.results} == {"tavily", "bocha"}


async def test_topic_job_queries_count_once_against_job_concurrency(make_services, upstream, slow, web):
    transport = slow(default=0.1)
    services = make_services()
    assert services.research.config.job_concurrency == 4
    out = await run_job(services, topic="python asyncio", read="none")
    assert out["status"] == "done"
    assert [p["provider"] for p in out["queries"][0]["providers_called"]] == ["tavily", "anysearch", "bocha"]
    assert transport.peak == 3  # one topic query: its three providers in flight together


# ---- search_multi -----------------------------------------------------------------------

async def test_search_multi_runs_all_five_queries_at_once(make_services, upstream, slow):
    transport = slow(default=0.1)
    services = make_services()
    assert services.search.config.multi_concurrency == 5
    requests = [SearchRequest(f"python asyncio taskgroup {i}") for i in range(5)]
    out = await services.search.search_many("general", requests, allow_fallback=False)
    assert len(out) == 5 and transport.peak == 5


# ---- identical searches in flight are merged ----------------------------------------------

async def test_identical_searches_in_flight_make_one_upstream_call(make_services, upstream, slow):
    slow({"tavily": 0.2})
    services = make_services()
    gateway = services.search.gateway
    outs: list = [None] * 5

    async def one(i: int) -> None:
        outs[i] = await gateway.search("tavily", SearchRequest("python asyncio taskgroup"), usage_id=None,
                                       client_id=f"device-{i}")

    async with anyio.create_task_group() as tg:
        for i in range(5):
            tg.start_soon(one, i)
    assert len(upstream.calls("tavily")) == 1
    assert sorted(o.cache_hit for o in outs) == [False, True, True, True, True]
    assert all(len(o.result.results) == 5 for o in outs)
    # Each waiter gets its own result objects (callers annotate them while merging).
    assert len({id(o.result.results[0]) for o in outs}) == 5
    rows = upstream_rows(services)
    assert sorted((r["cache_hit"], r["billed_units"]) for r in rows) == [(0, 1.0)] + [(1, 0.0)] * 4
    assert gateway._flights == {}


async def test_a_failed_call_is_not_handed_to_the_callers_waiting_on_it(make_services, upstream, slow):
    slow({"tavily": 0.1})
    answers = iter([httpx2.Response(400, json={"error": "bad"})])

    def first_fails(request, body):
        return next(answers, "tavily_search.json")

    upstream.on_search("tavily", first_fails)
    services = make_services()
    gateway = services.search.gateway
    results: list = []

    async def one() -> None:
        try:
            results.append(await gateway.search("tavily", SearchRequest("python asyncio"), usage_id=None,
                                                client_id="c"))
        except Exception as exc:  # the first caller's own failure
            results.append(exc)

    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(one)
    failures = [r for r in results if isinstance(r, Exception)]
    answered = [r for r in results if not isinstance(r, Exception)]
    assert len(failures) == 1  # only the caller whose call failed
    assert len(answered) == 2 and len(upstream.calls("tavily")) == 2  # one waiter called again, one waited on it


async def test_an_ordinary_call_does_not_wait_on_a_research_jobs_call(make_services, upstream, slow):
    slow({"tavily": 0.2})
    services = make_services()
    gateway = services.search.gateway
    req = SearchRequest("python asyncio")

    async def job_call() -> None:
        bind_budget(JobBudget(max_calls=5, max_reads=0, max_credits=5, max_seconds=60))
        await gateway.search("tavily", req, usage_id=None, client_id="job")

    async def ordinary_calls() -> None:
        await anyio.sleep(0.05)  # the job's call is in flight
        async with anyio.create_task_group() as inner:
            for _ in range(3):
                inner.start_soon(lambda: gateway.search("tavily", req, usage_id=None, client_id="device"))

    async with anyio.create_task_group() as tg:
        tg.start_soon(job_call)
        tg.start_soon(ordinary_calls)
    # The job's call, plus one for the three ordinary ones (merged among themselves).
    assert len(upstream.calls("tavily")) == 2


# ---- SQLite write lock ------------------------------------------------------------------

def test_write_transactions_share_one_lock_per_file(tmp_path: Path):
    a, b = Database(tmp_path / "x.db"), Database(tmp_path / "x.db")
    other = Database(tmp_path / "y.db")
    assert a._write_lock is b._write_lock and a._write_lock is not other._write_lock
    a.migrate()
    errors: list[Exception] = []

    def writer(n: int) -> None:
        try:
            for i in range(20):
                with (a if n % 2 else b).transaction() as conn:
                    conn.execute("INSERT INTO rate_limit_hits (client_id, minute, hits) VALUES (?, ?, 1)",
                                 (f"c{n}", str(i)))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with a.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM rate_limit_hits").fetchone()[0] == 160


# ---- GitHub: a few requests at a time -----------------------------------------------------

async def test_gather_limited_keeps_order_limit_and_the_first_error():
    in_flight = peak = 0

    async def call(i: int, fail: bool = False) -> int:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await anyio.sleep(0.01 * (5 - i))
        in_flight -= 1
        if fail:
            raise ValueError(f"failed {i}")
        return i

    assert await gather_limited([lambda i=i: call(i) for i in range(5)], limit=3) == [0, 1, 2, 3, 4]
    assert peak == 3
    with pytest.raises(ValueError, match="failed 1"):  # first in call order, unwrapped
        await gather_limited([lambda i=i: call(i, fail=i in (1, 3)) for i in range(5)])


# ---- read_url page metadata -------------------------------------------------------------

@pytest.mark.parametrize(("name", "charset"), [("article.html", "utf-8"), ("news_zh_gbk.html", None),
                                               ("login.html", "utf-8"), ("spa_shell.html", "utf-8")])
def test_metadata_only_pass_matches_the_full_extraction(name, charset):
    body = (WEB_DATA / name).read_bytes()
    url = "https://docs.example.org/page"
    full = ex.extract_html(body, charset, url)
    meta = ex.extract_html_metadata(body, charset, url)
    assert (meta.title, meta.published_at, meta.metadata) == (full.title, full.published_at, full.metadata)


async def test_provider_read_takes_metadata_without_a_second_full_extraction(services, upstream, web, monkeypatch):
    web.html("https://docs.example.org/asyncio", (WEB_DATA / "article.html").read_text(encoding="utf-8"))

    def no_full_extraction(*_a):
        raise AssertionError("the provider tier answered: no main-content extraction needed")

    monkeypatch.setattr(ex, "extract_html", no_full_extraction)
    p = (await services.reader.read("https://docs.example.org/asyncio", include_metadata=True)).payload
    assert p["extraction"]["tier"] == "tavily"
    assert p["title"] == "asyncio.TaskGroup explained" and p["published_at"] == "2025-09-18T15:19:00Z"


async def test_a_metadata_failure_does_not_fail_a_paid_read(services, upstream, web, monkeypatch):
    web.html("https://docs.example.org/asyncio", (WEB_DATA / "article.html").read_text(encoding="utf-8"))

    def broken(*_a):
        raise RuntimeError("metadata parser bug")

    monkeypatch.setattr(ex, "extract_html_metadata", broken)
    p = (await services.reader.read("https://docs.example.org/asyncio")).payload
    assert p["extraction"]["tier"] == "tavily" and p["content"] and p["title"] is None



# ---- 0.11.0: identical read_url calls in flight are merged, like identical searches -----

PAGE = "https://docs.example.org/guide"


def _article(web) -> None:
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))


async def test_identical_reads_in_flight_walk_the_chain_once(make_services, upstream, web, slow):
    slow({"tavily": 0.2})
    _article(web)
    services = make_services()
    outs: list = [None] * 4

    async def one(i: int) -> None:
        outs[i] = await services.reader.read(PAGE, client_id=f"device-{i}")

    async with anyio.create_task_group() as tg:
        for i in range(4):
            tg.start_soon(one, i)
    assert len(upstream.calls("tavily")) == 1  # one paid Extract, not four
    assert len(web.requests) == 1  # one probe
    assert sorted(o.cache_hit for o in outs) == [False, True, True, True]
    assert len({o.payload["content"] for o in outs}) == 1 and outs[0].payload["content"]
    assert all(o.payload["url"] == PAGE for o in outs)
    rows = upstream_rows(services)
    assert sorted((r["provider"], r["cache_hit"], r["billed_units"]) for r in rows) == [
        ("reader", 1, 0.0)] * 3 + [("tavily", 0, 1.0)]
    assert services.reader._flights == {}


async def test_identical_reads_are_merged_even_with_the_page_cache_off(make_services, upstream, web, slow):
    slow({"tavily": 0.2})
    _article(web)
    services = make_services()
    services.reader.cache = type(services.reader.cache)(services.db, ttl_seconds=0, max_entries=0)
    outs: list = []

    async def one() -> None:
        outs.append(await services.reader.read(PAGE))

    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(one)
    assert len(upstream.calls("tavily")) == 1 and sorted(o.cache_hit for o in outs) == [False, True, True]
    await services.reader.read(PAGE)  # nothing in flight and no cache: a real read again
    assert len(upstream.calls("tavily")) == 2


async def test_a_failed_read_is_not_handed_to_the_readers_waiting_on_it(make_services, upstream, web, slow):
    """The first read fails on every tier. The waiters are not handed its
    exception: each looks again, and finds the failure remembered (every
    provider tier was really called), so the chain is still walked only once."""
    from app.reader.service import ReadFailed

    slow(default=0.05)
    hits = iter([None])

    def page(request):
        if next(hits, "ok") is None:
            raise httpx2.ConnectError("refused")
        return httpx2.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                               content=(WEB_DATA / "article.html").read_bytes())

    web.site("docs.example.org")
    web.page(PAGE, page)
    for name, path in (("tavily", "/extract"), ("deepseek", "/v1/tools/fetch"), ("anysearch", "/v1/extract")):
        upstream.on(name, path, httpx2.Response(500, json={}))
    services = make_services()
    results: list = []

    async def one() -> None:
        try:
            results.append(await services.reader.read(PAGE))
        except ReadFailed as exc:
            results.append(exc)

    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(one)
    assert services.reader._flights == {}
    assert len(results) == 3 and all(isinstance(r, ReadFailed) for r in results)
    assert sorted(bool(r.payload.get("cache_hit")) for r in results) == [False, True, True]
    assert len(upstream.calls("tavily")) == 1 and len(web.requests) == 1


async def test_a_reader_waits_only_once_when_failures_are_not_remembered(make_services, upstream, web, slow):
    from app.reader.service import ReadFailed

    slow(default=0.05)
    web.html(PAGE, "<h1>Service Unavailable</h1>", status=503)
    for name, path in (("tavily", "/extract"), ("deepseek", "/v1/tools/fetch"), ("anysearch", "/v1/extract")):
        upstream.on(name, path, httpx2.Response(500, json={}))
    services = make_services()
    services.reader.config = dataclasses.replace(services.reader.config, failure_cache_ttl_seconds=0)
    results: list = []

    async def one() -> None:
        try:
            await services.reader.read(PAGE)
        except ReadFailed as exc:
            results.append(exc)

    async with anyio.create_task_group() as tg:
        for _ in range(4):
            tg.start_soon(one)
    # The first reads; the other three wait for it once, then each reads for itself
    # (in parallel, not queued one behind the other): 4 walks, as before the merge.
    assert len(results) == 4 and not any(r.payload.get("cache_hit") for r in results)
    assert len(upstream.calls("tavily")) == 4 and services.reader._flights == {}


async def test_an_ordinary_read_does_not_wait_on_a_research_jobs_read(make_services, upstream, web, slow):
    slow({"tavily": 0.3})
    _article(web)
    services = make_services()
    order: list[str] = []

    async def job_read() -> None:
        bind_budget(JobBudget(max_calls=5, max_reads=5, max_credits=10, max_seconds=60))
        try:
            await services.reader.read(PAGE)
        finally:
            bind_budget(None)
        order.append("job")

    async def ordinary_read() -> None:
        await anyio.sleep(0.05)  # the job's read is in flight by now
        out = await services.reader.read(PAGE)
        order.append("ordinary")
        assert out.cache_hit is False  # it read for itself instead of queueing behind the job

    async with anyio.create_task_group() as tg:
        tg.start_soon(job_read)
        tg.start_soon(ordinary_read)
    assert len(upstream.calls("tavily")) == 2 and services.reader._flights == {}
