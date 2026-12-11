"""Search tools (M2): search_web, search_chinese, search_academic, search_multi.

Each tool picks a route from the configurable routing table; the router calls
one provider and only falls back to a second when a trigger fires. All
returned content is third-party web data -- untrusted, never instructions.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from app.providers.base import SearchRequest
from app.search.router import RoutedSearch, SearchFailed, called_providers
from app.services.container import AppServices
from app.services.usage import CallSummary
from app.tools._common import READ_ONLY, ToolCallError, tracked_call

MAX_QUERY_CHARS = 400
MAX_DOMAINS = 50
_DOMAIN_RE = re.compile(r"^(\*\.)?([a-z0-9-]+\.)*[a-z0-9-]+(\.[a-z]{2,63})?$")

# exa (round 8) is on demand only: it runs when named here, never by routing.
Provider = Literal["tavily", "anysearch", "bocha", "deepseek", "exa"]
TimeRange = Literal["day", "week", "month", "year"]

Query = Annotated[str, Field(description="Search query.", min_length=1, max_length=MAX_QUERY_CHARS)]
MaxResults = Annotated[
    int | None, Field(description="Maximum number of results (default 10, max 20).", ge=1, le=20)
]
TimeRangeArg = Annotated[
    TimeRange | None, Field(description="Only results from the last day / week / month / year.")
]
Domains = Annotated[
    list[str] | None,
    Field(description="Domain list, e.g. [\"python.org\"]. Sub-domains match too.", max_length=MAX_DOMAINS),
]
AllowFallback = Annotated[
    bool,
    Field(
        description=(
            "Allow a second provider when the first fails or its results are thin, irrelevant, "
            "duplicated, stale or lack authoritative sources. Quality fallback uses at most two providers; "
            "after initial providers fail, configured hard-failure providers may be tried in turn."
        )
    ),
]


def _domains(values: list[str] | None, name: str) -> tuple[str, ...]:
    out = []
    for raw in values or []:
        d = raw.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
        if d.startswith("www."):
            d = d[4:]
        if not d or not _DOMAIN_RE.match(d):
            raise ToolCallError({"error": "INVALID_ARGUMENT", "message": f"{name}: {raw!r} is not a domain"})
        out.append(d)
    return tuple(dict.fromkeys(out))


def _query(text: str) -> str:
    q = " ".join(text.split())
    if not q:
        raise ToolCallError({"error": "INVALID_ARGUMENT", "message": "query is empty"})
    return q


def _summarise(summary: CallSummary, routed: list[RoutedSearch]) -> None:
    providers: list[str] = []
    for r in routed:
        for p in r.providers_called:
            if p not in providers:
                providers.append(p)
    summary.providers = providers
    summary.result_count = sum(len(r.results) for r in routed)
    summary.cache_hit = bool(routed) and all(r.cache_hit for r in routed)


def register(mcp: MCPServer, services: AppServices) -> None:
    search = services.search
    default_max = search.config.default_max_results

    def request(
        query: str,
        max_results: int | None,
        *,
        time_range: str | None = None,
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        search_depth: str | None = None,
        language: str | None = None,
        country: str | None = None,
    ) -> SearchRequest:
        return SearchRequest(
            query=_query(query),
            max_results=min(max_results or default_max, search.config.max_results_cap),
            search_depth=search_depth,
            time_range=time_range,
            include_domains=_domains(include_domains, "include_domains"),
            exclude_domains=_domains(exclude_domains, "exclude_domains"),
            language=language,
            country=country,
        )

    async def routed_call(
        ctx: Context, tool: str, route: str, build: Any, preferred: str | None, allow_fallback: bool
    ) -> str:
        async def body(usage_id: int, client_id: str, summary: CallSummary) -> dict[str, Any]:
            req = build()
            try:
                routed = await search.search(
                    route,
                    req,
                    preferred_provider=preferred,
                    allow_fallback=allow_fallback,
                    usage_id=usage_id,
                    client_id=client_id,
                )
            except SearchFailed as exc:
                summary.providers = called_providers(exc.attempts)
                raise ToolCallError(exc.to_dict()) from None
            _summarise(summary, [routed])
            return {"tool": tool, **routed.to_dict()}

        return await tracked_call(services, ctx, tool, body)

    @mcp.tool(annotations=READ_ONLY)
    async def search_web(
        query: Query,
        ctx: Context,
        max_results: MaxResults = None,
        query_type: Annotated[
            Literal["general", "english", "tech_docs", "simple"],
            Field(
                description=(
                    "Picks the route: general (default), english, tech_docs (technical documentation), "
                    "simple (short factual lookups; cheapest provider)."
                )
            ),
        ] = "general",
        search_depth: Annotated[
            Literal["basic", "advanced"] | None,
            Field(description="Tavily only: advanced costs 2 credits instead of 1."),
        ] = None,
        time_range: TimeRangeArg = None,
        include_domains: Domains = None,
        exclude_domains: Domains = None,
        preferred_provider: Annotated[
            Provider | None, Field(description="Try this provider first instead of the route's default.")
        ] = None,
        allow_fallback: AllowFallback = True,
    ) -> str:
        """General web search. Calls one provider from the routing table and only
        adds a second when needed. Returns unified results (title, url, snippet,
        published_at, source, provider, score) plus which providers ran, why a
        fallback happened, ignored parameters and estimated cost."""
        return await routed_call(
            ctx,
            "search_web",
            query_type,
            lambda: request(
                query,
                max_results,
                time_range=time_range,
                include_domains=include_domains,
                exclude_domains=exclude_domains,
                search_depth=search_depth,
            ),
            preferred_provider,
            allow_fallback,
        )

    @mcp.tool(annotations=READ_ONLY)
    async def search_chinese(
        query: Query,
        ctx: Context,
        max_results: MaxResults = None,
        time_range: TimeRangeArg = None,
        include_domains: Domains = None,
        exclude_domains: Domains = None,
        preferred_provider: Annotated[
            Provider | None, Field(description="Try this provider first instead of the route's default.")
        ] = None,
        allow_fallback: AllowFallback = True,
    ) -> str:
        """Chinese-language web search (Chinese news, policy and regulations, domestic
        sites and technical material). Bocha first by default."""
        return await routed_call(
            ctx,
            "search_chinese",
            "chinese",
            lambda: request(
                query,
                max_results,
                time_range=time_range,
                include_domains=include_domains,
                exclude_domains=exclude_domains,
                country="cn",
            ),
            preferred_provider,
            allow_fallback,
        )

    @mcp.tool(annotations=READ_ONLY)
    async def search_academic(
        query: Query,
        ctx: Context,
        field: Annotated[
            Literal["academic", "medical"],
            Field(description="academic (papers, research) or medical (science / medicine)."),
        ] = "academic",
        max_results: MaxResults = None,
        time_range: TimeRangeArg = None,
        allow_fallback: AllowFallback = True,
    ) -> str:
        """Academic and professional search. AnySearch first, using a vertical
        capability only after its official catalog confirms it; falls back when
        no authoritative source (journals, .edu/.gov, arXiv, ...) comes back."""
        return await routed_call(
            ctx,
            "search_academic",
            field,
            lambda: request(query, max_results, time_range=time_range),
            None,
            allow_fallback,
        )

    @mcp.tool(annotations=READ_ONLY)
    async def search_multi(
        queries: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=MAX_QUERY_CHARS)]],
            Field(description="Explicit queries, run as one budgeted batch.", min_length=1),
        ],
        ctx: Context,
        max_results: MaxResults = None,
        query_type: Annotated[
            Literal["general", "english", "tech_docs", "simple", "chinese"],
            Field(description="Route used for every query in the batch."),
        ] = "general",
        allow_fallback: Annotated[
            bool, Field(description="Allow a second provider per query (off by default to bound cost).")
        ] = False,
    ) -> str:
        """Batch search over several explicit queries with bounded concurrency and
        a per-call query limit. Each query counts against this token's quota."""
        limit = search.config.multi_max_queries
        cleaned = list(dict.fromkeys(" ".join(q.split()) for q in queries if q.strip()))

        async def body(usage_id: int, client_id: str, summary: CallSummary) -> dict[str, Any]:
            if not cleaned:
                raise ToolCallError({"error": "INVALID_ARGUMENT", "message": "no non-empty queries"})
            if len(cleaned) > limit:
                raise ToolCallError(
                    {"error": "INVALID_ARGUMENT", "message": f"at most {limit} queries per call ({len(cleaned)} given)"}
                )
            reqs = [
                request(q, max_results, country="cn" if query_type == "chinese" else None) for q in cleaned
            ]
            outcomes = await search.search_many(
                query_type, reqs, allow_fallback=allow_fallback, usage_id=usage_id, client_id=client_id
            )
            ok = [o for o in outcomes if isinstance(o, RoutedSearch)]
            _summarise(summary, ok)
            totals: dict[str, float] = {}
            for o in ok:
                for cur, amount in o.estimated_cost().items():
                    totals[cur] = round(totals.get(cur, 0.0) + amount, 6)
            if not ok:
                raise ToolCallError(
                    {"error": "SEARCH_FAILED", "message": "every query failed", "queries": [o.to_dict() for o in outcomes]}
                )
            return {
                "tool": "search_multi",
                "route": query_type,
                "queries": [o.to_dict() for o in outcomes],
                "estimated_cost": totals,
            }

        units = len(cleaned) if 0 < len(cleaned) <= limit else 1
        return await tracked_call(services, ctx, "search_multi", body, quota_units=units)
