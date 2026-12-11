"""MCP tool registration."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from app.services.container import AppServices
from app.tools import github_tools, research_tools, search_tools, web_tools

# The 21 tools of plan-original ch.7, in plan order. Round 5 (M5) replaced the
# research / task placeholders (deep_research, get_task_status,
# get_task_result, cancel_task) with the work order's research_* names.
EXPECTED_TOOLS: tuple[str, ...] = (
    "search_web",
    "search_chinese",
    "search_academic",
    "search_multi",
    "read_url",
    "github_get_repo",
    "github_list_tree",
    "github_read_file",
    "github_search_code",
    "github_list_commits",
    "github_list_branches",
    "github_get_pr",
    "github_get_issues",
    "github_get_release",
    "github_get_wiki",
    "github_get_file_history",
    "github_get_actions",
    "research_start",
    "research_status",
    "research_result",
    "research_cancel",
)

IMPLEMENTED_TOOLS: frozenset[str] = frozenset(EXPECTED_TOOLS)


def register_all(mcp: MCPServer, services: AppServices) -> None:
    for module in (search_tools, web_tools, github_tools, research_tools):
        module.register(mcp, services)
