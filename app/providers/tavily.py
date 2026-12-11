"""Tavily Search (POST /search). M0 matrix §4.2.

The base URL is configurable (TAVILY_BASE_URL), so a Tavily-compatible gateway
can be used instead of the official API; its limits are enforced by our
provider budgets.
We never enable `include_answer` (LLM-generated) or `auto_parameters` (may
silently upgrade to advanced = 2 credits).
"""

from __future__ import annotations

from typing import Any

from app.providers.base import (
    BaseSearchProvider,
    ErrorCode,
    ExtractResult,
    ProviderError,
    ProviderResult,
    SearchRequest,
    SearchResult,
)
from app.search.normalize import source_domain, to_utc_iso

CREDITS = {"basic": 1.0, "advanced": 2.0}
# Extract: Tavily's official rate is 1 credit per 5 successful URLs (advanced 2),
# failures free (M0 §4.2) -- but we send one URL per call and a gateway in
# use charged 1 credit per basic extract call (checked on its console on
# 2026-11-15: we had booked 0.2, 5x too low). Effective from 0.4.0; rows booked
# before that keep 0.2 / 0.4. Advanced = 2 keeps Tavily's basic:advanced ratio
# (unverified against the gateway console).
EXTRACT_CREDITS = {"basic": 1.0, "advanced": 2.0}
# Tavily's `country` is an enum of lower-case English names (official OpenAPI).
# Only the code our tools actually send is mapped; anything else is ignored with a note.
COUNTRY_NAMES = {"cn": "china", "china": "china"}


class TavilyProvider(BaseSearchProvider):
    name = "tavily"
    max_results_cap = 20
    billing_unit = "credit"
    supports_extract = True

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "search": True,
            "extract": True,  # POST /extract, one URL per call
            "max_results": self.max_results_cap,
            "params": [
                "query", "max_results", "search_depth", "time_range",
                "include_domains", "exclude_domains", "language", "country",
            ],
        }

    def map_status(self, status: int) -> str:
        if status in (432, 433):
            return ErrorCode.PROVIDER_QUOTA_EXHAUSTED
        if status == 434:
            return ErrorCode.RATE_LIMITED
        return super().map_status(status)

    def estimate_units(self, request: SearchRequest) -> float:
        return CREDITS.get(request.search_depth or "basic", 1.0)

    def billed_units(self, request: SearchRequest, result: ProviderResult) -> float:
        # Tavily charges per request by depth, whether or not results come back.
        return CREDITS.get(request.search_depth or "basic", 1.0)

    def build_payload(self, request: SearchRequest) -> tuple[dict[str, Any], list[str]]:
        notes: list[str] = []
        payload: dict[str, Any] = {
            "query": request.query,
            "max_results": min(request.max_results, self.max_results_cap),
            "search_depth": request.search_depth or "basic",
            "include_answer": False,
            "auto_parameters": False,
            "include_published_date": True,
            "include_raw_content": "markdown" if request.include_content else False,
        }
        if request.max_results > self.max_results_cap:
            notes.append(f"tavily: max_results capped at {self.max_results_cap}")
        if request.time_range:
            payload["time_range"] = request.time_range
        if request.include_domains:
            payload["include_domains"] = list(request.include_domains)[:300]
        if request.exclude_domains:
            payload["exclude_domains"] = list(request.exclude_domains)[:150]
        if request.language:
            payload["language"] = request.language
        if request.country:
            name = COUNTRY_NAMES.get(request.country.lower())
            if name:
                payload["country"] = name
            else:
                notes.append(f"tavily: country {request.country!r} not mapped to Tavily's country enum; ignored")
        if request.vertical:
            notes.append("tavily: vertical capability tags are AnySearch-only; ignored")
        return payload, notes

    async def _search(self, request: SearchRequest) -> ProviderResult:
        payload, notes = self.build_payload(request)
        data, response = await self._request_json("POST", "/search", json_body=payload)
        items = data.get("results") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise self._invalid("missing results[]", response)
        results: list[SearchResult] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            metadata: dict[str, Any] = {}
            if item.get("favicon"):
                metadata["favicon"] = item["favicon"]
            if item.get("published_date"):
                metadata["published_date_note"] = "Tavily estimate: publish or last-update time"
            score = item.get("score")
            results.append(
                SearchResult(
                    title=str(item.get("title") or ""),
                    url=str(item["url"]),
                    snippet=item.get("content") or None,
                    content=item.get("raw_content") or None,
                    published_at=to_utc_iso(item.get("published_date")),
                    source=source_domain(str(item["url"])),
                    provider=self.name,
                    score=float(score) if isinstance(score, int | float) else None,
                    metadata=metadata,
                )
            )
        request_id = data.get("request_id") or self.request_id_from(response)
        return ProviderResult(self.name, results, notes, request_id, response.status_code)

    # ---- extract (M3) -------------------------------------------------------
    def extract_units(self, depth: str) -> float:
        return EXTRACT_CREDITS.get(depth, EXTRACT_CREDITS["basic"])

    async def _extract(self, url: str, depth: str, timeout: float | None) -> ExtractResult:
        payload: dict[str, Any] = {
            "urls": url,
            "extract_depth": depth if depth in EXTRACT_CREDITS else "basic",
            "format": "markdown",
            "include_published_date": True,
            "include_images": False,
        }
        if timeout:
            # Tavily's own per-URL timeout must stay inside our HTTP timeout.
            payload["timeout"] = max(1.0, min(60.0, timeout - 5))
        data, response = await self._request_json("POST", "/extract", json_body=payload, timeout=timeout)
        if not isinstance(data, dict):
            raise self._invalid("extract response is not an object", response)
        request_id = data.get("request_id") or self.request_id_from(response)
        items = [r for r in data.get("results") or [] if isinstance(r, dict) and r.get("raw_content")]
        if not items:
            # HTTP 200 with every URL in failed_results (M0: check both arrays).
            raise ProviderError(
                self.name, ErrorCode.EXTRACT_FAILED, "tavily could not extract this URL",
                http_status=response.status_code, request_id=request_id,
            )
        item = items[0]
        return ExtractResult(
            provider=self.name,
            url=str(item.get("url") or url),
            title=None,  # Tavily Extract returns no title
            content=str(item["raw_content"]),
            content_format="markdown",
            published_at=to_utc_iso(item.get("published_date")),
            truncated=None,
            request_id=request_id,
            http_status=response.status_code,
        )
