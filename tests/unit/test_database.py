import sqlite3

import pytest

from app.services.database import SCHEMA_VERSION, Database


def test_migrate_creates_schema(tmp_path):
    db = Database(tmp_path / "sub" / "search.db")
    assert db.migrate() == SCHEMA_VERSION == 7
    with db.connection() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(clients)")}
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert {"client_id", "token_hash", "enabled", "permission_scope", "created_at", "last_seen", "revoked_at"} <= cols
    assert mode == "wal"
    with db.connection() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"provider_secrets", "admin_audit", "research_jobs", "rate_limit_hits"} <= tables


def test_migrate_is_idempotent(tmp_path):
    db = Database(tmp_path / "search.db")
    db.migrate()
    assert db.migrate() == SCHEMA_VERSION
    assert db.schema_version() == SCHEMA_VERSION


def test_refuses_newer_schema(tmp_path):
    db = Database(tmp_path / "search.db")
    db.migrate()
    with db.connection() as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError):
        db.migrate()


def test_ping(db):
    assert db.ping() is True


def test_v4_to_v5_only_adds_tables_and_keeps_rows(tmp_path):
    """Round 5: schema v5 adds research_jobs / research_sources; every existing
    table keeps its schema and its rows unchanged."""
    from app.services.database import MIGRATIONS

    path = tmp_path / "v4.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for _version, _desc, sql in MIGRATIONS[:4]:
        for stmt in [p.strip() for p in sql.split(";") if p.strip()]:
            conn.execute(stmt)
    conn.execute("PRAGMA user_version = 4")
    conn.execute("INSERT INTO clients (client_id, token_hash, created_at, owner_name, device_label, github_repos) "
                 "VALUES ('test-client', 'h', '2026-11-15T00:00:00+00:00', '测试员', 'test device', '*')")
    conn.execute("INSERT INTO usage (created_at, client_id, tool, status) VALUES ('2026-11-15T00:00:00+00:00', "
                 "'test-client', 'search_web', 'ok')")
    conn.execute("INSERT INTO usage_upstream (usage_id, created_at, client_id, provider, operation, status, "
                 "billed_units) VALUES (1, '2026-11-15T00:00:00+00:00', 'test-client', 'tavily', 'search', 'ok', 1)")
    # search_cache is left out: v7 adds a column to it (test_v6_to_v7_cache_size_backfill).
    tables = ["clients", "usage", "usage_upstream", "provider_secrets", "admin_audit"]

    def snapshot(c):
        return {
            t: (c.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)).fetchone()[0],
                [tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY rowid")])
            for t in tables
        }

    before = snapshot(conn)
    conn.close()
    db = Database(path)
    assert db.migrate() == SCHEMA_VERSION  # v5 (research), v6 only add tables; v7 touches search_cache only
    with db.connection() as c:
        assert snapshot(c) == before
        new = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"research_jobs", "research_sources"} <= new


def test_v6_to_v7_cache_size_backfill(tmp_path):
    """Schema v7: search_cache gets size_bytes, backfilled from the stored JSON
    (UTF-8 bytes), and a covering index replaces idx_search_cache_created, so
    size accounting never reads the cached values. Rows are kept."""
    from app.services.database import MIGRATIONS

    path = tmp_path / "v6.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for _version, _desc, sql in MIGRATIONS[:6]:
        for stmt in [p.strip() for p in sql.split(";") if p.strip()]:
            conn.execute(stmt)
    conn.execute("PRAGMA user_version = 6")
    rows = [("k1", "tavily", "q", '{"r": "abc"}'), ("k2", "reader", "q", '{"t": "中文页面"}')]
    for key, provider, qh, blob in rows:
        conn.execute("INSERT INTO search_cache (cache_key, provider, query_hash, result_json, created_at, expires_at) "
                     "VALUES (?, ?, ?, ?, '2026-11-19T00:00:00', '2026-11-20T00:00:00')", (key, provider, qh, blob))
    conn.close()

    db = Database(path)
    assert db.migrate() == 7
    with db.connection() as c:
        got = {r["cache_key"]: (r["result_json"], r["size_bytes"])
               for r in c.execute("SELECT cache_key, result_json, size_bytes FROM search_cache")}
        assert got == {k: (b, len(b.encode("utf-8"))) for k, _p, _q, b in rows}
        indexes = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert "idx_search_cache_size" in indexes and "idx_search_cache_created" not in indexes
        plan = " ".join(r[-1] for r in c.execute("EXPLAIN QUERY PLAN SELECT SUM(size_bytes) FROM search_cache"))
        assert "COVERING INDEX idx_search_cache_size" in plan
        plan = " ".join(r[-1] for r in c.execute(
            "EXPLAIN QUERY PLAN SELECT cache_key, size_bytes FROM search_cache ORDER BY created_at"))
        assert "COVERING INDEX idx_search_cache_size" in plan


# ---- 0.12.0: connections stay open, in a pool ------------------------------------------

@pytest.fixture
def db(db):
    with db.write() as conn:
        conn.execute("CREATE TABLE scratch (x)")
    return db


def _counting(db, monkeypatch):
    opened = []
    connect = db.connect

    def counted():
        conn = connect()
        opened.append(conn)
        return conn

    monkeypatch.setattr(db, "connect", counted)
    return opened


def test_connections_are_reused_whichever_thread_asks(db, monkeypatch):
    """A connection per operation made SQLite checkpoint and fsync the WAL after
    every one (the last connection closing does that)."""
    import threading

    opened = _counting(db, monkeypatch)

    def work():
        with db.connection() as conn:
            conn.execute("SELECT 1").fetchone()
        with db.write() as conn:
            conn.execute("INSERT INTO scratch VALUES (1)")

    for _ in range(50):  # worker threads come and go; their connections must not pile up
        t = threading.Thread(target=work)
        t.start()
        t.join()
    assert len(opened) <= 1 and len(db._idle) == 1
    assert db.path.with_name(db.path.name + "-wal").exists()  # still open: no checkpoint per operation


def test_pool_grows_with_concurrent_use_and_keeps_a_bounded_number(db, monkeypatch):
    from contextlib import ExitStack

    from app.services import database

    monkeypatch.setattr(database, "POOL_IDLE_MAX", 3)
    with ExitStack() as stack:
        held = [stack.enter_context(db.connection()) for _ in range(6)]
        assert len({id(c) for c in held}) == 6  # one caller per connection at a time
    assert len(db._idle) == 3  # the rest were closed when handed back
    with pytest.raises(sqlite3.ProgrammingError):
        held[0].execute("SELECT 1")  # handed back last, when the pool was full: closed


def test_close_closes_everything_and_folds_the_wal_back(db):
    with db.write() as conn:
        conn.execute("INSERT INTO scratch VALUES (1)")
    wal = db.path.with_name(db.path.name + "-wal")
    assert wal.exists() and wal.stat().st_size > 0
    db.close()
    assert not db._idle and not wal.exists()  # the database file alone is complete after a clean stop
    with db.connection() as conn:  # and usable again
        assert conn.execute("SELECT COUNT(*) FROM scratch").fetchone()[0] == 1


def test_a_begin_cut_short_is_rolled_back_before_the_connection_is_reused(db):
    with pytest.raises(RuntimeError), db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO scratch VALUES (1)")
        raise RuntimeError("caller failed")
    with db.connection() as again:
        assert again is conn and not again.in_transaction
        assert again.execute("SELECT COUNT(*) FROM scratch").fetchone()[0] == 0


def test_a_failed_statement_does_not_cost_the_connection_but_a_dead_one_is_dropped(db):
    with pytest.raises(sqlite3.OperationalError), db.connection() as conn:
        conn.execute("SELECT * FROM no_such_table")
    with pytest.raises(sqlite3.ProgrammingError), db.connection() as same:
        assert same is conn
        same.close()
        same.execute("SELECT 1")
    assert not db._idle
    assert db.ping()


def test_single_writes_wait_their_turn_behind_a_transaction(db):
    """write() takes the process write lock: it queues behind a running
    transaction instead of meeting it inside SQLite's busy handler."""
    import threading
    import time

    order = []
    inside = threading.Event()

    def long_transaction():
        with db.transaction() as conn:
            conn.execute("INSERT INTO scratch VALUES (1)")
            inside.set()
            time.sleep(0.3)
            order.append("transaction")

    t = threading.Thread(target=long_transaction)
    t.start()
    inside.wait(5)
    with db.write() as conn:
        conn.execute("INSERT INTO scratch VALUES (1)")
        order.append("write")
    t.join()
    assert order == ["transaction", "write"]


def test_a_cursor_left_half_read_is_finished_when_its_connection_goes_back(db):
    """A SELECT that is not read to its end keeps a read snapshot. If the
    connection went back to the pool like that, the next caller's write on it
    failed (SQLITE_BUSY_SNAPSHOT) as soon as anyone else had written in
    between, or was silently lost when the cursor was freed at that moment."""
    with db.write() as conn:
        for n in range(10):
            conn.execute("INSERT INTO scratch VALUES (?)", (n,))
    with db.connection() as conn:
        cursor = conn.execute("SELECT x FROM scratch ORDER BY x")
        assert next(cursor)[0] == 0  # the caller walks away with rows still to come
    other = db.connect()  # somebody else commits: the snapshot above is now stale
    other.execute("INSERT INTO scratch VALUES (99)")
    other.close()

    with db.transaction() as conn:  # the same pooled connection
        conn.execute("UPDATE scratch SET x = x + 100 WHERE x = 0")
    with db.write() as conn:
        conn.execute("UPDATE scratch SET x = x + 100 WHERE x = 1")
    with db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM scratch WHERE x IN (100, 101)").fetchone()[0] == 2
    # as when every block closed its own connection, the cursor is of no use afterwards
    with pytest.raises(sqlite3.ProgrammingError):
        next(cursor)
    assert len(db._idle) == 1
