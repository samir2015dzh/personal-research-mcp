"""SQLite access and schema migrations.

The schema version lives in `PRAGMA user_version`. Every structural change is a
new entry appended to MIGRATIONS (never edit an applied one); `migrate()` runs
the pending ones in order inside a transaction each.

One deliberate edit to an applied migration (0.10.3): v2 used to backfill
owner_name / device_label for a single deployment-specific client row. That
UPDATE was removed; it only ever matched a database of that one deployment,
which has long since passed v2, so already-migrated databases are unaffected
and a fresh install is identical (the clients table is empty at that point).
A v1 database migrated now leaves owner_name / device_label NULL; set them with
`python -m app.cli client set <client_id> --owner NAME --device LABEL`.
"""

from __future__ import annotations

import sqlite3
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# (version, description, SQL). Append only.
MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "clients: per-client bearer tokens (hashed), revocable",
        """
        CREATE TABLE clients (
            client_id        TEXT PRIMARY KEY,
            token_hash       TEXT NOT NULL UNIQUE,
            enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            permission_scope TEXT NOT NULL DEFAULT '*',
            note             TEXT,
            created_at       TEXT NOT NULL,
            last_seen        TEXT,
            revoked_at       TEXT
        );
        """,
    ),
    (
        2,
        "multi-user data layer (person x device, per-token quotas, usage accounting) + search cache",
        """
        ALTER TABLE clients ADD COLUMN owner_name TEXT;
        ALTER TABLE clients ADD COLUMN device_label TEXT;
        ALTER TABLE clients ADD COLUMN daily_quota INTEGER
            CHECK (daily_quota IS NULL OR daily_quota >= 0);
        ALTER TABLE clients ADD COLUMN monthly_quota INTEGER
            CHECK (monthly_quota IS NULL OR monthly_quota >= 0);
        CREATE INDEX idx_clients_owner ON clients(owner_name);

        CREATE TABLE usage (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at   TEXT NOT NULL,
            finished_at  TEXT,
            client_id    TEXT NOT NULL,
            tool         TEXT NOT NULL,
            status       TEXT NOT NULL,
            quota_units  INTEGER NOT NULL DEFAULT 1,
            providers    TEXT,
            result_count INTEGER,
            cache_hit    INTEGER NOT NULL DEFAULT 0,
            cost_cny     REAL,
            cost_usd     REAL,
            latency_ms   INTEGER,
            error_code   TEXT
        );
        CREATE INDEX idx_usage_client_time ON usage(client_id, created_at);
        CREATE INDEX idx_usage_time ON usage(created_at);

        CREATE TABLE usage_upstream (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            usage_id       INTEGER REFERENCES usage(id),
            created_at     TEXT NOT NULL,
            client_id      TEXT NOT NULL,
            provider       TEXT NOT NULL,
            operation      TEXT NOT NULL,
            status         TEXT NOT NULL,
            cache_hit      INTEGER NOT NULL DEFAULT 0,
            request_hash   TEXT,
            http_status    INTEGER,
            error_code     TEXT,
            latency_ms     INTEGER,
            result_count   INTEGER,
            billed_units   REAL NOT NULL DEFAULT 0,
            unit           TEXT,
            estimated_cost REAL,
            currency       TEXT
        );
        CREATE INDEX idx_upstream_provider_time ON usage_upstream(provider, created_at);
        CREATE INDEX idx_upstream_usage ON usage_upstream(usage_id);

        CREATE TABLE search_cache (
            cache_key   TEXT PRIMARY KEY,
            provider    TEXT NOT NULL,
            query_hash  TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            expires_at  TEXT NOT NULL
        );
        CREATE INDEX idx_search_cache_expires ON search_cache(expires_at);
        CREATE INDEX idx_search_cache_created ON search_cache(created_at)
        """,
    ),
    (
        3,
        "admin WebUI: provider keys stored server-side (Fernet-encrypted) + admin audit log",
        """
        CREATE TABLE provider_secrets (
            provider     TEXT PRIMARY KEY,
            api_key_enc  TEXT,
            key_hint     TEXT,
            base_url     TEXT,
            updated_at   TEXT NOT NULL
        );
        CREATE TABLE admin_audit (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            action     TEXT NOT NULL,
            provider   TEXT,
            peer       TEXT,
            detail     TEXT
        );
        CREATE INDEX idx_admin_audit_time ON admin_audit(created_at)
        """,
    ),
    (
        4,
        "GitHub Reader: per-client private repository grants (NULL = public repositories only)",
        """
        ALTER TABLE clients ADD COLUMN github_repos TEXT
        """,
    ),
    (
        5,
        "Research Engine: asynchronous research jobs and their evidence (sources + read content)",
        """
        CREATE TABLE research_jobs (
            job_id           TEXT PRIMARY KEY,
            client_id        TEXT NOT NULL,
            status           TEXT NOT NULL
                CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
            mode             TEXT NOT NULL CHECK (mode IN ('queries', 'topic')),
            request_json     TEXT NOT NULL,
            limits_json      TEXT NOT NULL,
            cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
            queries_total    INTEGER NOT NULL DEFAULT 0,
            queries_done     INTEGER NOT NULL DEFAULT 0,
            reads_done       INTEGER NOT NULL DEFAULT 0,
            calls_used       INTEGER NOT NULL DEFAULT 0,
            credits_used     REAL NOT NULL DEFAULT 0,
            sources_count    INTEGER NOT NULL DEFAULT 0,
            package_chars    INTEGER NOT NULL DEFAULT 0,
            stop_reason      TEXT,
            budget_limit     TEXT,
            error_json       TEXT,
            queries_json     TEXT,
            ledger_json      TEXT,
            usage_id         INTEGER REFERENCES usage(id),
            created_at       TEXT NOT NULL,
            started_at       TEXT,
            finished_at      TEXT,
            expires_at       TEXT
        );
        CREATE INDEX idx_research_jobs_client ON research_jobs(client_id, created_at);
        CREATE INDEX idx_research_jobs_status ON research_jobs(status, created_at);
        CREATE INDEX idx_research_jobs_expires ON research_jobs(expires_at);

        CREATE TABLE research_sources (
            job_id        TEXT NOT NULL REFERENCES research_jobs(job_id) ON DELETE CASCADE,
            seq           INTEGER NOT NULL,
            url           TEXT NOT NULL,
            source_json   TEXT NOT NULL,
            content       TEXT,
            content_chars INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (job_id, seq)
        )
        """,
    ),
    (
        6,
        "per-client rate limit: 429 counts per client per minute (admin client status)",
        """
        CREATE TABLE rate_limit_hits (
            client_id TEXT NOT NULL,
            minute    TEXT NOT NULL,
            hits      INTEGER NOT NULL DEFAULT 0 CHECK (hits >= 0),
            PRIMARY KEY (client_id, minute)
        );
        CREATE INDEX idx_rate_limit_hits_minute ON rate_limit_hits(minute)
        """,
    ),
    (
        7,
        "search_cache: stored size per entry + a covering index (created_at, size_bytes, expires_at, "
        "cache_key), so size accounting and pruning never read the cached values (the column alone is "
        "not enough: it sits after result_json, behind its overflow pages); replaces idx_search_cache_created",
        """
        ALTER TABLE search_cache ADD COLUMN size_bytes INTEGER NOT NULL DEFAULT 0;
        UPDATE search_cache SET size_bytes = LENGTH(CAST(result_json AS BLOB));
        DROP INDEX idx_search_cache_created;
        CREATE INDEX idx_search_cache_size ON search_cache(created_at, size_bytes, expires_at, cache_key)
        """,
    ),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# One write lock per database file for this process: write transactions queue
# here, in arrival order, instead of colliding inside SQLite, whose busy handler
# backs off with sleeps of up to 100 ms -- under a burst of simultaneous calls a
# single write waited 0.6 s that way. Other processes (the CLI) still meet the
# busy handler as before. Reentrant, so a nested transaction() on the same
# thread fails in SQLite as it always did instead of deadlocking here.
_WRITE_LOCKS: dict[str, threading.RLock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


def _broken(conn: sqlite3.Connection) -> bool:
    """True when the connection cannot be used any more (so it is not pooled again)."""
    try:
        conn.execute("SELECT 1").fetchone()
    except sqlite3.Error:
        return True
    return False


def _write_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _WRITE_LOCKS_GUARD:
        return _WRITE_LOCKS.setdefault(key, threading.RLock())


POOL_IDLE_MAX = 16  # idle connections kept; more than that are closed when handed back


class _Connection(sqlite3.Connection):
    """Knows the cursors of its execute() calls that are still alive, so the
    pool can finish them when the connection changes hands. A SELECT that was
    not read to its end keeps its read snapshot; the next caller's write on
    that connection then fails with SQLITE_BUSY_SNAPSHOT, or, when the cursor
    is freed by its old thread at that very moment, is lost without an error
    (both measured). Costs about half a microsecond per statement."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._live: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()

    def execute(self, *args: Any) -> sqlite3.Cursor:
        cursor = super().execute(*args)
        self._live.add(cursor)
        return cursor

    def finish(self) -> None:
        for cursor in list(self._live):
            cursor.close()


class Database:
    """One SQLite file and a small pool of connections to it.

    Opening a connection per operation looked harmless but was the largest
    single cost of a tool call: whenever the last connection to a WAL database
    closes, SQLite checkpoints the whole WAL into the database file and fsyncs
    both -- on every operation, since each one opened and closed its own.
    Measured for 0.12.0 (5 database steps of a cached search): 4.9 ms with a
    connection per operation, 0.44 ms with connections that stay open.

    A pool and not one connection per thread: worker threads come and go, and a
    connection left behind by a finished thread is only closed when the garbage
    collector gets to it (measured: about 60 file descriptors still open after
    1,000 short-lived threads). Here every connection is either idle in the
    pool or in the hands of exactly one caller, and close() closes them all.
    The pool is last-in first-out, so a quiet server works on one connection
    and its warm statement cache; as long as one connection stays open the WAL
    is checkpointed when it has grown (SQLite's auto-checkpoint), not after
    every operation."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._write_lock = _write_lock(self.path)
        self._idle: list[_Connection] = []
        self._pool_lock = threading.Lock()

    def connect(self) -> _Connection:
        """A new connection the caller owns (and must close)."""
        # check_same_thread=False: a pooled connection is used by one caller at a
        # time, but not always from the same thread.
        conn = sqlite3.connect(
            self.path, timeout=10, isolation_level=None, check_same_thread=False, factory=_Connection
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """A connection (autocommit) for the length of the block. It goes back to
        the pool afterwards and the next caller may be another thread: fetch
        every row you need before leaving the block. A cursor still open at
        that point is closed (as it was when every block closed its connection)."""
        with self._pool_lock:
            conn = self._idle.pop() if self._idle else None
        if conn is None:
            conn = self.connect()
        keep = True
        try:
            yield conn
        except sqlite3.Error:
            keep = not _broken(conn)
            raise
        finally:
            try:
                conn.finish()
                if keep and conn.in_transaction:  # a caller's own BEGIN that an exception cut short
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                keep = False
            if keep:
                with self._pool_lock:
                    if len(self._idle) < POOL_IDLE_MAX:
                        self._idle.append(conn)
                        conn = None
            if conn is not None:
                conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """A connection for autocommit write statements (one INSERT / UPDATE /
        DELETE, each its own transaction), taking turns on the same process
        lock as transaction(). A write that skips the lock meets the current
        writer inside SQLite and waits in the busy handler's sleeps. Reads
        keep using connection(): in WAL mode they never wait for a writer.

        Measured for 0.12.0 with connections that stay open (end to end, 16
        concurrent callers, two runs each): same throughput, median about 10%
        higher, p99 of a cached search 260-380 ms -> 150-170 ms and of an
        uncached one 640-800 ms -> 255-265 ms. (0.11.0 measured the opposite
        and left these writes outside the lock; that measurement was dominated
        by the cost of a connection per operation, which is gone.)"""
        with self._write_lock, self.connection() as conn:
            yield conn

    def close(self) -> None:
        """Close the idle connections (one still in a caller's hands goes back
        to the pool when the caller is done). When the last connection to the
        file closes, SQLite folds the WAL back into the database file: after a
        clean stop the file alone is complete. The database is usable again
        afterwards; this is for shutdown and for tools that move the file."""
        with self._pool_lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """A write transaction that takes the database write lock up front
        (BEGIN IMMEDIATE), so check-then-insert sequences cannot interleave.
        Within this process, write transactions on the same file take turns on
        a lock first (see _WRITE_LOCKS).

        Single-statement writes take the same lock through write()."""
        with self._write_lock, self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def schema_version(self) -> int:
        with self.connection() as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> int:
        """Create the database if needed, enable WAL and apply pending migrations."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema version {current} is newer than this code ({SCHEMA_VERSION})"
                )
            for version, _desc, sql in MIGRATIONS:
                if version <= current:
                    continue
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _split_sql(sql):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {version}")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                current = version
            return current

    def ping(self) -> bool:
        with self.connection() as conn:
            conn.execute("SELECT 1").fetchone()
        return True


def _split_sql(sql: str) -> list[str]:
    return [part.strip() for part in sql.split(";") if part.strip()]
