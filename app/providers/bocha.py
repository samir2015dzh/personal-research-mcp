"""Bocha Web Search (POST /v1/web-search). M0 matrix §4.4.

- 403 means "insufficient balance", not an auth failure.
- Only `datePublished` is used (UTC+8); `dateLastCrawled` is mislabelled upstream.
- The AI Search API (LLM-generated, ¥0.06/call) is never used.
"""

from __future__ import annotations

from typing import Any

from app.providers.base import (
    BaseSearchProvider,
    ErrorCode,
    ProviderResult,
    SearchRequest,
    SearchResult,
)
from app.search.normalize import CHINA_TZ, source_domain, to_utc_iso

FRESHNESS = {"day": "oneDay", "week": "oneWeek", "month": "oneMonth", "year": "oneYear"}


class BochaProvider(BaseSearchProvider):
    name = "bocha"
    max_results_cap = 50

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "search": True,
            "extract": False,  # Bocha has no extraction API
            "max_results": self.max_results_cap,
            "params": ["query", "max_results", "time_range", "include_domains", "exclude_domains"],
        }

    def map_status(self, status: int) -> str:
        if status == 403:
            return ErrorCode.INSUFFICIENT_BALANCE
        return super().map_status(status)

    def billed_units(self, request: SearchRequest, result: ProviderResult) -> float:
        # Bocha bills per call; treat every successful call as billed (conservative:
        # the docs do not say empty results are free).
        return 1.0

    def build_payload(self, request: SearchRequest) -> tuple[dict[str, Any], list[str]]:
        notes: list[str] = []
        payload: dict[str, Any] = {
            "query": request.query,
            "count": max(1, min(request.max_results, self.max_results_cap)),
            "summary": bool(request.include_content),
            "freshness": FRESHNESS.get(request.time_range or "", "noLimit"),
        }
        if request.include_domains:
            payload["include"] = "|".join(list(request.include_domains)[:100])
        if request.exclude_domains:
            payload["exclude"] = "|".join(list(request.exclude_domains)[:100])
        if request.language:
            notes.append("bocha: language not supported; ignored")
        if request.country:
            notes.append("bocha: country not supported; ignored")
        if request.search_depth:
            notes.append("bocha: search_depth not supported; ignored")
        if request.vertical:
            notes.append("bocha: vertical capability tags are AnySearch-only; ignored")
        if request.include_content:
            notes.append("bocha: no page content available; long summary returned in metadata.summary")
        return payload, notes

    async def _search(self, request: SearchRequest) -> ProviderResult:
        payload, notes = self.build_payload(request)
        data, response = await self._request_json("POST", "/v1/web-search", json_body=payload)
        if not isinstance(data, dict):
            raise self._invalid("not an object", response)
        code = data.get("code")
        if code not in (200, "200", None):
            raise self._invalid(f"envelope code {code!r}", response)
        pages = ((data.get("data") or {}).get("webPages") or {}).get("value")
        if pages is None:
            pages = []  # no webPages block = no results
        if not isinstance(pages, list):
            raise self._invalid("data.webPages.value is not a list", response)
        results: list[SearchResult] = []
        for item in pages:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            metadata: dict[str, Any] = {}
            for src, dst in (("siteName", "site_name"), ("siteIcon", "site_icon"), ("language", "language")):
                if item.get(src):
                    metadata[dst] = item[src]
            if request.include_content and item.get("summary"):
                metadata["summary"] = item["summary"]
            results.append(
                SearchResult(
                    title=str(item.get("name") or ""),
                    url=str(item["url"]),
                    snippet=item.get("snippet") or None,
                    content=None,  # Bocha's summary is not page content
                    published_at=to_utc_iso(item.get("datePublished"), naive_tz=CHINA_TZ),
                    source=source_domain(str(item["url"])),
                    provider=self.name,
                    score=None,
                    metadata=metadata,
                )
            )
        return ProviderResult(self.name, results, notes, data.get("log_id"), response.status_code)
