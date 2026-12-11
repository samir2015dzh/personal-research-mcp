"""Search tools through a real MCP client (in-memory transport)."""

from __future__ import annotations

import json

import httpx2
import pytest
from mcp import Client

from app.main import build_mcp

pytestmark = pytest.mark.anyio


def payload(result) -> dict:
    text = result.content[0].text
    return json.loads(text[text.index("{"):])


async def call(services, tool, args):
    async with Client(build_mcp(services)) as client:
        return await client.call_tool(tool, args)


async def test_search_web_returns_unified_results(services, upstream):
    res = await call(services, "search_web", {"query": "python asyncio taskgroup", "max_results": 5})
    assert not res.is_error
    p = payload(res)
    assert p["tool"] == "search_web" and p["route"] == "general" and p["result_count"] == 5
    assert set(p["results"][0]) == {"title", "url", "snippet", "content", "published_at", "source", "provider", "score", "metadata"}
    assert p["providers"] == [{"provider": "tavily", "role": "primary", "status": "ok", "result_count": 5,
                               "cache_hit": False, "latency_ms": p["providers"][0]["latency_ms"], "billed": "1 credit"}]
    assert p["fallback"] == {"used": False, "reasons": []}
    [row] = services.usage.recent()
    assert (row["tool"], row["status"], row["providers"], row["result_count"]) == ("search_web", "ok", "tavily", 5)


async def test_search_web_query_types_and_params(services, upstream):
    await call(services, "search_web", {"query": "python asyncio taskgroup", "query_type": "simple"})
    assert [p for p, *_ in upstream.requests] == ["tavily"]
    upstream.requests.clear()
    await call(services, "search_web", {"query": "python asyncio taskgroup", "search_depth": "advanced",
                                        "include_domains": ["https://www.python.org/"], "time_range": "month"})
    body = upstream.calls("tavily")[0]
    assert body["search_depth"] == "advanced" and body["include_domains"] == ["python.org"] and body["time_range"] == "month"


async def test_search_chinese_routes_to_bocha(services, upstream):
    p = payload(await call(services, "search_chinese", {"query": "个人所得税 专项附加扣除"}))
    assert p["route"] == "chinese" and [x["provider"] for x in p["providers"]] == ["bocha"]
    assert p["estimated_cost"] == {"CNY": 0.036}
    assert "bocha: country not supported; ignored" in p["notes"]


async def test_search_academic_medical_without_tag_note(services, upstream):
    p = payload(await call(services, "search_academic", {"query": "python asyncio taskgroup", "field": "medical"}))
    assert p["route"] == "medical"
    assert "tag" not in upstream.calls("anysearch", "/v1/search")[0]


async def test_invalid_arguments(services, upstream):
    res = await call(services, "search_web", {"query": "q", "include_domains": ["not a domain!"]})
    assert res.is_error and payload(res)["error"] == "INVALID_ARGUMENT"
    res = await call(services, "search_web", {"query": "q", "time_range": "decade"})
    assert res.is_error  # schema validation
    res = await call(services, "search_web", {"query": "q", "max_results": 50})
    assert res.is_error
    res = await call(services, "search_web", {"query": "q", "preferred_provider": "google"})
    assert res.is_error
    assert upstream.requests == []


async def test_search_failed_is_tool_error_and_recorded(services, upstream):
    for p in ("tavily", "anysearch", "bocha", "deepseek"):
        upstream.on_search(p, httpx2.Response(500))
    res = await call(services, "search_web", {"query": "python asyncio taskgroup"})
    assert res.is_error
    p = payload(res)
    assert p["error"] == "SEARCH_FAILED"
    assert [(a["provider"], a["role"]) for a in p["providers"]] == [
        ("tavily", "primary"), ("anysearch", "fallback"), ("bocha", "cascade"), ("deepseek", "last_resort")]
    [row] = services.usage.recent()
    assert row["status"] == "error" and row["error_code"] == "SEARCH_FAILED"
    assert row["providers"] == "tavily,anysearch,bocha,deepseek"


async def test_search_multi_cascade_inherited(services, upstream):
    for p in ("tavily", "anysearch"):
        upstream.on_search(p, httpx2.Response(500))
    p = payload(await call(services, "search_multi", {"queries": ["python asyncio taskgroup"], "allow_fallback": True}))
    [q] = p["queries"]
    assert [a["provider"] for a in q["providers"]] == ["tavily", "anysearch", "bocha"]
    assert upstream.calls("deepseek") == []


async def test_failed_search_without_keys_records_no_providers(make_services, upstream):
    services = make_services(keys={})
    res = await call(services, "search_web", {"query": "python asyncio taskgroup"})
    assert res.is_error and payload(res)["providers"][0]["error"]["code"] == "NOT_CONFIGURED"
    [row] = services.usage.recent()
    assert row["providers"] is None and upstream.requests == []


async def test_search_multi(services, upstream):
    p = payload(await call(services, "search_multi", {"queries": ["python asyncio", "python asyncio", "rust tokio"]}))
    assert [q["query"] for q in p["queries"]] == ["python asyncio", "rust tokio"]  # duplicates dropped
    assert len(upstream.calls("tavily")) == 2 and upstream.calls("anysearch") == []  # no fallback by default
    [row] = services.usage.recent()
    assert row["quota_units"] == 2
    res = await call(services, "search_multi", {"queries": [f"q{i}" for i in range(6)]})
    assert res.is_error and "at most 5 queries" in payload(res)["message"]


async def test_search_multi_partial_failure(services, upstream):
    def by_query(request, body):
        if body["query"] == "bad":
            return httpx2.Response(500)
        return httpx2.Response(200, json={"results": [{"title": body["query"], "url": "https://x.org/" + body["query"]}]})

    upstream.on_search("tavily", by_query)
    p = payload(await call(services, "search_multi", {"queries": ["good", "bad"]}))
    assert p["queries"][0]["result_count"] == 1 and p["queries"][1]["error"] == "SEARCH_FAILED"


async def test_quota_exceeded_before_any_upstream_call(services, upstream, registry, monkeypatch):
    registry.create("dev", owner_name="Bob", device_label="codex", daily_quota=0)
    monkeypatch.setattr("app.tools._common.client_id_from", lambda ctx: "dev")
    res = await call(services, "search_web", {"query": "python asyncio taskgroup"})
    assert res.is_error
    p = payload(res)
    assert p["error"] == "QUOTA_EXCEEDED" and p["scope"] == "daily" and p["limit"] == 0
    assert upstream.requests == []
    [row] = services.usage.recent()
    assert row["status"] == "quota_exceeded"


async def test_fallback_schema_distinguishes_quality_and_hard_failure_cascade(services):
    async with Client(build_mcp(services)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    description = tools["search_web"].input_schema["properties"]["allow_fallback"]["description"]
    assert "Quality fallback uses at most two providers" in description
    assert "hard-failure" in description
    assert "Never more than two providers" not in description
