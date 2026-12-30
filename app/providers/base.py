"""Provider adapter contract (plan-original 3.5) and shared HTTP handling.

Every search provider is wrapped in its own adapter. Adapters translate the
unified `SearchRequest` into the provider's own fields, translate the response
into unified `SearchResult`s, and say explicitly which requested parameters
they could not honour (`ProviderResult.notes`). The router never touches
provider-specific fields.

Error bodies are never logged or returned: some providers put credentials in
them (AnySearch's anonymous-mode 402). Only the HTTP status and the provider's
request id are kept.

Connections: each adapter keeps one HTTP client for its lifetime, so calls to
the same provider reuse a pooled connection instead of paying a TCP + TLS
handshake per request (idle connections are kept KEEPALIVE_SECONDS). The
client is still built by `_client()` -- `trust_env=False` plus OUTBOUND_PROXY --
the only place an upstream client is configured.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx2

logger = logging.getLogger("app.providers")

TIME_RANGES = ("day", "week", "month", "year")
SEARCH_DEPTHS = ("basic", "advanced")
# How long an idle upstream connection is kept for reuse. Short enough that a
# provider / gateway has rarely closed it on its side first.
KEEPALIVE_SECONDS = 30.0


# Wall-clock limit of one request attempt (connect, send, the whole response),
# as a multiple of the per-operation timeout. That timeout alone is not a
# deadline: it restarts with every chunk received, so a response that drips in
# slowly would hold the tool call -- and its pending usage rows -- indefinitely
# (the reason the Web Reader's own fetch has `total_timeout`).
TOTAL_TIMEOUT_FACTOR = 2.0


def pool_limits() -> httpx2.Limits:
    return httpx2.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=KEEPALIVE_SECONDS)


def running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class PooledClient:
    """One lazily built httpx2.AsyncClient that is reused across requests.

    A pool belongs to the event loop its connections were opened on: when the
    holder is used from another loop (CLI commands, tests) a fresh client is
    built instead of reusing sockets of a loop that is gone."""

    def __init__(self, factory: Any):
        self._factory = factory  # () -> httpx2.AsyncClient
        self._client: httpx2.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def get(self) -> httpx2.AsyncClient:
        loop = running_loop()
        if self._client is None or self._client.is_closed or self._loop is not loop:
            self._client = self._factory()
            self._loop = loop
        return self._client

    def adopt(self, other: PooledClient) -> None:
        """Take over `other`'s open client (same egress settings), leaving it empty."""
        self._client, self._loop = other._client, other._loop
        other._client = other._loop = None

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None and not client.is_closed and self._loop is running_loop():
            await client.aclose()
        self._loop = None


class ErrorCode:
    NOT_CONFIGURED = "NOT_CONFIGURED"  # no API key: the adapter refuses to call
    AUTH_FAILED = "AUTH_FAILED"
    INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
    PROVIDER_QUOTA_EXHAUSTED = "PROVIDER_QUOTA_EXHAUSTED"  # quota enforced upstream
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"  # our own budget for that provider is used up
    RATE_LIMITED = "RATE_LIMITED"
    BAD_REQUEST = "BAD_REQUEST"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    NOT_SUPPORTED = "NOT_SUPPORTED"
    # Extract / fetch (M3): the provider answered, but produced no usable text.
    EXTRACT_FAILED = "EXTRACT_FAILED"
    EXTRACT_REFUSED = "EXTRACT_REFUSED"  # provider's safety policy refused the URL


class ProviderError(Exception):
    def __init__(
        self,
        provider: str,
        code: str,
        message: str = "",
        *,
        http_status: int | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
        maybe_billed: bool = False,
    ):
        self.provider = provider
        self.code = code
        self.http_status = http_status
        self.request_id = request_id
        # Seconds after which the same request is worth one more try (429 / 502 /
        # 503 / 504 with no or a short Retry-After); None: do not retry.
        self.retry_after = retry_after
        # The request reached the provider and no answer came back (read timeout,
        # connection lost mid-response): it may have been processed and billed.
        self.maybe_billed = maybe_billed
        self.message = message or code
        super().__init__(f"{provider}: {code}" + (f" (HTTP {http_status})" if http_status else ""))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"provider": self.provider, "code": self.code, "message": self.message}
        if self.http_status is not None:
            out["http_status"] = self.http_status
        if self.request_id:
            out["request_id"] = self.request_id
        return out


class NotSupported(ProviderError):
    def __init__(self, provider: str, capability: str):
        super().__init__(provider, ErrorCode.NOT_SUPPORTED, f"{provider} does not support {capability}")


@dataclass(frozen=True)
class SearchRequest:
    query: str
    max_results: int = 10
    search_depth: str | None = None  # basic | advanced (Tavily only)
    time_range: str | None = None  # day | week | month | year
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    language: str | None = None  # ISO 639-1, e.g. "zh", "en"
    country: str | None = None
    include_content: bool = False  # ask for page content where the provider offers it
    vertical: str | None = None  # AnySearch capability tag, e.g. "academic.paper"

    def fingerprint(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "max_results": self.max_results,
            "search_depth": self.search_depth,
            "time_range": self.time_range,
            "include_domains": sorted(self.include_domains),
            "exclude_domains": sorted(self.exclude_domains),
            "language": self.language,
            "country": self.country,
            "include_content": self.include_content,
            "vertical": self.vertical,
        }


@dataclass
class SearchResult:
    """Unified result (plan-original 3.7). Nothing here is invented: fields the
    provider does not return stay None."""

    title: str
    url: str
    snippet: str | None
    content: str | None
    published_at: str | None
    source: str | None
    provider: str
    score: float | None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "content": self.content,
            "published_at": self.published_at,
            "source": self.source,
            "provider": self.provider,
            "score": self.score,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SearchResult:
        return cls(
            title=data.get("title") or "",
            url=data["url"],
            snippet=data.get("snippet"),
            content=data.get("content"),
            published_at=data.get("published_at"),
            source=data.get("source"),
            provider=data["provider"],
            score=data.get("score"),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class ProviderResult:
    provider: str
    results: list[SearchResult]
    notes: list[str] = field(default_factory=list)
    request_id: str | None = None
    http_status: int | None = 200
    # Results the provider returned before any local post-filtering (billing basis).
    raw_count: int | None = None
    # Cost of this call as the provider itself reports it (Exa: costDollars.total).
    # When set, the gateway books it instead of billed units x configured price.
    cost: float | None = None

    def returned_count(self) -> int:
        return len(self.results) if self.raw_count is None else self.raw_count


EXTRACT_DEPTHS = ("basic", "advanced")


@dataclass
class ExtractResult:
    """One page read through a provider's extract / fetch API (M3).

    `truncated` is only True/False when the provider says so (AnySearch's
    marker); None means unknown -- providers do not report completeness."""

    provider: str
    url: str
    title: str | None
    content: str
    content_format: str = "markdown"  # markdown | text
    published_at: str | None = None
    truncated: bool | None = None
    request_id: str | None = None
    http_status: int | None = 200
    notes: list[str] = field(default_factory=list)
    cost: float | None = None  # provider-reported cost of this call (see ProviderResult.cost)


@dataclass(frozen=True)
class ProviderSettings:
    name: str
    api_key: str = field(default="", repr=False)
    base_url: str = ""
    timeout_seconds: float = 15.0
    retries: int = 1  # extra attempts on 429 / 502 / 503 / 504 only
    proxy: str | None = None  # OUTBOUND_PROXY (None = direct); ambient *_PROXY variables are ignored
    search_type: str = ""  # provider-specific search mode ([providers.exa] search_type: auto | lite)


class BaseSearchProvider:
    """Adapter base. Subclasses implement `_search` and the billing hooks."""

    name: str = "base"
    max_results_cap: int = 10
    # Unit the provider bills in ("request" or "credit").
    billing_unit: str = "request"

    def __init__(self, settings: ProviderSettings, transport: httpx2.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport
        self._pool = PooledClient(self._client)

    def adopt_connections(self, other: BaseSearchProvider) -> None:
        """Keep the pooled connections of the adapter this one replaces (a key
        or base URL changed in the admin WebUI; the egress settings did not)."""
        self._pool.adopt(other._pool)

    async def aclose(self) -> None:
        await self._pool.aclose()

    # ---- contract -------------------------------------------------------
    def configured(self) -> bool:
        return bool(self.settings.api_key)

    def get_capabilities(self) -> dict[str, Any]:
        raise NotImplementedError

    def health_check(self) -> dict[str, Any]:
        """Local check only: calling upstream would cost money on most providers."""
        return {"provider": self.name, "configured": self.configured()}

    # ---- extract (M3) -------------------------------------------------------
    supports_extract: bool = False

    async def extract(self, url: str, *, depth: str = "basic", timeout: float | None = None) -> ExtractResult:
        if not self.supports_extract:
            raise NotSupported(self.name, "extract")
        if not self.configured():
            raise ProviderError(
                self.name, ErrorCode.NOT_CONFIGURED, f"{self.name} API key is not configured"
            )
        return await self._extract(url, depth, timeout)

    async def _extract(self, url: str, depth: str, timeout: float | None) -> ExtractResult:
        raise NotSupported(self.name, "extract")

    def extract_units(self, depth: str) -> float:
        """Units reserved / billed for one successful extract."""
        return 1.0

    def estimate_units(self, request: SearchRequest) -> float:
        """Units reserved against our provider budget before the call."""
        return 1.0

    def billed_units(self, request: SearchRequest, result: ProviderResult) -> float:
        """Units the provider bills for a successful call (per M0 billing rules)."""
        return 1.0 if result.returned_count() else 0.0

    async def search(self, request: SearchRequest) -> ProviderResult:
        if not self.configured():
            raise ProviderError(
                self.name, ErrorCode.NOT_CONFIGURED, f"{self.name} API key is not configured"
            )
        return await self._search(request)

    async def _search(self, request: SearchRequest) -> ProviderResult:
        raise NotImplementedError

    # ---- error mapping ----------------------------------------------------
    def map_status(self, status: int) -> str:
        if status == 401:
            return ErrorCode.AUTH_FAILED
        if status == 403:
            return ErrorCode.AUTH_FAILED
        if status == 402:
            return ErrorCode.INSUFFICIENT_BALANCE
        if status == 429:
            return ErrorCode.RATE_LIMITED
        if status in (400, 413, 415, 422):
            return ErrorCode.BAD_REQUEST
        if status in (408, 504):
            return ErrorCode.TIMEOUT
        if status >= 500:
            return ErrorCode.UPSTREAM_ERROR
        return ErrorCode.UPSTREAM_ERROR

    def request_id_from(self, response: httpx2.Response) -> str | None:
        return response.headers.get("x-request-id")

    # ---- HTTP -------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _client(self, timeout: float | None = None) -> httpx2.AsyncClient:
        """Build an upstream client (the single place its egress is configured).
        Requests go through the pooled instance of it, `self._pool.get()`."""
        return httpx2.AsyncClient(
            transport=self.transport,
            timeout=timeout or self.settings.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            proxy=self.settings.proxy if self.transport is None else None,
            limits=pool_limits(),
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Any = None,
        timeout: float | None = None,
        status_map: dict[int, str] | None = None,
    ) -> tuple[Any, httpx2.Response]:
        """One HTTP attempt. Retrying is the gateway's job (ProviderError.retry_after
        says when it is worth it), so that every attempt takes a QPS slot, a budget
        row and -- inside a research job -- a call of the job's budget."""
        url = self.settings.base_url.rstrip("/") + path
        started = time.monotonic()
        per_operation = timeout or self.settings.timeout_seconds
        total = per_operation * TOTAL_TIMEOUT_FACTOR
        try:
            with anyio.fail_after(total):
                response = await self._pool.get().request(
                    method, url, json=json_body, params=params, headers=self._headers(),
                    timeout=per_operation,
                )
        except httpx2.TimeoutException as exc:
            sent = not isinstance(exc, httpx2.ConnectTimeout | httpx2.PoolTimeout)
            raise ProviderError(self.name, ErrorCode.TIMEOUT, "request timed out", maybe_billed=sent) from exc
        except httpx2.HTTPError as exc:
            sent = not isinstance(
                exc, httpx2.ConnectError | httpx2.UnsupportedProtocol | httpx2.ProxyError | httpx2.LocalProtocolError
            )
            raise ProviderError(
                self.name, ErrorCode.NETWORK_ERROR, f"network error: {type(exc).__name__}", maybe_billed=sent
            ) from exc
        except TimeoutError:
            raise ProviderError(
                self.name, ErrorCode.TIMEOUT, f"no complete response within {total:g}s", maybe_billed=True
            ) from None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        request_id = self.request_id_from(response)
        if response.status_code >= 400:
            code = (status_map or {}).get(response.status_code) or self.map_status(response.status_code)
            # Status and request id only -- never the body (may hold credentials).
            logger.warning(
                "provider error: provider=%s status=%s code=%s request_id=%s latency_ms=%s",
                self.name,
                response.status_code,
                code,
                request_id or "-",
                elapsed_ms,
            )
            raise ProviderError(
                self.name,
                code,
                f"{self.name} returned HTTP {response.status_code}",
                http_status=response.status_code,
                request_id=request_id,
                retry_after=_retry_delay(response) if response.status_code in (429, 502, 503, 504) else None,
            )
        try:
            data = _scrub(response.json())
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            raise ProviderError(
                self.name,
                ErrorCode.INVALID_RESPONSE,
                "response is not valid JSON",
                http_status=response.status_code,
                request_id=request_id,
            ) from exc
        return data, response

    def _invalid(self, what: str, response: httpx2.Response | None = None) -> ProviderError:
        return ProviderError(
            self.name,
            ErrorCode.INVALID_RESPONSE,
            f"unexpected response shape: {what}",
            http_status=response.status_code if response is not None else None,
            request_id=self.request_id_from(response) if response is not None else None,
        )


MAX_RETRY_AFTER_SECONDS = 2.0


RETRY_DELAY_SECONDS = 0.5


def _retry_delay(response: httpx2.Response) -> float | None:
    """Delay before a retry, or None when the provider asks us to wait too long
    (then we fail fast and let the router fall back instead of blocking)."""
    retry_after = response.headers.get("retry-after")
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            return None
        return seconds if 0 <= seconds <= MAX_RETRY_AFTER_SECONDS else None
    return RETRY_DELAY_SECONDS


def _scrub(value: Any) -> Any:
    """Provider JSON with lone surrogates replaced by U+FFFD.

    `"\\ud83d"` (half an emoji: a snippet cut in the middle by a UTF-16 backend)
    is valid JSON and a valid Python str, but it cannot be encoded as UTF-8 --
    and everything downstream does that: the cache, the research store, the tool
    result. One such character failed a paid call after the fact, and a whole
    research job with it."""
    if isinstance(value, str):
        if value.isascii():
            return value
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return value
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {_scrub(k): _scrub(v) for k, v in value.items()}
    return value


def post_filter_domains(
    results: list[SearchResult], include: tuple[str, ...], exclude: tuple[str, ...]
) -> tuple[list[SearchResult], int]:
    """Apply include/exclude domain filters locally, for providers that cannot."""
    from app.search.normalize import domain_matches, source_domain

    kept: list[SearchResult] = []
    for r in results:
        domain = source_domain(r.url)
        if include and not domain_matches(domain, include):
            continue
        if exclude and domain_matches(domain, exclude):
            continue
        kept.append(r)
    return kept, len(results) - len(kept)
