"""Operator tools (round 6, M6). Run inside the container:

    python -m app.cli ops backup --out /srv/data/backup/search-YYYYmmdd.db
    python -m app.cli ops check-restore [--json]
    python -m app.cli ops egress-probe [--proxy http://192.0.2.55:7890] [--rounds 5] [--json]
    python -m app.cli ops prune
    python -m app.cli ops drill-call --url http://127.0.0.1:8000/mcp --token ... [--tool ... --args '{...}']

- backup: a consistent copy of the live SQLite database through SQLite's
  online backup API (safe while the server writes; a plain `cp` of a WAL
  database is not), checked with `PRAGMA integrity_check`, with its sha256.
- check-restore: what a restored data directory must pass before it can serve
  (integrity, schema version, tokens, stored provider keys decryptable with
  this MCP_SECRETS_KEY).
- egress-probe: reachability and latency of every upstream API (four search
  providers at their configured base URLs, GitHub REST) directly and through a
  proxy, to settle the runtime egress (adapted plan §一). Sends no keys: plain
  unauthenticated GETs of each base URL; any HTTP answer counts as reachable.
- drill-call: an MCP client for the restore drill (initialize, list tools,
  one tool call, plus a request without a token that must get 401).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import statistics
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx2

from app.services.database import SCHEMA_VERSION

# ---- backup / restore ----------------------------------------------------------------

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def backup_database(source: Path, target: Path) -> dict[str, Any]:
    """Online, consistent copy of `source` to `target` (refuses to overwrite)."""
    if target.exists():
        raise ValueError(f"{target} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        try:
            # Reserve the name atomically: another backup may have won since exists().
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise ValueError(f"{target} already exists") from None
        os.close(fd)
        try:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode = DELETE")  # the copy is one self-contained file
                check = dst.execute("PRAGMA integrity_check").fetchone()[0]
                version = int(dst.execute("PRAGMA user_version").fetchone()[0])
        except BaseException:
            # No backup was made: leave no file that looks like one (and that
            # makes the next attempt fail with "already exists").
            target.unlink(missing_ok=True)
            raise
    return {"source": str(source), "backup": str(target), "bytes": target.stat().st_size,
            "sha256": sha256_file(target), "integrity_check": check, "schema_version": version}


def check_restore(services: Any) -> dict[str, Any]:
    """Health of the data directory this process runs on (after a restore)."""
    db = services.db
    out: dict[str, Any] = {"database": str(db.path)}
    with db.connection() as conn:
        out["integrity_check"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
        out["schema_version"] = int(conn.execute("PRAGMA user_version").fetchone()[0])
        out["clients_total"] = int(conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0])
        out["clients_active"] = int(conn.execute("SELECT COUNT(*) FROM clients WHERE enabled = 1").fetchone()[0])
        out["usage_rows"] = int(conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0])
        out["last_usage_at"] = conn.execute("SELECT MAX(created_at) FROM usage").fetchone()[0]
    stored = services.secrets.load_all()
    out["stored_provider_keys"] = {
        s.provider: ("unreadable" if s.decrypt_failed else ("ok" if s.api_key else "base_url_only")) for s in stored
    }
    out["code_schema_version"] = SCHEMA_VERSION
    out["ok"] = (
        out["integrity_check"] == "ok"
        and out["schema_version"] <= SCHEMA_VERSION
        and "unreadable" not in out["stored_provider_keys"].values()
    )
    return out


# ---- egress probe ---------------------------------------------------------------------

def egress_targets(services: Any) -> list[tuple[str, str]]:
    targets = [(name, p.settings.base_url.rstrip("/") + "/") for name, p in services.search.providers.items()]
    targets.append(("github", services.github.settings.api_url.rstrip("/") + "/"))
    return targets


def _summary(latencies: list[float], statuses: list[int], errors: list[str], rounds: int) -> dict[str, Any]:
    ok = len(latencies)
    out: dict[str, Any] = {"ok": ok, "rounds": rounds, "statuses": sorted(set(statuses)), "errors": errors}
    if latencies:
        s = sorted(latencies)
        out.update(min_ms=round(s[0]), median_ms=round(statistics.median(s)),
                   p95_ms=round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))]), max_ms=round(s[-1]))
    return out


async def probe_path(
    targets: list[tuple[str, str]], *, proxy: str | None, rounds: int, timeout: float,
    transport: httpx2.AsyncBaseTransport | None = None, clock: Callable[[], float] = time.perf_counter,
) -> dict[str, dict[str, Any]]:
    """GET every target `rounds` times on fresh connections (connect + TLS +
    first response is what a cold upstream call pays)."""
    results: dict[str, dict[str, Any]] = {}
    for name, url in targets:
        latencies: list[float] = []
        statuses: list[int] = []
        errors: list[str] = []
        for _ in range(rounds):
            async with httpx2.AsyncClient(
                transport=transport, proxy=proxy if transport is None else None, trust_env=False,
                timeout=timeout, follow_redirects=False,
            ) as client:
                started = clock()
                try:
                    r = await client.get(url, headers={"User-Agent": "personal-research-mcp egress-probe"})
                except httpx2.HTTPError as exc:
                    errors.append(type(exc).__name__)
                    continue
                latencies.append((clock() - started) * 1000)
                statuses.append(r.status_code)
        results[name] = {"url": url, **_summary(latencies, statuses, errors, rounds)}
    return results


def recommend(direct: dict[str, dict[str, Any]], proxied: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Healthy = every target answered in >= 80% of rounds. Both healthy:
    direct (one hop fewer) unless the proxy's total median is under 2/3 of it."""
    def healthy(res: dict[str, dict[str, Any]]) -> bool:
        return all(t["ok"] >= 0.8 * t["rounds"] for t in res.values())

    def total(res: dict[str, dict[str, Any]]) -> int:
        return sum(t.get("median_ms", 0) for t in res.values())

    d_ok = healthy(direct)
    if proxied is None:
        return {"choice": "direct" if d_ok else "undecided",
                "reason": "only the direct path was probed" + ("" if d_ok else "; it is not healthy")}
    p_ok = healthy(proxied)
    if d_ok and p_ok:
        if total(proxied) < total(direct) * 2 / 3:
            return {"choice": "proxy", "reason": f"both healthy; proxy medians {total(proxied)} ms vs direct "
                                                  f"{total(direct)} ms (more than a third faster)"}
        return {"choice": "direct", "reason": f"both healthy; direct medians {total(direct)} ms vs proxy "
                                               f"{total(proxied)} ms (direct is one hop fewer)"}
    if d_ok:
        return {"choice": "direct", "reason": "only the direct path reached every upstream"}
    if p_ok:
        return {"choice": "proxy", "reason": "only the proxy path reached every upstream"}
    return {"choice": "undecided", "reason": "neither path reached every upstream; see the per-target errors"}


async def egress_probe(
    services: Any, *, proxy: str | None, rounds: int = 5, timeout: float = 10.0,
    transports: dict[str, httpx2.AsyncBaseTransport] | None = None,
) -> dict[str, Any]:
    targets = egress_targets(services)
    transports = transports or {}
    direct = await probe_path(targets, proxy=None, rounds=rounds, timeout=timeout, transport=transports.get("direct"))
    proxied = None
    if proxy:
        proxied = await probe_path(targets, proxy=proxy, rounds=rounds, timeout=timeout,
                                   transport=transports.get("proxy"))
    return {"rounds": rounds, "timeout_seconds": timeout, "proxy": proxy, "direct": direct, "via_proxy": proxied,
            "recommendation": recommend(direct, proxied),
            "configured": services.settings.outbound_proxy or "direct"}


def egress_table(report: dict[str, Any]) -> str:
    lines = [f"{'target':<10} {'path':<6} {'ok':>5} {'median':>7} {'p95':>6} {'max':>6}  status / errors"]
    for path, key in (("direct", "direct"), ("proxy", "via_proxy")):
        for name, t in (report.get(key) or {}).items():
            lines.append(
                f"{name:<10} {path:<6} {t['ok']:>2}/{t['rounds']:<2} {t.get('median_ms', '-'):>7} "
                f"{t.get('p95_ms', '-'):>6} {t.get('max_ms', '-'):>6}  {t['statuses']} {t['errors'] or ''}"
            )
    rec = report["recommendation"]
    lines.append(f"recommendation: {rec['choice']} ({rec['reason']}); configured now: {report['configured']}")
    return "\n".join(lines)


# ---- restore drill client --------------------------------------------------------------

async def drill_call(
    url: str, token: str, tool: str, args: dict[str, Any], timeout: float = 30.0, *, expect_tool_error: bool = False
) -> dict[str, Any]:
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    out: dict[str, Any] = {"url": url}
    async with httpx2.AsyncClient(trust_env=False, timeout=timeout) as plain:
        r = await plain.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        out["without_token_status"] = r.status_code
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False,
                                  timeout=timeout) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                out["tools"] = len(tools.tools)
                result = await session.call_tool(tool, args)
    text = result.content[0].text if result.content else ""
    out["tool"] = tool
    out["tool_is_error"] = bool(result.is_error)
    try:
        payload = json.loads(text[text.index("{"):]) if "{" in text else {}
    except ValueError:
        payload = {}
    out["tool_summary"] = {k: payload[k] for k in ("error", "full_name", "default_branch", "private", "commit_sha",
                                                  "result_count") if k in payload}
    # Offline drills (no network) expect the tool to fail upstream; it must still answer cleanly.
    tool_ok = bool(result.is_error) if expect_tool_error else not result.is_error
    out["ok"] = out["without_token_status"] == 401 and out["tools"] > 0 and tool_ok
    return out
