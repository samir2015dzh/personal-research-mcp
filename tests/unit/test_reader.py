"""Web Reader (M3, plan-original 4.x / 15.2 / 15.4): extraction chain order,
local extraction, PDF / binary identification, redirects and SSRF on every
hop, failure reasons, truncation, cache and accounting. Hermetic: fake DNS,
fake web and fake provider APIs only."""

from __future__ import annotations

import json

import httpx2
import pytest
from mcp import Client

from app.main import build_mcp
from app.providers.base import SearchRequest
from app.reader.fetch import Fetcher, FetchError
from app.reader.service import ReadFailed
from tests.conftest import TEST_KEYS, WEB_DATA

pytestmark = pytest.mark.anyio

URL = "https://docs.example.org/guide/asyncio-taskgroup"


def article(web, url=URL):
    web.html(url, (WEB_DATA / "article.html").read_text(encoding="utf-8"))


def local_only(raw):
    raw["reader"]["chain"] = ["local"]


def upstream_rows(services):
    with services.db.connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM usage_upstream ORDER BY id")]


async def test_default_chain_tavily_first_with_local_probe(services, upstream, web):
    article(web)
    out = await services.reader.read(URL)
    p = out.payload
    assert p["extraction"] == {"method": "tavily_extract", "tier": "tavily"}
    assert [x for x, path, *_ in upstream.requests] == ["tavily"]
    body = upstream.calls("tavily", "/extract")[0]
    assert body["urls"] == URL and body["extract_depth"] == "basic" and body["format"] == "markdown"
    assert p["final_url"] == URL and p["http_status"] == 200 and p["content_type"] == "text/html"
    assert p["resource_type"] == "html" and p["domain"] == "docs.example.org"
    assert p["status"] == {"http_ok": True, "page_loaded": True, "extracted": True, "complete": None}
    assert p["title"] == "asyncio.TaskGroup explained"  # Tavily gives no title: from the local probe
    assert p["published_at"] == "2025-09-18T15:19:00Z"
    assert p["content"].startswith("# asyncio.TaskGroup") and p["truncated"] is False
    assert p["attempts"] == [{"tier": "tavily", "status": "ok", "chars": len(p["content"]),
                              "latency_ms": p["attempts"][0]["latency_ms"], "billed": "1 credit"}]
    assert "metadata" not in p
    assert out.providers == ["tavily"]
    [row] = upstream_rows(services)
    assert (row["provider"], row["operation"], row["status"], row["billed_units"], row["unit"]) == (
        "tavily", "extract", "ok", 1.0, "credit")


async def test_probe_connects_to_validated_ip_with_real_host(services, web):
    article(web)
    await services.reader.read(URL)
    [req] = web.requests
    assert req.url.host == web.dns["docs.example.org"][0]
    assert req.headers["host"] == "docs.example.org"
    assert req.extensions["sni_hostname"] == "docs.example.org"
    assert "personalresearchmcp" in req.headers["user-agent"].lower()


async def test_chain_falls_through_in_order(services, upstream, web):
    article(web)
    upstream.on("tavily", "/extract", "tavily_extract_failed.json")  # HTTP 200, all URLs failed
    upstream.on("deepseek", "/v1/tools/fetch", httpx2.Response(404, json={"error": {"message": "x"}}))
    out = await services.reader.read(URL)
    p = out.payload
    assert [a["tier"] for a in p["attempts"]] == ["tavily", "deepseek", "anysearch"]
    assert [a["error"]["code"] for a in p["attempts"][:2]] == ["EXTRACT_FAILED", "EXTRACT_FAILED"]
    assert p["extraction"]["method"] == "anysearch_extract"
    # AnySearch's truncation marker is stripped and reported
    assert not p["content"].endswith("(content truncated)") and p["status"]["complete"] is False
    assert upstream.calls("anysearch", "/v1/extract")[0] == {"url": URL}  # body holds only url
    rows = upstream_rows(services)
    assert [(r["provider"], r["status"], r["billed_units"]) for r in rows] == [
        ("tavily", "error", 0.0), ("deepseek", "error", 0.0), ("anysearch", "ok", 1.0)]


async def test_failed_extracts_are_not_billed(services, upstream, web):
    article(web)
    upstream.on("tavily", "/extract", "tavily_extract_failed.json")
    await services.reader.read(URL)
    tavily = [r for r in upstream_rows(services) if r["provider"] == "tavily"][0]
    assert tavily["status"] == "error" and tavily["billed_units"] == 0 and tavily["estimated_cost"] is None


async def test_deepseek_fetch_403_is_policy_refusal(services, upstream, web):
    article(web)
    upstream.on("tavily", "/extract", httpx2.Response(500))
    upstream.on("deepseek", "/v1/tools/fetch", httpx2.Response(403, json={"error": {"message": "blocked"}}))
    p = (await services.reader.read(URL)).payload
    assert p["attempts"][1]["error"]["code"] == "EXTRACT_REFUSED"
    assert "blocked" not in json.dumps(p)  # provider error bodies never reach the client


async def test_deepseek_fetch_answers_with_title_and_cost(make_services, upstream, web):
    services = make_services(mutate=lambda raw: raw["reader"].update(chain=["deepseek", "local"]))
    article(web)
    out = await services.reader.read(URL)
    assert out.payload["title"] == "asyncio.TaskGroup | Example Docs"
    assert out.costs == {"CNY": 0.005} and out.payload["estimated_cost"] == {"CNY": 0.005}


async def test_unconfigured_providers_are_skipped_without_calls(make_services, upstream, web):
    services = make_services(keys={})
    article(web)
    out = await services.reader.read(URL)
    p = out.payload
    assert upstream.requests == [] and out.providers == []
    assert [(a["tier"], a["status"]) for a in p["attempts"]] == [
        ("tavily", "error"), ("deepseek", "error"), ("anysearch", "error"), ("local", "ok")]
    assert p["extraction"]["method"] == "local" and p["status"]["complete"] is True


async def test_local_extraction_markdown_and_metadata(make_services, upstream, web):
    services = make_services(mutate=local_only)
    article(web)
    p = (await services.reader.read(URL, include_metadata=True)).payload
    assert upstream.requests == []
    assert p["content_format"] == "markdown" and p["content"].startswith("# asyncio.TaskGroup explained")
    assert "| TaskGroup | yes |" in p["content"]  # tables kept
    assert "[ExceptionGroup](https://docs.example.org/exceptions#ExceptionGroup)" in p["content"]
    for noise in ("Advertisement", "Copyright", "window.analytics", "About"):
        assert noise not in p["content"]
    assert p["published_at"] == "2026-11-01"
    m = p["metadata"]
    assert m["author"] == "Example Author" and m["language"] == "en"
    assert m["canonical_url"] == URL and m["extractor"] == "trafilatura"
    assert m["response_headers"]["content-type"].startswith("text/html")


async def test_local_gbk_chinese_page(make_services, web):
    services = make_services(mutate=local_only)
    url = "https://www.example.gov.cn/zcjd/2026/1020.html"
    web.page(url, httpx2.Response(200, headers={"content-type": "text/html"},
                                  content=(WEB_DATA / "news_zh_gbk.html").read_bytes()))
    p = (await services.reader.read(url)).payload
    assert p["title"] == "个人所得税专项附加扣除标准调整说明"
    assert "每月2500元" in p["content"] and "首页" not in p["content"]
    assert p["published_at"] == "2026-10-20"


async def test_plain_text_and_json(make_services, web):
    services = make_services(mutate=local_only)
    web.page("https://api.example.org/data.json",
             httpx2.Response(200, headers={"content-type": "application/json"}, content=b'{"a": 1, "b": "' + b"x" * 100 + b'"}'))
    p = (await services.reader.read("https://api.example.org/data.json")).payload
    assert p["resource_type"] == "text" and p["content"].startswith('{\n  "a": 1')


@pytest.mark.parametrize(
    ("headers", "body", "resource"),
    [
        ({"content-type": "application/pdf", "content-length": "1048576"}, b"%PDF-1.7" + b"\0" * 64, "pdf"),
        ({"content-type": "application/octet-stream"}, b"%PDF-1.4\n%binary", "pdf"),
        ({"content-type": "image/png"}, b"\x89PNG\r\n", "image"),
        ({"content-type": "video/mp4"}, b"\0\0\0 ftyp", "video"),
        ({"content-type": "application/zip"}, b"PK\x03\x04", "binary"),
    ],
)
async def test_binary_resources_identified_not_parsed(services, upstream, web, headers, body, resource):
    url = "https://files.example.org/paper"
    web.page(url, httpx2.Response(200, headers=headers, content=body))
    out = await services.reader.read(url)
    p = out.payload
    assert p["resource_type"] == resource and p["content"] is None
    assert p["status"]["extracted"] is False and p["extraction"]["method"] == "none"
    assert upstream.requests == []  # never sent to an extract API
    if resource == "pdf" and "content-length" in headers:
        assert p["content_length"] == 1048576 and p["content_type"] == "application/pdf"


async def test_pdf_by_extension_when_probe_fails(services, upstream, web):
    web.site("files.example.org")
    web.page("https://files.example.org/a.pdf", lambda req: (_ for _ in ()).throw(httpx2.ConnectError("refused")))
    p = (await services.reader.read("https://files.example.org/a.pdf")).payload
    assert p["resource_type"] == "pdf" and p["http_status"] is None and upstream.requests == []
    assert any("local probe failed (NETWORK_ERROR)" in n for n in p["notes"])


async def test_404_stops_without_provider_calls(services, upstream, web):
    web.site("docs.example.org")
    with pytest.raises(ReadFailed) as e:
        await services.reader.read("https://docs.example.org/missing")
    assert e.value.payload["reason"] == "PAGE_NOT_FOUND" and e.value.payload["http_status"] == 404
    assert upstream.requests == []


async def test_redirects_followed_and_each_hop_validated(services, web):
    web.page("http://old.example.org/a", httpx2.Response(301, headers={"location": "https://new.example.org/b"}))
    web.page("https://new.example.org/b", httpx2.Response(302, headers={"location": "/guide/asyncio-taskgroup"}))
    article(web, "https://new.example.org/guide/asyncio-taskgroup")
    p = (await services.reader.read("http://old.example.org/a")).payload
    assert p["final_url"] == "https://new.example.org/guide/asyncio-taskgroup"
    assert p["redirects"] == ["https://new.example.org/b", "https://new.example.org/guide/asyncio-taskgroup"]
    assert web.dns_queries == ["old.example.org", "new.example.org", "new.example.org"]


@pytest.mark.parametrize(
    "location",
    ["http://127.0.0.1:8000/healthz", "http://169.254.169.254/latest/meta-data/", "http://intranet.example.org/",
     "http://localhost/", "file:///etc/passwd"],
)
async def test_redirect_into_private_space_blocked(services, upstream, web, location):
    web.page("https://evil.example.org/r", httpx2.Response(302, headers={"location": location}))
    web.site("intranet.example.org", ["10.20.30.40"])
    with pytest.raises(ReadFailed) as e:
        await services.reader.read("https://evil.example.org/r")
    assert e.value.payload["error"] == "URL_BLOCKED" and "redirect target refused" in e.value.payload["message"]
    assert upstream.requests == [] and len(web.requests) == 1


async def test_dns_rebinding_answer_blocked_before_any_request(services, upstream, web):
    web.site("rebind.example.org", ["93.184.216.34", "10.20.30.1"])
    with pytest.raises(ReadFailed) as e:
        await services.reader.read("https://rebind.example.org/")
    assert e.value.payload["reason"] == "PRIVATE_ADDRESS"
    assert web.requests == [] and upstream.requests == []


async def test_too_many_redirects(make_services, web):
    services = make_services(mutate=local_only)
    for i in range(7):
        web.page(f"https://loop.example.org/{i}", httpx2.Response(302, headers={"location": f"/{i + 1}"}))
    with pytest.raises(ReadFailed) as e:
        await services.reader.read("https://loop.example.org/0")
    assert e.value.payload["reason"] == "FETCH_FAILED"
    assert any("TOO_MANY_REDIRECTS" in n for n in e.value.payload["notes"])


async def test_js_shell_fails_with_reason(make_services, web):
    services = make_services(mutate=local_only)
    web.html("https://app.example.org/dash", (WEB_DATA / "spa_shell.html").read_text(encoding="utf-8"))
    with pytest.raises(ReadFailed) as e:
        await services.reader.read("https://app.example.org/dash")
    p = e.value.payload
    assert p["reason"] == "JS_REQUIRED" and p["status"]["http_ok"] is True and p["status"]["extracted"] is False
    assert p["preview"]["text"].startswith("You need to enable JavaScript")


async def test_login_wall_fails_with_reason(make_services, web):
    services = make_services(mutate=local_only)
    web.html("https://news.example.org/login?next=/a", (WEB_DATA / "login.html").read_text(encoding="utf-8"))
    web.page("https://news.example.org/a", httpx2.Response(302, headers={"location": "/login?next=/a"}))
    with pytest.raises(ReadFailed) as e:
        await services.reader.read("https://news.example.org/a")
    assert e.value.payload["reason"] == "LOGIN_REQUIRED"


async def test_provider_login_page_is_not_accepted(services, upstream, web):
    article(web)
    upstream.on("tavily", "/extract", {"results": [{"url": URL, "raw_content": "Sign in to continue. Please log in to read this article. " * 2}]})
    p = (await services.reader.read(URL)).payload
    assert p["attempts"][0]["warnings"][0].startswith("LOGIN_REQUIRED")
    assert p["extraction"]["tier"] == "deepseek"


async def test_http_error_page_falls_back_to_providers(services, upstream, web):
    web.html(URL, "<h1>Forbidden</h1>", status=403)
    p = (await services.reader.read(URL)).payload
    assert p["http_status"] == 403 and p["status"]["http_ok"] is False
    assert p["extraction"]["tier"] == "tavily"


async def test_all_tiers_fail_on_http_error(make_services, upstream, web):
    services = make_services(keys={})
    web.html(URL, "<h1>Service Unavailable</h1>", status=503)
    with pytest.raises(ReadFailed) as e:
        await services.reader.read(URL)
    assert e.value.payload["reason"] == "HTTP_ERROR"
    assert e.value.payload["attempts"][-1]["error"] == {"code": "HTTP_ERROR", "http_status": 503}


async def test_max_content_length_truncates(services, web):
    article(web)
    p = (await services.reader.read(URL, max_content_length=50)).payload
    assert p["truncated"] is True and len(p["content"]) == 50 and p["original_length"] > 50
    assert p["content_length_returned"] == 50


async def test_download_cap_marks_incomplete(make_services, web):
    services = make_services(mutate=lambda raw: raw["reader"].update(chain=["local"], max_download_bytes=1200))
    article(web)
    p = (await services.reader.read(URL)).payload
    assert p["status"]["complete"] is False and any("stopped at 1200 bytes" in n for n in p["notes"])


async def test_page_cache(services, upstream, web, clock):
    article(web)
    await services.reader.read(URL, usage_id=None, client_id="c1")
    out = await services.reader.read(URL, max_content_length=30, client_id="c2")
    assert out.cache_hit and out.payload["cache_hit"] is True and len(out.payload["content"]) == 30
    assert len(web.requests) == 1 and len(upstream.requests) == 1
    assert [(r["provider"], r["cache_hit"]) for r in upstream_rows(services)] == [("tavily", 0), ("reader", 1)]
    clock.advance(seconds=3601)
    await services.reader.read(URL)
    assert len(web.requests) == 2


async def test_advanced_depth_costs_more_and_has_own_cache_key(services, upstream, web):
    article(web)
    await services.reader.read(URL)
    await services.reader.read(URL, extraction_depth="advanced")
    assert [b["extract_depth"] for b in upstream.calls("tavily", "/extract")] == ["basic", "advanced"]
    assert [r["billed_units"] for r in upstream_rows(services)] == [1.0, 2.0]


async def test_extract_counts_against_shared_provider_budget(make_services, upstream, web):
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "requests", "window": "day", "limit": 1}]
    services = make_services(mutate=tight)
    await services.search.search("general", SearchRequest("q"))
    article(web)
    p = (await services.reader.read(URL)).payload
    assert p["attempts"][0]["error"]["code"] == "BUDGET_EXHAUSTED" and p["extraction"]["tier"] == "deepseek"
    assert len(upstream.calls("tavily", "/extract")) == 0


async def test_github_urls_get_a_hint(make_services, web):
    services = make_services(mutate=local_only)
    article(web, "https://github.com/python/cpython")
    p = (await services.reader.read("https://github.com/python/cpython")).payload
    assert p["github"]["host"] == "github.com" and "github_*" in p["github"]["hint"]


# ---- the MCP tool ---------------------------------------------------------------

def _payload(result):
    text = result.content[0].text
    return json.loads(text[text.index("{"):])


async def test_read_url_tool_success_and_usage(services, web):
    article(web)
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("read_url", {"url": URL, "include_metadata": True})
    assert not res.is_error
    p = _payload(res)
    assert p["tool"] == "read_url" and p["extraction"]["method"] == "tavily_extract" and "metadata" in p
    [row] = services.usage.recent()
    assert (row["tool"], row["status"], row["providers"], row["result_count"]) == ("read_url", "ok", "tavily", 1)


async def test_read_url_tool_blocked_url(services, upstream, web):
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("read_url", {"url": "http://10.20.30.40:8000/mcp"})
    assert res.is_error
    p = _payload(res)
    assert p["error"] == "URL_BLOCKED" and p["reason"] == "PRIVATE_ADDRESS"
    assert web.requests == [] and upstream.requests == []
    [row] = services.usage.recent()
    assert row["status"] == "error" and row["error_code"] == "URL_BLOCKED"


async def test_read_url_tool_failure_is_tool_error(make_services, web):
    services = make_services(keys={})
    web.site("docs.example.org")
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("read_url", {"url": "https://docs.example.org/nope"})
    assert res.is_error and _payload(res)["reason"] == "PAGE_NOT_FOUND"
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("read_url", {"url": URL, "extraction_depth": "deep"})
    assert res.is_error  # schema validation


async def test_read_url_quota_checked_before_fetch(services, registry, upstream, web):
    # In-process clients authenticate as "unknown"; give that id a zero quota.
    registry.create("unknown", owner_name="o", device_label="d", daily_quota=0)
    article(web)
    async with Client(build_mcp(services)) as client:
        res = await client.call_tool("read_url", {"url": URL})
    assert res.is_error and _payload(res)["error"] == "QUOTA_EXCEEDED"
    assert web.requests == [] and upstream.requests == [] and web.dns_queries == []


def test_keys_are_test_placeholders():
    assert all(v.endswith("0000") for v in TEST_KEYS.values())


# ---- 0.8.1 -------------------------------------------------------------------------

async def test_github_hint_points_at_the_github_tools(make_services, web):
    services = make_services(mutate=local_only)
    article(web, "https://github.com/python/cpython")
    hint = (await services.reader.read("https://github.com/python/cpython")).payload["github"]["hint"]
    assert "github_read_file" in hint and "not implemented" not in hint


async def test_local_extraction_runs_off_the_event_loop(make_services, web, monkeypatch):
    """trafilatura on a large page takes seconds; on the event loop that stalls
    every other request (health check, auth, other clients' calls)."""
    import threading

    from app.reader import extract as ex

    services = make_services(mutate=local_only)
    article(web)
    web.page("https://docs.example.org/notes.txt",
             httpx2.Response(200, headers={"content-type": "text/plain"}, content=b"plain notes " * 30))
    loop_thread = threading.get_ident()
    ran_in: list[tuple[str, int]] = []
    real_html, real_text = ex.extract_html, ex.extract_text
    monkeypatch.setattr(ex, "extract_html", lambda *a: ran_in.append(("html", threading.get_ident())) or real_html(*a))
    monkeypatch.setattr(ex, "extract_text", lambda *a: ran_in.append(("text", threading.get_ident())) or real_text(*a))
    assert (await services.reader.read(URL)).payload["extraction"]["tier"] == "local"
    assert (await services.reader.read("https://docs.example.org/notes.txt")).payload["content"].startswith("plain")
    assert [kind for kind, _ in ran_in] == ["html", "text"]
    assert all(thread != loop_thread for _, thread in ran_in)


async def test_page_cache_is_keyed_by_the_exact_page(make_services, web):
    """http / https, www / bare domain and a trailing slash can be different
    pages: they no longer share a cache entry. Host case and the fragment
    cannot change the response: those still do."""
    services = make_services(mutate=local_only)
    page = "<html><body><article><p>%s</p></article></body></html>"
    web.html("https://example.org/a", page % ("apex page. " * 40))
    web.html("http://www.example.org/a/", page % ("another page on www. " * 40))
    web.html("https://example.org/a/", page % ("the directory listing. " * 40))
    first = await services.reader.read("https://example.org/a")
    www = await services.reader.read("http://www.example.org/a/")
    slash = await services.reader.read("https://example.org/a/")
    assert not www.cache_hit and www.payload["content"].startswith("another page on www")
    assert not slash.cache_hit and slash.payload["content"].startswith("the directory listing")
    same = await services.reader.read("https://EXAMPLE.org/a#section-2")
    assert same.cache_hit and same.payload["content"] == first.payload["content"]
    assert same.payload["url"] == "https://EXAMPLE.org/a#section-2"  # the URL asked for, not the first caller's


def _extract_fails(upstream):
    upstream.on("tavily", "/extract", {"results": [], "failed_results": [{"url": URL, "error": "x"}]})
    upstream.on("deepseek", "/v1/tools/fetch", httpx2.Response(404, json={}))
    upstream.on("anysearch", "/v1/extract", httpx2.Response(422, json={}))
    upstream.on("exa", "/contents", {"results": [{"url": URL, "title": "t", "text": "exa text. " * 40}]})


async def test_failed_read_is_remembered_briefly(services, upstream, web, clock):
    """A read that failed after provider tiers were called is not walked again
    for failure_cache_ttl_seconds (three tiers, up to 35 s each, per retry)."""
    _extract_fails(upstream)
    web.html(URL, "<html><body><p>tiny</p></body></html>")
    with pytest.raises(ReadFailed) as first:
        await services.reader.read(URL, client_id="c1")
    assert first.value.providers == ["tavily", "deepseek", "anysearch"] and "cache_hit" not in first.value.payload
    sent, fetched = len(upstream.requests), len(web.requests)

    with pytest.raises(ReadFailed) as again:
        await services.reader.read(URL, client_id="c2")
    p = again.value.payload
    assert (len(upstream.requests), len(web.requests)) == (sent, fetched)  # nothing was called again
    assert p["cache_hit"] is True and p["reason"] == first.value.payload["reason"] and again.value.providers == []
    assert p["attempts"] == first.value.payload["attempts"] and p["estimated_cost"] == {}
    assert any("remembered" in n for n in p["notes"])
    assert [(r["provider"], r["cache_hit"], r["result_count"]) for r in upstream_rows(services)][-1] == ("reader", 1, 0)

    # another extractor preference is a different read: tried at once, and it can succeed
    services.search.apply_override("exa", api_key="exa-test-key-0000", base_url=None)
    out = await services.reader.read(URL, preferred_extractor="exa")
    assert out.payload["extraction"]["tier"] == "exa"


async def test_remembered_failure_expires_and_free_failures_are_not_remembered(make_services, upstream, web, clock):
    services = make_services()
    _extract_fails(upstream)
    web.html(URL, "<html><body><p>tiny</p></body></html>")
    with pytest.raises(ReadFailed):
        await services.reader.read(URL)
    sent = len(upstream.requests)
    clock.advance(seconds=301)
    with pytest.raises(ReadFailed) as e:
        await services.reader.read(URL)
    assert len(upstream.requests) == sent + 3 and "cache_hit" not in e.value.payload

    # one tier was refused locally (its budget is used up): it was not really tried, so the
    # failure is not this URL's verdict and the next caller walks the chain again
    def tight(raw):
        raw["providers"]["tavily"]["budgets"] = [{"metric": "requests", "window": "day", "limit": 1}]
    partial = make_services(mutate=tight)
    await partial.search.search("general", SearchRequest("uses up the tavily budget"))
    budgeted = "https://docs.example.org/budgeted"
    web.html(budgeted, "<html><body><p>tiny</p></body></html>")
    for _ in range(2):
        before = len(upstream.requests)
        with pytest.raises(ReadFailed) as e:
            await partial.reader.read(budgeted)
        assert e.value.providers == ["deepseek", "anysearch"] and "cache_hit" not in e.value.payload
        assert len(upstream.requests) == before + 2

    # no provider was called (no keys): retrying costs nothing, so nothing is remembered
    free = make_services(keys={})
    other = "https://docs.example.org/other"
    web.html(other, "<html><body><p>tiny</p></body></html>")
    for expected_fetches in (1, 2):
        before = len(web.requests)
        with pytest.raises(ReadFailed) as e:
            await free.reader.read(other)
        assert "cache_hit" not in e.value.payload and len(web.requests) == before + 1, expected_fetches

    # failure_cache_ttl_seconds = 0 turns it off
    off = make_services(mutate=lambda raw: raw["reader"].update(failure_cache_ttl_seconds=0))
    third = "https://docs.example.org/third"
    web.html(third, "<html><body><p>tiny</p></body></html>")
    for _ in range(2):
        before = len(upstream.requests)
        with pytest.raises(ReadFailed):
            await off.reader.read(third)
        assert len(upstream.requests) == before + 3


async def test_read_url_tool_reports_a_remembered_failure_as_cache_hit(services, upstream, web):
    _extract_fails(upstream)
    web.html(URL, "<html><body><p>tiny</p></body></html>")
    async with Client(build_mcp(services)) as client:
        for _ in range(2):
            result = await client.call_tool("read_url", {"url": URL})
            assert result.is_error
    assert _payload(result)["cache_hit"] is True
    with services.db.connection() as conn:
        rows = [dict(r) for r in conn.execute("SELECT status, cache_hit, providers FROM usage ORDER BY id")]
    assert rows == [{"status": "error", "cache_hit": 0, "providers": "tavily,deepseek,anysearch"},
                    {"status": "error", "cache_hit": 1, "providers": None}]


async def test_local_fetch_has_a_total_deadline():
    """The per-operation timeout never fires on a response that keeps dripping;
    total_timeout bounds the whole fetch (measured before the fix: timeout=1s,
    fetch ran 8.1s against a dripping server)."""
    import time

    import anyio

    from app.reader.fetch import Fetcher, FetchError
    from app.reader.url_security import SafeTarget

    async def drip():
        for _ in range(200):
            yield b"<p>still loading</p>"
            await anyio.sleep(0.05)

    transport = httpx2.MockTransport(
        lambda request: httpx2.Response(200, headers={"content-type": "text/html"}, content=drip())
    )
    target = SafeTarget("https://slow.example/", "https", "slow.example", 443, ("93.184.0.1",))
    fetcher = Fetcher(user_agent="t", timeout=15, total_timeout=0.3, transport=transport)
    started = time.monotonic()
    with pytest.raises(FetchError) as e:
        await fetcher.fetch(target.url, first=target)
    assert e.value.code == "FETCH_TIMEOUT" and "in total" in e.value.message
    assert time.monotonic() - started < 3
    # 0 / None = no total limit (the old behaviour), and a fast page is unaffected by a limit
    quick = httpx2.MockTransport(lambda r: httpx2.Response(200, headers={"content-type": "text/html"}, content=b"ok"))
    for total in (None, 0, 5):
        got = await Fetcher(user_agent="t", total_timeout=total, transport=quick).fetch(target.url, first=target)
        assert got.body == b"ok"


def test_reader_timeouts_from_config(make_services):
    services = make_services()
    f = services.reader.fetcher
    assert (f.timeout, f.connect_timeout, f.total_timeout) == (15.0, 5.0, 30.0)  # shipped search_config.toml
    assert services.reader.config.failure_cache_ttl_seconds == 300
    tuned = make_services(mutate=lambda raw: raw["reader"].update(
        fetch_timeout_seconds=4, fetch_connect_timeout_seconds=9, fetch_total_timeout_seconds=0))
    f = tuned.reader.fetcher
    assert (f.timeout, f.connect_timeout, f.total_timeout) == (4.0, 4.0, None)  # connect never above the op timeout
    from app.config import ConfigError

    with pytest.raises(ConfigError):
        make_services(mutate=lambda raw: raw["reader"].update(fetch_connect_timeout_seconds=0))


# ---- 0.11.0: several validated addresses, in-flight merging ----------------------------

def _dead(ips: set[str], exc: type[Exception] = httpx2.ConnectError):
    """A page handler that cannot be connected to on `ips` and answers on the others."""
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host in ips:
            raise exc("no route")
        return httpx2.Response(200, headers={"content-type": "text/html"}, content=b"<p>hello</p>")
    return handler


@pytest.mark.parametrize("exc", [httpx2.ConnectError, httpx2.ConnectTimeout])
async def test_fetch_tries_the_next_validated_address_when_connecting_fails(web, exc):
    """The fetcher used to connect to the first address only: an AAAA record on a
    network without IPv6 failed the fetch although the A record worked."""
    web.site("dual.example.org", ["2606:2800:220:1::1", "93.184.216.34"])
    web.page("https://dual.example.org/", _dead({"2606:2800:220:1::1"}, exc))
    got = await Fetcher(user_agent="t", transport=web.transport, resolver=web.resolve).fetch("https://dual.example.org/")
    assert got.http_status == 200 and got.body == b"<p>hello</p>"
    assert [r.url.host for r in web.requests] == ["2606:2800:220:1::1", "93.184.216.34"]
    # same request on both: real host in Host and SNI, never the IP
    assert {r.headers["host"] for r in web.requests} == {"dual.example.org"}
    assert {r.extensions["sni_hostname"] for r in web.requests} == {"dual.example.org"}


async def test_fetch_address_attempts_are_capped_and_only_for_connect_failures(web):
    ips = [f"93.184.216.{i}" for i in range(1, 6)]
    web.site("down.example.org", ips)
    web.page("https://down.example.org/", _dead(set(ips)))
    with pytest.raises(FetchError) as e:
        await Fetcher(user_agent="t", transport=web.transport, resolver=web.resolve).fetch("https://down.example.org/")
    assert e.value.code == "NETWORK_ERROR" and [r.url.host for r in web.requests] == ips[:3]

    # a failure after the connection exists (here: reading the response) is not retried elsewhere
    web.requests.clear()
    web.site("flaky.example.org", ips)
    web.page("https://flaky.example.org/", _dead(set(ips), httpx2.ReadError))
    with pytest.raises(FetchError):
        await Fetcher(user_agent="t", transport=web.transport, resolver=web.resolve).fetch("https://flaky.example.org/")
    assert [r.url.host for r in web.requests] == ips[:1]
    # nor is a TLS failure: every address serves the same certificate
    web.requests.clear()
    web.site("tls.example.org", ips)
    web.page("https://tls.example.org/", lambda r: (_ for _ in ()).throw(httpx2.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED")))
    with pytest.raises(FetchError) as e:
        await Fetcher(user_agent="t", transport=web.transport, resolver=web.resolve).fetch("https://tls.example.org/")
    assert e.value.code == "TLS_ERROR" and len(web.requests) == 1


def test_pinned_url_refuses_an_address_that_was_not_validated():
    from app.reader.url_security import SafeTarget

    t = SafeTarget("https://a.example.org/x", "https", "a.example.org", 443, ("93.184.216.34", "93.184.216.35"))
    assert t.pinned_url("93.184.216.35") == "https://93.184.216.35/x"
    with pytest.raises(ValueError):
        t.pinned_url("10.0.0.1")


# ---- 0.12.0 --------------------------------------------------------------------------------

async def test_a_page_built_to_stall_the_spa_check_does_not(make_services, web):
    """`<div[^>]+id=...` scanned to the end of the document from every "<div"
    that has no ">" after it: quadratic (48 s for 200 KB), with the GIL held, so
    nothing else in the server ran. 40,000 of them now take milliseconds."""
    import time

    services = make_services(mutate=local_only)
    bomb = ("<html><head><title>t</title></head><body><!-- " + "<div " * 40_000 + " --></body></html>").encode()
    web.page("https://docs.example.org/bomb", httpx2.Response(200, headers={"content-type": "text/html"}, content=bomb))
    started = time.perf_counter()
    with pytest.raises(ReadFailed):
        await services.reader.read("https://docs.example.org/bomb")
    assert time.perf_counter() - started < 5  # was about 45 s


def test_spa_root_is_still_recognised():
    from app.reader.extract import _SPA_ROOT

    for html in ('<div id="root"></div>', "<DIV class='x' id='app' data-x=1>\n </div>", '<div data-a="1" id="__next"></div>'):
        assert _SPA_ROOT.search("<body>" + html + "</body>")
    assert not _SPA_ROOT.search('<div id="root">text</div>') and not _SPA_ROOT.search('<div><p id="root"></p></div>')


@pytest.mark.parametrize(("content_type", "body"), [
    ("text/html; charset=undefined", "<html><head><title>t</title></head><body><p>" + "hello world. " * 40 + "</p></body></html>"),
    ("text/html", '<html><head><meta charset="undefined"><title>t</title></head><body><p>' + "hello world. " * 40 + "</p></body></html>"),
    ("text/plain; charset=punycode", "hello world " * 40),
    ("application/json", "[" * 100_000),
])
async def test_what_a_page_declares_cannot_crash_the_local_tier(make_services, web, content_type, body):
    """A charset label that is a Python codec but no text encoding, or JSON
    nested too deep to load, raised through the whole call: INTERNAL_ERROR."""
    services = make_services(mutate=local_only)
    web.page("https://docs.example.org/p", httpx2.Response(200, headers={"content-type": content_type}, content=body.encode()))
    out = (await services.reader.read("https://docs.example.org/p")).payload
    assert out["extraction"]["tier"] == "local" and out["content"]


async def test_a_local_tier_that_raises_is_a_failed_tier(make_services, web, upstream, monkeypatch):
    """Backstop for the parsers: the page decides what they are fed. Their
    exception used to end the call after the provider tiers had been paid for,
    and -- never remembered -- again on every retry."""
    from app.reader import extract

    def boom(*_a, **_k):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(extract, "extract_html", boom)
    services = make_services()
    article(web)
    upstream.on("tavily", "/extract", {"results": [{"url": URL, "raw_content": "x"}], "failed_results": []})
    upstream.on("deepseek", "/v1/tools/fetch", httpx2.Response(500, json={}))
    upstream.on("anysearch", "/v1/extract", httpx2.Response(500, json={}))
    for _ in range(2):
        with pytest.raises(ReadFailed) as e:
            await services.reader.read(URL)
    local = [a for a in e.value.payload["attempts"] if a["tier"] == "local"]
    assert local == [{"tier": "local", "status": "error", "error": {"code": "EXTRACTION_ERROR"}}]
    assert e.value.payload["cache_hit"] is True  # remembered: the second call paid for nothing
    assert len(upstream.requests) == 3


async def test_html_without_a_content_type_is_extracted_as_html(make_services, web):
    services = make_services(mutate=local_only)
    html = (b"\n<!DOCTYPE html><html><head><title>Hello</title><script>var a=1;</script></head><body><nav>menu</nav>"
            b"<article><h1>Hello</h1><p>" + b"Real text of the article. " * 30 + b"</p></article></body></html>")
    web.page("https://docs.example.org/noct", httpx2.Response(200, content=html))  # no Content-Type at all
    out = (await services.reader.read("https://docs.example.org/noct")).payload
    assert out["content_type"] == "text/html" and out["title"] == "Hello"
    assert "<script>" not in out["content"] and "Real text of the article." in out["content"]
    web.page("https://docs.example.org/plain", httpx2.Response(200, content=b"just some plain text. " * 30))
    assert (await services.reader.read("https://docs.example.org/plain")).payload["content_type"] == "text/plain"


async def test_local_extractions_have_their_own_few_threads(services):
    """Parsing has no deadline; pages built to be slow must not be able to take
    every worker thread (authentication and the database run on the same pool)."""
    assert services.reader._extracting.total_tokens == 4


async def test_a_provider_answered_read_does_not_wait_for_an_extraction_slot(services, upstream, web, monkeypatch):
    """The page metadata taken from the probe is a bonus. When the extraction
    slots were all busy with other pages, a read a provider tier had already
    answered waited for one."""
    import threading

    import anyio

    import app.reader.extract as ex

    html = (WEB_DATA / "article.html").read_text(encoding="utf-8")
    for n in range(4):
        web.html(f"https://slow{n}.example.org/p", html)
    web.html("https://docs.example.org/fast", html)
    release, real = threading.Event(), ex.extract_html

    def slow_extract(body, charset, url):
        if "slow" in url:
            release.wait(20)
        return real(body, charset, url)

    monkeypatch.setattr(ex, "extract_html", slow_extract)
    async with anyio.create_task_group() as tg:
        for n in range(4):
            tg.start_soon(lambda n=n: services.reader.read(f"https://slow{n}.example.org/p", preferred_extractor="local"))
        while services.reader._extracting.available_tokens:
            await anyio.sleep(0.01)
        try:
            with anyio.fail_after(5):
                out = await services.reader.read("https://docs.example.org/fast")
        finally:
            release.set()
    assert out.payload["extraction"]["tier"] == "tavily" and out.payload["content"]
