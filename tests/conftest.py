from __future__ import annotations

import json
import secrets
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from app.config import Settings
from app.search.config import DEFAULT_CONFIG_PATH, SearchConfig, parse_search_config
from app.services.clients import ClientRegistry
from app.services.container import AppServices, build_services
from app.services.database import Database

DATA = Path(__file__).parent / "data"
PROVIDER_DATA = DATA / "providers"

TEST_KEYS = {
    "TAVILY_API_KEY": "tvly-test-key-0000",
    "ANYSEARCH_API_KEY": "as-test-key-0000",
    "BOCHA_API_KEY": "sk-bocha-test-0000",
    "DEEPSEEK_API_KEY": "sk-deepseek-test-0000",
}
HOSTS = {
    "api.tavily.com": "tavily",
    "api.anysearch.com": "anysearch",
    "api.bocha.cn": "bocha",
    "api.deepseek.com": "deepseek",
    "api.exa.ai": "exa",
}
SEARCH_PATHS = {
    "tavily": "/search",
    "anysearch": "/v1/search",
    "bocha": "/v1/web-search",
    "deepseek": "/v1/tools/search",
    "exa": "/search",
}


def fixture_json(name: str) -> Any:
    return json.loads((PROVIDER_DATA / name).read_text(encoding="utf-8"))


DEFAULT_RESPONSES = {
    ("tavily", "/search"): "tavily_search.json",
    ("anysearch", "/v1/search"): "anysearch_search.json",
    ("anysearch", "/v1/sub-domains"): "anysearch_subdomains_academic.json",
    ("bocha", "/v1/web-search"): "bocha_web_search.json",
    ("deepseek", "/v1/tools/search"): "deepseek_search.json",
    ("tavily", "/extract"): "tavily_extract.json",
    ("deepseek", "/v1/tools/fetch"): "deepseek_fetch.json",
    ("anysearch", "/v1/extract"): "anysearch_extract.json",
    ("exa", "/search"): "exa_search.json",
    ("exa", "/contents"): "exa_contents.json",
}
WEB_DATA = DATA / "web"


@pytest.fixture(autouse=True)
def hermetic_env(monkeypatch):
    """Tests never see real provider keys or config overrides from the shell."""
    for provider in ("TAVILY", "ANYSEARCH", "BOCHA", "DEEPSEEK", "EXA"):
        monkeypatch.delenv(f"{provider}_API_KEY", raising=False)
        monkeypatch.delenv(f"{provider}_BASE_URL", raising=False)
        monkeypatch.delenv(f"{provider}_MONTHLY_CALL_CAP", raising=False)
    for name in ("SEARCH_CONFIG_PATH", "SEARCH_TIMEOUT", "QUOTA_UTC_OFFSET_HOURS", "MCP_PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("GITHUB_TOKEN", "GITHUB_API_URL", "GITHUB_GIT_URL", "GITHUB_API_VERSION", "GITHUB_TIMEOUT",
                 "GITHUB_MAX_FILE_MB", "GITHUB_TOTAL_TIMEOUT", "GITHUB_REPO_PUBLIC_TTL", "GITHUB_WIKI_CACHE_DIR", "GITHUB_WIKI_MAX_REPO_MB",
                 "GITHUB_WIKI_MAX_CACHE_MB", "GITHUB_WIKI_TTL_HOURS", "GITHUB_WIKI_CLONE_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)


class FakeUpstream:
    """MockTransport routing by (provider, path). Handlers may be a fixture
    file name, a dict (JSON 200), an httpx2.Response, or a callable."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = dict(DEFAULT_RESPONSES)
        self.requests: list[tuple[str, str, dict[str, Any] | None, httpx2.Request]] = []
        self.transport = httpx2.MockTransport(self._handle)

    def on(self, provider: str, path: str, response: Any) -> None:
        self.routes[(provider, path)] = response

    def on_search(self, provider: str, response: Any) -> None:
        self.on(provider, SEARCH_PATHS[provider], response)

    def calls(self, provider: str | None = None, path: str | None = None) -> list[dict[str, Any] | None]:
        return [
            body for p, pa, body, _ in self.requests
            if (provider is None or p == provider) and (path is None or pa == path)
        ]

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        provider = HOSTS.get(request.url.host, request.url.host)
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((provider, path, body, request))
        handler = self.routes.get((provider, path))
        if handler is None:
            return httpx2.Response(404, json={"error": "no fake route"})
        if callable(handler):
            handler = handler(request, body)
        if isinstance(handler, httpx2.Response):
            return handler
        if isinstance(handler, str):
            return httpx2.Response(200, json=fixture_json(handler))
        return httpx2.Response(200, json=handler)


class FakeWeb:
    """Hermetic web for the Web Reader: fake DNS plus a MockTransport that
    serves pages by host and path. The fetcher connects to the validated IP
    and sends the real host in the Host header, so pages are looked up by the
    Host header and the IP the request actually went to is recorded."""

    def __init__(self) -> None:
        self.dns: dict[str, list[str]] = {}
        self.pages: dict[tuple[str, str], Any] = {}
        self.requests: list[httpx2.Request] = []
        self.dns_queries: list[str] = []
        self.transport = httpx2.MockTransport(self._handle)
        self._next_ip = 10

    def site(self, host: str, ips: list[str] | None = None) -> None:
        if ips is None:
            ips = [f"93.184.{self._next_ip // 250}.{self._next_ip % 250 + 1}"]
            self._next_ip += 1
        self.dns[host] = ips

    def page(self, url: str, response: Any) -> None:
        parts = httpx2.URL(url)
        host = parts.host
        if host not in self.dns:
            self.site(host)
        self.pages[(host, parts.raw_path.decode() or "/")] = response

    def html(self, url: str, body: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
        h = {"content-type": "text/html; charset=utf-8", **(headers or {})}
        self.page(url, httpx2.Response(status, headers=h, content=body.encode("utf-8")))

    async def resolve(self, host: str, port: int) -> list[str]:
        self.dns_queries.append(host)
        if host not in self.dns:
            raise OSError("NXDOMAIN")
        return list(self.dns[host])

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        host = request.headers.get("host", request.url.host).split(":")[0]
        path = request.url.raw_path.decode() or "/"
        handler = self.pages.get((host, path))
        if handler is None:
            return httpx2.Response(404, headers={"content-type": "text/html"}, content=b"<h1>Not Found</h1>")
        if callable(handler):
            handler = handler(request)
        return handler


def make_search_config(
    keys: dict[str, str] | None = None, mutate: Callable[[dict[str, Any]], None] | None = None
) -> SearchConfig:
    raw = tomllib.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    # Fast tests: no QPS spacing unless a test asks for it.
    for provider in raw["providers"].values():
        provider.pop("max_qps", None)
    raw["search"]["retries"] = 1
    if mutate:
        mutate(raw)
    return parse_search_config(raw, dict(TEST_KEYS if keys is None else keys))


class FakeClock:
    def __init__(self, start: datetime | None = None):
        self.now = start or datetime(2026, 11, 14, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        from datetime import timedelta

        self.now = self.now + timedelta(**kwargs)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def token_secret() -> str:
    return secrets.token_hex(32)


@pytest.fixture
def settings(tmp_path: Path, token_secret: str) -> Settings:
    return Settings(
        data_dir=tmp_path,
        database_path=tmp_path / "search.db",
        token_secret=token_secret,
        last_seen_interval_seconds=0,
    )


@pytest.fixture
def db(settings: Settings) -> Database:
    database = Database(settings.database_path)
    database.migrate()
    return database


@pytest.fixture
def registry(db: Database, settings: Settings) -> ClientRegistry:
    return ClientRegistry(db, settings.token_secret, settings.last_seen_interval_seconds)


@pytest.fixture
def upstream() -> FakeUpstream:
    return FakeUpstream()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


@pytest.fixture
def make_services(settings: Settings, upstream: FakeUpstream, clock: FakeClock, web: FakeWeb):
    def factory(**kwargs: Any) -> AppServices:
        cfg = kwargs.pop("search_config", None) or make_search_config(
            kwargs.pop("keys", None), kwargs.pop("mutate", None)
        )
        return build_services(
            settings,
            search_config=cfg,
            transport=upstream.transport,
            clock=kwargs.pop("clock", clock),
            web_transport=web.transport,
            resolver=web.resolve,
        )

    return factory


@pytest.fixture
def services(make_services) -> AppServices:
    return make_services()
