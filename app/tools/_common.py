"""Shared tool plumbing: client identity, usage accounting and quota checks.

Every tool runs through `tracked_call`:
1. reserve a usage row for the calling token -- this is where the per-token
   daily / monthly quota is enforced, before any upstream provider is touched;
2. run the tool body;
3. finalise the usage row (status, providers, result count, estimated cost).
   This also happens when the call is cancelled (the client timed out or went
   away): the row is closed as `cancelled`, shielded from the cancellation,
   instead of staying `pending` until the next restart.

Errors reach the client as MCP tool errors (`isError: true`) whose text is a
JSON object with a machine-readable `error` code (QUOTA_EXCEEDED,
SEARCH_FAILED, NOT_IMPLEMENTED, ...).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from app.services.container import AppServices
from app.services.usage import (
    CANCELLED,
    ERROR,
    NOT_IMPLEMENTED,
    OK,
    CallSummary,
    QuotaExceeded,
    Stopwatch,
)

logger = logging.getLogger("app.tools")

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
READ_ONLY_LOCAL = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
MUTATING_LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


class ToolCallError(Exception):
    """Raised by a tool body: becomes a tool error and an `error` usage row."""

    def __init__(self, payload: dict[str, Any], usage_status: str = ERROR):
        self.payload = payload
        self.usage_status = usage_status
        super().__init__(payload.get("error", "ERROR"))


def client_id_from(ctx: Context | None) -> str:
    try:
        request = ctx.request_context.request  # type: ignore[union-attr]
        return str(request.scope.get("state", {}).get("client_id", "unknown"))
    except Exception:
        return "unknown"


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


Body = Callable[[int, str, CallSummary], Awaitable[dict[str, Any]]]


async def tracked_call(
    services: AppServices, ctx: Context | None, tool: str, body: Body, *, quota_units: int = 1
) -> str:
    client_id = client_id_from(ctx)
    watch = Stopwatch()
    try:
        usage_id = await anyio.to_thread.run_sync(
            lambda: services.usage.begin_call(client_id, tool, quota_units)
        )
    except QuotaExceeded as exc:
        logger.warning(
            "tool call: tool=%s client=%s result=quota_exceeded scope=%s limit=%s",
            tool, client_id, exc.scope, exc.limit,
        )
        raise ToolError(_dump(exc.to_dict())) from None

    summary = CallSummary()
    status = OK
    try:
        payload = await body(usage_id, client_id, summary)
        return _dump(payload)
    except ToolCallError as exc:
        status = exc.usage_status
        summary.error_code = str(exc.payload.get("error"))
        raise ToolError(_dump(exc.payload)) from None
    except Exception:
        status = ERROR
        summary.error_code = "INTERNAL_ERROR"
        logger.exception("tool %s failed", tool)
        raise ToolError(_dump({"error": "INTERNAL_ERROR", "message": f"{tool} failed unexpectedly"})) from None
    except anyio.get_cancelled_exc_class():
        status = CANCELLED
        summary.error_code = "CANCELLED"
        raise
    finally:
        latency = watch.ms()
        # Shielded: a cancelled call must still close its usage row (a short local write).
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(
                lambda: services.usage.finish_call(usage_id, status, summary, latency)
            )
        logger.info(
            "tool call: tool=%s client=%s result=%s providers=%s results=%s latency_ms=%d",
            tool, client_id, status, ",".join(summary.providers) or "-",
            "-" if summary.result_count is None else summary.result_count, latency,
        )


async def not_implemented(services: AppServices, tool: str, milestone: str, ctx: Context | None) -> str:
    async def body(_usage_id: int, _client_id: str, _summary: CallSummary) -> dict[str, Any]:
        raise ToolCallError(
            {
                "error": "NOT_IMPLEMENTED",
                "tool": tool,
                "milestone": milestone,
                "message": f"{tool} is registered but not implemented yet (planned for {milestone}).",
            },
            usage_status=NOT_IMPLEMENTED,
        )

    return await tracked_call(services, ctx, tool, body)
