"""M4 wiki exception: shallow clone of `{owner}/{repo}.wiki.git` only, limits
(per-wiki size, cache total, TTL, one clone at a time), token never on a
command line or URL, reads confined to the checkout. The "GitHub" here is a
local bare repository served over file:// (tests only; real settings only
accept https)."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.github.client import CallContext, GitHubError
from app.github.config import GitHubSettings, WikiSettings
from app.github.github_wiki import WikiCache, dir_bytes
from app.services.container import build_services
from tests.conftest import make_search_config
from tests.unit.test_github import REPO, TOKEN, FakeGitHub, fx, private_repo

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")]

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "HOME": "/nonexistent",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "PATH": os.environ["PATH"]}


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout


def make_wiki(remote_root: Path, owner: str, repo: str, pages: dict[str, bytes], symlink: bool = False) -> str:
    work = remote_root / "_work" / f"{owner}-{repo}"
    work.mkdir(parents=True)
    git("init", "-q", "-b", "master", str(work))
    for name, data in pages.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_bytes(data)
    if symlink:
        os.symlink("/etc/passwd", work / "Leak.md")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "wiki", cwd=work)
    bare = remote_root / owner / f"{repo}.wiki.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    git("clone", "-q", "--bare", str(work), str(bare))
    return git("rev-parse", "HEAD", cwd=work).strip()


PAGES = {
    "Home.md": b"# Home\n\nWelcome to the wiki.\n",
    "Getting-Started.md": "# 入门\n\n第一步：安装。\n第二步：配置。\n".encode(),
    "_Sidebar.md": b"* [[Home]]\n",
    "guides/Deploy.md": b"# Deploy\n",
    "images/logo.png": b"\x89PNG....",
}


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    root = tmp_path / "remote"
    root.mkdir()
    return root


@pytest.fixture
def wiki_settings(tmp_path: Path, remote: Path) -> GitHubSettings:
    return GitHubSettings(token=TOKEN, git_url=f"file://{remote}",
                          wiki=WikiSettings(cache_dir=tmp_path / "wiki", clone_timeout_seconds=30))


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def svc(settings, upstream, clock, web, gh, wiki_settings):
    return build_services(settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                          web_transport=web.transport, resolver=web.resolve, github_settings=wiki_settings,
                          github_transport=gh.transport)


def ctx(client_id: str = "tester") -> CallContext:
    return CallContext(client_id=client_id)


async def test_page_list_and_page_read(svc, remote):
    commit = make_wiki(remote, "octo-org", "hello-world", PAGES)
    out = await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    names = [p["page"] for p in out["pages"]]
    assert names == ["Getting-Started", "Home", "_Sidebar", "Deploy"]
    assert out["wiki_commit"] == commit and out["complete"] is True
    assert next(p for p in out["pages"] if p["page"] == "_Sidebar")["special"] is True
    assert all(not p["file"].endswith(".png") for p in out["pages"])
    page = await svc.github.get_wiki(ctx(), "octo-org", "hello-world", page="getting started")
    assert page["file"] == "Getting-Started.md" and page["content"].startswith("# 入门")
    assert page["total_lines"] == 4 and page["complete"] is True
    part = await svc.github.get_wiki(ctx(), "octo-org", "hello-world", page="Getting-Started", start_line=3, max_bytes=20)
    assert part["start_line"] == 3 and part["truncated"] is True and part["next_start_line"] == 4
    deep = await svc.github.get_wiki(ctx(), "octo-org", "hello-world", page="guides/Deploy.md")
    assert deep["content"] == "# Deploy\n"
    with pytest.raises(GitHubError) as e:
        await svc.github.get_wiki(ctx(), "octo-org", "hello-world", page="../../../etc/passwd")
    assert e.value.code == "WIKI_PAGE_NOT_FOUND"
    # .git removed after the clone, meta kept
    cache = svc.github.settings.wiki.cache_dir / "octo-org" / "hello-world"
    assert not (cache / "pages" / ".git").exists() and json.loads((cache / "meta.json").read_text())["commit"] == commit


async def test_cached_until_ttl_then_refreshed(svc, remote, wiki_settings):
    make_wiki(remote, "octo-org", "hello-world", PAGES)
    now = [1_800_000_000.0]
    svc.github.wiki = WikiCache(wiki_settings, clock=lambda: now[0])
    await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    shutil.rmtree(remote / "octo-org")  # the remote is gone: a cache hit must not need it
    now[0] += 6 * 24 * 3600
    assert (await svc.github.get_wiki(ctx(), "octo-org", "hello-world"))["count"] == 4
    now[0] += 2 * 24 * 3600  # past 7 days: refresh; remote missing -> not found (no stale serve for that)
    with pytest.raises(GitHubError) as e:
        await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    assert e.value.code == "WIKI_NOT_FOUND"
    shutil.rmtree(remote / "_work")
    make_wiki(remote, "octo-org", "hello-world", {"Home.md": b"# New home\n"})
    out = await svc.github.get_wiki(ctx(), "octo-org", "hello-world", page="Home")
    assert out["content"] == "# New home\n"


async def test_stale_copy_served_when_refresh_fails(svc, remote, wiki_settings):
    make_wiki(remote, "octo-org", "hello-world", PAGES)
    now = [1_800_000_000.0]
    cache = WikiCache(wiki_settings, clock=lambda: now[0])
    svc.github.wiki = cache
    await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    now[0] += 8 * 24 * 3600
    cache.wiki = dataclasses.replace(cache.wiki, git_binary="/nonexistent/git")  # simulate a failing refresh

    async def failing(*a, **k):
        raise GitHubError("WIKI_CLONE_FAILED", "network")

    cache._clone = failing
    out = await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    assert out["stale"] is True and "WIKI_CLONE_FAILED" in out["warning"] and out["count"] == 4


async def test_too_large_wiki_is_refused_and_cleaned(svc, remote, wiki_settings):
    make_wiki(remote, "octo-org", "hello-world", {"Home.md": os.urandom(400_000).hex().encode()})
    small = dataclasses.replace(wiki_settings, wiki=dataclasses.replace(wiki_settings.wiki, max_repo_bytes=100_000))
    svc.github.wiki = WikiCache(small)
    with pytest.raises(GitHubError) as e:
        await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    assert e.value.code == "WIKI_TOO_LARGE" and "clone it locally" in e.value.message
    cache_dir = small.wiki.cache_dir
    assert not (cache_dir / "octo-org").exists() and not any(p.name.startswith(".tmp-") for p in cache_dir.iterdir())


async def test_cache_total_evicts_least_recently_used(svc, remote, wiki_settings, gh):
    for repo in ("one", "two", "three"):
        make_wiki(remote, "octo-org", repo, {"Home.md": (repo[0] * 50_000).encode()})
        gh.on(f"/repos/octo-org/{repo}", {**fx("repo.json"), "name": repo, "full_name": f"octo-org/{repo}"})
    now = [1_800_000_000.0]
    capped = dataclasses.replace(wiki_settings, wiki=dataclasses.replace(wiki_settings.wiki, max_cache_bytes=120_000))
    svc.github.wiki = WikiCache(capped, clock=lambda: now[0])
    for repo in ("one", "two"):
        await svc.github.get_wiki(ctx(), "octo-org", repo)
        now[0] += 10
    await svc.github.get_wiki(ctx(), "octo-org", "one")  # "one" is now the most recently used
    now[0] += 10
    await svc.github.get_wiki(ctx(), "octo-org", "three")
    base = capped.wiki.cache_dir / "octo-org"
    assert sorted(p.name for p in base.iterdir()) == ["one", "three"]
    assert dir_bytes(capped.wiki.cache_dir) <= 120_000 + 4096


async def test_disabled_missing_and_private_wikis(svc, gh, remote):
    gh.on(REPO, {**fx("repo.json"), "has_wiki": False})
    with pytest.raises(GitHubError) as e:
        await svc.github.get_wiki(ctx(), "octo-org", "hello-world")
    assert e.value.code == "WIKI_DISABLED"
    gh.on("/repos/octo-org/empty", {**fx("repo.json"), "full_name": "octo-org/empty"})
    with pytest.raises(GitHubError) as e:
        await svc.github.get_wiki(ctx(), "octo-org", "empty")
    assert e.value.code == "WIKI_NOT_FOUND"
    # private: the grant applies to the wiki like to everything else
    gh.on("/repos/octo-org/secret", private_repo(full_name="octo-org/secret"))
    make_wiki(remote, "octo-org", "secret", PAGES)
    with pytest.raises(GitHubError) as e:
        await svc.github.get_wiki(ctx("guest"), "octo-org", "secret")
    assert e.value.code == "GITHUB_REPO_NOT_ALLOWED"
    svc.registry.create("owner", owner_name="测试员", device_label="Desktop", github_repos="octo-org/secret")
    assert (await svc.github.get_wiki(ctx("owner"), "octo-org", "secret"))["count"] == 4


async def test_symlinks_are_plain_files(svc, remote):
    make_wiki(remote, "octo-org", "hello-world", PAGES, symlink=True)
    out = await svc.github.get_wiki(ctx(), "octo-org", "hello-world", page="Leak")
    assert out["content"] == "/etc/passwd" and "root:" not in out["content"]


def test_token_never_on_command_line(wiki_settings):
    cache = WikiCache(dataclasses.replace(wiki_settings, git_url="https://github.com"))
    cmd = cache._cmd("https://github.com/o/r.wiki.git", Path("/tmp/x"))
    assert TOKEN not in " ".join(cmd) and "--depth" in cmd and "core.symlinks=false" in cmd
    assert "protocol.allow=never" in cmd and "protocol.https.allow=always" in cmd
    env = cache._env()
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ") and TOKEN not in env["GIT_CONFIG_VALUE_0"]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert set(env) <= {"PATH", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
                        "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GIT_TERMINAL_PROMPT",
                        "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_ASKPASS", "SSH_ASKPASS", "HOME", "LC_ALL",
                        "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"}


async def test_one_clone_at_a_time(svc, remote, wiki_settings):
    import anyio

    make_wiki(remote, "octo-org", "hello-world", PAGES)
    cache = WikiCache(wiki_settings)
    running, peak = [0], [0]
    original = cache._clone

    async def counting(*a, **k):
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        try:
            await anyio.sleep(0.05)
            return await original(*a, **k)
        finally:
            running[0] -= 1

    cache._clone = counting
    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(lambda: cache.checkout("octo-org", "hello-world", private=False))
    assert peak[0] == 1


def test_dot_prefixed_repositories_expire_and_count_towards_the_cap(tmp_path):
    """0.8.1: `.github` is a legal repository name. Its wiki used to be skipped
    by expiry and eviction (every dot-directory was), so it was never removed."""
    def put(root: Path, repo: str, last_used: float, size: int = 1000) -> Path:
        d = root / "octo-org" / repo
        (d / "pages").mkdir(parents=True)
        (d / "pages" / "Home.md").write_text("x" * size)
        (d / "meta.json").write_text(json.dumps({"fetched_at": last_used, "last_used": last_used, "bytes": size}))
        return d

    now = 10_000_000.0
    root = tmp_path / "ttl"
    cache = WikiCache(GitHubSettings(token="t", wiki=WikiSettings(cache_dir=root)), clock=lambda: now)
    old, fresh = put(root, ".github", 1.0), put(root, ".profile", now - 60)
    assert cache.expire()["expired"] == 1
    assert not old.exists() and fresh.exists()

    root = tmp_path / "cap"
    cache = WikiCache(GitHubSettings(token="t", wiki=WikiSettings(cache_dir=root, max_cache_bytes=1500)),
                      clock=lambda: now)
    older, newer = put(root, ".github", now - 120), put(root, "normal", now - 60)
    cache.expire()
    assert not older.exists() and newer.exists()  # least recently used goes first, dot or not
    # leftovers of a replaced checkout are still not treated as wikis
    stale = root / "octo-org" / ".old-normal-abc"
    stale.mkdir()
    cache._evict(keep=None)
    assert stale.exists()
