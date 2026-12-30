"""M4 GitHub Reader: REST client, access control, every tool's mapping and
completeness flags, budgets, error handling. Hermetic: a fake GitHub API
(MockTransport) serving the fixtures in tests/data/github/."""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client import Client

from app.config import ConfigError
from app.github.client import CallContext
from app.github.config import GitHubSettings, WikiSettings, load_github_settings
from app.github.service import normalize_repo_rule, repo_allowed
from app.main import build_mcp
from app.services.container import build_services
from app.services.database import Database
from tests.conftest import DATA, make_search_config

pytestmark = pytest.mark.anyio

GH = DATA / "github"
TOKEN = "github_pat_TESTONLY_0123456789abcdef"
REPO = "/repos/octo-org/hello-world"
HEAD = "9fb037999f264ba9a7fc6274d15fa3ae2ab98312"
OTHER = "6dcb09b5b57875f334f61aebed695e2e4193db5e"
SECRET_BODY = "SECRET-IN-ERROR-BODY-should-never-be-logged"


def fx(name: str) -> Any:
    return json.loads((GH / name).read_text(encoding="utf-8"))


class FakeGitHub:
    """Routes by path (exact match). A handler is a fixture file name, a JSON
    value, an httpx2.Response, or a callable(request) returning one of those."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.routes: dict[str, Any] = {
            REPO: "repo.json",
            f"{REPO}/commits/main": lambda r: httpx2.Response(200, text=HEAD + "\n"),
            f"{REPO}/git/trees/{HEAD}": "tree_recursive.json",
            f"{REPO}/contents/src/app.py": "contents_file.json",
            "/search/code": "search_code.json",
            f"{REPO}/commits": "commits.json",
            f"{REPO}/pulls/1347": "pull.json",
            f"{REPO}/pulls/1347/files": "pull_files.json",
            f"{REPO}/issues": "issues.json",
        }
        self.transport = httpx2.MockTransport(self._handle)

    def on(self, path: str, handler: Any) -> None:
        self.routes[path] = handler

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        handler = self.routes.get(request.url.path)
        if handler is None:
            return httpx2.Response(404, json={"message": "Not Found " + SECRET_BODY})
        if callable(handler):
            handler = handler(request)
        if isinstance(handler, httpx2.Response):
            return handler
        if isinstance(handler, str):
            return httpx2.Response(200, json=fx(handler))
        return httpx2.Response(200, json=handler)


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def gh_settings(tmp_path: Path) -> GitHubSettings:
    return GitHubSettings(token=TOKEN, wiki=WikiSettings(cache_dir=tmp_path / "wiki"))


@pytest.fixture
def svc(settings, upstream, clock, web, gh, gh_settings):
    return build_services(
        settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
        web_transport=web.transport, resolver=web.resolve, github_settings=gh_settings,
        github_transport=gh.transport,
    )


@pytest.fixture
def reader(svc):
    return svc.github


def ctx(client_id: str = "tester") -> CallContext:
    return CallContext(client_id=client_id)


def private_repo(**extra: Any) -> dict[str, Any]:
    return {**fx("repo.json"), "private": True, "visibility": "private", **extra}


async def expect(code: str, coro) -> dict[str, Any]:
    from app.github.client import GitHubError

    with pytest.raises(GitHubError) as info:
        await coro
    assert info.value.code == code, info.value.to_payload()
    return info.value.to_payload()


# ---- settings -----------------------------------------------------------------------

def test_settings_from_env(tmp_path):
    s = load_github_settings({}, data_dir=tmp_path)
    assert not s.configured and s.api_url == "https://api.github.com" and s.api_version == "2022-11-28"
    assert s.wiki.cache_dir == tmp_path / "wiki" and s.wiki.max_repo_bytes == 50 * 1024 * 1024
    assert s.wiki.max_cache_bytes == 500 * 1024 * 1024 and s.wiki.ttl_seconds == 7 * 24 * 3600
    assert s.rest_budget.limit == 4500 and s.rest_budget.seconds == 3600
    assert s.search_budget.limit == 9 and s.search_budget.seconds == 60
    s = load_github_settings({"GITHUB_TOKEN": " " + TOKEN + " "}, data_dir=tmp_path)
    assert s.configured and s.token == TOKEN and TOKEN not in repr(s)
    from app.config import ConfigError

    with pytest.raises(ConfigError):
        load_github_settings({"GITHUB_API_URL": "http://api.github.com"})


# ---- request basics --------------------------------------------------------------------

async def test_get_repo_and_request_headers(reader, gh, svc):
    out = await reader.get_repo(ctx(), "octo-org", "hello-world")
    assert out["repository"] == "octo-org/hello-world" and out["private"] is False
    assert out["default_branch"] == "main" and out["license"] == {"spdx_id": "MIT", "name": "MIT License"}
    assert out["stars"] == 80 and out["has_wiki"] is True and out["topics"] == ["octocat", "api"]
    req = gh.requests[0]
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["x-github-api-version"] == "2022-11-28"
    assert req.headers["accept"] == "application/vnd.github+json"
    # counted in usage_upstream under the github budget, no token stored
    with svc.db.connection() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM usage_upstream").fetchall()]
    assert [(r["provider"], r["status"], r["http_status"]) for r in rows] == [("github", "ok", 200)]
    assert TOKEN not in str(rows)


async def test_repo_meta_is_cached(reader, gh):
    await reader.get_repo(ctx(), "octo-org", "hello-world")
    await reader.get_repo(ctx(), "Octo-Org", "Hello-World")
    assert gh.paths() == [REPO]


async def test_repo_meta_cache_is_bounded(reader, gh, monkeypatch):
    """The cache used to be a plain dict that only ever grew (one whole
    repository object per name a client cared to ask about)."""
    from app.github import service

    monkeypatch.setattr(service, "REPO_META_CACHE_ITEMS", 3)
    reader._meta = service._LRU(3)
    for i in range(10):
        gh.on(f"/repos/octo-org/r{i}", {**fx("repo.json"), "name": f"r{i}", "full_name": f"octo-org/r{i}"})
        await reader.get_repo(ctx(), "octo-org", f"r{i}")
    assert list(reader._meta.items) == [("octo-org", f"r{i}") for i in (7, 8, 9)]


async def test_public_verdict_is_rechecked_sooner_than_other_metadata(reader, gh):
    """A repository made private must stop being readable by a token without a
    grant within repo_public_ttl_seconds, not the 10 minutes metadata is cached."""
    now = [1000.0]
    reader.monotonic = lambda: now[0]
    assert reader.settings.repo_public_ttl_seconds == 60 < reader.settings.repo_meta_ttl_seconds
    await reader.get_repo(ctx(), "octo-org", "hello-world")
    gh.on(REPO, {**fx("repo.json"), "private": True, "visibility": "private"})
    now[0] += 59
    await reader.get_repo(ctx(), "octo-org", "hello-world")  # still inside the window: no request
    assert gh.paths() == [REPO]
    now[0] += 2
    await expect("GITHUB_REPO_NOT_ALLOWED", reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert gh.paths() == [REPO, REPO]
    # "private" is kept for the full metadata TTL: it can only refuse, never disclose.
    now[0] += 500
    await expect("GITHUB_REPO_NOT_ALLOWED", reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert gh.paths() == [REPO, REPO]


def test_repo_public_ttl_setting():
    assert load_github_settings({}).repo_public_ttl_seconds == 60
    assert load_github_settings({"GITHUB_REPO_PUBLIC_TTL": "0"}).repo_public_ttl_seconds == 0
    for bad in ("-1", "601", "1.5", "soon"):
        with pytest.raises(ConfigError):
            load_github_settings({"GITHUB_REPO_PUBLIC_TTL": bad})


@pytest.mark.parametrize(("owner", "repo"), [("octo org", "x"), ("-bad", "x"), ("o", ".."), ("o", "a/b"), ("", "r")])
async def test_invalid_owner_repo(reader, gh, owner, repo):
    await expect("INVALID_ARGUMENT", reader.get_repo(ctx(), owner, repo))
    assert gh.requests == []


async def test_repository_url_form(svc, gh):
    async with Client(build_mcp(svc)) as client:
        r = await client.call_tool("github_get_repo", {"repository_url": "https://github.com/octo-org/hello-world.git"})
    assert not r.is_error
    payload = json.loads(r.content[0].text)
    assert payload["repository"] == "octo-org/hello-world" and payload["github_requests"] == 1


# ---- errors ------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx2.Response(401, json={"message": SECRET_BODY}), "GITHUB_AUTH_FAILED"),
        (httpx2.Response(403, json={"message": SECRET_BODY}), "GITHUB_FORBIDDEN"),
        (httpx2.Response(404, json={"message": SECRET_BODY}), "GITHUB_NOT_FOUND"),
        (httpx2.Response(422, json={"message": SECRET_BODY}), "GITHUB_INVALID_REQUEST"),
        (httpx2.Response(502, json={"message": SECRET_BODY}), "GITHUB_UPSTREAM_ERROR"),
    ],
)
async def test_error_mapping_never_logs_or_returns_bodies(reader, gh, caplog, response, code):
    gh.on(REPO, response)
    with caplog.at_level(logging.DEBUG):
        payload = await expect(code, reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert SECRET_BODY not in caplog.text and SECRET_BODY not in json.dumps(payload)
    assert TOKEN not in caplog.text


async def test_upstream_rate_limit(reader, gh):
    gh.on(REPO, httpx2.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1795000000"}))
    payload = await expect("GITHUB_RATE_LIMITED", reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert payload["scope"] == "github" and payload["resets_at"].startswith("2026-11-18")
    gh.on(REPO, httpx2.Response(429, headers={"retry-after": "30"}))
    reader._meta.clear()
    payload = await expect("GITHUB_RATE_LIMITED", reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert payload["retry_after_seconds"] == 30


async def test_server_rest_budget_stops_before_github(svc, gh, gh_settings, settings, upstream, clock, web):
    tight = dataclasses.replace(gh_settings, rest_budget=dataclasses.replace(gh_settings.rest_budget, limit=2))
    s = build_services(settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                       web_transport=web.transport, resolver=web.resolve, github_settings=tight,
                       github_transport=gh.transport)
    await s.github.read_file(ctx(), "octo-org", "hello-world", "src/app.py", ref=HEAD)  # repo + contents
    payload = await expect("GITHUB_RATE_LIMITED",
                           s.github.read_file(ctx(), "octo-org", "hello-world", "README.md", ref=HEAD))
    assert payload["scope"] == "server_budget"
    assert gh.paths() == [REPO, f"{REPO}/contents/src/app.py"]


async def test_redirects_only_within_api_host(reader, gh):
    gh.on(REPO, httpx2.Response(301, headers={"location": "https://api.github.com/repositories/1296269"}))
    gh.on("/repositories/1296269", "repo.json")
    out = await reader.get_repo(ctx(), "octo-org", "hello-world")
    assert out["repository"] == "octo-org/hello-world"
    assert gh.requests[1].headers["authorization"] == f"Bearer {TOKEN}"
    gh.on(REPO, httpx2.Response(302, headers={"location": "https://evil.example/steal"}))
    reader._meta.clear()
    await expect("GITHUB_UPSTREAM_ERROR", reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert all(r.url.host == "api.github.com" for r in gh.requests)


async def test_network_errors(reader, gh):
    def boom(request):
        raise httpx2.ConnectError("refused")

    gh.on(REPO, boom)
    await expect("GITHUB_NETWORK_ERROR", reader.get_repo(ctx(), "octo-org", "hello-world"))


# ---- access control (plan-original 5.8) ------------------------------------------------

def test_repo_rules():
    assert not repo_allowed(None, "a/b") and not repo_allowed("", "a/b")
    assert repo_allowed("*", "a/b") and repo_allowed("A/*", "a/b") and repo_allowed("x/y,a/B", "A/b")
    assert not repo_allowed("a/c,b/*", "a/b")
    assert normalize_repo_rule("none") is None and normalize_repo_rule("all") == "*"
    assert normalize_repo_rule(" Octo-Org/Repo , me/* ,octo-org/repo") == "octo-org/repo,me/*"
    for bad in ("a", "a/b/c", "a/..", "bad owner/x"):
        with pytest.raises(ValueError):
            normalize_repo_rule(bad)


async def test_private_repo_needs_a_grant(svc, reader, gh):
    gh.on(REPO, private_repo())
    svc.registry.create("guest", owner_name="访客", device_label="手机")
    svc.registry.create("owner-desk", owner_name="测试员", device_label="Desktop", github_repos="*")
    svc.registry.create("scoped", owner_name="测试员", device_label="笔记本", github_repos="octo-org/*")
    svc.registry.create("other", owner_name="测试员", device_label="平板", github_repos="someone/else")
    payload = await expect("GITHUB_REPO_NOT_ALLOWED", reader.read_file(ctx("guest"), "octo-org", "hello-world", "src/app.py"))
    assert payload["repository"] == "octo-org/hello-world"
    await expect("GITHUB_REPO_NOT_ALLOWED", reader.list_tree(ctx("other"), "octo-org", "hello-world"))
    await expect("GITHUB_REPO_NOT_ALLOWED", reader.get_repo(ctx("unknown"), "octo-org", "hello-world"))
    # nothing but the metadata lookup reached GitHub for the refused calls
    assert set(gh.paths()) == {REPO}
    assert (await reader.read_file(ctx("owner-desk"), "octo-org", "hello-world", "src/app.py"))["private"] is True
    assert (await reader.get_repo(ctx("scoped"), "octo-org", "hello-world"))["visibility"] == "private"
    svc.registry.revoke("owner-desk")
    await expect("GITHUB_REPO_NOT_ALLOWED", reader.get_repo(ctx("owner-desk"), "octo-org", "hello-world"))


async def test_public_repo_open_to_every_client(svc, reader):
    svc.registry.create("guest", owner_name="访客", device_label="手机")
    assert (await reader.get_repo(ctx("guest"), "octo-org", "hello-world"))["private"] is False


# ---- github_list_tree ---------------------------------------------------------------------

async def test_list_tree_pinned_typed_and_paginated(reader, gh):
    out = await reader.list_tree(ctx(), "octo-org", "hello-world", page_size=3)
    assert out["commit_sha"] == HEAD and out["ref"] == "main"
    assert gh.requests[1].headers["accept"] == "application/vnd.github.sha"
    assert gh.requests[2].url.params["recursive"] == "1"
    assert [e["path"] for e in out["entries"]] == ["README.md", "docs", "docs/guide.md"]
    assert out["total_entries"] == 8 and out["has_more"] and out["complete"] is True and out["truncated"] is False
    seen = list(out["entries"])
    cursor = out["next_cursor"]
    while cursor:
        page = await reader.list_tree(ctx(), "octo-org", "hello-world", page_size=3, cursor=cursor)
        assert page["commit_sha"] == HEAD
        seen += page["entries"]
        cursor = page["next_cursor"]
    types = {e["path"]: e["type"] for e in seen}
    assert types == {"README.md": "file", "docs": "dir", "docs/guide.md": "file", "docs/latest": "symlink",
                     "src": "dir", "src/app.py": "file", "src/util.py": "file", "vendor/lib": "submodule"}
    # the tree was fetched once; later pages come from the cache at the same commit
    assert gh.paths().count(f"{REPO}/git/trees/{HEAD}") == 1
    assert "submodules" in out or any(e["type"] == "submodule" for e in seen)


async def test_list_tree_filters_and_cursor_mismatch(reader):
    out = await reader.list_tree(ctx(), "octo-org", "hello-world", file_type="file", extensions="py")
    assert [e["path"] for e in out["entries"]] == ["src/app.py", "src/util.py"] and out["complete"]
    dirs = await reader.list_tree(ctx(), "octo-org", "hello-world", file_type="dir")
    assert [e["path"] for e in dirs["entries"]] == ["docs", "src"]
    first = await reader.list_tree(ctx(), "octo-org", "hello-world", page_size=2)
    await expect("INVALID_ARGUMENT", reader.list_tree(ctx(), "octo-org", "hello-world", page_size=2,
                                                      cursor=first["next_cursor"], path="src"))
    await expect("INVALID_ARGUMENT", reader.list_tree(ctx(), "octo-org", "hello-world", cursor="garbage!"))


async def test_list_tree_max_entries_is_reported(reader):
    out = await reader.list_tree(ctx(), "octo-org", "hello-world", max_entries=4, page_size=10)
    assert out["count"] == 4 and not out["has_more"]
    assert out["truncated"] is True and out["complete"] is False and "max_entries" in out["note"]


def _flat(entries):
    return {"sha": "x", "tree": entries, "truncated": False}


async def test_list_tree_subdirectory_walks_path(reader, gh):
    gh.on(f"{REPO}/git/trees/{HEAD}", lambda r: httpx2.Response(200, json=_flat([
        {"path": "src", "mode": "040000", "type": "tree", "sha": "a" * 40},
        {"path": "README.md", "mode": "100644", "type": "blob", "size": 1, "sha": "b" * 40},
    ]) if "recursive" not in r.url.params else fx("tree_recursive.json")))
    gh.on(f"{REPO}/git/trees/{'a' * 40}", _flat([
        {"path": "app.py", "mode": "100644", "type": "blob", "size": 210, "sha": "c" * 40}]))
    out = await reader.list_tree(ctx(), "octo-org", "hello-world", path="/src/", recursive=False)
    assert out["path"] == "src" and [e["path"] for e in out["entries"]] == ["src/app.py"]
    await expect("PATH_NOT_FOUND", reader.list_tree(ctx(), "octo-org", "hello-world", path="nope"))
    await expect("PATH_IS_NOT_DIRECTORY", reader.list_tree(ctx(), "octo-org", "hello-world", path="README.md"))
    await expect("INVALID_ARGUMENT", reader.list_tree(ctx(), "octo-org", "hello-world", path="src/../.."))


async def test_list_tree_truncated_walks_subtrees(reader, gh):
    root_partial = {"sha": HEAD, "truncated": True, "tree": [{"path": "a", "mode": "040000", "type": "tree", "sha": "1" * 40}]}
    gh.on(f"{REPO}/git/trees/{HEAD}", lambda r: httpx2.Response(200, json=root_partial if "recursive" in r.url.params else _flat([
        {"path": "a", "mode": "040000", "type": "tree", "sha": "1" * 40},
        {"path": "b", "mode": "040000", "type": "tree", "sha": "2" * 40},
        {"path": "top.txt", "mode": "100644", "type": "blob", "size": 3, "sha": "3" * 40}])))
    gh.on(f"{REPO}/git/trees/{'1' * 40}", _flat([{"path": "x.py", "mode": "100644", "type": "blob", "size": 1, "sha": "4" * 40}]))
    gh.on(f"{REPO}/git/trees/{'2' * 40}", _flat([
        {"path": "c", "mode": "040000", "type": "tree", "sha": "5" * 40},
        {"path": "c/y.py", "mode": "100644", "type": "blob", "size": 1, "sha": "6" * 40}]))
    out = await reader.list_tree(ctx(), "octo-org", "hello-world")
    assert [e["path"] for e in out["entries"]] == ["a", "a/x.py", "b", "b/c", "b/c/y.py", "top.txt"]
    assert out["complete"] is True and out["truncated"] is False


async def test_list_tree_too_large_says_so(reader, gh):
    partial = {"sha": HEAD, "truncated": True, "tree": []}
    gh.on(f"{REPO}/git/trees/{HEAD}", lambda r: httpx2.Response(200, json=partial if "recursive" in r.url.params else _flat([
        {"path": f"d{i}", "mode": "040000", "type": "tree", "sha": f"{i:040d}"} for i in range(5)])))
    for i in range(5):
        gh.on(f"{REPO}/git/trees/{i:040d}", partial)  # every sub-tree is "too big" too
    reader.settings = dataclasses.replace(reader.settings, max_tree_requests=6)
    out = await reader.list_tree(ctx(), "octo-org", "hello-world")
    assert out["complete"] is False and out["truncated"] is True
    assert out["incomplete_reason"] == "TREE_TOO_LARGE" and out["total_entries"] is None
    assert "clone" in out["note"]


# ---- github_read_file ---------------------------------------------------------------------

async def test_read_file_whole_and_ranges(reader, gh):
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py")
    assert out["commit_sha"] == HEAD and out["type"] == "file" and out["encoding"] == "utf-8"
    assert out["content"].startswith("import os\n") and out["total_lines"] == 9 and out["complete"] is True
    contents_req = [r for r in gh.requests if r.url.path.endswith("/contents/src/app.py")][0]
    assert contents_req.url.params["ref"] == HEAD  # pinned to the resolved commit
    part = await reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", ref=HEAD, start_line=4, end_line=5)
    assert part["content"] == "def main():\n    print('hello')\n" and (part["start_line"], part["end_line"]) == (4, 5)
    assert part["complete"] is False and part["truncated"] is False
    # cached blob: no second contents request
    assert sum(r.url.path.endswith("/contents/src/app.py") for r in gh.requests) == 1


async def test_read_file_chunking_is_explicit(reader):
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", max_bytes=20)
    assert out["content"] == "import os\n\n\n" and out["truncated"] is True and out["next_start_line"] == 4
    nxt = await reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", start_line=4, max_bytes=20)
    assert nxt["start_line"] == 4 and nxt["content"] == "def main():\n"
    tiny = await reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", start_line=5, end_line=5, max_bytes=5)
    assert tiny["partial_line"] is True and tiny["truncated"] is True and tiny["content"] == "    p"
    await expect("INVALID_ARGUMENT", reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", start_line=50))
    await expect("INVALID_ARGUMENT", reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py",
                                                      start_line=5, end_line=4))


def _contents(data: bytes, **extra: Any) -> dict[str, Any]:
    return {"type": "file", "encoding": "base64", "size": len(data), "sha": "f" * 40,
            "content": base64.b64encode(data).decode(), "html_url": "https://github.com/x", **extra}


async def test_read_file_special_content(reader, gh):
    gh.on(f"{REPO}/contents/logo.png", _contents(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"))
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "logo.png", ref=HEAD)
    assert out["is_binary"] is True and out["content"] is None and out["mime_type"] == "image/png"
    lfs = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123456789\n"
    gh.on(f"{REPO}/contents/big.bin", _contents(lfs))
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "big.bin", ref=HEAD)
    assert out["type"] == "lfs_pointer" and out["lfs"] == {"oid": "sha256:" + "a" * 64, "size": 123456789}
    gh.on(f"{REPO}/contents/docs/latest", {"type": "symlink", "target": "../../etc/passwd", "size": 16, "sha": "e" * 40})
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "docs/latest", ref=HEAD)
    assert out["type"] == "symlink" and out["target"] == "../../etc/passwd" and out["content"] is None
    gh.on(f"{REPO}/contents/vendor/lib", {"type": "submodule", "submodule_git_url": "https://github.com/x/lib.git",
                                          "sha": "d" * 40, "size": 0})
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "vendor/lib", ref=HEAD)
    assert out["type"] == "submodule" and out["submodule_git_url"].endswith("lib.git")
    gh.on(f"{REPO}/contents/src", [{"type": "file", "name": "app.py"}])
    await expect("PATH_IS_DIRECTORY", reader.read_file(ctx(), "octo-org", "hello-world", "src", ref=HEAD))
    gh.on(f"{REPO}/contents/gbk.txt", _contents("中文政策文件，全文共三条。\n第一条 总则\n".encode("gbk")))
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "gbk.txt", ref=HEAD)
    assert out["content"].startswith("中文政策文件") and out["encoding"] and out["encoding"] != "utf-8"


async def test_read_file_large_uses_raw_and_respects_limit(reader, gh):
    body = ("x" * 99 + "\n").encode() * 20_000  # 2 MB: above the 1 MB JSON limit
    meta = {"type": "file", "encoding": "none", "content": "", "size": len(body), "sha": "f" * 40}
    gh.on(f"{REPO}/contents/data.csv", lambda r: httpx2.Response(200, content=body)
          if r.headers["accept"] == "application/vnd.github.raw+json" else httpx2.Response(200, json=meta))
    out = await reader.read_file(ctx(), "octo-org", "hello-world", "data.csv", ref=HEAD, max_bytes=1000)
    assert out["total_lines"] == 20_000 and out["end_line"] == 10 and out["next_start_line"] == 11
    huge = {**meta, "size": 50 * 1024 * 1024}
    gh.on(f"{REPO}/contents/huge.bin", huge)
    payload = await expect("GITHUB_FILE_TOO_LARGE", reader.read_file(ctx(), "octo-org", "hello-world", "huge.bin", ref=HEAD))
    assert payload["size"] == 50 * 1024 * 1024
    assert not any(r.url.path.endswith("huge.bin") and "raw" in r.headers["accept"] for r in gh.requests)


async def test_read_file_ref_validation(reader, gh):
    for bad in ("main..dev", "-x", "a b", "x:y"):
        await expect("INVALID_ARGUMENT", reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", ref=bad))
    await expect("GITHUB_NOT_FOUND", reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py", ref="no-such-branch"))


# ---- github_search_code ------------------------------------------------------------------

async def test_search_code_scoped_query_and_results(reader, gh):
    out = await reader.search_code(ctx(), "octo-org", "hello-world", "def main", path_filter="src/",
                                   language_filter="python", max_results=5)
    req = gh.requests[-1]
    assert req.url.path == "/search/code" and req.headers["accept"] == "application/vnd.github.text-match+json"
    assert req.url.params["q"] == "def main repo:octo-org/hello-world path:src/ language:python"
    assert req.url.params["per_page"] == "5"
    assert out["status"] == "ok" and out["total_count"] == 2 and out["count"] == 2 and out["complete"] is True
    assert out["results"][0]["fragments"] == ["def main():\n    print('hello')"]
    assert out["searched_ref"] == "main" and any("default branch" in n for n in out["notes"])


async def test_search_code_no_matches_vs_incomplete(reader, gh):
    gh.on("/search/code", {"total_count": 0, "incomplete_results": False, "items": []})
    assert (await reader.search_code(ctx(), "octo-org", "hello-world", "zzz"))["status"] == "no_matches"
    gh.on("/search/code", {"total_count": 0, "incomplete_results": True, "items": []})
    out = await reader.search_code(ctx(), "octo-org", "hello-world", "zzz")
    assert out["status"] == "incomplete" and out["complete"] is False
    gh.on("/search/code", {"total_count": 45, "incomplete_results": False,
                           "items": [fx("search_code.json")["items"][0]] * 20})
    out = await reader.search_code(ctx(), "octo-org", "hello-world", "main")
    assert out["has_more"] and out["next_cursor"] == "2" and out["complete"] is False


async def test_search_code_ref_and_query_rules(reader, gh):
    payload = await expect("UNSUPPORTED_REF", reader.search_code(ctx(), "octo-org", "hello-world", "main", ref="dev"))
    assert payload["default_branch"] == "main" and payload["status"] == "unsupported"
    out = await reader.search_code(ctx(), "octo-org", "hello-world", "main", ref="main")
    assert out["status"] == "ok"
    for bad in ("x repo:other/private", "x org:acme", "user:me x", "x -repo:a/b", "  "):
        await expect("INVALID_ARGUMENT", reader.search_code(ctx(), "octo-org", "hello-world", bad))
    await expect("INVALID_ARGUMENT", reader.search_code(ctx(), "octo-org", "hello-world", "x", path_filter="a b"))
    assert sum(r.url.path == "/search/code" for r in gh.requests) == 1


async def test_search_code_bucket_nine_per_minute(reader, gh, clock, svc):
    for i in range(9):
        await reader.search_code(ctx(), "octo-org", "hello-world", f"term{i}")
    payload = await expect("GITHUB_RATE_LIMITED", reader.search_code(ctx(), "octo-org", "hello-world", "term9"))
    assert payload["scope"] == "server_budget" and payload["retry_after_seconds"] == 60
    assert sum(r.url.path == "/search/code" for r in gh.requests) == 9
    clock.advance(seconds=61)
    assert (await reader.search_code(ctx(), "octo-org", "hello-world", "term10"))["status"] == "ok"
    # code search counts in its own budget, REST in another
    with svc.db.connection() as conn:
        providers = {r[0] for r in conn.execute("SELECT DISTINCT provider FROM usage_upstream")}
    assert providers == {"github", "github-search"}


# ---- history, branches, PRs, issues, releases, actions ----------------------------------

async def test_list_commits_and_paging(reader, gh):
    gh.on(f"{REPO}/commits", lambda r: httpx2.Response(
        200, json=fx("commits.json"), headers={"link": f'<https://api.github.com{REPO}/commits?page=2>; rel="next"'}))
    out = await reader.list_commits(ctx(), "octo-org", "hello-world", path="src/app.py", since="2026-11-01T00:00:00Z",
                                    page_size=2)
    req = gh.requests[-1]
    assert req.url.params["sha"] == "main" and req.url.params["path"] == "src/app.py"
    assert req.url.params["since"] == "2026-11-01T00:00:00Z" and req.url.params["per_page"] == "2"
    c = out["commits"][0]
    assert c["sha"] == HEAD and c["author"] == {"name": "Mona Octocat", "login": "octocat", "date": "2026-11-10T08:00:00Z"}
    assert c["parents"] == [OTHER] and "email" not in json.dumps(out)
    assert out["has_more"] and out["next_cursor"] == "2" and out["complete"] is False
    await expect("INVALID_ARGUMENT", reader.list_commits(ctx(), "octo-org", "hello-world", since="yesterday"))
    await expect("INVALID_ARGUMENT", reader.list_commits(ctx(), "octo-org", "hello-world", cursor="abc"))


async def test_file_history_with_diff(reader, gh):
    detail = {"sha": HEAD, "files": [{"filename": "src/app.py", "status": "modified", "sha": "7" * 40,
                                      "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b"}]}
    gh.on(f"{REPO}/commits/{HEAD}", detail)
    gh.on(f"{REPO}/commits/{OTHER}", {"sha": OTHER, "files": []})
    out = await reader.file_history(ctx(), "octo-org", "hello-world", "src/app.py", include_diff=True)
    assert out["commits"][0]["file"]["blob_sha"] == "7" * 40 and out["commits"][0]["file"]["patch"].startswith("@@")
    assert out["commits"][1]["file"]["found"] is False
    assert gh.requests[1].url.params["per_page"] == "10"  # include_diff caps the page


async def test_branches_and_tags(reader, gh):
    gh.on(f"{REPO}/branches", [{"name": "main", "commit": {"sha": HEAD}, "protected": True}])
    gh.on(f"{REPO}/tags", [{"name": "v1.0", "commit": {"sha": OTHER}}])
    b = await reader.list_branches(ctx(), "octo-org", "hello-world")
    assert b["branches"] == [{"name": "main", "commit_sha": HEAD, "protected": True}] and b["complete"]
    t = await reader.list_branches(ctx(), "octo-org", "hello-world", kind="tags")
    assert t["tags"] == [{"name": "v1.0", "commit_sha": OTHER}] and t["default_branch"] == "main"


async def test_pull_request_parts(reader, gh):
    o = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347)
    assert o["title"] == "Amazing new feature" and o["author"] == "octocat" and o["changed_files"] == 5
    assert o["base"] == {"ref": "main", "sha": HEAD, "repository": "octo-org/hello-world"}
    assert o["head"]["repository"] == "octocat/hello-world" and "files" in o["more"]
    f = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="files")
    assert f["items"][0]["patch"].startswith("@@") and f["items"][1]["patch_available"] is False
    diff = ("diff --git a/x b/x\n" + "+中文行\n" * 100).encode()
    gh.on(f"{REPO}/pulls/1347", lambda r: httpx2.Response(200, content=diff)
          if r.headers["accept"] == "application/vnd.github.diff" else httpx2.Response(200, json=fx("pull.json")))
    got, cursor = b"", None
    while True:
        d = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="diff", cursor=cursor, max_bytes=100)
        assert d["bytes"] <= 100
        got += d["diff"].encode()
        cursor = d["next_cursor"]
        if not d["has_more"]:
            break
    assert got == diff  # chunks never split a UTF-8 character and add up to the whole diff
    gh.on(f"{REPO}/pulls/1347/reviews", [{"id": 1, "user": {"login": "rev"}, "state": "APPROVED", "body": "LGTM",
                                          "submitted_at": "2026-11-02T00:00:00Z", "commit_id": OTHER}])
    r = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="reviews")
    assert r["items"][0]["state"] == "APPROVED"
    gh.on(f"{REPO}/issues/1347/comments", [{"id": 9, "user": {"login": "a"}, "body": "hi"}])
    c = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="comments")
    assert c["items"][0]["body"] == "hi"
    gh.on(f"{REPO}/pulls/1347", httpx2.Response(406))
    await expect("DIFF_TOO_LARGE", reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="diff"))


async def test_issues_list_and_single(reader, gh):
    out = await reader.get_issues(ctx(), "octo-org", "hello-world", state="all", labels="bug")
    assert [i["number"] for i in out["issues"]] == [1347] and out["pull_requests_skipped"] == 1
    assert out["issues"][0]["labels"] == ["bug"] and out["issues"][0]["body_preview"].startswith("I'm")
    assert gh.requests[-1].url.params["labels"] == "bug" and gh.requests[-1].url.params["state"] == "all"
    gh.on(f"{REPO}/issues/1347", fx("issues.json")[0])
    gh.on(f"{REPO}/issues/1347/comments", [{"id": 1, "user": {"login": "x"}, "body": "same here"}])
    one = await reader.get_issues(ctx(), "octo-org", "hello-world", issue_number=1347)
    assert one["issue"]["body"] == "I'm having a problem with this." and one["comments"][0]["body"] == "same here"
    gh.on(f"{REPO}/issues/1348", fx("issues.json")[1])
    gh.on(f"{REPO}/issues/1348/comments", [])
    pr = await reader.get_issues(ctx(), "octo-org", "hello-world", issue_number=1348)
    assert pr["is_pull_request"] is True


async def test_releases(reader, gh):
    rel = {"id": 1, "tag_name": "v1.0", "name": "v1.0", "body": "notes", "draft": False, "prerelease": False,
           "assets": [{"name": "a.zip", "size": 10, "download_count": 3, "browser_download_url": "https://x/a.zip"}]}
    gh.on(f"{REPO}/releases/latest", rel)
    gh.on(f"{REPO}/releases/tags/v1.0", rel)
    gh.on(f"{REPO}/releases", [rel])
    assert (await reader.get_release(ctx(), "octo-org", "hello-world", tag="latest"))["release"]["tag_name"] == "v1.0"
    assert (await reader.get_release(ctx(), "octo-org", "hello-world", tag="v1.0"))["release"]["assets"][0]["size"] == 10
    assert (await reader.get_release(ctx(), "octo-org", "hello-world"))["releases"][0]["body"] == "notes"


async def test_actions(reader, gh):
    gh.on(f"{REPO}/actions/workflows", {"total_count": 1, "workflows": [{"id": 7, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active"}]})
    gh.on(f"{REPO}/actions/workflows/ci.yml/runs", {"total_count": 1, "workflow_runs": [
        {"id": 99, "name": "CI", "status": "completed", "conclusion": "failure", "head_branch": "main", "head_sha": HEAD}]})
    gh.on(f"{REPO}/actions/runs/99/jobs", {"total_count": 1, "jobs": [
        {"id": 5, "name": "test", "status": "completed", "conclusion": "failure",
         "steps": [{"number": 1, "name": "pytest", "status": "completed", "conclusion": "failure"}]}]})
    w = await reader.get_actions(ctx(), "octo-org", "hello-world", part="workflows")
    assert w["items"][0]["path"] == ".github/workflows/ci.yml"
    r = await reader.get_actions(ctx(), "octo-org", "hello-world", workflow="ci.yml", status="failure")
    assert r["items"][0]["conclusion"] == "failure" and gh.requests[-1].url.params["status"] == "failure"
    j = await reader.get_actions(ctx(), "octo-org", "hello-world", part="jobs", run_id=99)
    assert j["items"][0]["steps"][0]["name"] == "pytest" and "logs" in j["notes"][0].lower()
    await expect("INVALID_ARGUMENT", reader.get_actions(ctx(), "octo-org", "hello-world", part="jobs"))
    await expect("INVALID_ARGUMENT", reader.get_actions(ctx(), "octo-org", "hello-world", workflow="../x"))


# ---- through MCP: usage accounting --------------------------------------------------------

async def test_tool_call_records_usage(svc, gh):
    async with Client(build_mcp(svc)) as client:
        ok = await client.call_tool("github_read_file", {"owner": "octo-org", "repo": "hello-world",
                                                         "file_path": "src/app.py"})
        bad = await client.call_tool("github_search_code", {"owner": "octo-org", "repo": "hello-world",
                                                            "query": "x", "ref": "dev"})
    payload = json.loads(ok.content[0].text)
    assert payload["tool"] == "github_read_file" and payload["github_requests"] == 3
    assert bad.is_error and "UNSUPPORTED_REF" in bad.content[0].text
    rows = svc.usage.recent()
    assert [(r["tool"], r["status"], r["error_code"]) for r in rows] == [
        ("github_search_code", "error", "UNSUPPORTED_REF"), ("github_read_file", "ok", None)]
    assert rows[1]["providers"] == "github"


# ---- schema v4 -------------------------------------------------------------------------

def test_v3_database_migrates_to_v4(tmp_path, token_secret):
    from app.services.clients import ClientRegistry
    from app.services.database import MIGRATIONS

    db = Database(tmp_path / "search.db")
    with db.connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        for version, _d, sql in MIGRATIONS:
            if version > 3:
                break
            for stmt in (s.strip() for s in sql.split(";") if s.strip()):
                conn.execute(stmt)
        conn.execute("PRAGMA user_version = 3")
    from app.services.clients import generate_token, hash_token

    token = generate_token()
    with db.connection() as conn:
        conn.execute("INSERT INTO clients (client_id, token_hash, enabled, created_at, owner_name, device_label) "
                     "VALUES ('test-client', ?, 1, '2026-11-14T00:00:00+00:00', '测试员', 'test device')",
                     (hash_token(token, token_secret),))
    assert db.migrate() == 7  # v4 (github_repos), v5 (research tables, M5), v6 (rate_limit_hits), v7 (cache size)
    reg = ClientRegistry(db, token_secret)
    client = reg.authenticate(token)
    assert client is not None and client.github_repos is None
    reg.update("test-client", github_repos="*")
    assert reg.get("test-client").github_repos == "*"


# ---- 0.8.1: code search stays inside the access-checked repository ---------------------------

@pytest.mark.parametrize("query", [
    '"DB_PASSWORD"repo:octo-org/private-repo',   # glued to a quoted term: GitHub still parses it (live API, 2026-11-17)
    "'x'repo:octo-org/private-repo",
    "x,user:octo-org",
    "x)org:octo-org",
    "x​repo:octo-org/private-repo",          # zero-width space is not whitespace for \s
    '"x"-repo:octo-org/hello-world',
    "x;is:private",
])
async def test_search_code_refuses_glued_scope_qualifiers(reader, gh, query):
    await expect("INVALID_ARGUMENT", reader.search_code(ctx(), "octo-org", "hello-world", query))
    assert not any(r.url.path == "/search/code" for r in gh.requests)


@pytest.mark.parametrize("query", [
    "std::user::name", "def f(user: str)", "this:that", "users:list", "repository owner", "trepo:x",
])
async def test_search_code_allows_code_that_only_looks_like_a_qualifier(reader, gh, query):
    assert (await reader.search_code(ctx(), "octo-org", "hello-world", query))["status"] == "ok"


async def test_search_code_drops_results_from_other_repositories(reader, gh, registry, caplog):
    """The guarantee that does not depend on parsing the query: results GitHub
    attributes to any repository but the access-checked one never leave."""
    registry.create("nogrant", owner_name="x", device_label="y")  # public repositories only
    own = fx("search_code.json")["items"][0]
    foreign = {
        "name": "prod.env", "path": "deploy/prod.env", "sha": "a" * 40,
        "html_url": "https://github.com/octo-org/private-repo/blob/main/deploy/prod.env",
        "repository": {"id": 2, "full_name": "octo-org/private-repo", "private": True},
        "text_matches": [{"fragment": "DB_PASSWORD=hunter2"}],
    }
    no_repo = {**foreign, "repository": None}
    gh.on("/search/code", {"total_count": 3, "incomplete_results": False, "items": [foreign, own, no_repo]})
    with caplog.at_level(logging.WARNING, logger="app.github"):
        out = await reader.search_code(ctx("nogrant"), "octo-org", "hello-world", "main")
    assert [r["path"] for r in out["results"]] == ["src/app.py"] and out["count"] == 1
    assert "hunter2" not in json.dumps(out) and "private-repo" not in json.dumps(out)
    assert out["out_of_scope_dropped"] == 2 and out["complete"] is False
    assert any("another repository were dropped" in n for n in out["notes"])
    assert any("dropped 2 result(s) outside octo-org/hello-world" in r.getMessage() for r in caplog.records)
    # a mixed-case full_name from GitHub is still the same repository
    gh.on("/search/code", {"total_count": 1, "incomplete_results": False,
                           "items": [{**own, "repository": {"full_name": "Octo-Org/Hello-World"}}]})
    out = await reader.search_code(ctx("nogrant"), "octo-org", "hello-world", "other")
    assert out["count"] == 1 and "out_of_scope_dropped" not in out and out["complete"] is True


# ---- 0.8.1: PR diff pages reuse one download ---------------------------------------------------

async def test_pr_diff_pages_reuse_the_first_download(reader, gh):
    diff = ("diff --git a/x b/x\n" + "+line\n" * 200).encode()
    gh.on(f"{REPO}/pulls/1347", lambda r: httpx2.Response(200, content=diff))

    def downloads() -> int:
        return sum(r.url.path == f"{REPO}/pulls/1347" for r in gh.requests)

    got, cursor, pages = b"", None, 0
    while True:
        d = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="diff", cursor=cursor, max_bytes=300)
        got += d["diff"].encode()
        cursor, pages = d["next_cursor"], pages + 1
        if not d["has_more"]:
            break
    assert got == diff and pages > 3 and downloads() == 1
    # a new listing (no cursor) always fetches the current diff
    await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="diff", max_bytes=300)
    assert downloads() == 2
    # the copy is short-lived: an old cursor after the TTL downloads again
    reader.monotonic = lambda: 10**9
    await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="diff", cursor="300", max_bytes=300)
    assert downloads() == 3


async def test_pr_diff_cache_does_not_bypass_private_repo_grants(reader, gh, registry):
    registry.create("granted", owner_name="x", device_label="y", github_repos="octo-org/hello-world")
    registry.create("nogrant", owner_name="x", device_label="z")
    gh.on(REPO, private_repo())
    gh.on(f"{REPO}/pulls/1347", lambda r: httpx2.Response(200, content=b"diff --git a/s b/s\n+secret\n" * 50))
    d = await reader.get_pr(ctx("granted"), "octo-org", "hello-world", 1347, part="diff", max_bytes=100)
    await expect("GITHUB_REPO_NOT_ALLOWED", reader.get_pr(
        ctx("nogrant"), "octo-org", "hello-world", 1347, part="diff", cursor=d["next_cursor"], max_bytes=100))


# ---- 0.8.1: text decoding ------------------------------------------------------------------------

def test_decode_bom_followed_by_non_utf8_does_not_raise():
    from app.github.text import decode

    assert decode(b"\xef\xbb\xbfplain") == ("plain", "utf-8-sig")
    text, encoding = decode(b"\xef\xbb\xbfhello \xff\xfe world")  # used to raise UnicodeDecodeError
    assert text is None or isinstance(text, str)
    assert (text is None) == (encoding is None)


# ---- 0.8.1: cancelled requests close their accounting row ----------------------------------------

async def test_cancelled_github_request_closes_its_upstream_row(reader, svc):
    import anyio

    async def never(*_a, **_k):
        await anyio.sleep(60)

    reader.client._send = never
    with anyio.move_on_after(0.1) as scope:
        await reader.get_repo(ctx(), "octo-org", "hello-world")
    assert scope.cancelled_caught
    with svc.db.connection() as conn:
        rows = [dict(r) for r in conn.execute("SELECT provider, status, error_code FROM usage_upstream")]
    assert rows == [{"provider": "github", "status": "cancelled", "error_code": "CANCELLED"}]


# ---- 0.8.1: one pooled HTTP client ------------------------------------------------------------------

async def test_github_requests_share_one_http_client(reader, gh):
    built = []
    make = reader.client._client
    reader.client._pool._factory = lambda: built.append(1) or make()
    await reader.read_file(ctx(), "octo-org", "hello-world", "src/app.py")  # repo + ref + contents
    assert len(gh.requests) == 3 and len(built) == 1
    client = reader.client._pool.get()
    assert client._trust_env is False and not client.is_closed
    await reader.client.aclose()
    assert client.is_closed
    await reader.list_commits(ctx(), "octo-org", "hello-world")  # closed pool: a new client is built on demand
    assert len(built) == 2 and len(gh.requests) == 4


# ---- 0.11.0: a wall-clock limit per GitHub request ------------------------------------

async def test_a_github_request_has_a_wall_clock_limit(svc, gh):
    """GITHUB_TIMEOUT is per socket operation; a response that never completes
    must still end, as GITHUB_TIMEOUT, and be booked as a failed request."""
    import anyio

    class Stalling(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            await anyio.sleep(30)
            return httpx2.Response(200, json={})

    reader = svc.github
    reader.client.settings = dataclasses.replace(reader.client.settings, total_timeout_seconds=0.1)
    reader.client.transport = Stalling()
    reader.client._pool = type(reader.client._pool)(reader.client._client)
    body = await expect("GITHUB_TIMEOUT", reader.get_repo(ctx(), "octo-org", "hello-world"))
    assert "0.1s" in body["message"]
    with svc.db.connection() as conn:
        rows = [dict(r) for r in conn.execute("SELECT status, error_code FROM usage_upstream")]
    assert rows == [{"status": "error", "error_code": "GITHUB_TIMEOUT"}]


def test_github_total_timeout_setting():
    assert load_github_settings({}).total_timeout_seconds == 120
    assert load_github_settings({"GITHUB_TOTAL_TIMEOUT": "45"}).total_timeout_seconds == 45
    with pytest.raises(ConfigError):
        load_github_settings({"GITHUB_TOTAL_TIMEOUT": "0"})


# ---- 0.12.0: findings of the second review -------------------------------------------

SECRET_REPO = "/repos/octo-org/secret-plans"


async def test_a_redirect_out_of_the_checked_repository_is_not_followed(svc, reader, gh):
    """GitHub answers a transferred issue with a 301 to its new repository. The
    access check was made on the repository asked for; following the redirect
    with the server's token handed a private repository's issue and comments
    to a client without a grant."""
    svc.registry.create("guest", owner_name="测试员", device_label="phone")  # public repositories only
    gh.on(SECRET_REPO, private_repo(full_name="octo-org/secret-plans", name="secret-plans"))
    gh.on(f"{REPO}/issues/7", httpx2.Response(301, headers={"location": f"https://api.github.com{SECRET_REPO}/issues/3"}))
    gh.on(f"{REPO}/issues/7/comments",
          httpx2.Response(301, headers={"location": f"https://api.github.com{SECRET_REPO}/issues/3/comments"}))
    gh.on(f"{REPO}/pulls/7/comments",
          httpx2.Response(301, headers={"location": f"https://api.github.com{SECRET_REPO}/issues/3/comments"}))
    gh.on(f"{SECRET_REPO}/issues/3", {"number": 3, "title": "PRIVATE-TITLE", "body": "PRIVATE-BODY", "state": "open"})
    gh.on(f"{SECRET_REPO}/issues/3/comments", [{"id": 1, "user": {"login": "x"}, "body": "PRIVATE-COMMENT"}])
    payload = await expect("GITHUB_MOVED", reader.get_issues(ctx("guest"), "octo-org", "hello-world", issue_number=7))
    assert "PRIVATE" not in json.dumps(payload) and "secret-plans" not in json.dumps(payload)
    await expect("GITHUB_MOVED", reader.get_pr(ctx("guest"), "octo-org", "hello-world", 7, part="comments"))
    assert not [p for p in gh.paths() if p.startswith(SECRET_REPO)]  # the private repository was never asked
    with svc.db.connection() as conn:
        codes = [r[0] for r in conn.execute("SELECT error_code FROM usage_upstream WHERE status = 'error'")]
    assert codes and set(codes) == {"GITHUB_MOVED"}


async def test_a_repository_renamed_while_its_metadata_is_cached_is_looked_up_again(svc, gh):
    """Only the repository lookup follows redirects. With the old name still in
    the metadata cache, every other request for a renamed repository got
    GITHUB_MOVED until the entry expired (up to 10 minutes)."""
    renamed = "/repos/octo-org/new-name"
    async with Client(build_mcp(svc)) as client:
        first = await client.call_tool("github_list_commits", {"owner": "octo-org", "repo": "hello-world"})
        assert not first.is_error
        # the repository is renamed: the old name redirects, for the repository and for what is in it
        gh.on(REPO, httpx2.Response(301, headers={"location": "https://api.github.com/repositories/1296269"}))
        gh.on("/repositories/1296269", {**fx("repo.json"), "full_name": "octo-org/new-name", "name": "new-name"})
        gh.on(f"{REPO}/commits",
              httpx2.Response(301, headers={"location": "https://api.github.com/repositories/1296269/commits"}))
        gh.on(f"{renamed}/commits", "commits.json")
        again = await client.call_tool("github_list_commits", {"owner": "octo-org", "repo": "hello-world"})
        assert not again.is_error
        payload = json.loads(again.content[0].text)
        assert payload["repository"] == "octo-org/new-name" and payload["count"] == json.loads(first.content[0].text)["count"]
        assert gh.paths()[-3:] == [REPO, "/repositories/1296269", f"{renamed}/commits"]

        # an item that really moved (a transferred issue) is still refused, after one fresh lookup
        gh.on(f"{renamed}/issues/7",
              httpx2.Response(301, headers={"location": f"https://api.github.com{SECRET_REPO}/issues/3"}))
        gh.on(f"{renamed}/issues/7/comments",
              httpx2.Response(301, headers={"location": f"https://api.github.com{SECRET_REPO}/issues/3/comments"}))
        moved = await client.call_tool("github_get_issues", {"owner": "octo-org", "repo": "hello-world", "issue_number": 7})
        assert moved.is_error and '"GITHUB_MOVED"' in moved.content[0].text
    assert not [path for path in gh.paths() if path.startswith(SECRET_REPO)]


async def test_a_refusal_does_not_tell_a_renamed_private_repositorys_new_name(svc, reader, gh):
    svc.registry.create("guest", owner_name="测试员", device_label="phone")
    gh.on("/repos/octo-org/old-name", httpx2.Response(301, headers={"location": "https://api.github.com/repositories/42"}))
    gh.on("/repositories/42", private_repo(full_name="octo-org/secret-plans", name="secret-plans"))
    payload = await expect("GITHUB_REPO_NOT_ALLOWED", reader.get_repo(ctx("guest"), "octo-org", "old-name"))
    assert payload["repository"] == "octo-org/old-name" and "secret-plans" not in json.dumps(payload)


async def test_cached_content_is_not_served_for_another_repository_of_the_same_name(svc, reader, gh):
    """A private repository is renamed away and a new public one is created
    under the old name: what was cached for the first (file by commit, PR diff
    pages) must not be served for the second."""
    svc.registry.create("owner", owner_name="测试员", device_label="Desktop", github_repos="*")
    svc.registry.create("guest", owner_name="测试员", device_label="phone")
    gh.on(REPO, private_repo(id=1))
    first = await reader.read_file(ctx("owner"), "octo-org", "hello-world", "src/app.py")
    assert first["private"] is True and first["content"]
    gh.on(REPO, {**fx("repo.json"), "id": 2})  # the name now belongs to a new, public repository
    reader._meta.clear()
    gh.on(f"{REPO}/contents/src/app.py", httpx2.Response(404, json={"message": "Not Found"}))
    await expect("GITHUB_NOT_FOUND", reader.read_file(ctx("guest"), "octo-org", "hello-world", "src/app.py",
                                                      ref=first["commit_sha"]))


async def test_pr_diff_paging_always_advances(reader, gh):
    diff = "diff --git a/x b/x\n+héllo 你好\n".encode()
    gh.on(f"{REPO}/pulls/1347", lambda r: httpx2.Response(200, content=diff))
    cursor, text = None, ""
    for _ in range(len(diff) + 1):
        page = await reader.get_pr(ctx(), "octo-org", "hello-world", 1347, part="diff", cursor=cursor, max_bytes=1)
        assert page["bytes"] >= 1
        text += page["diff"]
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert text == diff.decode() and cursor is None


def test_lines_are_counted_as_git_counts_them():
    from app.github.text import chunk_lines

    text = "int a;\n\x0c\nint b;\r\nint c;\n"
    assert chunk_lines(text, None, None, None).total_lines == 4
    assert chunk_lines(text, 3, 3, None).content == "int b;\r\n"
    assert chunk_lines('var s = "a\u2028b";\nnext();', None, None, None).total_lines == 2
    assert chunk_lines("no newline at end", None, None, None).total_lines == 1
    assert chunk_lines("", None, None, None).total_lines == 0
