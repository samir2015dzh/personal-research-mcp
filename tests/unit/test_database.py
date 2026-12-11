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
