"""Wiki reader: the single git-CLI exception of the GitHub Reader (adapted §0).

GitHub wikis are separate git repositories with no REST API. Only the wiki
repository itself is cloned -- `{owner}/{repo}.wiki.git`, shallow (depth 1,
single branch, no tags) -- never the main repository.

Limits (adapted §0): <= 50 MB per wiki (the clone is watched and killed when
it grows past that), <= 500 MB for the whole cache (least recently used wikis
are evicted), refreshed after 7 days, one clone at a time.

Safety:
- owner / repo are validated before they reach a path or a URL; git is run
  without a shell, with an empty environment except what it needs.
- The token never appears in a URL or on a command line: it is passed as an
  `http.<git_url>/.extraHeader` through GIT_CONFIG_* environment variables,
  scoped to the GitHub host. Credential helpers, prompts, system / global git
  config and every protocol but the configured one are disabled.
- core.symlinks=false: links are checked out as plain files, and reads are
  confined to the checkout directory. The .git directory is deleted after the
  clone (the commit SHA is kept in meta.json).
- git's stderr is never logged or returned (it can echo URLs).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio

from app.github.client import GitHubError
from app.github.config import GitHubSettings

logger = logging.getLogger("app.github.wiki")

META = "meta.json"
CHECKOUT = "pages"
WIKI_EXTENSIONS = (
    ".md", ".markdown", ".mdown", ".mkdn", ".mediawiki", ".wiki", ".textile", ".rdoc",
    ".org", ".creole", ".rst", ".rest", ".asciidoc", ".adoc", ".asc", ".pod",
)
# Proxies come only from OUTBOUND_PROXY (GitHubSettings.proxy), never from the
# ambient environment (round 6: one explicit egress setting for every upstream).
PASS_ENV = ("PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO")
POLL_SECONDS = 0.2


# What _install leaves behind for a moment when it replaces a checkout. Matched
# exactly: `.old-anything` is also a legal repository name.
_LEFTOVER = re.compile(r"\.old-.+-[0-9a-f]{32}")


def _is_wiki_dir(p: Path) -> bool:
    """A cached wiki inside an owner directory. Repository names may start with
    a dot (`.github`, even `.old-x`), so only _install's own leftovers are
    skipped -- not every dot-directory."""
    return p.is_dir() and not _LEFTOVER.fullmatch(p.name)


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def dir_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


@dataclass
class WikiCheckout:
    path: Path
    commit: str | None
    fetched_at: float
    bytes: int
    stale_reason: str | None = None

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"wiki_commit": self.commit, "fetched_at": _iso(self.fetched_at),
                               "source": "shallow clone of the wiki repository"}
        if self.stale_reason:
            out["stale"] = True
            out["warning"] = f"refreshing the wiki failed ({self.stale_reason}); serving the copy from {out['fetched_at']}"
        return out

    def _files(self) -> list[Path]:
        out = []
        for root, dirs, files in os.walk(self.path, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                p = Path(root, name)
                if p.suffix.lower() in WIKI_EXTENSIONS and not p.is_symlink():
                    out.append(p)
        return sorted(out)

    @staticmethod
    def page_name(rel: str) -> str:
        return Path(rel).stem

    def pages(self) -> list[dict[str, Any]]:
        out = []
        for p in self._files():
            rel = p.relative_to(self.path).as_posix()
            name = self.page_name(rel)
            out.append({
                "page": name, "title": name.replace("-", " "), "file": rel, "bytes": p.stat().st_size,
                **({"special": True} if name.startswith("_") else {}),
            })
        return out

    def find(self, page: str) -> Path | None:
        wanted = page.strip().lower()
        if not wanted or "\x00" in wanted:
            return None
        variants = {wanted, wanted.replace(" ", "-"), wanted.replace("-", " ")}
        root = self.path.resolve()
        for p in self._files():
            rel = p.relative_to(self.path).as_posix().lower()
            stem = Path(rel).stem
            if rel in variants or stem in variants or stem.replace("-", " ") in variants:
                resolved = p.resolve()
                if resolved.is_relative_to(root) and resolved.is_file():
                    return resolved
        return None


class WikiCache:
    def __init__(self, settings: GitHubSettings, clock: Callable[[], float] = time.time):
        self.settings = settings
        self.wiki = settings.wiki
        self.clock = clock
        self._lock = anyio.Lock()  # one clone at a time

    def _dir(self, owner: str, repo: str) -> Path:
        return self.wiki.cache_dir / owner.lower() / repo.lower()

    def _read_meta(self, d: Path) -> dict[str, Any] | None:
        try:
            meta = json.loads((d / META).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not (d / CHECKOUT).is_dir():
            return None
        return meta

    def _touch(self, d: Path, meta: dict[str, Any]) -> None:
        meta["last_used"] = self.clock()
        try:
            # Replaced in one step: expire() and _evict() read this file from another
            # thread, and a half-written one reads as "no metadata" -- a wiki to delete.
            tmp = d / f"{META}.{uuid.uuid4().hex}"
            tmp.write_text(json.dumps(meta), encoding="utf-8")
            os.replace(tmp, d / META)
        except OSError:
            pass

    def _read_own(self, d: Path, repo_id: int | None) -> dict[str, Any] | None:
        """The cached checkout in `d`, if it belongs to this repository. The
        directory is named after owner/repo, and a name can change hands: a
        private repository renamed away, a new public one created under the old
        name. A checkout recorded for another repository id (or, from before
        ids were recorded, for none) is not this repository's wiki."""
        meta = self._read_meta(d)
        if meta is not None and repo_id is not None and meta.get("repo_id") != repo_id:
            return None
        return meta

    async def checkout(self, owner: str, repo: str, *, private: bool, repo_id: int | None = None) -> WikiCheckout:
        d = self._dir(owner, repo)
        meta = await anyio.to_thread.run_sync(lambda: self._read_own(d, repo_id))
        if meta and self.clock() - float(meta.get("fetched_at", 0)) < self.wiki.ttl_seconds:
            await anyio.to_thread.run_sync(lambda: self._touch(d, meta))
            return WikiCheckout(d / CHECKOUT, meta.get("commit"), float(meta["fetched_at"]), int(meta.get("bytes", 0)))
        async with self._lock:
            meta = await anyio.to_thread.run_sync(lambda: self._read_own(d, repo_id))
            if meta and self.clock() - float(meta.get("fetched_at", 0)) < self.wiki.ttl_seconds:
                return WikiCheckout(d / CHECKOUT, meta.get("commit"), float(meta["fetched_at"]),
                                    int(meta.get("bytes", 0)))
            if meta is None and d.exists():
                # Another repository's checkout under this name (or an unreadable one):
                # it must not outlive a failed clone below as this repository's wiki.
                await anyio.to_thread.run_sync(lambda: shutil.rmtree(d, ignore_errors=True))
            try:
                return await self._clone(owner, repo, d, private=private, repo_id=repo_id)
            except GitHubError as exc:
                if meta and exc.code in ("WIKI_CLONE_TIMEOUT", "WIKI_CLONE_FAILED"):
                    await anyio.to_thread.run_sync(lambda: self._touch(d, meta))
                    return WikiCheckout(d / CHECKOUT, meta.get("commit"), float(meta["fetched_at"]),
                                        int(meta.get("bytes", 0)), stale_reason=exc.code)
                raise

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k in PASS_ENV}
        env.update({
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "HOME": str(self.wiki.cache_dir),
            "LC_ALL": "C",
        })
        if self.settings.proxy:
            env["HTTPS_PROXY"] = env["HTTP_PROXY"] = self.settings.proxy
        if self.settings.token:
            basic = base64.b64encode(f"x-access-token:{self.settings.token}".encode()).decode()
            env.update({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{self.settings.git_url.rstrip('/')}/.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            })
        return env

    def _cmd(self, url: str, target: Path) -> list[str]:
        scheme = urlsplit(self.settings.git_url).scheme or "https"
        return [
            self.wiki.git_binary,
            "-c", "protocol.allow=never", "-c", f"protocol.{scheme}.allow=always",
            "-c", "core.symlinks=false", "-c", "core.hooksPath=" + os.devnull,
            "-c", "credential.helper=", "-c", "submodule.recurse=false", "-c", "core.fsmonitor=false",
            "clone", "--depth", "1", "--single-branch", "--no-tags", "--quiet", "--", url, str(target),
        ]

    async def _clone(self, owner: str, repo: str, d: Path, *, private: bool,
                     repo_id: int | None = None) -> WikiCheckout:
        self.wiki.cache_dir.mkdir(parents=True, exist_ok=True)
        url = f"{self.settings.git_url.rstrip('/')}/{owner}/{repo}.wiki.git"
        tmp = self.wiki.cache_dir / f".tmp-{uuid.uuid4().hex}"
        work = tmp / CHECKOUT
        tmp.mkdir()
        started = time.monotonic()
        try:
            try:
                # Its own session, so the whole process group can be killed: `git clone`
                # runs the transfer in helper processes (git-remote-https) that outlive a
                # kill of the parent and keep the stderr pipe open.
                proc = await anyio.open_process(self._cmd(url, work), env=self._env(), stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                                start_new_session=True)
            except OSError:
                raise GitHubError("WIKI_UNAVAILABLE", "git is not available on this server") from None
            err = b""
            async with proc:
                async def drain() -> None:
                    nonlocal err
                    assert proc.stderr is not None
                    async for chunk in proc.stderr:
                        if len(err) < 4096:
                            err += chunk
                verdict: str | None = None
                async with anyio.create_task_group() as tg:
                    tg.start_soon(drain)
                    while proc.returncode is None:
                        with anyio.move_on_after(POLL_SECONDS):
                            await proc.wait()
                        if proc.returncode is not None:
                            break
                        if time.monotonic() - started > self.wiki.clone_timeout_seconds:
                            verdict = "timeout"
                        elif await anyio.to_thread.run_sync(lambda: dir_bytes(tmp)) > self.wiki.max_repo_bytes:
                            verdict = "too_large"
                        if verdict:
                            _kill_group(proc.pid)
                            await proc.wait()
                            # A helper that somehow survived must not keep drain() -- and
                            # with it this call and the clone lock -- waiting for EOF.
                            tg.cancel_scope.cancel()
                            break
                code = proc.returncode
            if verdict == "timeout":
                raise GitHubError("WIKI_CLONE_TIMEOUT",
                                  f"cloning the wiki took longer than {self.wiki.clone_timeout_seconds:g}s")
            if verdict == "too_large":
                raise self._too_large()
            if code != 0:
                raise self._clone_error(err, private)
            size = await anyio.to_thread.run_sync(lambda: dir_bytes(tmp))
            if size > self.wiki.max_repo_bytes:
                raise self._too_large()
            commit = await anyio.to_thread.run_sync(lambda: _head_commit(work / ".git"))
            await anyio.to_thread.run_sync(lambda: shutil.rmtree(work / ".git", ignore_errors=True))
            size = await anyio.to_thread.run_sync(lambda: dir_bytes(work))
            now = self.clock()
            meta = {"owner": owner, "repo": repo, "repo_id": repo_id, "commit": commit, "fetched_at": now,
                    "last_used": now, "bytes": size}
            (tmp / META).write_text(json.dumps(meta), encoding="utf-8")
            await anyio.to_thread.run_sync(lambda: self._install(tmp, d))
            tmp = None  # moved into place
            await anyio.to_thread.run_sync(lambda: self._evict(keep=d))
            logger.info("wiki: cloned %s/%s (%d bytes, %.1fs)", owner, repo, size, time.monotonic() - started)
            return WikiCheckout(d / CHECKOUT, commit, now, size)
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)

    def _too_large(self) -> GitHubError:
        mb = self.wiki.max_repo_bytes / (1024 * 1024)
        return GitHubError("WIKI_TOO_LARGE", f"the wiki is larger than this server's {mb:g} MB limit; "
                           "clone it locally (git clone --depth 1 <repo>.wiki.git)", limit_bytes=self.wiki.max_repo_bytes)

    @staticmethod
    def _clone_error(stderr: bytes, private: bool) -> GitHubError:
        text = stderr.decode("utf-8", errors="replace").lower()
        if "not found" in text or "does not exist" in text or "does not appear to be a git repository" in text:
            msg = "the wiki repository does not exist (wiki enabled but no page created yet)"
            if private:
                msg += ", or this server's token cannot read the wiki of a private repository (unverified for fine-grained PATs)"
            return GitHubError("WIKI_NOT_FOUND", msg)
        if "could not read username" in text:
            # GitHub asks for credentials for missing repositories too (seen 2026-11-15 without a token)
            return GitHubError("WIKI_NOT_FOUND", "the wiki repository does not exist, or GitHub wants credentials "
                               "this server did not send")
        if "authentication" in text or "403" in text or "401" in text:
            return GitHubError("WIKI_ACCESS_DENIED", "GitHub refused the wiki clone for this server's token")
        return GitHubError("WIKI_CLONE_FAILED", "cloning the wiki failed (network or GitHub error)")

    @staticmethod
    def _install(tmp: Path, d: Path) -> None:
        d.parent.mkdir(parents=True, exist_ok=True)
        old = None
        if d.exists():
            old = d.with_name(f".old-{d.name}-{uuid.uuid4().hex}")
            d.rename(old)
        tmp.rename(d)
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)

    def expire(self) -> dict[str, int]:
        """Maintenance (round 6): delete wikis not used for a TTL (7 days),
        leftovers of interrupted clones (.tmp-* / .old-* over an hour old) and
        empty owner directories, then enforce the 500 MB cap. Returns counts."""
        root = self.wiki.cache_dir
        out = {"expired": 0, "leftovers": 0, "bytes_after": 0}
        if not root.is_dir():
            return out
        now = self.clock()
        owners = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")]
        leftovers = [p for p in root.iterdir() if p.name.startswith((".tmp-", ".old-"))]
        leftovers += [p for o in owners for p in o.iterdir() if _LEFTOVER.fullmatch(p.name)]
        for p in leftovers:
            try:
                if now - p.stat().st_mtime > 3600:
                    shutil.rmtree(p, ignore_errors=True)
                    out["leftovers"] += 1
            except OSError:
                pass
        for owner_dir in owners:
            for d in (p for p in owner_dir.iterdir() if _is_wiki_dir(p)):
                meta = self._read_meta(d)
                last = float(meta.get("last_used", meta.get("fetched_at", 0))) if meta else 0.0
                if meta is None or now - last > self.wiki.ttl_seconds:
                    shutil.rmtree(d, ignore_errors=True)
                    out["expired"] += 1
                    logger.info("wiki: removed %s (unused for over %ds)", d.relative_to(root).as_posix(),
                                self.wiki.ttl_seconds)
            try:
                owner_dir.rmdir()  # only succeeds when empty
            except OSError:
                pass
        self._evict(keep=None)
        out["bytes_after"] = dir_bytes(root)
        return out

    def _evict(self, keep: Path | None) -> None:
        entries = []
        root = self.wiki.cache_dir
        for owner_dir in (p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for d in (p for p in owner_dir.iterdir() if _is_wiki_dir(p)):
                meta = self._read_meta(d)
                size = int(meta.get("bytes", 0)) if meta else dir_bytes(d)
                entries.append((float(meta.get("last_used", 0)) if meta else 0.0, d, size))
        total = sum(e[2] for e in entries)
        for _used, d, size in sorted(entries, key=lambda e: e[0]):
            if total <= self.wiki.max_cache_bytes:
                break
            if d == keep:
                continue
            shutil.rmtree(d, ignore_errors=True)
            total -= size
            logger.info("wiki: evicted %s (cache over %d bytes)", d.relative_to(root).as_posix(), self.wiki.max_cache_bytes)


def _head_commit(git_dir: Path) -> str | None:
    try:
        head = (git_dir / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            ref = head[5:]
            p = git_dir / ref
            if p.is_file():
                return p.read_text().strip()
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text().splitlines():
                    if line.endswith(" " + ref):
                        return line.split(" ", 1)[0]
            return None
        return head or None
    except OSError:
        return None
