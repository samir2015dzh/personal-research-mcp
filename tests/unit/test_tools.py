import json

import pytest
from mcp import Client

from app.main import build_mcp
from app.tools import EXPECTED_TOOLS, IMPLEMENTED_TOOLS

pytestmark = pytest.mark.anyio


async def test_exactly_the_21_planned_tools_are_registered(services):
    async with Client(build_mcp(services)) as client:
        result = await client.list_tools()
    names = [t.name for t in result.tools]
    assert len(EXPECTED_TOOLS) == 21
    assert sorted(names) == sorted(EXPECTED_TOOLS)


async def test_tool_metadata(services):
    async with Client(build_mcp(services)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    for name, tool in tools.items():
        assert tool.description
        assert "Not implemented" not in tool.description, name
        assert tool.input_schema["type"] == "object"
        assert "ctx" not in tool.input_schema.get("properties", {})
        expected_read_only = name != "research_cancel"
        assert tool.annotations.read_only_hint is expected_read_only, name
    assert tools["github_read_file"].input_schema["required"] == ["owner", "repo", "file_path"]
    assert tools["search_web"].input_schema["required"] == ["query"]


MINIMAL_ARGS = {
    "search_web": {"query": "q"},
    "search_chinese": {"query": "q"},
    "search_academic": {"query": "q"},
    "search_multi": {"queries": ["a", "b"]},
    "read_url": {"url": "https://example.com"},
    "github_get_repo": {"owner": "o", "repo": "r"},
    "github_list_tree": {"owner": "o", "repo": "r"},
    "github_read_file": {"owner": "o", "repo": "r", "file_path": "README.md"},
    "github_search_code": {"owner": "o", "repo": "r", "query": "q"},
    "github_list_commits": {"owner": "o", "repo": "r"},
    "github_list_branches": {"owner": "o", "repo": "r"},
    "github_get_pr": {"owner": "o", "repo": "r", "pull_number": 1},
    "github_get_issues": {"owner": "o", "repo": "r"},
    "github_get_release": {"owner": "o", "repo": "r"},
    "github_get_wiki": {"owner": "o", "repo": "r"},
    "github_get_file_history": {"owner": "o", "repo": "r", "file_path": "a.py"},
    "github_get_actions": {"owner": "o", "repo": "r"},
    "research_start": {"topic": "q"},
    "research_status": {"job_id": "t"},
    "research_result": {"job_id": "t"},
    "research_cancel": {"job_id": "t"},
}

async def test_no_placeholder_tools_left(services):
    """Round 5 (M5): the last placeholders are gone; every planned tool is real."""
    assert set(MINIMAL_ARGS) == set(EXPECTED_TOOLS)
    assert IMPLEMENTED_TOOLS == frozenset(EXPECTED_TOOLS)
    async with Client(build_mcp(services)) as client:
        for name in ("research_status", "research_result", "research_cancel"):
            result = await client.call_tool(name, MINIMAL_ARGS[name])
            assert result.is_error, name
            text = result.content[0].text
            payload = json.loads(text[text.index("{") :])
            assert payload["error"] == "JOB_NOT_FOUND" and payload["job_id"] == "t", name


async def test_missing_required_argument_is_validation_error(services):
    async with Client(build_mcp(services)) as client:
        result = await client.call_tool("github_read_file", {"owner": "o", "repo": "r"})
    assert result.is_error
    assert "NOT_IMPLEMENTED" not in result.content[0].text


async def test_research_lookups_are_recorded_without_quota(services):
    async with Client(build_mcp(services)) as client:
        await client.call_tool("research_status", {"job_id": "rj_x"})
    [row] = services.usage.recent()
    assert row["tool"] == "research_status" and row["status"] == "error"
    assert row["error_code"] == "JOB_NOT_FOUND" and row["quota_units"] == 0 and row["finished_at"]


async def test_github_tools_without_token_report_not_configured(services, upstream):
    """M4: no GITHUB_TOKEN -> an explicit not-configured status, no upstream call, no crash."""
    assert not services.github.configured
    async with Client(build_mcp(services)) as client:
        for name, args in MINIMAL_ARGS.items():
            if not name.startswith("github_"):
                continue
            result = await client.call_tool(name, args)
            assert result.is_error, name
            text = result.content[0].text
            payload = json.loads(text[text.index("{") :])
            assert payload["error"] == "GITHUB_NOT_CONFIGURED" and payload["status"] == "not_configured", name
            assert payload["tool"] == name
    assert upstream.requests == []
    rows = services.usage.recent(limit=50)
    assert len(rows) == 12 and {r["error_code"] for r in rows} == {"GITHUB_NOT_CONFIGURED"}


async def test_cancelled_tool_call_closes_its_usage_row(services, registry):
    """0.8.1: a call the client gave up on (timeout, disconnect, cancel) used to
    leave its usage row `pending` until the next restart. It is now closed as
    `cancelled`, and still counts against the quota like any started call."""
    import anyio

    from app.services.usage import QuotaExceeded
    from app.tools._common import tracked_call

    registry.create("c1", owner_name="x", device_label="y", daily_quota=1)

    class Ctx:  # what client_id_from() reads
        class request_context:
            class request:
                scope = {"state": {"client_id": "c1"}}

    async def body(_usage_id, _client_id, _summary):
        await anyio.sleep(60)
        return {}

    with anyio.move_on_after(0.1) as scope:
        await tracked_call(services, Ctx, "read_url", body)
    assert scope.cancelled_caught
    with services.db.connection() as conn:
        [row] = [dict(r) for r in conn.execute("SELECT tool, status, error_code, finished_at FROM usage")]
    assert (row["tool"], row["status"], row["error_code"]) == ("read_url", "cancelled", "CANCELLED")
    assert row["finished_at"] is not None
    assert services.usage.mark_interrupted() == 0  # nothing left pending for the next start-up to relabel
    with pytest.raises(QuotaExceeded):
        services.usage.begin_call("c1", "read_url")
