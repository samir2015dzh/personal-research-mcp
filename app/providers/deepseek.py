"""DeepSeek Search (POST /v1/tools/search). M0 matrix §4.1.

Filters have no request fields; they go into the query as search syntax
(`site:`, `-site:`, `lang:`, `after:`), and the whole query must stay within
128 characters. If the syntax would not fit, domain filters are applied
locally instead and the note says so.

Fetch (POST /v1/tools/fetch, M3 Web Reader chain): returns title + Markdown;
403 = refused by DeepSeek's safety policy, 404 = no usable content. Only
HTTP 200 with content is billed. Fetch has its own 25 QPS account limit.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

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
from app.search.normalize import source_domain, time_range_start, to_utc_iso

MAX_QUERY_CHARS = 128


class DeepSeekProvider(BaseSearchProvider):
    name = "deepseek"
    max_results_cap = 50
    supports_extract = True

    def __init__(self, *args: Any, now: Any = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._now = now  # injectable clock for tests

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "search": True,
            "extract": True,  # Fetch (POST /v1/tools/fetch), used by read_url
            "max_results": self.max_results_cap,
            "params": ["query", "max_results", "include_content"],
            "query_syntax": ["time_range (after:)", "include_domains (site:)", "exclude_domains (-site:)", "language (lang:)"],
        }

    def map_status(self, status: int) -> str:
        if status == 402:
            return ErrorCode.INSUFFICIENT_BALANCE
        return super().map_status(status)

    def build_query(self, request: SearchRequest) -> tuple[str, list[str], bool]:
        """Return (query with syntax, notes, domains_applied_upstream)."""
        notes: list[str] = []
        base = request.query.strip()
        if not base:
            raise ProviderError(self.name, ErrorCode.BAD_REQUEST, "query is empty")
        if len(base) > MAX_QUERY_CHARS:
            raise ProviderError(
                self.name, ErrorCode.BAD_REQUEST, f"query longer than {MAX_QUERY_CHARS} characters"
            )
        extra: list[str] = []
        if request.time_range:
            now = self._now() if callable(self._now) else datetime.now().astimezone()
            extra.append("after:" + time_range_start(request.time_range, now).strftime("%Y-%m-%d"))
        if request.language:
            extra.append(f"lang:{request.language}")
        domain_terms: list[str] = []
        if request.include_domains:
            sites = [f"site:{d}" for d in request.include_domains]
            domain_terms.append(sites[0] if len(sites) == 1 else "(" + " OR ".join(sites) + ")")
        domain_terms.extend(f"-site:{d}" for d in request.exclude_domains)

        with_domains = " ".join([base, *domain_terms, *extra])
        if len(with_domains) <= MAX_QUERY_CHARS:
            return with_domains, notes, True
        without_domains = " ".join([base, *extra])
        if len(without_domains) <= MAX_QUERY_CHARS:
            if domain_terms:
                notes.append("deepseek: domain filters do not fit in the 128-char query; applied locally")
            return without_domains, notes, False
        notes.append("deepseek: filters do not fit in the 128-char query; time/language filters dropped, domains applied locally")
        return base, notes, False

    async def _search(self, request: SearchRequest) -> ProviderResult:
        query, notes, domains_upstream = self.build_query(request)
        if request.country:
            notes.append("deepseek: country not supported (it localises by IP address); ignored")
        if request.search_depth:
            notes.append("deepseek: search_depth not supported; ignored")
        if request.vertical:
            notes.append("deepseek: vertical capability tags are AnySearch-only; ignored")
        payload: dict[str, Any] = {
            "query": query,
            "count": max(1, min(request.max_results, self.max_results_cap)),
            "need_content": bool(request.include_content),
        }
        data, response = await self._request_json("POST", "/v1/tools/search", json_body=payload)
        items = data.get("results") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise self._invalid("missing results[]", response)
        results: list[SearchResult] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            metadata: dict[str, Any] = {}
            for key in ("site_name", "site_icon", "summary", "authority"):
                if item.get(key) not in (None, ""):
                    metadata[key] = item[key]
            score = item.get("rerank_score")
            if isinstance(score, int | float):
                metadata["score_scale"] = "deepseek rerank_score 0-3 (>=1.5 high quality)"
            results.append(
                SearchResult(
                    title=str(item.get("title") or ""),
                    url=str(item["url"]),
                    snippet=item.get("snippet") or None,
                    content=(item.get("content") or None) if request.include_content else None,
                    published_at=to_utc_iso(item.get("date")),
                    source=source_domain(str(item["url"])),
                    provider=self.name,
                    score=float(score) if isinstance(score, int | float) else None,
                    metadata=metadata,
                )
            )
        raw_count = len(results)
        if not domains_upstream and (request.include_domains or request.exclude_domains):
            results, _ = post_filter_domains(results, request.include_domains, request.exclude_domains)
        return ProviderResult(
            self.name, results, notes, self.request_id_from(response), response.status_code, raw_count=raw_count
        )

    # ---- fetch (M3) -----------------------------------------------------------
    FETCH_STATUS = {403: ErrorCode.EXTRACT_REFUSED, 404: ErrorCode.EXTRACT_FAILED}

    async def _extract(self, url: str, depth: str, timeout: float | None) -> ExtractResult:
        data, response = await self._request_json(
            "POST", "/v1/tools/fetch", json_body={"url": url}, timeout=timeout, status_map=self.FETCH_STATUS
        )
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise self._invalid("fetch response without content", response)
        content = data["content"]
        if not content.strip():
            raise ProviderError(
                self.name, ErrorCode.EXTRACT_FAILED, "deepseek returned no content",
                http_status=response.status_code, request_id=self.request_id_from(response),
            )
        notes = []
        if depth == "advanced":
            notes.append("deepseek: fetch has no depth option; extraction_depth ignored")
        return ExtractResult(
            provider=self.name,
            url=url,
            title=(data.get("title") or None),
            content=content,
            content_format="markdown",
            truncated=None,  # Fetch has no truncation flag (M0 §4.1)
            request_id=self.request_id_from(response),
            http_status=response.status_code,
            notes=notes,
        )
