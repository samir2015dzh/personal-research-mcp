"""Round 6 (M6): egress setting and probe, backup / restore check, housekeeping
(cache caps, wiki TTL, accounting retention), client visibility."""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

import httpx2
import pytest
from cryptography.fernet import Fernet

from app import ops
from app.config import ConfigError, load_settings, outbound_proxy_env
from app.github.config import load_github_settings
from app.github.github_wiki import META, WikiCache
from app.main import maintenance_loop
from app.services.cache import SearchCache
from app.services.container import build_services
from app.services.database import SCHEMA_VERSION
from app.services.usage import iso
from tests.conftest import make_search_config

pytestmark = pytest.mark.anyio
BASE_ENV = {"MCP_CLIENT_TOKEN_SECRET": "x" * 40}


# ---- egress: one explicit setting -------------------------------------------------------

def test_outbound_proxy_parsing():
    assert outbound_proxy_env({}) is None
    assert outbound_proxy_env({"OUTBOUND_PROXY": " http://192.0.2.55:7890/ "}) == "http://192.0.2.55:7890"
    for bad in ("192.0.2.55:7890", "ftp://h:1", "http://h:1/path", "http://h:99999", "http://"):
        with pytest.raises(ConfigError):
            outbound_proxy_env({"OUTBOUND_PROXY": bad})
    s = load_settings({**BASE_ENV, "OUTBOUND_PROXY": "http://192.0.2.55:7890"})
    assert s.outbound_proxy == "http://192.0.2.55:7890"


def test_ops_settings_bounds():
    s = load_settings(BASE_ENV)
    assert (s.log_max_mb, s.log_backup_count, s.usage_retention_days, s.maintenance_interval_seconds) == (
        10, 5, 400, 3600)
    with pytest.raises(ConfigError, match="USAGE_RETENTION_DAYS"):
        load_settings({**BASE_ENV, "USAGE_RETENTION_DAYS": "30"})  # would cut monthly windows
    with pytest.raises(ConfigError, match="LOG_MAX_MB"):
        load_settings({**BASE_ENV, "LOG_MAX_MB": "0"})


def test_upstream_clients_use_only_outbound_proxy(monkeypatch):
    from app.providers import PROVIDER_CLASSES

    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.invalid:1")
    monkeypatch.setenv("HTTP_PROXY", "http://ambient.invalid:1")
    cfg = make_search_config()
    for name, cls in PROVIDER_CLASSES.items():
        client = cls(cfg.providers[name].settings)._client()
        assert client._trust_env is False and client._mounts == {}, name  # ambient proxy ignored
    proxied = dataclasses.replace(cfg.providers["tavily"].settings, proxy="http://192.0.2.55:7890")
    assert len(PROVIDER_CLASSES["tavily"](proxied)._client()._mounts) == 1  # all:// via OUTBOUND_PROXY


def test_search_and_github_config_carry_the_proxy(tmp_path):
    from app.search.config import load_search_config

    env = {"OUTBOUND_PROXY": "http://192.0.2.55:7890"}
    cfg = load_search_config(env=env)
    assert {p.settings.proxy for p in cfg.providers.values()} == {"http://192.0.2.55:7890"}
    gh = load_github_settings(env, data_dir=tmp_path)
    assert gh.proxy == "http://192.0.2.55:7890"
    assert load_github_settings({}, data_dir=tmp_path).proxy is None


def test_wiki_git_gets_outbound_proxy_not_ambient(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.invalid:1")
    plain = WikiCache(load_github_settings({}, data_dir=tmp_path))
    assert "HTTPS_PROXY" not in plain._env() and "https_proxy" not in plain._env()
    proxied = WikiCache(load_github_settings({"OUTBOUND_PROXY": "http://192.0.2.55:7890"}, data_dir=tmp_path))
    env = proxied._env()
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == "http://192.0.2.55:7890"


def test_reader_fetch_never_uses_a_proxy(services):
    assert services.reader.fetcher  # its client is built with trust_env=False and no proxy (SSRF pinning)
    import inspect

    from app.reader import fetch

    assert "trust_env=False" in inspect.getsource(fetch) and "proxy=" not in inspect.getsource(fetch)


# ---- egress probe -------------------------------------------------------------------------

def _answer(status=200):
    return httpx2.MockTransport(lambda request: httpx2.Response(status))


def _refuse():
    def handler(request):
        raise httpx2.ConnectError("refused", request=request)

    return httpx2.MockTransport(handler)


async def test_egress_probe_targets_and_report(services):
    report = await ops.egress_probe(services, proxy="http://192.0.2.55:7890", rounds=3, timeout=2,
                                    transports={"direct": _answer(404), "proxy": _refuse()})
    assert set(report["direct"]) == {"tavily", "anysearch", "bocha", "deepseek", "exa", "github"}
    assert report["direct"]["github"]["url"] == "https://api.github.com/"
    assert all(t["ok"] == 3 and t["statuses"] == [404] for t in report["direct"].values())  # any answer = reachable
    assert all(t["ok"] == 0 and t["errors"] == ["ConnectError"] * 3 for t in report["via_proxy"].values())
    assert report["recommendation"]["choice"] == "direct"
    assert report["configured"] == "direct"
    table = ops.egress_table(report)
    assert "recommendation: direct" in table and "github" in table


def test_recommend_rules():
    def path(ok, median):
        return {"t": {"ok": ok, "rounds": 5, "median_ms": median}}

    assert ops.recommend(path(5, 300), path(5, 280))["choice"] == "direct"  # healthy both: fewer hops
    assert ops.recommend(path(5, 900), path(5, 300))["choice"] == "proxy"  # proxy much faster
    assert ops.recommend(path(2, 100), path(5, 300))["choice"] == "proxy"  # direct unreliable
    assert ops.recommend(path(0, 0), path(1, 300))["choice"] == "undecided"
    assert ops.recommend(path(5, 100), None)["choice"] == "direct"


async def test_probe_sends_no_keys(services):
    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        return httpx2.Response(401)

    await ops.probe_path(ops.egress_targets(services), proxy=None, rounds=1, timeout=2,
                         transport=httpx2.MockTransport(handler))
    assert seen and all("authorization" not in h and "x-api-key" not in h for h in seen)


# ---- backup / restore check ----------------------------------------------------------------

def test_backup_is_consistent_while_wal_is_live(tmp_path, services, registry):
    registry.create("test-client", owner_name="测试员", device_label="test device")
    live = sqlite3.connect(services.db.path)  # keep a connection open so the WAL is not checkpointed away
    live.execute("INSERT INTO admin_audit (created_at, action) VALUES ('2026-11-16T00:00:00+00:00', 'in-wal')")
    live.commit()
    assert Path(f"{services.db.path}-wal").exists()
    out = ops.backup_database(services.db.path, tmp_path / "bk" / "search.db")
    live.close()
    assert out["integrity_check"] == "ok" and out["schema_version"] == SCHEMA_VERSION and len(out["sha256"]) == 64
    copy = sqlite3.connect(tmp_path / "bk" / "search.db")
    assert copy.execute("SELECT action FROM admin_audit").fetchall() == [("in-wal",)]
    assert copy.execute("SELECT client_id FROM clients").fetchall() == [("test-client",)]
    assert copy.execute("PRAGMA journal_mode").fetchone()[0] == "delete"  # one self-contained file
    with pytest.raises(ValueError, match="exists"):
        ops.backup_database(services.db.path, tmp_path / "bk" / "search.db")


def test_check_restore(settings, upstream, web, clock, tmp_path):
    key = Fernet.generate_key().decode()
    s = dataclasses.replace(settings, secrets_key=key)
    svc = build_services(s, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                         web_transport=web.transport, resolver=web.resolve)
    svc.registry.create("test-client", owner_name="o", device_label="d")
    svc.secrets.set_key("tavily", "tvly-stored-key-123456")
    out = ops.check_restore(svc)
    assert out["ok"] and out["integrity_check"] == "ok" and out["clients_active"] == 1
    assert out["stored_provider_keys"] == {"tavily": "ok"}
    wrong = dataclasses.replace(settings, secrets_key=Fernet.generate_key().decode())  # .env not restored with it
    svc2 = build_services(wrong, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                          web_transport=web.transport, resolver=web.resolve)
    out2 = ops.check_restore(svc2)
    assert not out2["ok"] and out2["stored_provider_keys"] == {"tavily": "unreadable"}


def test_cli_ops_backup_and_check(tmp_path, settings, services, monkeypatch, capsys):
    from app import cli

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    assert cli.main(["ops", "backup", "--out", str(tmp_path / "b.db")]) == 0
    assert json.loads(capsys.readouterr().out)["integrity_check"] == "ok"
    monkeypatch.setattr(cli, "_services", lambda: services)
    assert cli.main(["ops", "check-restore", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


# ---- housekeeping ----------------------------------------------------------------------

def test_cache_expiry_entry_and_byte_caps(db, clock):
    cache = SearchCache(db, ttl_seconds=600, max_entries=1000, clock=clock, max_bytes=None)
    for i in range(5):
        cache.put(f"k{i}", "tavily", f"q{i}", {"x": "y" * 100})
        clock.advance(seconds=1)
    clock.advance(seconds=600)
    for i in range(5, 8):
        cache.put(f"k{i}", "tavily", f"q{i}", {"x": "y" * 100})
        clock.advance(seconds=1)
    assert cache.stats()["entries"] == 8 and cache.stats()["expired"] >= 4
    assert cache.prune() >= 4 and cache.stats()["entries"] <= 4 and cache.stats()["expired"] == 0
    small = SearchCache(db, ttl_seconds=3600, max_entries=1000, clock=clock, max_bytes=300)
    for i in range(10):
        small.put(f"b{i}", "tavily", f"b{i}", {"x": "z" * 100})  # ~110 bytes each
        clock.advance(seconds=1)
    small.prune()
    st = small.stats()
    assert st["bytes"] <= 300 and st["entries"] >= 1
    assert small.get("b9") is not None and small.get("b0") is None  # oldest went first


def test_cache_size_is_stored_utf8_bytes(db, clock):
    """Schema v7: each entry stores its UTF-8 size; stats and the byte cap use
    it (multi-byte text counts as bytes, not characters), and a replaced entry
    is re-measured."""
    cache = SearchCache(db, ttl_seconds=600, max_entries=1000, clock=clock, max_bytes=None)
    cache.put("zh", "reader", "q", {"t": "中文页面" * 10})
    cache.put("en", "tavily", "q", {"t": "abc"})
    expected = {k: len(json.dumps(v, ensure_ascii=False).encode("utf-8"))
                for k, v in (("zh", {"t": "中文页面" * 10}), ("en", {"t": "abc"}))}
    with db.connection() as conn:
        got = {r["cache_key"]: r["size_bytes"] for r in conn.execute("SELECT cache_key, size_bytes FROM search_cache")}
    assert got == expected and cache.stats()["bytes"] == sum(expected.values())
    cache.put("zh", "reader", "q", {"t": "x"})
    assert cache.stats()["bytes"] == expected["en"] + len('{"t": "x"}')


def test_default_cache_cap_is_two_gb(services):
    assert make_search_config().cache_max_mb == 2048
    assert services.maintenance.cache.max_bytes == 2048 * 1024 * 1024


def _fake_wiki(cache: WikiCache, owner: str, repo: str, *, used: float, size: int = 1000) -> Path:
    d = cache.wiki.cache_dir / owner / repo
    (d / "pages").mkdir(parents=True)
    (d / "pages" / "Home.md").write_bytes(b"x" * size)
    (d / META).write_text(json.dumps({"fetched_at": used, "last_used": used, "bytes": size}))
    return d


def test_wiki_expire_ttl_leftovers_and_cap(tmp_path):
    now = [10_000_000.0]
    settings = load_github_settings({"GITHUB_WIKI_MAX_CACHE_MB": "0.003"}, data_dir=tmp_path)  # ~3 KB cap
    cache = WikiCache(settings, clock=lambda: now[0])
    old = _fake_wiki(cache, "a", "old", used=now[0] - 8 * 86400)
    fresh1 = _fake_wiki(cache, "b", "one", used=now[0] - 3600, size=2000)
    fresh2 = _fake_wiki(cache, "b", "two", used=now[0] - 60, size=2000)
    leftover = cache.wiki.cache_dir / ".tmp-abc"
    leftover.mkdir()
    os.utime(leftover, (time.time() - 7200, time.time() - 7200))
    young = cache.wiki.cache_dir / ".tmp-new"
    young.mkdir()
    now[0] = time.time()  # leftovers are judged by file mtime
    old_meta = json.loads((old / META).read_text())
    for d in (fresh1, fresh2):
        meta = json.loads((d / META).read_text())
        meta["last_used"] = now[0] - (3600 if d == fresh1 else 60)
        (d / META).write_text(json.dumps(meta))
    old_meta["last_used"] = now[0] - 8 * 86400
    (old / META).write_text(json.dumps(old_meta))
    out = cache.expire()
    assert out["expired"] == 1 and not old.exists() and not (cache.wiki.cache_dir / "a").exists()
    assert out["leftovers"] == 1 and not leftover.exists() and young.exists()
    # 2 x ~2 KB over the ~3 KB cap: the least recently used one went.
    assert not fresh1.exists() and fresh2.exists() and out["bytes_after"] <= settings.wiki.max_cache_bytes


def test_wiki_expire_without_cache_dir(tmp_path):
    cache = WikiCache(load_github_settings({}, data_dir=tmp_path / "none"))
    assert cache.expire() == {"expired": 0, "leftovers": 0, "bytes_after": 0}


def test_accounting_retention(services, clock):
    usage = services.usage
    old_id = usage.begin_call("c", "search_web")
    clock.advance(days=401)
    new_id = usage.begin_call("c", "search_web")
    with services.db.connection() as conn:
        conn.execute("INSERT INTO usage_upstream (usage_id, created_at, client_id, provider, operation, status) "
                     "VALUES (?, ?, 'c', 'tavily', 'search', 'ok')", (old_id, iso(clock() - timedelta(days=401))))
        conn.execute("INSERT INTO usage_upstream (usage_id, created_at, client_id, provider, operation, status) "
                     "VALUES (?, ?, 'c', 'tavily', 'search', 'ok')", (new_id, iso(clock())))
        conn.execute("INSERT INTO admin_audit (created_at, action) VALUES (?, 'old')",
                     (iso(clock() - timedelta(days=401)),))
        conn.execute("INSERT INTO rate_limit_hits (client_id, minute, hits) VALUES ('c', ?, 3), ('c', ?, 2)",
                     (iso(clock() - timedelta(days=401))[:16], iso(clock())[:16]))
    out = services.maintenance.prune_accounting()
    assert out == {"usage": 1, "usage_upstream": 1, "admin_audit": 1, "rate_limit_hits": 1}
    with services.db.connection() as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM usage")] == [new_id]
        assert [r[0] for r in conn.execute("SELECT hits FROM rate_limit_hits")] == [2]


def test_retention_keeps_usage_rows_still_referenced(services, clock):
    old_id = services.usage.begin_call("c", "search_web")
    clock.advance(days=401)
    with services.db.connection() as conn:  # an upstream row inside the window still points at it
        conn.execute("INSERT INTO usage_upstream (usage_id, created_at, client_id, provider, operation, status) "
                     "VALUES (?, ?, 'c', 'tavily', 'search', 'ok')", (old_id, iso(clock())))
    assert services.maintenance.prune_accounting()["usage"] == 0


def test_retention_keeps_usage_rows_referenced_by_research_jobs(services, clock):
    """Round 8 (round 7 review leftover): the research_jobs branch of the guard.
    A job's own usage row (tool research_job) has no usage_upstream rows when
    the job made no paid call; while the job row still points at it, the
    accounting prune must not delete it (research_jobs.usage_id is a foreign key)."""
    job_usage = services.usage.begin_call("c", "research_job", 0)
    loose = services.usage.begin_call("c", "search_web")
    store = services.research.store
    store.create(job_id="rj_guard", client_id="c", mode="queries", request={"queries": []}, limits={},
                 queries_total=0, now=clock())
    store.set_usage("rj_guard", job_usage)
    clock.advance(days=401)
    out = services.maintenance.prune_accounting()
    assert out["usage"] == 1  # only the unreferenced row
    with services.db.connection() as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM usage ORDER BY id")] == [job_usage]
        assert loose not in [r[0] for r in conn.execute("SELECT id FROM usage")]
    # Once the job itself is purged, the usage row goes on the next pass.
    with services.db.connection() as conn:
        conn.execute("DELETE FROM research_jobs WHERE job_id = 'rj_guard'")
    assert services.maintenance.prune_accounting()["usage"] == 1


async def test_maintenance_runs_once_at_start_and_reports(services, clock):
    import anyio

    services.search.router.gateway.cache.put("k", "tavily", "q", {"a": 1})
    clock.advance(days=1)
    with anyio.move_on_after(0.2):
        await maintenance_loop(services, 3600)
    assert services.maintenance.cache.stats()["entries"] == 0


def test_cli_ops_prune(services, monkeypatch, capsys):
    from app import cli

    monkeypatch.setattr(cli, "_services", lambda: services)
    assert cli.main(["ops", "prune"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"at", "cache", "wiki", "accounting", "research"}


# ---- client visibility (adapted §二) -----------------------------------------------------

def test_client_activity_flags(services, registry, clock):
    registry.create("ok-client", owner_name="o", device_label="d")
    registry.create("noisy", owner_name="o", device_label="d")
    registry.create("idle", owner_name="o", device_label="d")
    registry.create("never", owner_name="o", device_label="d")
    registry.create("gone", owner_name="o", device_label="d")
    registry.revoke("gone")
    usage = services.usage
    with services.db.connection() as conn:
        for cid, seen in (("ok-client", clock()), ("noisy", clock()), ("idle", clock() - timedelta(days=9))):
            conn.execute("UPDATE clients SET last_seen = ? WHERE client_id = ?", (iso(seen), cid))
    for status in ("ok", "ok", "error"):
        uid = usage.begin_call("ok-client", "search_web")
        conn_status = status
        with services.db.connection() as conn:
            conn.execute("UPDATE usage SET status = ?, error_code = ? WHERE id = ?",
                         (conn_status, "SEARCH_FAILED" if status == "error" else None, uid))
    for _ in range(5):
        uid = usage.begin_call("noisy", "read_url")
        with services.db.connection() as conn:
            conn.execute("UPDATE usage SET status = 'error', error_code = 'READ_FAILED' WHERE id = ?", (uid,))
    rows = {r["client_id"]: r for r in usage.client_activity(registry.list())}
    assert {k: v["flag"] for k, v in rows.items()} == {
        "ok-client": "ok", "noisy": "errors", "idle": "stale", "never": "never_seen", "gone": "revoked"}
    assert (rows["ok-client"]["calls_24h"], rows["ok-client"]["errors_24h"]) == (3, 1)
    assert rows["noisy"]["last_error"]["code"] == "READ_FAILED" and rows["noisy"]["errors_7d"] == 5


def test_cli_usage_clients(services, registry, monkeypatch, capsys):
    from app import cli

    registry.create("test-client", owner_name="测试员", device_label="test device")
    monkeypatch.setattr(cli, "_services", lambda: services)
    assert cli.main(["usage", "clients"]) == 0
    out = capsys.readouterr().out
    assert "test-client" in out and "never_seen" in out
    assert cli.main(["usage", "clients", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["flag"] == "never_seen"


def test_backup_does_not_overwrite_target_created_after_precheck(services, tmp_path, monkeypatch):
    target = tmp_path / "raced.db"
    exists = Path.exists

    def race(path):
        if path == target:
            winner = sqlite3.connect(target)
            try:
                winner.execute("CREATE TABLE winner (value TEXT)")
                winner.execute("INSERT INTO winner VALUES ('keep me')")
                winner.commit()
            finally:
                winner.close()
            return False  # another writer won just after the precheck
        return exists(path)

    monkeypatch.setattr(Path, "exists", race)
    with pytest.raises(ValueError, match="already exists"):
        ops.backup_database(services.db.path, target)
    saved = sqlite3.connect(target)
    try:
        assert saved.execute("SELECT value FROM winner").fetchall() == [("keep me",)]
    finally:
        saved.close()


def test_backup_source_path_with_uri_fragment_character(tmp_path):
    source = tmp_path / "source #1.db"
    target = tmp_path / "backup.db"
    original = sqlite3.connect(source)
    try:
        original.execute("CREATE TABLE marker (value TEXT)")
        original.execute("INSERT INTO marker VALUES ('from exact source')")
        original.commit()
    finally:
        original.close()
    assert ops.backup_database(source, target)["integrity_check"] == "ok"
    saved = sqlite3.connect(target)
    try:
        assert saved.execute("SELECT value FROM marker").fetchall() == [("from exact source",)]
    finally:
        saved.close()
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o600


# ---- 0.12.0 --------------------------------------------------------------------------------

def test_a_failed_backup_leaves_no_file(tmp_path, monkeypatch, capsys):
    """An empty file stayed at the target and the retry said "already exists"."""
    from app import cli

    src = tmp_path / "live.db"
    src.write_bytes(b"this is not a database " * 400)
    out = tmp_path / "backup" / "search.db"
    for _ in range(2):
        with pytest.raises(sqlite3.DatabaseError):
            ops.backup_database(src, out)
        assert not out.exists()
    # ... and the command line reports it as an error, not as a traceback
    monkeypatch.setattr(cli, "load_settings", lambda: dataclasses.replace(load_settings(), database_path=src))
    assert cli.main(["ops", "backup", "--out", str(out)]) == 2
    assert "error: file is not a database" in capsys.readouterr().err and not out.exists()


def test_cli_egress_probe_returns_an_exit_status(services, monkeypatch, capsys):
    from app import cli

    async def probe(_services, **_kw):
        return {"rounds": 1, "timeout_seconds": 1, "proxy": None, "direct": {}, "via_proxy": None,
                "recommendation": {"choice": "undecided", "reason": "x"}, "configured": "direct"}

    monkeypatch.setattr(cli, "_services", lambda: services)
    monkeypatch.setattr(ops, "egress_probe", probe)
    assert cli.main(["ops", "egress-probe", "--rounds", "1"]) == 0  # it fell off the end: None
