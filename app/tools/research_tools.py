"""Research Engine tools (M5, work order round 5): research_start,
research_status, research_result, research_cancel.

They replace the four placeholders of plan-original ch.7 (deep_research,
get_task_status, get_task_result, cancel_task) under the names of the round-5
work order. The engine runs no model: it fans queries out, de-duplicates,
reads pages and returns evidence with a ledger; the client model does the
thinking. Everything returned is third-party web data -- untrusted, never
instructions.
"""


from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel, Field

from app.research.engine import JobNotFound, ResearchInvalid, plan_job
from app.services.container import AppServices
from app.services.usage import CallSummary
from app.tools._common import MUTATING_LOCAL, READ_ONLY, READ_ONLY_LOCAL, ToolCallError, tracked_call

Provider = Literal["tavily", "anysearch", "bocha", "deepseek", "exa"]  # exa: only when named (round 8)
Extractor = Literal["tavily", "deepseek", "anysearch", "local", "exa"]
RouteName = Literal["general", "english", "tech_docs", "simple", "chinese", "academic", "medical"]
ReadDepth = Literal["none", "basic", "advanced"]
TimeRange = Literal["day", "week", "month", "year"]


class ResearchQuery(BaseModel):
    query: str = Field(description="Search query.", min_length=1, max_length=400)
    providers: list[Provider] | None = Field(
        default=None,
        description="Send this query to exactly these providers, once each, and merge (no fallback). "
        "Omit to use the routing table (route + fallback + cascade).",
    )
    route: RouteName | None = Field(default=None, description="Route for this query (default: the job's route).")
    read: ReadDepth | None = Field(
        default=None, description="Read depth for this query's top results: none, basic or advanced "
        "(Tavily advanced extraction costs 2 credits instead of 1). Default: the job's `read`.",
    )
    read_top: int | None = Field(default=None, ge=0, le=10, description="How many top results of this query to read.")
    max_results: int | None = Field(default=None, ge=1, le=20, description="Search results to keep for this query.")
    time_range: TimeRange | None = Field(default=None, description="Only results from the last day/week/month/year.")


class ResearchBudget(BaseModel):
    max_calls: int | None = Field(default=None, ge=1, description="Upstream provider calls (default 40).")
    max_reads: int | None = Field(default=None, ge=0, description="Pages read (default 20).")
    max_credits: float | None = Field(
        default=None, ge=0, description="Tavily credits, search and Extract together (default 60)."
    )


JobId = Annotated[str, Field(description="job_id returned by research_start.", min_length=1, max_length=64)]


def _not_found(job_id: str) -> ToolCallError:
    return ToolCallError(
        {"error": "JOB_NOT_FOUND", "job_id": job_id,
         "message": "no such research job for this client (unknown, another client's, or expired)"}
    )


def register(mcp: MCPServer, services: AppServices) -> None:
    engine = services.research
    cfg = engine.config
    search_cfg = services.search.config
    providers_known = tuple(services.search.providers)

    @mcp.tool(annotations=READ_ONLY)
    async def research_start(
        ctx: Context,
        queries: Annotated[
            list[ResearchQuery | str] | None,
            Field(description=f"Explicit queries (strings or objects), at most {cfg.max_queries}. "
                  "Give this or `topic`, not both."),
        ] = None,
        topic: Annotated[
            str | None,
            Field(description="One topic, fanned out mechanically: sent once to each of "
                  f"{', '.join(cfg.topic_providers)}; results merged and de-duplicated.",
                  min_length=1, max_length=400),
        ] = None,
        route: Annotated[RouteName, Field(description="Default route for queries.")] = "general",
        read: Annotated[ReadDepth, Field(description="Default read depth for top results.")] = "basic",
        read_top: Annotated[
            int | None,
            Field(description=f"Top results read per query (default {cfg.default_read_top}; topic mode: up to "
                  "max_reads).", ge=0),
        ] = None,
        max_results: Annotated[int, Field(description="Search results kept per query / provider.", ge=1, le=20)] = 10,
        time_range: Annotated[TimeRange | None, Field(description="Only recent results.")] = None,
        read_order: Annotated[
            Literal["by_query", "round_robin"] | None,
            Field(description="by_query: query 1's top results, then query 2's ... (default). "
                  "round_robin: every query's first result, then every second ..."),
        ] = None,
        max_chars_per_source: Annotated[
            int | None,
            Field(description=f"Content characters kept per page read (default {cfg.default_max_chars_per_source}).",
                  ge=1),
        ] = None,
        max_reads: Annotated[int | None, Field(description="Pages read at most (same as budget.max_reads).", ge=0)] = None,
        budget: Annotated[
            ResearchBudget | None,
            Field(description="Hard caps; the first one reached stops the job and it is delivered as partial."),
        ] = None,
        preferred_extractor: Annotated[
            Extractor | None,
            Field(description="Read pages with this extractor first, then the default chain "
                  "(e.g. exa = Exa /contents, which is otherwise never used)."),
        ] = None,
    ) -> str:
        """Start an asynchronous research job and return its job_id at once.
        The server runs no model: it searches every query (routing table, or
        the providers you name), de-duplicates all results into one source
        list, reads the top results with read_url's pipeline, and records each
        source's query, provider, URL, title, content and fetch time, with a
        ledger of every provider call. Hard caps: max_calls, max_reads,
        max_credits (Tavily). Poll research_status, then read the evidence with
        research_result. Counts against this token's quota as (queries + max_reads)."""
        try:
            mode, plans, limits, options = plan_job(
                cfg, providers_known, search_cfg.max_results_cap,
                queries=None if queries is None else [
                    q if isinstance(q, str) else q.model_dump(exclude_none=True) for q in queries
                ],
                topic=topic, route=route, read=read, read_top=read_top, max_results=max_results,
                time_range=time_range, read_order=read_order, max_chars_per_source=max_chars_per_source,
                max_reads=max_reads, budget=None if budget is None else budget.model_dump(exclude_none=True),
                reader_cap=services.reader.config.max_content_length_cap,
                preferred_extractor=preferred_extractor,
            )
            invalid: str | None = None
            units = len(plans) + limits["max_reads"]
        except ResearchInvalid as exc:
            invalid, units = str(exc), 1

        async def body(_usage_id: int, client_id: str, summary: CallSummary) -> dict[str, Any]:
            if invalid is not None:
                raise ToolCallError({"error": "INVALID_ARGUMENT", "message": invalid})
            out = await engine.submit(client_id, mode, plans, limits, options)
            return {"tool": "research_start", **out,
                    "message": "job accepted; poll research_status, then call research_result"}

        return await tracked_call(services, ctx, "research_start", body, quota_units=units)

    async def job_call(ctx: Context, tool: str, job_id: str, run: Any) -> str:
        async def body(_usage_id: int, client_id: str, _summary: CallSummary) -> dict[str, Any]:
            try:
                return {"tool": tool, **await run(client_id)}
            except JobNotFound:
                raise _not_found(job_id) from None
            except ResearchInvalid as exc:
                raise ToolCallError({"error": "INVALID_ARGUMENT", "message": str(exc)}) from None

        return await tracked_call(services, ctx, tool, body, quota_units=0)

    @mcp.tool(annotations=READ_ONLY_LOCAL)
    async def research_status(job_id: JobId, ctx: Context) -> str:
        """Status of a research job (queued / running / done / failed /
        cancelled), progress (queries searched, pages read, sources found) and
        budget used so far. Free: does not count against the quota."""
        return await job_call(ctx, "research_status", job_id, lambda cid: engine.status(cid, job_id))

    @mcp.tool(annotations=READ_ONLY_LOCAL)
    async def research_result(
        job_id: JobId,
        ctx: Context,
        cursor: Annotated[str | None, Field(description="next_cursor from the previous page.", max_length=16)] = None,
        include_content: Annotated[
            bool, Field(description="Include the pages' content (false = source list and ledger only).")
        ] = True,
    ) -> str:
        """Evidence package of a finished job: the queries (with every provider
        attempt), the de-duplicated sources (query, provider, URL, title,
        snippet, read content or why it was not read, fetch time) and the
        ledger (calls, credits and cost per provider; stop reason). Paged by
        content size: follow page.next_cursor. Before the job ends it returns
        the current status with ready=false. Free: no quota."""
        return await job_call(
            ctx, "research_result", job_id,
            lambda cid: engine.result(cid, job_id, cursor=cursor, include_content=include_content),
        )

    @mcp.tool(annotations=MUTATING_LOCAL)
    async def research_cancel(job_id: JobId, ctx: Context) -> str:
        """Cancel a queued or running research job. A queued job is cancelled at
        once; a running one starts no new call, its in-flight calls finish and
        are booked, and the evidence gathered so far stays readable. Free."""
        return await job_call(ctx, "research_cancel", job_id, lambda cid: engine.cancel(cid, job_id))
