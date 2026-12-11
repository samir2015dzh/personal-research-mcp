"""Web Reader tool (M3): read_url.

Everything returned is third-party web content -- untrusted data, never
instructions (plan-original 10.6).
"""


from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from app.reader.service import ReadFailed
from app.services.container import AppServices
from app.services.usage import CallSummary
from app.tools._common import READ_ONLY, ToolCallError, tracked_call


def register(mcp: MCPServer, services: AppServices) -> None:
    reader = services.reader
    cap = reader.config.max_content_length_cap

    @mcp.tool(annotations=READ_ONLY)
    async def read_url(
        url: Annotated[str, Field(description="Public http(s) URL to read.", min_length=1, max_length=8192)],
        ctx: Context,
        max_content_length: Annotated[
            int | None,
            Field(description=f"Max characters of content returned (default 20000, max {cap}).", ge=1, le=cap),
        ] = None,
        extraction_depth: Annotated[
            Literal["basic", "advanced"],
            Field(description="advanced: Tavily's deeper extraction (tables, embedded content; costs twice as much)."),
        ] = "basic",
        include_metadata: Annotated[
            bool, Field(description="Also return page metadata (author, description, site, language, headers).")
        ] = False,
        preferred_extractor: Annotated[
            Literal["tavily", "deepseek", "anysearch", "local", "exa"] | None,
            Field(description="Try this extractor first, then the default chain. exa (Exa /contents) is used "
                  "only when named here. A page read within the last hour is returned from cache as is."),
        ] = None,
    ) -> str:
        """Read a web page and return its main content as Markdown, with title,
        final URL, publish time (when known), extraction method and separate
        flags for HTTP success, page load, extraction and completeness.
        PDFs, images and video are identified (type, size, final URL) but not
        downloaded or parsed. Internal / private addresses are refused."""

        async def body(usage_id: int, client_id: str, summary: CallSummary) -> dict[str, Any]:
            try:
                out = await reader.read(
                    url,
                    max_content_length=max_content_length,
                    extraction_depth=extraction_depth,
                    include_metadata=include_metadata,
                    preferred_extractor=preferred_extractor,
                    usage_id=usage_id,
                    client_id=client_id,
                )
            except ReadFailed as exc:
                summary.providers = exc.providers
                summary.cache_hit = bool(exc.payload.get("cache_hit"))
                summary.result_count = 0
                raise ToolCallError({"tool": "read_url", **exc.payload}) from None
            summary.providers = out.providers
            summary.cache_hit = out.cache_hit
            summary.result_count = 1 if out.payload.get("content") else 0
            return {"tool": "read_url", **out.payload}

        return await tracked_call(services, ctx, "read_url", body)
