"""GitHub Reader settings (M4), read from the environment.

The token is a dedicated fine-grained read-only PAT entered by the owner in
the server's .env (adapted §4). Without it every GitHub tool answers with a
machine-readable GITHUB_NOT_CONFIGURED error and calls nothing upstream.

Budgets (adapted §3): REST <= 4,500 requests / rolling hour (GitHub allows
5,000 authenticated), Code Search <= 9 / rolling minute (GitHub's own limit is
10 / minute, M0 §4.5). Both are counted in usage_upstream, so they survive
restarts and are shared by every client.

Wiki exception (adapted §0): shallow clone of `{owner}/{repo}.wiki.git` only;
<= 50 MB per wiki, <= 500 MB for the whole cache, TTL 7 days, one clone at a
time.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from app.config import ConfigError, outbound_proxy_env
from app.search.config import Budget

DEFAULT_API_URL = "https://api.github.com"
DEFAULT_GIT_URL = "https://github.com"
# 2022-11-28 is GitHub's default and supported until 2028-03-10 (M0 §4.5); the
# response shapes this code parses are the ones documented for it.
DEFAULT_API_VERSION = "2022-11-28"
MB = 1024 * 1024


@dataclass(frozen=True)
class WikiSettings:
    cache_dir: Path = Path("data/wiki")
    max_repo_bytes: int = 50 * MB
    max_cache_bytes: int = 500 * MB
    ttl_seconds: int = 7 * 24 * 3600
    clone_timeout_seconds: float = 60.0
    git_binary: str = "git"


@dataclass(frozen=True)
class GitHubSettings:
    token: str = field(default="", repr=False)
    api_url: str = DEFAULT_API_URL
    git_url: str = DEFAULT_GIT_URL
    api_version: str = DEFAULT_API_VERSION
    timeout_seconds: float = 20.0  # per socket operation
    # One request as a whole (connect, headers, complete body), by the clock: the
    # per-operation timeout restarts with every chunk received.
    total_timeout_seconds: float = 120.0
    rest_budget: Budget = Budget(metric="requests", window="rolling", limit=4500, seconds=3600)
    search_budget: Budget = Budget(metric="requests", window="rolling", limit=9, seconds=60)
    # Files above this are not downloaded (Contents API itself stops at 100 MB).
    max_file_bytes: int = 10 * MB
    # Repository metadata (private flag, default branch) is cached this long.
    repo_meta_ttl_seconds: int = 600
    # ...except the verdict "this repository is public" (readable by every token):
    # re-checked with GitHub after this long (0 = on every call).
    repo_public_ttl_seconds: int = 60
    # Tree walks that need more REST calls than this report complete=false.
    max_tree_requests: int = 200
    max_tree_entries: int = 200_000
    wiki: WikiSettings = WikiSettings()
    proxy: str | None = None  # OUTBOUND_PROXY (None = direct), for REST calls and wiki clones

    @property
    def configured(self) -> bool:
        return bool(self.token)


def _num(env: dict[str, str], name: str, default: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive")
    return value


def _seconds(env: dict[str, str], name: str, default: int, hi: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isdecimal() or int(raw) > hi:
        raise ConfigError(f"{name} must be a whole number of seconds between 0 and {hi}, got {raw!r}")
    return int(raw)


def _url(env: dict[str, str], name: str, default: str) -> str:
    raw = (env.get(name) or "").strip().rstrip("/")
    if not raw:
        return default
    if not raw.startswith("https://"):
        raise ConfigError(f"{name} must be an https:// URL")
    return raw


def load_github_settings(env: dict[str, str] | None = None, data_dir: Path | None = None) -> GitHubSettings:
    env = dict(os.environ if env is None else env)
    token = (env.get("GITHUB_TOKEN") or "").strip()
    if token and any(c.isspace() for c in token):
        raise ConfigError("GITHUB_TOKEN must not contain whitespace")
    base = Path(data_dir) if data_dir is not None else Path(env.get("DATA_DIR") or "data")
    wiki = WikiSettings(
        cache_dir=Path(env.get("GITHUB_WIKI_CACHE_DIR") or base / "wiki"),
        max_repo_bytes=int(_num(env, "GITHUB_WIKI_MAX_REPO_MB", 50) * MB),
        max_cache_bytes=int(_num(env, "GITHUB_WIKI_MAX_CACHE_MB", 500) * MB),
        ttl_seconds=int(_num(env, "GITHUB_WIKI_TTL_HOURS", 7 * 24) * 3600),
        clone_timeout_seconds=_num(env, "GITHUB_WIKI_CLONE_TIMEOUT", 60),
    )
    return GitHubSettings(
        token=token,
        api_url=_url(env, "GITHUB_API_URL", DEFAULT_API_URL),
        git_url=_url(env, "GITHUB_GIT_URL", DEFAULT_GIT_URL),
        api_version=(env.get("GITHUB_API_VERSION") or DEFAULT_API_VERSION).strip(),
        timeout_seconds=_num(env, "GITHUB_TIMEOUT", 20),
        total_timeout_seconds=_num(env, "GITHUB_TOTAL_TIMEOUT", 120),
        max_file_bytes=int(_num(env, "GITHUB_MAX_FILE_MB", 10) * MB),
        repo_public_ttl_seconds=_seconds(env, "GITHUB_REPO_PUBLIC_TTL", 60, 600),
        wiki=wiki,
        proxy=outbound_proxy_env(env),
    )
