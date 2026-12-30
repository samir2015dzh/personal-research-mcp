"""AnySearch (POST /v1/search, GET /v1/sub-domains). M0 matrix §4.3.

Hard rules (owner ruling 2026-11-14):
- Without an API key the adapter refuses to call. AnySearch would otherwise
  run in anonymous mode, whose 402 body can contain auto-generated account
  credentials.
- No 4xx/5xx body is ever logged or returned (handled in the base class).

Vertical tags are only used after the official capability catalog confirms
them (plan-original 3.2: never guess vertical fields). The catalog call is free
but rate-limited; results are cached in memory.
"""

from __future__ import annotations

import time
from typing import Any

import anyio

from app.providers.base import (
    BaseSearchProvider,
    ErrorCode,
    ExtractResult,
    ProviderError,
    ProviderResult,
    SearchRequest,
    SearchResult,
    post_filter_domains,
)
from app.search.normalize import source_domain

CATALOG_TTL_SECONDS = 24 * 3600
CATALOG_FAILURE_TTL_SECONDS = 60
TRUNCATION_MARKER = "...(content truncated)"
EXTRACT_MAX_CHARS = 50_000
LANGUAGE_MAP = {"zh": "zh-CN", "en": "en"}


class AnySearchProvider(BaseSearchProvider):
    name = "anysearch"
    max_results_cap = 10
    supports_extract = True

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._catalog: dict[str, tuple[float, dict[str, Any]]] = {}
        self._catalog_failed: dict[str, tuple[float, ProviderError]] = {}

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "search": True,
            "extract": True,  # POST /v1/extract, used by read_url
            "max_results": self.max_results_cap,
            "params": ["query", "max_results", "language", "country (as zone cn/intl)", "vertical tag"],
            "post_filtered_locally": ["include_domains", "exclude_domains"],
        }

    def map_status(self, status: int) -> str:
        if status == 402:
            return ErrorCode.PROVIDER_QUOTA_EXHAUSTED
        if status == 403:
            return ErrorCode.AUTH_FAILED
        return super().map_status(status)

    # ---- capability catalog ----------------------------------------------
    async def fetch_catalog(self, domain: str) -> dict[str, Any]:
        """Return {tag: {"description":..., "params": {...}}} for one domain."""
        if not self.configured():
            raise ProviderError(self.name, ErrorCode.NOT_CONFIGURED, "anysearch API key is not configured")
        cached = self._catalog.get(domain)
        if cached and time.monotonic() - cached[0] < CATALOG_TTL_SECONDS:
            return cached[1]
        failed = self._catalog_failed.get(domain)
        if failed and time.monotonic() - failed[0] < CATALOG_FAILURE_TTL_SECONDS:
            raise ProviderError(self.name, failed[1].code, failed[1].message, http_status=failed[1].http_status)
        for last in (False, True):
            try:
                data, response = await self._request_json("GET", "/v1/sub-domains", params=[("domain", domain)])
                if not isinstance(data, dict) or data.get("code") != 0:
                    raise self._invalid("catalog envelope", response)
                break
            except ProviderError as exc:
                # The gateway's retry does not reach this lookup (its failure only
                # downgrades the search), so a 429 / 502 / 503 / 504 gets one more
                # try here.
                if not last and exc.retry_after is not None:
                    await anyio.sleep(exc.retry_after)
                    continue
                # Free but unmetered (no QPS slot, no budget row): when it fails,
                # do not repeat it in front of every search of that domain.
                self._catalog_failed[domain] = (time.monotonic(), exc)
                raise
        self._catalog_failed.pop(domain, None)
        tags: dict[str, Any] = {}
        for group in (data.get("data") or {}).get("domains") or []:
            for sub in group.get("sub_domains") or []:
                if isinstance(sub, dict) and sub.get("sub_domain"):
                    tags[str(sub["sub_domain"])] = {
                        "description": sub.get("description"),
                        "params": sub.get("params") or {},
                    }
        self._catalog[domain] = (time.monotonic(), tags)
        return tags

    async def resolve_vertical(self, tag: str) -> tuple[str | None, str | None]:
        """(tag to use or None, note). Only catalog-confirmed tags without
        required parameters are used; anything else falls back to general search."""
        domain = tag.split(".", 1)[0]
        try:
            catalog = await self.fetch_catalog(domain)
        except ProviderError as exc:
            return None, f"anysearch: capability catalog unavailable ({exc.code}); vertical {tag!r} not used, general search instead"
        entry = catalog.get(tag)
        if entry is None:
            return None, f"anysearch: {tag!r} is not in the official capability catalog; general search instead"
        required = [
            name for name, spec in (entry.get("params") or {}).items()
            if isinstance(spec, dict) and spec.get("required")
        ]
        if required:
            return None, (
                f"anysearch: {tag!r} requires parameters {required} that this tool cannot fill; "
                "general search instead"
            )
        return tag, None

    # ---- search ------------------------------------------------------------
    async def _search(self, request: SearchRequest) -> ProviderResult:
        notes: list[str] = []
        payload: dict[str, Any] = {
            "query": request.query,
            "max_results": max(1, min(request.max_results, self.max_results_cap)),
            "format": "markdown",
        }
        if request.max_results > self.max_results_cap:
            notes.append(f"anysearch: max_results capped at {self.max_results_cap}")
        if request.language:
            payload["language"] = LANGUAGE_MAP.get(request.language, request.language)
        if request.country:
            cc = request.country.lower()
            if cc in ("cn", "china"):
                payload["zone"] = "cn"
            else:
                payload["zone"] = "intl"
        if request.vertical:
            tag, note = await self.resolve_vertical(request.vertical)
            if tag:
                payload["tag"] = tag
            if note:
                notes.append(note)
        if request.time_range:
            notes.append("anysearch: time_range not supported; ignored")
        if request.search_depth:
            notes.append("anysearch: search_depth not supported; ignored")

        data, response = await self._request_json("POST", "/v1/search", json_body=payload)
        if not isinstance(data, dict) or data.get("code") != 0:
            raise self._invalid("envelope code != 0", response)
        items = (data.get("data") or {}).get("results")
        if not isinstance(items, list):
            raise self._invalid("missing data.results[]", response)
        results: list[SearchResult] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            results.append(
                SearchResult(
                    title=str(item.get("title") or ""),
                    url=str(item["url"]),
                    snippet=item.get("snippet") or None,
                    content=(item.get("content") or None) if request.include_content else None,
                    published_at=None,  # AnySearch returns no date
                    source=source_domain(str(item["url"])),
                    provider=self.name,
                    score=None,  # no provider score; never substitute rank
                    metadata={},
                )
            )
        raw_count = len(results)
        if request.include_domains or request.exclude_domains:
            results, dropped = post_filter_domains(results, request.include_domains, request.exclude_domains)
            notes.append(
                f"anysearch: domain filters not supported upstream; applied locally (dropped {dropped})"
            )
        # Billing (base class): one request when successful and non-empty;
        # AnySearch bills its own cache hits too.
        return ProviderResult(
            self.name,
            results,
            notes,
            data.get("request_id") or self.request_id_from(response),
            response.status_code,
            raw_count=raw_count,
        )

    # ---- extract (M3) -----------------------------------------------------------
    EXTRACT_STATUS = {422: ErrorCode.EXTRACT_FAILED}

    async def _extract(self, url: str, depth: str, timeout: float | None) -> ExtractResult:
        # The body may hold only the url field (unknown fields are rejected).
        data, response = await self._request_json(
            "POST", "/v1/extract", json_body={"url": url}, timeout=timeout, status_map=self.EXTRACT_STATUS
        )
        if not isinstance(data, dict) or data.get("code") != 0:
            raise self._invalid("envelope code != 0", response)
        inner = data.get("data") or {}
        content = inner.get("content")
        request_id = data.get("request_id") or self.request_id_from(response)
        if not isinstance(content, str) or not content.strip():
            raise ProviderError(
                self.name, ErrorCode.EXTRACT_FAILED, "anysearch returned no content",
                http_status=response.status_code, request_id=request_id,
            )
        notes = []
        truncated: bool | None = None
        if content.rstrip().endswith(TRUNCATION_MARKER):
            truncated = True
            content = content.rstrip()[: -len(TRUNCATION_MARKER)].rstrip()
        elif len(content) >= EXTRACT_MAX_CHARS:
            truncated = True  # JSON / Markdown are cut at 50,000 chars without a marker
        if depth == "advanced":
            notes.append("anysearch: extract has no depth option; extraction_depth ignored")
        notes.append("anysearch: a successful extract can still be a login or verification page")
        return ExtractResult(
            provider=self.name,
            url=url,
            title=(inner.get("title") or None),
            content=content,
            content_format="text",  # cleaned content; format not selectable
            truncated=truncated,
            request_id=request_id,
            http_status=response.status_code,
            notes=notes,
        )
