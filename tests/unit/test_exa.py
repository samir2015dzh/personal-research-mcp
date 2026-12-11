"""Round 8: Exa as an on-demand supplementary provider.

Acceptance list of the work order: search parsing, /contents, error mapping,
refusal without a key, refusal at the monthly cap; usage_upstream rows with
Exa's dollar cost (never Tavily credits); and the defaults of the original
four providers left untouched (routes, cascade, topic fan-out, read chain).
Round 9 dropped DeepSeek from the topic fan-out; the assertions below follow it."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

import anyio
import httpx2
import pytest
from cryptography.fernet import Fernet
from mcp import Client

from app.admin.secrets import SecretStore
from app.config import ConfigError
from app.main import build_mcp
from app.providers import DEFAULT_PROVIDER_NAMES, PROVIDER_NAMES
from app.providers.base import ErrorCode, ProviderError, SearchRequest
from app.providers.exa import ExaProvider
from app.research.engine import plan_job
from app.services.container import build_services
from tests.conftest import WEB_DATA, make_search_config

pytestmark = pytest.mark.anyio

EXA_KEY = "exa-test-key-0000"
PAGE = "https://docs.python.org/3/library/asyncio-task.html"


def exa_on(services, key: str = EXA_KEY) -> None:
    """What the admin WebUI does when the owner saves the Exa key."""
    services.search.apply_override("exa", api_key=key, base_url=None)


def rows(services, provider: str | None = "exa") -> list[dict]:
    with services.db.connection() as conn:
        q = "SELECT * FROM usage_upstream" + (" WHERE provider = ?" if provider else "") + " ORDER BY id"
        return [dict(r) for r in conn.execute(q, (provider,) if provider else ())]


def exa_requests(upstream) -> list[tuple[str, dict | None, httpx2.Request]]:
    return [(path, body, req) for p, path, body, req in upstream.requests if p == "exa"]


# ---- payload ----------------------------------------------------------------------------

def test_search_payload_maps_the_unified_request():
    p = ExaProvider(make_search_config().providers["exa"].settings)
    payload, notes = p.build_payload(
        SearchRequest(query="python taskgroup", max_results=20, time_range="week", include_domains=("python.org",),
                      exclude_domains=("example.com",), language="zh", country="cn", search_depth="advanced"),
        now=datetime(2026, 11, 16, 12, 0, tzinfo=UTC),
    )
    assert payload == {
        "query": "python taskgroup", "type": "auto", "numResults": 10, "contents": {"highlights": True},
        "startPublishedDate": "2026-11-09T12:00:00.000Z", "includeDomains": ["python.org"],
        "excludeDomains": ["example.com"], "userLocation": "CN",
    }
    assert any("capped at 10" in n for n in notes) and any("language ignored" in n for n in notes)
    assert any("search_depth" in n for n in notes)
    full, _ = p.build_payload(SearchRequest(query="q", include_content=True))
    assert full["contents"] == {"highlights": True, "text": {"maxCharacters": 100000}}


def test_search_type_config():
    assert make_search_config().providers["exa"].settings.search_type == "auto"
    lite = make_search_config(mutate=lambda raw: raw["providers"]["exa"].update(search_type="lite"))
    assert ExaProvider(lite.providers["exa"].settings).build_payload(SearchRequest(query="q"))[0]["type"] == "lite"
    for bad in ("neural", "deep", "deep-reasoning"):  # neural no longer exists; deep types synthesise
        with pytest.raises(ConfigError, match="search_type"):
            make_search_config(mutate=lambda raw, b=bad: raw["providers"]["exa"].update(search_type=b))
    with pytest.raises(ConfigError, match="not supported for tavily"):
        make_search_config(mutate=lambda raw: raw["providers"]["tavily"].update(search_type="auto"))


# ---- search -----------------------------------------------------------------------------

async def test_search_parses_results_and_books_exa_dollars(services, upstream):
    exa_on(services)
    out = await services.search.gateway.search("exa", SearchRequest(query="python taskgroup"),
                                               usage_id=None, client_id="c1")
    res = out.result
    assert [r.url for r in res.results] == [
        PAGE, "https://example.org/blog/taskgroup", "https://peps.python.org/pep-0654/"]
    first = res.results[0]
    assert first.provider == "exa" and first.score is None and first.source == "docs.python.org"
    assert first.snippet == ("TaskGroup is an asynchronous context manager holding a group of tasks. … "
                             "If any task in the group fails, the remaining tasks are cancelled.")
    assert first.published_at.startswith("2025-10-07T00:00:00")
    assert res.results[1].metadata["author"] == "Jane Doe"
    assert res.results[2].snippet is None  # no highlights: nothing invented
    assert res.request_id == "b5947044c4b78efa9552a7c89b306d95"
    assert any(n.startswith("exa notice RESTRICTIONS_RELAXED") for n in res.notes)
    assert not any("IGNORED_FIELD" in n for n in res.notes)  # warnings are not passed to the model
    (path, body, req), = exa_requests(upstream)
    assert path == "/search" and body["type"] == "auto" and body["numResults"] == 10
    assert req.headers["authorization"] == f"Bearer {EXA_KEY}"
    (row,) = rows(services)
    assert (row["operation"], row["status"], row["billed_units"], row["unit"]) == ("search", "ok", 1.0, "request")
    assert row["estimated_cost"] == pytest.approx(0.007) and row["currency"] == "USD"  # costDollars.total
    assert out.estimated_cost == pytest.approx(0.007) and out.currency == "USD"


@pytest.mark.parametrize(("search_type", "price"), [("auto", 0.007), ("lite", 0.004)])
async def test_cost_falls_back_to_the_table_price(make_services, upstream, search_type, price):
    services = make_services(mutate=lambda raw: raw["providers"]["exa"].update(search_type=search_type))
    exa_on(services)
    data = json.loads((WEB_DATA.parent / "providers" / "exa_search.json").read_text(encoding="utf-8"))
    data.pop("costDollars")
    upstream.on("exa", "/search", data)
    await services.search.gateway.search("exa", SearchRequest(query="q"), usage_id=None, client_id="c1")
    assert rows(services)[0]["estimated_cost"] == pytest.approx(price)


async def test_cached_search_is_free(services, upstream):
    exa_on(services)
    req = SearchRequest(query="python taskgroup")
    await services.search.gateway.search("exa", req, usage_id=None, client_id="c1")
    again = await services.search.gateway.search("exa", req, usage_id=None, client_id="c1")
    assert again.cache_hit and again.estimated_cost == 0.0 and len(exa_requests(upstream)) == 1


# ---- contents ---------------------------------------------------------------------------

async def test_contents_extract(services, upstream):
    exa_on(services)
    out = await services.search.gateway.extract("exa", PAGE, usage_id=None, client_id="c1")
    res = out.result
    assert res.provider == "exa" and res.title == "asyncio.TaskGroup — Python documentation"
    assert res.content.startswith("Coroutines and Tasks") and res.content_format == "text"
    (path, body, _), = exa_requests(upstream)
    assert path == "/contents" and body == {"urls": [PAGE], "text": {"maxCharacters": 100000}}
    (row,) = rows(services)
    assert (row["operation"], row["billed_units"], row["estimated_cost"]) == ("extract", 1.0, pytest.approx(0.001))


async def test_contents_url_failure_in_a_200_is_extract_failed_and_free(services, upstream):
    exa_on(services)
    upstream.on("exa", "/contents", "exa_contents_failed.json")
    with pytest.raises(ProviderError) as e:
        await services.search.gateway.extract("exa", "https://example.org/missing", usage_id=None, client_id="c1")
    assert e.value.code == ErrorCode.EXTRACT_FAILED and "CRAWL_NOT_FOUND" in e.value.message
    assert "404" in e.value.message
    (row,) = rows(services)
    assert (row["status"], row["error_code"], row["billed_units"]) == ("error", "EXTRACT_FAILED", 0.0)


# ---- errors -----------------------------------------------------------------------------

@pytest.mark.parametrize(("status", "code"), [
    (400, ErrorCode.BAD_REQUEST), (401, ErrorCode.AUTH_FAILED), (402, ErrorCode.INSUFFICIENT_BALANCE),
    (403, ErrorCode.AUTH_FAILED), (429, ErrorCode.RATE_LIMITED), (500, ErrorCode.UPSTREAM_ERROR),
    (503, ErrorCode.UPSTREAM_ERROR), (504, ErrorCode.TIMEOUT),
])
async def test_error_mapping(services, upstream, status, code):
    exa_on(services)
    secret_body = {"requestId": "r1", "error": f"key {EXA_KEY} rejected", "tag": "SOMETHING"}
    upstream.on("exa", "/search", httpx2.Response(status, json=secret_body, headers={"retry-after": "0"}))
    with pytest.raises(ProviderError) as e:
        await services.search.gateway.search("exa", SearchRequest(query="q"), usage_id=None, client_id="c1")
    assert e.value.code == code and e.value.http_status == status
    assert EXA_KEY not in json.dumps(e.value.to_dict())  # error bodies are never surfaced
    assert all(r["status"] == "error" and r["billed_units"] == 0 for r in rows(services))


async def test_invalid_response_shape(services, upstream):
    exa_on(services)
    upstream.on("exa", "/search", {"requestId": "r", "data": []})
    with pytest.raises(ProviderError) as e:
        await services.search.gateway.search("exa", SearchRequest(query="q"), usage_id=None, client_id="c1")
    assert e.value.code == ErrorCode.INVALID_RESPONSE


# ---- key: WebUI only --------------------------------------------------------------------

async def test_no_key_refuses_before_any_call_even_with_env_key(make_services, upstream, monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "exa-from-env")
    from app.search.config import load_search_config

    assert load_search_config().providers["exa"].settings.api_key == ""  # environment ignored
    services = make_services()
    assert not services.search.providers["exa"].configured()
    with pytest.raises(ProviderError) as e:
        await services.search.gateway.search("exa", SearchRequest(query="q"), usage_id=None, client_id="c1")
    assert e.value.code == ErrorCode.NOT_CONFIGURED
    with pytest.raises(ProviderError) as e:
        await services.search.gateway.extract("exa", PAGE, usage_id=None, client_id="c1")
    assert e.value.code == ErrorCode.NOT_CONFIGURED
    assert exa_requests(upstream) == [] and rows(services) == []


async def test_key_saved_in_the_webui_is_used(settings, upstream, web, clock):
    from dataclasses import replace

    s = replace(settings, secrets_key=Fernet.generate_key().decode())
    first = build_services(s, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                           web_transport=web.transport, resolver=web.resolve)
    SecretStore(first.db, s.secrets_key).set_key("exa", EXA_KEY)
    services = build_services(s, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                              web_transport=web.transport, resolver=web.resolve)
    assert services.search.key_source["exa"] == "webui"
    await services.search.gateway.search("exa", SearchRequest(query="q"), usage_id=None, client_id="c1")
    assert exa_requests(upstream)[0][2].headers["authorization"] == f"Bearer {EXA_KEY}"


# ---- monthly soft cap -------------------------------------------------------------------

async def test_monthly_cap_refuses_with_a_clear_error(make_services, upstream, clock):
    services = make_services(mutate=lambda raw: raw["providers"]["exa"].update(monthly_call_cap=2))
    exa_on(services)
    gw = services.search.gateway
    await gw.search("exa", SearchRequest(query="a"), usage_id=None, client_id="c1")
    await gw.extract("exa", PAGE, usage_id=None, client_id="c1")  # contents calls count too
    with pytest.raises(ProviderError) as e:
        await gw.search("exa", SearchRequest(query="b"), usage_id=None, client_id="c1")
    assert e.value.code == ErrorCode.BUDGET_EXHAUSTED
    assert "exa" in e.value.message and "2 requests / month" in e.value.message
    assert len(exa_requests(upstream)) == 2 and len(rows(services)) == 2  # nothing sent or booked
    clock.now = datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC)  # next calendar month (UTC)
    await gw.search("exa", SearchRequest(query="c"), usage_id=None, client_id="c1")
    assert len(exa_requests(upstream)) == 3


def test_monthly_cap_default_zero_and_env_override():
    def caps(cfg):
        return [(b.metric, b.window, b.limit) for b in cfg.providers["exa"].budgets]

    assert caps(make_search_config()) == [("requests", "month", 2000.0)]  # work-order default
    assert caps(make_search_config(mutate=lambda raw: raw["providers"]["exa"].update(monthly_call_cap=0))) == []
    import tomllib

    from app.search.config import DEFAULT_CONFIG_PATH, parse_search_config

    raw = tomllib.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    assert caps(parse_search_config(raw, {"EXA_MONTHLY_CALL_CAP": "500"})) == [("requests", "month", 500.0)]
    assert caps(parse_search_config(raw, {"EXA_MONTHLY_CALL_CAP": "0"})) == []
    for bad in ("-1", "lots"):
        with pytest.raises(ConfigError, match="EXA_MONTHLY_CALL_CAP"):
            parse_search_config(raw, {"EXA_MONTHLY_CALL_CAP": bad})
    assert all(not cfg.budgets for n, cfg in make_search_config().providers.items() if n == "deepseek")


# ---- defaults of the original four are unchanged -----------------------------------------

def test_exa_is_in_no_default():
    cfg = make_search_config()
    assert "exa" in PROVIDER_NAMES and "exa" not in DEFAULT_PROVIDER_NAMES
    assert all("exa" not in (r.primary, r.fallback) for r in cfg.routes.values())
    assert "exa" not in cfg.cascade.order and cfg.cascade.last_resort == "deepseek"
    assert cfg.research.topic_providers == ("tavily", "anysearch", "bocha")  # round 9: DeepSeek out
    assert cfg.reader.chain == ("tavily", "deepseek", "anysearch", "local")


async def test_cascade_never_reaches_exa(services, upstream):
    exa_on(services)
    for p in ("tavily", "anysearch", "bocha", "deepseek"):
        upstream.on_search(p, httpx2.Response(500, json={}))
    from app.search.router import SearchFailed

    with pytest.raises(SearchFailed) as e:
        await services.search.search("general", SearchRequest(query="q"))
    assert "exa" not in [a.provider for a in e.value.attempts] and exa_requests(upstream) == []


async def test_default_read_never_uses_exa(services, upstream, web):
    exa_on(services)
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))
    out = await services.reader.read(PAGE)
    assert out.payload["extraction"]["tier"] == "tavily" and exa_requests(upstream) == []


async def test_topic_job_does_not_fan_out_to_exa(services, upstream):
    exa_on(services)
    job = await _job(services, topic="python taskgroup", read="none")
    assert job["status"] == "done" and set(job["ledger"]["providers"]) == {"tavily", "anysearch", "bocha"}
    assert exa_requests(upstream) == []


# ---- explicit use -----------------------------------------------------------------------

async def test_search_tool_with_preferred_provider_exa(services, upstream):
    exa_on(services)
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("search_web", {"query": "python taskgroup", "preferred_provider": "exa"})
    payload = json.loads(res.content[0].text)
    first = payload["providers"][0]
    assert not res.is_error and first["provider"] == "exa" and first["billed"] == "1 request"
    assert rows(services)[0]["estimated_cost"] == pytest.approx(0.007) and rows(services)[0]["currency"] == "USD"


async def test_read_url_with_preferred_extractor_exa(services, upstream, web):
    exa_on(services)
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))
    out = await services.reader.read(PAGE, preferred_extractor="exa")
    p = out.payload
    assert p["extraction"] == {"method": "exa_contents", "tier": "exa"}
    assert p["content"].startswith("Coroutines and Tasks") and p["estimated_cost"] == {"USD": 0.001}
    assert [r[0] for r in exa_requests(upstream)] == ["/contents"]
    assert upstream.calls("tavily", "/extract") == []


async def test_read_url_exa_failure_falls_through_to_the_chain(services, upstream, web):
    exa_on(services)
    upstream.on("exa", "/contents", httpx2.Response(503, json={}))
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))
    out = await services.reader.read(PAGE, preferred_extractor="exa")
    assert out.payload["extraction"]["tier"] == "tavily"
    assert [a["tier"] for a in out.payload["attempts"]] == ["exa", "tavily"]


async def test_read_url_exa_without_key_is_reported_not_sent(services, upstream, web):
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))
    out = await services.reader.read(PAGE, preferred_extractor="exa")
    first = out.payload["attempts"][0]
    assert first["tier"] == "exa" and first["error"]["code"] == "NOT_CONFIGURED"
    assert exa_requests(upstream) == [] and out.providers == ["tavily"]


# ---- research jobs ----------------------------------------------------------------------

async def _job(services, client_id="c1", **kwargs):
    kwargs.setdefault("queries", None)
    kwargs.setdefault("topic", None)
    extractor = kwargs.pop("preferred_extractor", None)
    mode, plans, limits, options = plan_job(services.research.config, tuple(services.search.providers), 20,
                                            preferred_extractor=extractor, **kwargs)
    out = await services.research.submit(client_id, mode, plans, limits, options)
    await services.research.wait_idle()
    return await services.research.result(client_id, out["job_id"])


async def test_job_names_exa_and_its_dollars_never_count_as_tavily_credits(services, upstream):
    exa_on(services)
    job = await _job(services, queries=[{"query": "python taskgroup", "providers": ["exa"]}], read="none",
                     budget={"max_credits": 0})
    assert job["status"] == "done" and job["stop_reason"] == "completed"
    exa = job["ledger"]["providers"]["exa"]
    assert exa["calls"] == 1 and job["budget"]["credits_used"] == 0
    (row,) = rows(services)
    assert row["usage_id"] is not None and row["estimated_cost"] == pytest.approx(0.007)


async def test_job_fanout_with_exa_failing_still_delivers_the_others(services, upstream):
    exa_on(services)
    upstream.on("exa", "/search", httpx2.Response(402, json={"tag": "NO_MORE_CREDITS"}))
    job = await _job(services, queries=[{"query": "python taskgroup", "providers": ["tavily", "exa"]}], read="none")
    assert job["status"] == "done" and job["sources"]
    q = job["queries"][0]
    assert q["status"] == "ok"
    attempts = {a["provider"]: a for a in q["providers_called"]}
    assert attempts["tavily"]["status"] == "ok"
    assert attempts["exa"]["status"] == "error" and attempts["exa"]["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert {s["provider"] for s in job["sources"]} == {"tavily"}


async def test_job_with_only_exa_failing_reports_the_error(services, upstream):
    exa_on(services)
    upstream.on("exa", "/search", httpx2.Response(500, json={}))
    job = await _job(services, queries=[{"query": "q one", "providers": ["exa"]}, "q two"], read="none")
    by_query = {q["query"]: q for q in job["queries"]}
    assert by_query["q one"]["status"] == "error"  # visible, not silently dropped
    assert by_query["q two"]["status"] == "ok"


async def test_job_preferred_extractor_reads_with_exa(services, upstream, web):
    exa_on(services)
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))
    upstream.on_search("tavily", {"results": [{"title": "TaskGroup", "url": PAGE, "content": "x"}]})
    job = await _job(services, queries=[{"query": "python taskgroup", "providers": ["tavily"]}], read="basic",
                     read_top=1, preferred_extractor="exa")
    (src,) = job["sources"]
    assert src["url"] == PAGE
    assert src["read"]["status"] == "ok" and src["read"]["extraction"]["tier"] == "exa"
    assert job["request"]["preferred_extractor"] == "exa"
    assert job["ledger"]["providers"]["exa"]["calls"] == 1


def test_plan_rejects_unknown_extractor(services):
    from app.research.engine import ResearchInvalid

    with pytest.raises(ResearchInvalid, match="preferred_extractor"):
        plan_job(services.research.config, tuple(services.search.providers), 20, queries=["q"], topic=None,
                 preferred_extractor="bing")


# ---- egress discipline -------------------------------------------------------------------

def test_exa_adds_no_client_of_its_own():
    import inspect

    from app.providers import exa

    src = inspect.getsource(exa)
    assert "AsyncClient" not in src and "trust_env" not in src  # the shared _client() is the only path
    assert re.search(r"_request_json\(", src)


async def test_concurrent_jobs_and_cap_do_not_overshoot(make_services, upstream):
    """Cap 3, five concurrent explicit Exa searches: exactly 3 go out."""
    services = make_services(mutate=lambda raw: raw["providers"]["exa"].update(monthly_call_cap=3))
    exa_on(services)
    gw = services.search.gateway
    results: list[str] = []

    async def one(i: int) -> None:
        try:
            await gw.search("exa", SearchRequest(query=f"q{i}"), usage_id=None, client_id="c1")
            results.append("ok")
        except ProviderError as exc:
            results.append(exc.code)

    async with anyio.create_task_group() as tg:
        for i in range(5):
            tg.start_soon(one, i)
    assert sorted(results) == ["BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED", "ok", "ok", "ok"]
    assert len(exa_requests(upstream)) == 3


async def test_search_tool_naming_exa_without_key(services, upstream):
    """No key: the Exa attempt is refused with NOT_CONFIGURED before any call.
    With allow_fallback=false that is the tool's answer; with fallback on, the
    route's own provider answers and the refusal stays visible in `providers`."""
    async with Client(build_mcp(services)) as client:
        strict = await client.call_tool(
            "search_web", {"query": "q", "preferred_provider": "exa", "allow_fallback": False})
        loose = await client.call_tool("search_web", {"query": "python taskgroup", "preferred_provider": "exa"})
    text = strict.content[0].text
    err = json.loads(text[text.index("{"):])  # error results carry a prefix before the JSON
    assert strict.is_error and err["providers"][0]["error"]["code"] == "NOT_CONFIGURED"
    ok = json.loads(loose.content[0].text)
    assert not loose.is_error and [a["provider"] for a in ok["providers"]][:2] == ["exa", "tavily"]
    assert ok["providers"][0]["error"]["code"] == "NOT_CONFIGURED"
    assert exa_requests(upstream) == []
