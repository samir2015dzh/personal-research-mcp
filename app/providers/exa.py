"""Exa (round 8): POST /search and POST /contents.

An on-demand supplementary provider: it is in no route, not in the cascade,
not in research topic mode's default fan-out and not in read_url's default
extraction chain. It runs only when a client names it (search tools'
`preferred_provider`, a research query's `providers`, `preferred_extractor`).

Facts from Exa's official docs and OpenAPI spec 2.0.0 (fetched 2026-11-16;
snapshots in the handover repo, samples/round8-exa-docs/):
- Base https://api.exa.ai; auth `Authorization: Bearer <key>` (or x-api-key).
- /search `type`: auto (default) | lite | deep-lite | deep, plus legacy instant /
  fast / deep-reasoning. There is no `neural` type any more. We allow only
  auto and lite: the deep types synthesise answers with a model on Exa's side
  and cost 2-3x more.
- Price per request covers up to 10 results; every result above 10 is extra,
  so numResults is capped at 10. auto / fast $7 per 1k requests, lite /
  instant $4 per 1k; /contents $1 per 1k pages per content type (we ask for
  text only). Responses carry `costDollars.total` (Exa's own estimate); we book
  that, and the table price only when it is missing.
- Results have no relevance score (score stays None).
- /contents reports per-URL failures in `statuses` of an HTTP 200 response.
- Free tier: $10 of credits, reset on the 1st of each month; 10 QPS.
- Error statuses: 401 invalid key, 402 credits / budget exhausted, 403 feature
  disabled / prohibited content / team blocked, 429 rate limit, 503 overloaded
  (not billed), 504 timeout.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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

SEARCH_TYPES = ("auto", "lite")
# USD per request (up to 10 results), Exa pricing page 2026-11-16. Used only
# when a response carries no costDollars.total.
SEARCH_PRICE_USD = {"auto": 0.007, "lite": 0.004}
CONTENTS_PRICE_USD = 0.001  # per page and content type; we request text only
TIME_RANGE_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}
MAX_TEXT_CHARS = 100000  # read_url's own cap (reader.max_content_length_cap)


class ExaProvider(BaseSearchProvider):
    name = "exa"
    max_results_cap = 10  # above 10 results each one is billed extra
    billing_unit = "request"
    supports_extract = True

    @property
    def search_type(self) -> str:
        return self.settings.search_type or "auto"  # [providers.exa] search_type

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "search": True,
            "extract": True,  # POST /contents, one URL per call, text only
            "max_results": self.max_results_cap,
            "search_type": self.search_type,
            "params": ["query", "max_results", "time_range", "include_domains", "exclude_domains", "country"],
        }

    def billed_units(self, request: SearchRequest, result: ProviderResult) -> float:
        return 1.0  # Exa bills every successful request, with or without results

    def build_payload(
        self, request: SearchRequest, now: datetime | None = None
    ) -> tuple[dict[str, Any], list[str]]:
        notes: list[str] = []
        payload: dict[str, Any] = {
            "query": request.query,
            "type": self.search_type,
            "numResults": min(request.max_results, self.max_results_cap),
            # Query-relevant excerpts as the snippet (part of the search price).
            "contents": {"highlights": True},
        }
        if request.max_results > self.max_results_cap:
            notes.append(f"exa: max_results capped at {self.max_results_cap} (each further result is billed extra)")
        if request.include_content:
            payload["contents"]["text"] = {"maxCharacters": MAX_TEXT_CHARS}
        if request.time_range:
            days = TIME_RANGE_DAYS.get(request.time_range)
            if days:
                start = (now or datetime.now(UTC)) - timedelta(days=days)
                payload["startPublishedDate"] = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if request.include_domains:
            payload["includeDomains"] = list(request.include_domains)
        if request.exclude_domains:
            payload["excludeDomains"] = list(request.exclude_domains)
        if request.country:
            code = request.country.strip().upper()
            if len(code) == 2 and code.isalpha():
                payload["userLocation"] = code
            else:
                notes.append(f"exa: country {request.country!r} is not a two-letter ISO code; ignored")
        if request.language:
            notes.append("exa: no language parameter; language ignored")
        if request.search_depth:
            notes.append("exa: search_depth is Tavily-only; ignored")
        if request.vertical:
            notes.append("exa: vertical capability tags are AnySearch-only; ignored")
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
            highlights = [h for h in item.get("highlights") or [] if isinstance(h, str) and h.strip()]
            metadata: dict[str, Any] = {}
            if item.get("author"):
                metadata["author"] = str(item["author"])
            if item.get("favicon"):
                metadata["favicon"] = item["favicon"]
            if item.get("publishedDate"):
                metadata["published_date_note"] = "Exa estimate from the page's HTML"
            results.append(
                SearchResult(
                    title=str(item.get("title") or ""),
                    url=str(item["url"]),
                    snippet=" … ".join(h.strip() for h in highlights) or None,
                    content=item.get("text") or None,
                    published_at=to_utc_iso(item.get("publishedDate")),
                    source=source_domain(str(item["url"])),
                    provider=self.name,
                    score=None,  # Exa returns no relevance score
                    metadata=metadata,
                )
            )
        for notice in data.get("notices") or []:  # Exa: pass notices on with the results
            if isinstance(notice, dict) and notice.get("message"):
                notes.append(f"exa notice {notice.get('code') or ''}: {notice['message']}".replace("  ", " "))
        out = ProviderResult(
            self.name, results, notes, data.get("requestId") or self.request_id_from(response), response.status_code
        )
        out.cost = _cost(data, SEARCH_PRICE_USD.get(self.search_type, SEARCH_PRICE_USD["auto"]))
        return out

    # ---- contents (read_url tier / research reads) ------------------------------------
    async def _extract(self, url: str, depth: str, timeout: float | None) -> ExtractResult:
        payload = {"urls": [url], "text": {"maxCharacters": MAX_TEXT_CHARS}}
        data, response = await self._request_json("POST", "/contents", json_body=payload, timeout=timeout)
        if not isinstance(data, dict):
            raise self._invalid("contents response is not an object", response)
        request_id = data.get("requestId") or self.request_id_from(response)
        for status in data.get("statuses") or []:
            if isinstance(status, dict) and status.get("status") == "error":
                err = status.get("error") if isinstance(status.get("error"), dict) else {}
                tag = str(err.get("tag") or "CRAWL_UNKNOWN_ERROR")
                target = err.get("httpStatusCode")
                raise ProviderError(
                    self.name, ErrorCode.EXTRACT_FAILED,
                    f"exa could not read this URL ({tag}" + (f", page HTTP {target}" if target else "") + ")",
                    http_status=response.status_code, request_id=request_id,
                )
        items = [r for r in data.get("results") or [] if isinstance(r, dict) and r.get("text")]
        if not items:
            raise ProviderError(
                self.name, ErrorCode.EXTRACT_FAILED, "exa returned no text for this URL",
                http_status=response.status_code, request_id=request_id,
            )
        item = items[0]
        notes = [] if depth == "basic" else ["exa: no extraction depth; advanced read as basic"]
        out = ExtractResult(
            provider=self.name,
            url=str(item.get("url") or url),
            title=item.get("title") or None,
            content=str(item["text"]),
            content_format="text",
            published_at=to_utc_iso(item.get("publishedDate")),
            truncated=True if len(item["text"]) >= MAX_TEXT_CHARS else None,
            request_id=request_id,
            http_status=response.status_code,
            notes=notes,
        )
        out.cost = _cost(data, CONTENTS_PRICE_USD)
        return out


def _cost(data: dict[str, Any], table_price: float) -> float:
    """Exa's own estimate for this request (costDollars.total), else the table price."""
    cost = data.get("costDollars")
    total = cost.get("total") if isinstance(cost, dict) else None
    if isinstance(total, int | float) and not isinstance(total, bool) and total >= 0:
        return float(total)
    return table_price
