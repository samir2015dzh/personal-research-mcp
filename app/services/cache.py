"""SQLite search-result cache (plan-original 9.2 / 9.7).

Keyed by provider + every request field, so two requests only share an entry
when they would send the provider the same thing. Search results are public
web data, so entries are shared across clients. Expired rows are pruned on
write, and the table is capped at `max_entries` and at `max_bytes` of stored
JSON (oldest first; adapted plan §三: 2 GB). Search results and read_url pages
share the table, so both caps apply to the table as a whole. Each row
stores its UTF-8 size (`size_bytes`, schema v7) in a covering index, so size
accounting and pruning read the index, never the cached values themselves. Besides the
pass every PRUNE_EVERY writes, the server's maintenance task prunes hourly
(round 6), so expired rows go even when nothing is written.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any

from app.services.database import Database
from app.services.usage import Clock, iso, system_clock


def request_hash(provider: str, operation: str, fingerprint: dict[str, Any]) -> str:
    blob = json.dumps({"p": provider, "op": operation, "r": fingerprint}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def query_hash(query: str) -> str:
    return hashlib.sha256(query.strip().lower().encode("utf-8")).hexdigest()[:32]


class SearchCache:
    PRUNE_EVERY = 50  # writes between prune passes

    def __init__(
        self, db: Database, ttl_seconds: int, max_entries: int, clock: Clock = system_clock,
        max_bytes: int | None = None,
    ):
        self.db = db
        self.ttl = timedelta(seconds=ttl_seconds)
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.clock = clock
        self._writes = 0

    @property
    def enabled(self) -> bool:
        return self.ttl.total_seconds() > 0 and self.max_entries > 0

    def get(self, key: str) -> Any | None:
        if not self.enabled:
            return None
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT result_json FROM search_cache WHERE cache_key = ? AND expires_at > ?",
                (key, iso(self.clock())),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["result_json"])
        except json.JSONDecodeError:
            return None

    def put(self, key: str, provider: str, query: str, value: Any, *, ttl_seconds: int | None = None) -> None:
        """`ttl_seconds` overrides this cache's TTL for one entry (short-lived
        entries such as remembered read failures)."""
        if not self.enabled:
            return
        now = self.clock()
        ttl = self.ttl if ttl_seconds is None else timedelta(seconds=ttl_seconds)
        blob = json.dumps(value, ensure_ascii=False)
        with self.db.connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO search_cache "
                "(cache_key, provider, query_hash, result_json, created_at, expires_at, size_bytes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, provider, query_hash(query), blob, iso(now), iso(now + ttl), len(blob.encode("utf-8"))),
            )
        self._writes += 1
        if self._writes % self.PRUNE_EVERY == 1:
            self.prune()

    def prune(self) -> int:
        with self.db.connection() as conn:
            removed = conn.execute(
                "DELETE FROM search_cache WHERE expires_at <= ?", (iso(self.clock()),)
            ).rowcount
            count = conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
            if count > self.max_entries:
                removed += conn.execute(
                    "DELETE FROM search_cache WHERE cache_key IN ("
                    "SELECT cache_key FROM search_cache ORDER BY created_at ASC LIMIT ?)",
                    (count - self.max_entries,),
                ).rowcount
            if self.max_bytes is not None:
                removed += self._prune_bytes(conn)
        return removed

    def _prune_bytes(self, conn: Any) -> int:
        total = int(conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM search_cache")
                    .fetchone()[0])
        if self.max_bytes is None or total <= self.max_bytes:
            return 0
        doomed: list[str] = []
        for row in conn.execute(
            "SELECT cache_key, size_bytes AS n FROM search_cache ORDER BY created_at ASC"
        ):
            if total <= self.max_bytes:
                break
            doomed.append(row["cache_key"])
            total -= int(row["n"])
        for start in range(0, len(doomed), 500):
            chunk = doomed[start : start + 500]
            conn.execute(f"DELETE FROM search_cache WHERE cache_key IN ({','.join('?' * len(chunk))})", chunk)
        return len(doomed)

    def stats(self) -> dict[str, int]:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS b, "
                "SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END) AS expired FROM search_cache",
                (iso(self.clock()),),
            ).fetchone()
        return {"entries": int(row["n"]), "bytes": int(row["b"]), "expired": int(row["expired"] or 0)}
