"""GitHub REST client (M4): auth headers, budgets, error mapping, pagination.

- Every request is counted in usage_upstream (provider "github", or
  "github-search" for Code Search) *before* it is sent, against the rolling
  budgets of GitHubSettings: REST <= 4,500 / hour, Code Search <= 9 / minute.
  An exhausted budget fails fast with GITHUB_RATE_LIMITED -- GitHub is never
  pushed into its own limits.
- Upstream errors become GitHubError with a machine-readable code. Only the
  status, GitHub's request id and our code are logged -- never a response body,
  never the token.
- Redirects are followed by hand and only within the API host, so the token is
  never sent anywhere else.
- One HTTP client for the lifetime of the reader: a tool call is usually
  several REST requests (repository, ref, content; up to hundreds for a large
  tree), which now share a pooled connection instead of a TLS handshake each.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx2

from app.github.config import GitHubSettings
from app.providers.base import PooledClient, pool_limits
from app.services.usage import (
    UP_CANCELLED,
    UP_ERROR,
    UP_OK,
    BudgetExhausted,
    UpstreamOutcome,
    UsageService,
)

logger = logging.getLogger("app.github")

PROVIDER_REST = "github"
PROVIDER_SEARCH = "github-search"
ACCEPT_JSON = "application/vnd.github+json"
ACCEPT_RAW = "application/vnd.github.raw+json"
ACCEPT_SHA = "application/vnd.github.sha"
ACCEPT_DIFF = "application/vnd.github.diff"
ACCEPT_TEXT_MATCH = "application/vnd.github.text-match+json"
MAX_REDIRECTS = 3
_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="([^"]+)"')


class GitHubError(Exception):
    """A GitHub tool failure the client should see (code + message, no secrets)."""

    def __init__(self, code: str, message: str, *, http_status: int | None = None, **extra: Any):
        self.code = code
        self.message = message
        self.http_status = http_status
        self.extra = extra
        super().__init__(f"{code}: {message}")

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.http_status is not None:
            out["http_status"] = self.http_status
        out.update({k: v for k, v in self.extra.items() if v is not None})
        return out


def not_configured() -> GitHubError:
    return GitHubError(
        "GITHUB_NOT_CONFIGURED",
        "GitHub Reader is not configured on this server (GITHUB_TOKEN is not set); no GitHub request was made.",
        status="not_configured",
    )


@dataclass
class CallContext:
    """Per tool call: who is asking (usage / access control) and what it cost."""

    client_id: str = "unknown"
    usage_id: int | None = None
    requests: int = 0
    providers: list[str] = field(default_factory=list)
    # repositories this call resolved from the metadata cache (see GitHubReader.forget_cached)
    cached_repos: list[tuple[str, str]] = field(default_factory=list)

    def used(self, provider: str) -> None:
        self.requests += 1
        if provider not in self.providers:
            self.providers.append(provider)


@dataclass
class GitHubResponse:
    status: int
    headers: httpx2.Headers
    body: bytes

    def json(self) -> Any:
        import json

        return json.loads(self.body) if self.body else None

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def links(self) -> dict[str, str]:
        return {rel: url for url, rel in _LINK_RE.findall(self.headers.get("link", ""))}

    @property
    def has_next(self) -> bool:
        return "next" in self.links


def _iso_from_epoch(raw: str | None) -> str | None:
    try:
        return datetime.fromtimestamp(int(raw or ""), UTC).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError):
        return None


class GitHubClient:
    def __init__(
        self,
        settings: GitHubSettings,
        usage: UsageService,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.usage = usage
        self.transport = transport
        self._api_host = urlsplit(settings.api_url).netloc.lower()
        self._pool = PooledClient(self._client)

    def _client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=self.transport, timeout=self.settings.timeout_seconds, follow_redirects=False,
            trust_env=False, proxy=self.settings.proxy if self.transport is None else None,
            limits=pool_limits(),
        )

    async def aclose(self) -> None:
        await self._pool.aclose()

    @property
    def configured(self) -> bool:
        return self.settings.configured

    def _headers(self, accept: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.token}",
            "Accept": accept,
            "X-GitHub-Api-Version": self.settings.api_version,
            "User-Agent": "personal-research-mcp",
        }

    async def _reserve(self, ctx: CallContext, provider: str, path: str) -> int:
        budget = self.settings.search_budget if provider == PROVIDER_SEARCH else self.settings.rest_budget
        digest = hashlib.sha256(path.encode()).hexdigest()[:32]
        try:
            return await anyio.to_thread.run_sync(
                lambda: self.usage.reserve_upstream(
                    usage_id=ctx.usage_id, client_id=ctx.client_id, provider=provider,
                    operation="search" if provider == PROVIDER_SEARCH else "rest",
                    request_hash=digest, units=0.0, unit="request", currency=None, budgets=(budget,),
                )
            )
        except BudgetExhausted as exc:
            logger.warning("github: internal budget exhausted (%s)", exc.budget)
            raise GitHubError(
                "GITHUB_RATE_LIMITED",
                f"this server's own GitHub budget is used up ({exc.budget}); try again later",
                scope="server_budget", budget=exc.budget,
                retry_after_seconds=budget.seconds,
            ) from None

    async def get(
        self,
        ctx: CallContext,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str = ACCEPT_JSON,
        search: bool = False,
        max_bytes: int | None = None,
        follow_redirects: bool = False,
    ) -> GitHubResponse:
        """GET `path` (relative to the API root). Raises GitHubError on any failure.

        max_bytes: refuse (GITHUB_FILE_TOO_LARGE) bodies larger than this.
        follow_redirects: only for a request whose RESPONSE the caller checks
        access on (the repository lookup). Everything else is requested under a
        repository that was already checked, and a redirect can leave it: GitHub
        answers a transferred issue with a 301 to its new repository, which may
        be private. Such a redirect is refused (GITHUB_MOVED), never followed.
        """
        if not self.configured:
            raise not_configured()
        provider = PROVIDER_SEARCH if search else PROVIDER_REST
        url = self.settings.api_url.rstrip("/") + path
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        for _hop in range(MAX_REDIRECTS + 1):
            upstream_id = await self._reserve(ctx, provider, urlsplit(url).path)
            ctx.used(provider)
            started = time.monotonic()
            outcome = UpstreamOutcome(status=UP_ERROR)
            try:
                response = await self._send(url, clean_params, accept, max_bytes)
                outcome.http_status = response.status
                if response.status in (301, 302, 307, 308):
                    if not follow_redirects:
                        outcome.error_code = "GITHUB_MOVED"
                        raise GitHubError(
                            "GITHUB_MOVED",
                            "GitHub answered with a redirect: this item has moved (for example an issue "
                            "transferred to another repository). The redirect is not followed.",
                            http_status=response.status,
                        )
                    location = response.headers.get("location", "")
                    target = httpx2.URL(url).join(location)
                    if target.scheme != "https" or target.netloc.decode().lower() != self._api_host:
                        outcome.error_code = "GITHUB_REDIRECT_REFUSED"
                        raise GitHubError(
                            "GITHUB_UPSTREAM_ERROR", "GitHub redirected outside its API host; not followed",
                            http_status=response.status,
                        )
                    outcome.status = UP_OK
                    url, clean_params = str(target), {}
                    continue
                if response.status >= 400:
                    err = self._error(response, path)
                    outcome.error_code = err.code
                    raise err
                outcome.status = UP_OK
                return response
            except GitHubError as exc:
                outcome.error_code = outcome.error_code or exc.code
                raise
            except anyio.get_cancelled_exc_class():
                outcome.status, outcome.error_code = UP_CANCELLED, "CANCELLED"
                raise
            finally:
                outcome.latency_ms = int((time.monotonic() - started) * 1000)
                # Shielded: a cancelled call still closes its row (it stays counted in the budget).
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(self.usage.finish_upstream, upstream_id, outcome)
        raise GitHubError("GITHUB_UPSTREAM_ERROR", "too many redirects from GitHub")

    async def _send(
        self, url: str, params: dict[str, Any], accept: str, max_bytes: int | None
    ) -> GitHubResponse:
        try:
            # The per-operation timeout restarts with every chunk; this bounds the whole
            # request (connect, headers, the complete body) by the clock.
            with anyio.fail_after(self.settings.total_timeout_seconds):
                return await self._receive(url, params, accept, max_bytes)
        except httpx2.TimeoutException:
            raise GitHubError("GITHUB_TIMEOUT", "GitHub did not answer in time") from None
        except httpx2.HTTPError as exc:
            raise GitHubError("GITHUB_NETWORK_ERROR", f"network error talking to GitHub: {type(exc).__name__}") from None
        except TimeoutError:
            raise GitHubError(
                "GITHUB_TIMEOUT",
                f"GitHub's response was not complete within {self.settings.total_timeout_seconds:g}s",
            ) from None

    async def _receive(
        self, url: str, params: dict[str, Any], accept: str, max_bytes: int | None
    ) -> GitHubResponse:
        async with self._pool.get().stream("GET", url, params=params, headers=self._headers(accept)) as r:
            body = bytearray()
            if r.status_code < 300:
                declared = r.headers.get("content-length")
                if max_bytes is not None and declared and declared.isdigit() and int(declared) > max_bytes:
                    raise GitHubError(
                        "GITHUB_FILE_TOO_LARGE",
                        f"content is {int(declared)} bytes, above this server's limit of {max_bytes}",
                        size=int(declared), limit=max_bytes,
                    )
                async for chunk in r.aiter_bytes():
                    body.extend(chunk)
                    if max_bytes is not None and len(body) > max_bytes:
                        raise GitHubError(
                            "GITHUB_FILE_TOO_LARGE",
                            f"content is larger than this server's limit of {max_bytes} bytes",
                            limit=max_bytes,
                        )
            # error bodies are not read: never logged, never returned
            return GitHubResponse(r.status_code, r.headers, bytes(body))

    def _error(self, response: GitHubResponse, path: str) -> GitHubError:
        status = response.status
        request_id = response.headers.get("x-github-request-id")
        h = response.headers
        if status == 401:
            err = GitHubError("GITHUB_AUTH_FAILED", "GitHub rejected this server's GITHUB_TOKEN (expired or revoked?)",
                              http_status=status)
        elif status in (403, 429) and (h.get("x-ratelimit-remaining") == "0" or h.get("retry-after")):
            retry = h.get("retry-after")
            err = GitHubError(
                "GITHUB_RATE_LIMITED", "GitHub's rate limit was hit; try again later", http_status=status,
                scope="github", resets_at=_iso_from_epoch(h.get("x-ratelimit-reset")),
                retry_after_seconds=int(retry) if retry and retry.isdigit() else None,
            )
        elif status == 403:
            err = GitHubError(
                "GITHUB_FORBIDDEN",
                "GitHub refused access (the server's token lacks the permission, or the resource is restricted)",
                http_status=status,
            )
        elif status == 404:
            err = GitHubError(
                "GITHUB_NOT_FOUND",
                "not found on GitHub -- it does not exist, or this server's token cannot see it",
                http_status=status,
            )
        elif status == 409:
            err = GitHubError("GITHUB_CONFLICT", "GitHub reported a conflict (for example: the repository is empty)",
                              http_status=status)
        elif status in (400, 406, 422):
            err = GitHubError("GITHUB_INVALID_REQUEST", "GitHub could not process this request", http_status=status)
        else:
            err = GitHubError("GITHUB_UPSTREAM_ERROR", f"GitHub returned HTTP {status}", http_status=status)
        logger.warning(
            "github error: status=%s code=%s path=%s request_id=%s", status, err.code, path, request_id or "-"
        )
        return err
