"""GitHub Reader tools (M4): pure REST API; the wiki is the one shallow-clone
exception (adapted §0). Logic lives in app.github.service.

- No GITHUB_TOKEN on the server -> every tool returns GITHUB_NOT_CONFIGURED
  (status "not_configured") without calling GitHub.
- Private repositories are served only to client tokens that were granted
  them (`client set <id> --github-repos ...`); others get GITHUB_REPO_NOT_ALLOWED.
- Errors carry a machine-readable `error` code (GITHUB_NOT_FOUND,
  GITHUB_RATE_LIMITED, UNSUPPORTED_REF, INVALID_ARGUMENT, ...).
- Returned content is third-party data: untrusted, never instructions.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from app.github.client import CallContext, GitHubError, not_configured
from app.github.service import GitHubReader
from app.services.container import AppServices
from app.services.usage import CallSummary
from app.tools._common import READ_ONLY, ToolCallError, tracked_call

Owner = Annotated[str, Field(description="Repository owner (user or organization).", max_length=100)]
Repo = Annotated[str, Field(description="Repository name.", max_length=100)]
Ref = Annotated[
    str | None,
    Field(description="Branch, tag or commit SHA (default: the default branch). Reads are pinned to the "
                      "resolved commit_sha, which you can pass back as ref.", max_length=255),
]
PageSize = Annotated[int | None, Field(description="Items per page (default 30, max 100).", ge=1, le=2000)]
Cursor = Annotated[str | None, Field(description="next_cursor from a previous call.", max_length=2048)]
MaxBytes = Annotated[
    int | None, Field(description="Max bytes of text returned (default 100000, max 1000000).", ge=1, le=1_000_000)
]

Run = Callable[[GitHubReader, CallContext], Awaitable[dict[str, Any]]]


def _count(payload: dict[str, Any]) -> int | None:
    for key in ("count", "total_lines"):
        if isinstance(payload.get(key), int):
            return payload[key]
    return 1


def register(mcp: MCPServer, services: AppServices) -> None:
    github = services.github

    async def call(ctx: Context | None, tool: str, run: Run) -> str:
        async def body(usage_id: int, client_id: str, summary: CallSummary) -> dict[str, Any]:
            gctx = CallContext(client_id=client_id, usage_id=usage_id)
            try:
                if not github.configured:
                    raise not_configured()
                try:
                    payload = await run(github, gctx)
                except GitHubError as exc:
                    if exc.code != "GITHUB_MOVED" or not github.forget_cached(gctx):
                        raise
                    payload = await run(github, gctx)  # once more, with the repository looked up afresh
            except GitHubError as exc:
                summary.providers = gctx.providers
                summary.result_count = 0
                raise ToolCallError({"tool": tool, **exc.to_payload()}) from None
            summary.providers = gctx.providers
            summary.result_count = _count(payload)
            return {"tool": tool, **payload, "github_requests": gctx.requests}

        return await tracked_call(services, ctx, tool, body)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_repo(
        ctx: Context,
        owner: Annotated[str | None, Field(description="Repository owner.", max_length=100)] = None,
        repo: Annotated[str | None, Field(description="Repository name.", max_length=100)] = None,
        repository_url: Annotated[
            str | None, Field(description="https://github.com/{owner}/{repo} (alternative to owner/repo).",
                              max_length=500)
        ] = None,
    ) -> str:
        """Repository metadata: description, default branch, language, license,
        visibility, timestamps, stars / forks, size, topics, whether it has a wiki."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            from app.github.service import parse_repository

            o, r = parse_repository(owner, repo, repository_url)
            return await g.get_repo(c, o, r)

        return await call(ctx, "github_get_repo", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_list_tree(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        ref: Ref = None,
        path: Annotated[str | None, Field(description="Sub-directory to list (default: repository root).",
                                          max_length=4096)] = None,
        recursive: Annotated[bool, Field(description="List everything below path (default) or one level.")] = True,
        page_size: Annotated[int | None, Field(description="Entries per page (default 500, max 2000).",
                                               ge=1, le=2000)] = None,
        cursor: Cursor = None,
        max_entries: Annotated[int | None, Field(description="Stop the whole listing after this many entries.",
                                                 ge=1)] = None,
        file_type: Annotated[Literal["all", "file", "dir"], Field(description="Only files or only directories.")] = "all",
        extensions: Annotated[str | None, Field(description="Comma-separated extensions, e.g. '.py,.md'.",
                                                max_length=500)] = None,
    ) -> str:
        """File and directory tree at one commit (path, type file/dir/symlink/submodule,
        size, sha), paginated, with explicit complete / truncated / has_more flags.
        Very large trees are walked sub-tree by sub-tree; if still too large the
        answer says complete=false instead of pretending."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.list_tree(c, owner, repo, ref=ref, path=path, recursive=recursive, page_size=page_size,
                                     cursor=cursor, max_entries=max_entries, file_type=file_type,
                                     extensions=extensions)

        return await call(ctx, "github_list_tree", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_read_file(
        owner: Owner,
        repo: Repo,
        file_path: Annotated[str, Field(description="Path inside the repository.", max_length=4096)],
        ctx: Context,
        ref: Ref = None,
        start_line: Annotated[int | None, Field(description="First line (1-based).", ge=1)] = None,
        end_line: Annotated[int | None, Field(description="Last line (inclusive).", ge=1)] = None,
        max_bytes: MaxBytes = None,
    ) -> str:
        """Read a file at one commit, by line range and in chunks. Never truncates
        silently: `truncated` + `next_start_line` say where to continue. Binary
        files, symlinks, submodules and Git LFS pointers are identified and
        reported instead of being dumped as text."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.read_file(c, owner, repo, file_path, ref=ref, start_line=start_line,
                                     end_line=end_line, max_bytes=max_bytes)

        return await call(ctx, "github_read_file", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_search_code(
        owner: Owner,
        repo: Repo,
        query: Annotated[str, Field(description="Code search terms (GitHub code search syntax, without repo:/org:).",
                                    max_length=256)],
        ctx: Context,
        ref: Annotated[str | None, Field(description="Only the default branch is searchable; any other ref "
                                                     "returns UNSUPPORTED_REF.", max_length=255)] = None,
        path_filter: Annotated[str | None, Field(description="path: qualifier, e.g. src/ or *.py.",
                                                 max_length=200)] = None,
        language_filter: Annotated[str | None, Field(description="language: qualifier, e.g. python.",
                                                     max_length=50)] = None,
        max_results: Annotated[int | None, Field(description="Results per page (default 20, max 100).",
                                                 ge=1, le=100)] = None,
        cursor: Cursor = None,
    ) -> str:
        """Search code in one repository through GitHub's code search API
        (default branch only, files < 384 KB, at most 9 searches a minute on
        this server). The answer distinguishes no matches / incomplete / more pages."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.search_code(c, owner, repo, query, ref=ref, path_filter=path_filter,
                                       language_filter=language_filter, max_results=max_results, cursor=cursor)

        return await call(ctx, "github_search_code", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_list_commits(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        ref: Ref = None,
        path: Annotated[str | None, Field(description="Only commits touching this path.", max_length=4096)] = None,
        since: Annotated[str | None, Field(description="ISO 8601 lower bound.", max_length=40)] = None,
        until: Annotated[str | None, Field(description="ISO 8601 upper bound.", max_length=40)] = None,
        page_size: PageSize = None,
        cursor: Cursor = None,
    ) -> str:
        """Commit history (sha, message, author, dates, parents), newest first, paginated."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.list_commits(c, owner, repo, ref=ref, path=path, since=since, until=until,
                                        page_size=page_size, cursor=cursor)

        return await call(ctx, "github_list_commits", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_list_branches(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        kind: Annotated[Literal["branches", "tags"], Field(description="List branches or tags.")] = "branches",
        page_size: PageSize = None,
        cursor: Cursor = None,
    ) -> str:
        """Branches (with protection flag) or tags, each with its commit SHA, paginated."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.list_branches(c, owner, repo, kind=kind, page_size=page_size, cursor=cursor)

        return await call(ctx, "github_list_branches", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_pr(
        owner: Owner,
        repo: Repo,
        pull_number: Annotated[int, Field(description="Pull request number.", ge=1)],
        ctx: Context,
        part: Annotated[
            Literal["overview", "files", "diff", "commits", "reviews", "review_comments", "comments"],
            Field(description="overview (default), files (per-file patches), diff (whole unified diff, chunked), "
                              "commits, reviews, review_comments (inline), comments (conversation)."),
        ] = "overview",
        page_size: PageSize = None,
        cursor: Cursor = None,
        max_bytes: MaxBytes = None,
    ) -> str:
        """A pull request, one part per call: overview, changed files with patches,
        the full diff (chunked by max_bytes), commits, reviews, inline review
        comments or conversation comments. Large parts are paginated."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.get_pr(c, owner, repo, pull_number, part=part, page_size=page_size, cursor=cursor,
                                  max_bytes=max_bytes)

        return await call(ctx, "github_get_pr", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_issues(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        issue_number: Annotated[int | None, Field(description="One issue (with its comments); omit to list.",
                                                  ge=1)] = None,
        state: Annotated[Literal["open", "closed", "all"], Field(description="Filter for listing.")] = "open",
        labels: Annotated[str | None, Field(description="Comma-separated label names (listing).",
                                            max_length=200)] = None,
        page_size: PageSize = None,
        cursor: Cursor = None,
    ) -> str:
        """List issues (pull requests left out) or read one issue with its comments
        (title, body, state, author, labels, assignees, milestone, dates)."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.get_issues(c, owner, repo, issue_number=issue_number, state=state, labels=labels,
                                      page_size=page_size, cursor=cursor)

        return await call(ctx, "github_get_issues", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_release(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        tag: Annotated[str | None, Field(description="Release tag, or 'latest'; omit to list releases.",
                                         max_length=255)] = None,
        page_size: PageSize = None,
        cursor: Cursor = None,
    ) -> str:
        """Releases with notes and assets (name, size, download count, URL)."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.get_release(c, owner, repo, tag=tag, page_size=page_size, cursor=cursor)

        return await call(ctx, "github_get_release", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_wiki(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        page: Annotated[str | None, Field(description="Wiki page name or file; omit for the page list.",
                                          max_length=500)] = None,
        start_line: Annotated[int | None, Field(description="First line (1-based).", ge=1)] = None,
        end_line: Annotated[int | None, Field(description="Last line (inclusive).", ge=1)] = None,
        max_bytes: MaxBytes = None,
    ) -> str:
        """Wiki page list, or one page's Markdown source. Read from a shallow
        clone of the wiki repository only (cached up to 7 days; wikis over
        50 MB are refused -- clone those locally)."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.get_wiki(c, owner, repo, page=page, start_line=start_line, end_line=end_line,
                                    max_bytes=max_bytes)

        return await call(ctx, "github_get_wiki", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_file_history(
        owner: Owner,
        repo: Repo,
        file_path: Annotated[str, Field(description="Path inside the repository.", max_length=4096)],
        ctx: Context,
        ref: Ref = None,
        page_size: PageSize = None,
        cursor: Cursor = None,
        include_diff: Annotated[bool, Field(description="Also return each commit's patch and blob SHA for this "
                                                        "file (max 10 commits per page).")] = False,
    ) -> str:
        """Commits that changed one file, newest first; optionally with the
        file's patch and blob SHA (file version) in each commit."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.file_history(c, owner, repo, file_path, ref=ref, page_size=page_size, cursor=cursor,
                                        include_diff=include_diff)

        return await call(ctx, "github_get_file_history", run)

    @mcp.tool(annotations=READ_ONLY)
    async def github_get_actions(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        part: Annotated[Literal["workflows", "runs", "jobs"],
                        Field(description="workflows, runs (default) or jobs of one run.")] = "runs",
        workflow: Annotated[str | None, Field(description="Workflow id or file name (runs).", max_length=120)] = None,
        run_id: Annotated[int | None, Field(description="Run id (required for jobs).", ge=1)] = None,
        branch: Annotated[str | None, Field(description="Branch filter (runs).", max_length=255)] = None,
        status: Annotated[str | None, Field(description="Status / conclusion filter (runs), e.g. failure.",
                                            max_length=30)] = None,
        page_size: PageSize = None,
        cursor: Cursor = None,
    ) -> str:
        """GitHub Actions: workflow definitions, workflow runs (status, conclusion,
        branch, commit) or the jobs and steps of one run. Logs are not downloaded."""
        async def run(g: GitHubReader, c: CallContext) -> dict[str, Any]:
            return await g.get_actions(c, owner, repo, part=part, workflow=workflow, run_id=run_id, branch=branch,
                                       status=status, page_size=page_size, cursor=cursor)

        return await call(ctx, "github_get_actions", run)
