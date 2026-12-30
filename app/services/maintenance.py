"""Periodic housekeeping (round 6, M6): every disk growth point has a limit
that is enforced on a schedule, not only when something new is written.

- search / read_url cache (SQLite table search_cache): expired rows deleted,
  then the entry and byte caps (adapted §三: 2 GB) enforced, oldest first;
- wiki clones (data/wiki): wikis unused for the TTL (7 days) and leftovers of
  interrupted clones deleted, then the 500 MB cap enforced;
- accounting rows: usage / usage_upstream / admin_audit (and the per-minute
  429 counts, round 7) older than
  USAGE_RETENTION_DAYS (default 400: a full year of monthly cost reports;
  never under 35 days, so monthly quota and budget windows stay intact).

The server runs this once at startup and then every MAINTENANCE_INTERVAL
seconds (default 3600); `python -m app.cli ops prune` runs it by hand.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from app.github.github_wiki import WikiCache
from app.services.cache import SearchCache
from app.services.database import Database
from app.services.usage import Clock, iso, system_clock

logger = logging.getLogger("app.maintenance")


class Maintenance:
    def __init__(
        self, db: Database, cache: SearchCache, wiki: WikiCache, *, usage_retention_days: int,
        clock: Clock = system_clock,
    ):
        self.db = db
        self.cache = cache
        self.wiki = wiki
        self.retention = timedelta(days=usage_retention_days)
        self.clock = clock

    def run_once(self) -> dict[str, Any]:
        out: dict[str, Any] = {"at": iso(self.clock())}
        out["cache"] = {"removed": self.cache.prune(), **self.cache.stats()}
        try:
            out["wiki"] = self.wiki.expire()
        except OSError as exc:  # never let housekeeping take the server down
            logger.warning("maintenance: wiki cache cleanup failed: %s", exc)
            out["wiki"] = {"error": type(exc).__name__}
        out["accounting"] = self.prune_accounting()
        # Finished research jobs past their retention. They were only purged when
        # a job was submitted or finished, so on a quiet server they outlived it.
        with self.db.write() as conn:
            out["research"] = {"removed": conn.execute(
                "DELETE FROM research_jobs WHERE expires_at IS NOT NULL AND expires_at <= ?", (out["at"],)
            ).rowcount}
        logger.info(
            "maintenance: cache removed=%d entries=%d bytes=%d; wiki expired=%s; accounting removed=%s",
            out["cache"]["removed"], out["cache"]["entries"], out["cache"]["bytes"],
            out["wiki"].get("expired", "-"), out["accounting"],
        )
        return out

    def prune_accounting(self) -> dict[str, int]:
        cutoff = iso(self.clock() - self.retention)
        with self.db.transaction() as conn:
            upstream = conn.execute("DELETE FROM usage_upstream WHERE created_at < ?", (cutoff,)).rowcount
            # A usage row stays while something newer still points at it (an upstream row, or a
            # research job when that table exists).
            guards = ["SELECT usage_id FROM usage_upstream WHERE usage_id IS NOT NULL"]
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'research_jobs'").fetchone():
                guards.append("SELECT usage_id FROM research_jobs WHERE usage_id IS NOT NULL")
            usage = conn.execute(
                f"DELETE FROM usage WHERE created_at < ? AND id NOT IN ({' UNION '.join(guards)})", (cutoff,)
            ).rowcount
            audit = conn.execute("DELETE FROM admin_audit WHERE created_at < ?", (cutoff,)).rowcount
            out = {"usage": usage, "usage_upstream": upstream, "admin_audit": audit}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rate_limit_hits'").fetchone():
                out["rate_limit_hits"] = conn.execute(
                    "DELETE FROM rate_limit_hits WHERE minute < ?", (cutoff[:16],)
                ).rowcount
        return out
