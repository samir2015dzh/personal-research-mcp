"""Adapters: request mapping, response normalisation and error handling,
against fake responses shaped per the M0-verified official docs."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

import anyio
import httpx2
import pytest

from app.providers.anysearch import AnySearchProvider
from app.providers.base import ErrorCode, ProviderError, ProviderSettings, SearchRequest
from app.providers.bocha import BochaProvider
from app.providers.deepseek import DeepSeekProvider
from app.providers.tavily import TavilyProvider
from tests.conftest import FakeUpstream, fixture_json

pytestmark = pytest.mark.anyio


def _settings(name: str, key: str = "test-key", base: str | None = None, retries: int = 1) -> ProviderSettings:
    bases = {
        "tavily": "https://api.tavily.com",
        "anysearch": "https://api.anysearch.com",
        "bocha": "https://api.bocha.cn",
        "deepseek": "https://api.deepseek.com",
    }
    return ProviderSettings(name=name, api_key=key, base_url=base or bases[name], timeout_seconds=5, retries=retries)


@pytest.fixture
def up() -> FakeUpstream:
    return FakeUpstream()


# ---- Tavily -----------------------------------------------------------------

async def test_tavily_maps_request_and_normalises(up):
    p = TavilyProvider(_settings("tavily"), transport=up.transport)
    req = SearchRequest(
        "python asyncio taskgroup", max_results=5, time_range="week",
        include_domains=("python.org",), exclude_domains=("w3schools.com",), language="en",
    )
    out = await p.search(req)
    [body] = up.calls("tavily", "/search")
    assert body == {
        "query": "python asyncio taskgroup",
        "max_results": 5,
        "search_depth": "basic",
        "include_answer": False,
        "auto_parameters": False,
        "include_published_date": True,
        "include_raw_content": False,
        "time_range": "week",
        "include_domains": ["python.org"],
        "exclude_domains": ["w3schools.com"],
        "language": "en",
    }
    request = up.requests[0][3]
    assert request.headers["authorization"] == "Bearer test-key"
    assert len(out.results) == 5 and out.request_id == "tv-req-0001"
    first = out.results[0]
    assert first.provider == "tavily" and first.source == "docs.python.org"
    assert first.score == pytest.approx(0.91)
    assert first.published_at == "2025-03-11T17:00:00Z"  # RFC 2822 -> UTC ISO
    assert first.content is None
    assert out.results[1].published_at is None  # never invented


async def test_tavily_country_mapping(up):
    p = TavilyProvider(_settings("tavily"), transport=up.transport)
    await p.search(SearchRequest("q", country="cn"))
    assert up.calls("tavily")[0]["country"] == "china"
    out = await p.search(SearchRequest("q2", country="xx"))
    assert "country" not in up.calls("tavily")[1] and "not mapped" in out.notes[0]


async def test_tavily_credits_by_depth(up):
    p = TavilyProvider(_settings("tavily"), transport=up.transport)
    adv = SearchRequest("q", search_depth="advanced")
    assert p.estimate_units(adv) == 2 and p.estimate_units(SearchRequest("q")) == 1
    out = await p.search(adv)
    assert up.calls("tavily")[0]["search_depth"] == "advanced"
    assert p.billed_units(adv, out) == 2


async def test_tavily_caps_max_results_and_notes_vertical(up):
    p = TavilyProvider(_settings("tavily"), transport=up.transport)
    out = await p.search(SearchRequest("q", max_results=30, vertical="academic.paper"))
    assert up.calls("tavily")[0]["max_results"] == 20
    assert any("capped at 20" in n for n in out.notes)
    assert any("AnySearch-only" in n for n in out.notes)


@pytest.mark.parametrize(("status", "code"), [(432, ErrorCode.PROVIDER_QUOTA_EXHAUSTED), (433, ErrorCode.PROVIDER_QUOTA_EXHAUSTED), (401, ErrorCode.AUTH_FAILED), (400, ErrorCode.BAD_REQUEST), (500, ErrorCode.UPSTREAM_ERROR)])
async def test_tavily_error_mapping(up, status, code):
    up.on_search("tavily", httpx2.Response(status, json={"detail": {"error": "x"}}))
    p = TavilyProvider(_settings("tavily", retries=0), transport=up.transport)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("q"))
    assert e.value.code == code and e.value.http_status == status


# ---- AnySearch ----------------------------------------------------------------

async def test_anysearch_refuses_without_key(up):
    p = AnySearchProvider(_settings("anysearch", key=""), transport=up.transport)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("q"))
    assert e.value.code == ErrorCode.NOT_CONFIGURED
    assert up.requests == []  # never falls into anonymous mode


async def test_anysearch_402_body_never_logged_or_returned(up, caplog):
    secret_body = {"code": -1, "message": "quota", "data": {"username": "anon-123", "password": "hunter2-secret", "api_key": "as-leaked-key"}}
    up.on_search("anysearch", httpx2.Response(402, json=secret_body))
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("q"))
    assert e.value.code == ErrorCode.PROVIDER_QUOTA_EXHAUSTED and e.value.http_status == 402
    dumped = repr(e.value.to_dict()) + str(e.value) + caplog.text
    for leaked in ("hunter2-secret", "as-leaked-key", "anon-123"):
        assert leaked not in dumped


async def test_anysearch_maps_and_post_filters_domains(up):
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    req = SearchRequest("python asyncio taskgroup", max_results=15, include_domains=("python.org",), time_range="day", language="zh", country="CN")
    out = await p.search(req)
    [body] = up.calls("anysearch", "/v1/search")
    assert body == {"query": "python asyncio taskgroup", "max_results": 10, "format": "markdown", "language": "zh-CN", "zone": "cn"}
    assert [r.url for r in out.results] == ["http://www.docs.python.org/3/library/asyncio-task.html"]
    assert out.raw_count == 3  # billing basis is what the provider returned
    assert all(r.score is None and r.published_at is None for r in out.results)
    assert out.results[0].content is None  # content only when asked
    joined = " ".join(out.notes)
    assert "time_range not supported" in joined and "applied locally (dropped 2)" in joined and "capped at 10" in joined
    assert p.billed_units(req, out) == 1


async def test_anysearch_vertical_used_only_when_catalog_confirms(up):
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    out = await p.search(SearchRequest("protein folding", vertical="academic.paper"))
    assert up.calls("anysearch", "/v1/search")[-1]["tag"] == "academic.paper"
    assert out.notes == []
    # catalog cached: a second search does not re-fetch it
    await p.search(SearchRequest("protein folding 2", vertical="academic.paper"))
    assert len(up.calls("anysearch", "/v1/sub-domains")) == 1
    cat_req = [r for prov, path, _, r in up.requests if path == "/v1/sub-domains"][0]
    assert cat_req.url.params.get_list("domain") == ["academic"]


async def test_anysearch_vertical_unknown_or_requiring_params_falls_back_to_general(up):
    up.on("anysearch", "/v1/sub-domains", {"code": 0, "data": {"domains": [{"domain": "health", "sub_domains": [
        {"sub_domain": "health.drug", "params": {"type": {"required": True, "description": "x"}}}]}]}})
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    out = await p.search(SearchRequest("aspirin", vertical="health.drug"))
    assert "tag" not in up.calls("anysearch", "/v1/search")[-1]
    assert "requires parameters ['type']" in out.notes[0]
    out = await p.search(SearchRequest("aspirin", vertical="health.unknown"))
    assert "not in the official capability catalog" in out.notes[0]


async def test_anysearch_catalog_failure_means_no_tag(up):
    up.on("anysearch", "/v1/sub-domains", httpx2.Response(502, json={"code": -1}))
    p = AnySearchProvider(_settings("anysearch", retries=0), transport=up.transport)
    out = await p.search(SearchRequest("q", vertical="academic.paper"))
    assert "tag" not in up.calls("anysearch", "/v1/search")[-1]
    assert "catalog unavailable" in out.notes[0]


async def test_anysearch_catalog_gets_one_more_try_before_the_failure_is_remembered(up, monkeypatch):
    """The gateway's retry does not cover the catalog lookup (its failure only
    downgrades the search). One transient 503 used to turn every vertical
    search of that domain into a general one for a minute."""
    monkeypatch.setattr("app.providers.base.RETRY_DELAY_SECONDS", 0)
    answers = [httpx2.Response(503), fixture_json("anysearch_subdomains_academic.json")]
    up.on("anysearch", "/v1/sub-domains", lambda _request, _body: answers.pop(0))
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    out = await p.search(SearchRequest("graph neural networks", vertical="academic.paper"))
    assert up.calls("anysearch", "/v1/search")[-1]["tag"] == "academic.paper" and not out.notes
    assert answers == []

    # two failures in a row: remembered, the next search does not ask again
    up.on("anysearch", "/v1/sub-domains", httpx2.Response(503))
    q = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    for _ in range(2):
        out = await q.search(SearchRequest("q", vertical="academic.paper"))
        assert "catalog unavailable" in out.notes[0]
    assert len(up.calls("anysearch", "/v1/sub-domains")) == 2 + 2


async def test_anysearch_envelope_error_is_invalid_response(up):
    up.on_search("anysearch", {"code": -1, "message": "bad"})
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("q"))
    assert e.value.code == ErrorCode.INVALID_RESPONSE


# ---- Bocha ------------------------------------------------------------------

async def test_bocha_maps_request_and_dates(up):
    p = BochaProvider(_settings("bocha"), transport=up.transport)
    req = SearchRequest("个人所得税 专项附加扣除", max_results=8, time_range="month", include_domains=("gov.cn", "chinatax.gov.cn"), language="zh")
    out = await p.search(req)
    [body] = up.calls("bocha")
    assert body == {"query": "个人所得税 专项附加扣除", "count": 8, "summary": False, "freshness": "oneMonth", "include": "gov.cn|chinatax.gov.cn"}
    first = out.results[0]
    assert first.title.startswith("个人所得税专项附加扣除暂行办法")
    assert first.published_at == "2025-02-23T00:18:30Z"  # UTC+8 -> UTC; dateLastCrawled ignored
    assert first.metadata["site_name"] == "国家税务总局" and "summary" not in first.metadata
    assert first.source == "chinatax.gov.cn" and first.content is None and first.score is None
    assert out.results[2].published_at is None
    assert out.request_id == "bc-log-0001"
    assert "bocha: language not supported; ignored" in out.notes


async def test_bocha_summary_goes_to_metadata_not_content(up):
    p = BochaProvider(_settings("bocha"), transport=up.transport)
    out = await p.search(SearchRequest("个税", include_content=True))
    assert up.calls("bocha")[0]["summary"] is True
    assert out.results[0].content is None and out.results[0].metadata["summary"].startswith("国务院")


async def test_bocha_403_is_insufficient_balance(up):
    up.on_search("bocha", httpx2.Response(403, json={"code": 403, "message": "余额不足"}))
    p = BochaProvider(_settings("bocha"), transport=up.transport)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("q"))
    assert e.value.code == ErrorCode.INSUFFICIENT_BALANCE


async def test_bocha_no_webpages_block_is_empty_result(up):
    up.on_search("bocha", {"code": 200, "log_id": "x", "data": {"_type": "SearchResponse"}})
    p = BochaProvider(_settings("bocha"), transport=up.transport)
    out = await p.search(SearchRequest("q"))
    assert out.results == [] and p.billed_units(SearchRequest("q"), out) == 1


# ---- DeepSeek -----------------------------------------------------------------

def _ds(up, **kw) -> DeepSeekProvider:
    return DeepSeekProvider(_settings("deepseek", **kw), transport=up.transport, now=lambda: datetime(2026, 11, 14, tzinfo=UTC))


async def test_deepseek_puts_filters_into_query_syntax(up):
    p = _ds(up)
    req = SearchRequest("python asyncio taskgroup", max_results=5, time_range="week", include_domains=("python.org", "peps.python.org"), exclude_domains=("w3schools.com",), language="en")
    out = await p.search(req)
    [body] = up.calls("deepseek")
    assert body == {
        "query": "python asyncio taskgroup (site:python.org OR site:peps.python.org) -site:w3schools.com after:2026-11-07 lang:en",
        "count": 5,
        "need_content": False,
    }
    first = out.results[0]
    assert first.score == pytest.approx(2.4) and "rerank_score" in first.metadata["score_scale"]
    assert first.metadata["authority"] == 4 and first.published_at == "2026-10-01T00:00:00Z"
    assert first.content is None
    assert p.billed_units(req, out) == 1


async def test_deepseek_query_length_limits(up):
    p = _ds(up)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("x" * 129))
    assert e.value.code == ErrorCode.BAD_REQUEST and up.requests == []
    # syntax that would overflow 128 chars: domains move to a local post-filter
    q = "a" * 100
    out = await p.search(SearchRequest(q, include_domains=("python.org", "docs.python.org")))
    sent = up.calls("deepseek")[0]["query"]
    assert sent == q and len(sent) <= 128
    assert "applied locally" in out.notes[0]
    assert {r.source for r in out.results} == {"docs.python.org"}
    assert out.raw_count == 3


async def test_deepseek_empty_results_not_billed(up):
    up.on_search("deepseek", {"results": []})
    p = _ds(up)
    out = await p.search(SearchRequest("q"))
    assert out.results == [] and p.billed_units(SearchRequest("q"), out) == 0


async def test_deepseek_402_is_insufficient_balance(up):
    up.on_search("deepseek", httpx2.Response(402, json={"error": {"message": "Insufficient Balance"}}))
    with pytest.raises(ProviderError) as e:
        await _ds(up).search(SearchRequest("q"))
    assert e.value.code == ErrorCode.INSUFFICIENT_BALANCE


# ---- shared HTTP behaviour ------------------------------------------------------

async def test_one_attempt_per_call_and_the_error_says_when_to_retry(up):
    """The adapter no longer retries by itself (the gateway does, metered): a
    retryable status is one request and an error carrying the delay."""
    up.on_search("deepseek", httpx2.Response(503))
    with pytest.raises(ProviderError) as e:
        await _ds(up).search(SearchRequest("q"))
    assert len(up.requests) == 1 and e.value.retry_after == 0.5 and not e.value.maybe_billed
    up.on_search("deepseek", httpx2.Response(429, headers={"Retry-After": "2"}))
    with pytest.raises(ProviderError) as e:
        await _ds(up).search(SearchRequest("q"))
    assert e.value.retry_after == 2.0
    for status in (400, 401, 500):
        up.on_search("deepseek", httpx2.Response(status))
        with pytest.raises(ProviderError) as e:
            await _ds(up).search(SearchRequest("q"))
        assert e.value.retry_after is None


async def test_long_retry_after_fails_fast(up):
    up.on_search("deepseek", httpx2.Response(429, headers={"Retry-After": "30"}))
    with pytest.raises(ProviderError) as e:
        await _ds(up).search(SearchRequest("q"))
    assert e.value.code == ErrorCode.RATE_LIMITED and len(up.requests) == 1
    assert e.value.retry_after is None


async def test_timeout_and_network_errors(up):
    def boom_timeout(request, body):
        raise httpx2.ReadTimeout("slow", request=request)

    up.on_search("deepseek", boom_timeout)
    with pytest.raises(ProviderError) as e:
        await _ds(up).search(SearchRequest("q"))
    assert e.value.code == ErrorCode.TIMEOUT

    def boom_net(request, body):
        raise httpx2.ConnectError("refused", request=request)

    up.on_search("deepseek", boom_net)
    with pytest.raises(ProviderError) as e:
        await _ds(up).search(SearchRequest("q"))
    assert e.value.code == ErrorCode.NETWORK_ERROR


async def test_non_json_body_is_invalid_response(up):
    up.on_search("tavily", httpx2.Response(200, content=b"<html>gateway</html>"))
    p = TavilyProvider(_settings("tavily"), transport=up.transport)
    with pytest.raises(ProviderError) as e:
        await p.search(SearchRequest("q"))
    assert e.value.code == ErrorCode.INVALID_RESPONSE


async def test_base_url_override_is_used(up):
    p = TavilyProvider(_settings("tavily", base="https://tavily.gateway.example/api"), transport=up.transport)
    up.routes[("tavily.gateway.example", "/api/search")] = "tavily_search.json"
    await p.search(SearchRequest("q"))
    assert up.requests[0][3].url == "https://tavily.gateway.example/api/search"


def test_capabilities_and_health_are_local():
    for cls, name in ((TavilyProvider, "tavily"), (AnySearchProvider, "anysearch"), (BochaProvider, "bocha"), (DeepSeekProvider, "deepseek")):
        p = cls(_settings(name, key=""))
        assert p.health_check() == {"provider": name, "configured": False}
        caps = p.get_capabilities()
        assert caps["search"] is True and caps["extract"] is (name != "bocha")


# ---- extract / fetch (M3) -------------------------------------------------------

async def test_tavily_extract_request_and_timeout(up):
    p = TavilyProvider(_settings("tavily"), transport=up.transport)
    out = await p.extract("https://docs.example.org/guide/asyncio-taskgroup", depth="advanced", timeout=35)
    body = up.calls("tavily", "/extract")[0]
    assert body == {"urls": "https://docs.example.org/guide/asyncio-taskgroup", "extract_depth": "advanced",
                    "format": "markdown", "include_published_date": True, "include_images": False, "timeout": 30}
    assert out.title is None and out.truncated is None and out.published_at == "2025-09-18T15:19:00Z"
    assert p.extract_units("basic") == 1.0 and p.extract_units("advanced") == 2.0


async def test_deepseek_fetch_empty_content_is_failure(up):
    up.on("deepseek", "/v1/tools/fetch", {"title": "", "content": "   "})
    p = DeepSeekProvider(_settings("deepseek"), transport=up.transport)
    with pytest.raises(ProviderError) as e:
        await p.extract("https://a.example.org/")
    assert e.value.code == ErrorCode.EXTRACT_FAILED


async def test_anysearch_extract_truncation_without_marker(up):
    up.on("anysearch", "/v1/extract", {"code": 0, "data": {"url": "u", "title": "", "content": "x" * 50000}})
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    out = await p.extract("https://a.example.org/")
    assert out.truncated is True and out.title is None


async def test_anysearch_extract_422_and_402_bodies_never_leak(up, caplog):
    p = AnySearchProvider(_settings("anysearch"), transport=up.transport)
    up.on("anysearch", "/v1/extract", httpx2.Response(422, json={"code": -1, "error_code": "extract_failed"}))
    with pytest.raises(ProviderError) as e:
        await p.extract("https://a.example.org/")
    assert e.value.code == ErrorCode.EXTRACT_FAILED
    up.on("anysearch", "/v1/extract", httpx2.Response(402, json={"code": -1, "message": "username=u\npassword=SECRETPW\napi_key=SECRETKEY"}))
    with caplog.at_level(logging.DEBUG), pytest.raises(ProviderError) as e:
        await p.extract("https://a.example.org/")
    assert "SECRET" not in str(e.value.to_dict()) and "SECRET" not in caplog.text


async def test_extract_refused_without_key(up):
    for cls, name in ((TavilyProvider, "tavily"), (AnySearchProvider, "anysearch"), (DeepSeekProvider, "deepseek")):
        with pytest.raises(ProviderError) as e:
            await cls(_settings(name, key=""), transport=up.transport).extract("https://a.example.org/")
        assert e.value.code == ErrorCode.NOT_CONFIGURED
    with pytest.raises(ProviderError) as e:
        await BochaProvider(_settings("bocha"), transport=up.transport).extract("https://a.example.org/")
    assert e.value.code == ErrorCode.NOT_SUPPORTED
    assert up.requests == []


# ---- 0.11.0: a wall-clock limit per request attempt ------------------------------------

class _Stalling(httpx2.AsyncBaseTransport):
    """Accepts the request and never completes the response (a mock transport
    is not bound by httpx's per-operation timeouts -- like a body that drips)."""

    def __init__(self) -> None:
        self.requests = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests += 1
        await anyio.sleep(30)
        return httpx2.Response(200, json={})


async def test_a_provider_request_has_a_wall_clock_limit():
    from app.providers import base
    from app.providers.tavily import TavilyProvider

    assert base.TOTAL_TIMEOUT_FACTOR == 2.0
    transport = _Stalling()
    provider = TavilyProvider(
        base.ProviderSettings("tavily", api_key="tvly-test-key", base_url="https://api.tavily.com",
                              timeout_seconds=0.05, retries=0),
        transport=transport,
    )
    started = time.monotonic()
    with pytest.raises(base.ProviderError) as e:
        await provider.search(base.SearchRequest("python"))
    assert e.value.code == base.ErrorCode.TIMEOUT and "0.1s" in e.value.message
    assert e.value.maybe_billed
    assert time.monotonic() - started < 5 and transport.requests == 1


# ---- 0.12.0 ------------------------------------------------------------------------

async def test_half_an_emoji_in_a_provider_answer_is_replaced(up):
    """`"\\ud83d"` is valid JSON but cannot be written as UTF-8; it used to fail
    the paid call at the cache write (and a whole research job with it)."""
    raw = ('{"results": [{"title": "cut \\ud83d", "url": "https://example.org/p", '
           '"content": "great news \\ud83d", "score": 0.8}]}')
    up.on_search("tavily", httpx2.Response(200, content=raw.encode(), headers={"content-type": "application/json"}))
    out = await TavilyProvider(_settings("tavily"), transport=up.transport).search(SearchRequest("q"))
    [item] = out.results
    assert item.snippet == "great news \ufffd" and item.title == "cut \ufffd"
    item.snippet.encode("utf-8")


@pytest.mark.parametrize(
    ("failure", "maybe_billed"),
    [(httpx2.ReadTimeout("x"), True), (httpx2.RemoteProtocolError("x"), True), (httpx2.ReadError("x"), True),
     (httpx2.ConnectTimeout("x"), False), (httpx2.ConnectError("x"), False), (httpx2.PoolTimeout("x"), False)],
)
async def test_errors_say_whether_the_request_reached_the_provider(up, failure, maybe_billed):
    def fail(_request, _body):
        raise failure

    up.on_search("tavily", fail)
    with pytest.raises(ProviderError) as e:
        await TavilyProvider(_settings("tavily"), transport=up.transport).search(SearchRequest("q"))
    assert e.value.maybe_billed is maybe_billed and e.value.retry_after is None
