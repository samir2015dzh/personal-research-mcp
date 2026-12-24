"""Schema v2 data layer: migration + backfill, per-token quotas, usage reports."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime

import pytest

from app.services.database import MIGRATIONS, Database
from app.services.usage import (
    ERROR,
    OK,
    CallSummary,
    QuotaExceeded,
    UpstreamOutcome,
    UsageService,
    window_end,
    window_start,
)
from tests.conftest import FakeClock


def test_v1_database_migrates_existing_clients(tmp_path):
    path = tmp_path / "search.db"
    conn = sqlite3.connect(path)
    conn.executescript(MIGRATIONS[0][2])
    conn.execute(
        "INSERT INTO clients (client_id, token_hash, created_at) VALUES "
        "('test-client', 'h1', '2026-11-13T00:00:00+00:00'), ('other', 'h2', '2026-11-13T00:00:00+00:00')"
    )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    db = Database(path)
    assert db.migrate() == 7
    with db.connection() as c:
        rows = {r["client_id"]: dict(r) for r in c.execute("SELECT * FROM clients")}
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert rows["test-client"]["token_hash"] == "h1"  # existing token keeps working
    assert rows["test-client"]["daily_quota"] is None and rows["test-client"]["monthly_quota"] is None
    # v2 no longer backfills any deployment-specific row: owner/device stay unset
    # until `client set` fills them.
    assert all(r["owner_name"] is None and r["device_label"] is None for r in rows.values())
    assert {"usage", "usage_upstream", "search_cache"} <= tables


def test_quota_check_constraint(db):
    with db.connection() as c, pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO clients (client_id, token_hash, created_at, daily_quota) VALUES ('x', 'h', 'now', -1)"
        )


def test_windows():
    now = datetime(2026, 11, 14, 17, 30, tzinfo=UTC)
    assert window_start("day", now) == datetime(2026, 11, 14, tzinfo=UTC)
    assert window_start("day", now, utc_offset_hours=8) == datetime(2026, 11, 14, 16, tzinfo=UTC)
    assert window_start("month", now) == datetime(2026, 11, 1, tzinfo=UTC)
    assert window_start("hour", now) == datetime(2026, 11, 14, 17, tzinfo=UTC)
    assert window_start("rolling", now, seconds=300) == datetime(2026, 11, 14, 17, 25, tzinfo=UTC)
    assert window_end("month", datetime(2026, 12, 1, tzinfo=UTC)) == datetime(2027, 1, 1, tzinfo=UTC)
    assert window_end("day", window_start("day", now, utc_offset_hours=8), 8) == datetime(2026, 11, 15, 16, tzinfo=UTC)


@pytest.fixture
def usage(db, clock):
    return UsageService(db, clock=clock)


def _done(usage: UsageService, client: str, tool: str = "search_web", units: int = 1) -> int:
    uid = usage.begin_call(client, tool, units)
    usage.finish_call(uid, OK, CallSummary(providers=["tavily"], result_count=3), 12)
    return uid


def test_daily_quota_rejects_and_records(registry, usage, clock):
    registry.create("dev", owner_name="Bob", device_label="codex", daily_quota=2)
    _done(usage, "dev")
    _done(usage, "dev")
    with pytest.raises(QuotaExceeded) as e:
        usage.begin_call("dev", "search_web")
    payload = e.value.to_dict()
    assert payload["error"] == "QUOTA_EXCEEDED" and payload["scope"] == "daily"
    assert payload["limit"] == 2 and payload["used"] == 2
    assert payload["resets_at"] == "2026-11-15T00:00:00+00:00"
    rows = usage.recent(client_id="dev")
    assert rows[0]["status"] == "quota_exceeded" and rows[0]["error_code"] == "QUOTA_EXCEEDED"
    # rejected rows do not consume quota; the next day is fresh
    clock.advance(days=1)
    _done(usage, "dev")


def test_monthly_quota_and_multi_units(registry, usage, clock):
    registry.create("dev", owner_name="Bob", device_label="codex", monthly_quota=5)
    _done(usage, "dev", "search_multi", units=4)
    with pytest.raises(QuotaExceeded) as e:
        usage.begin_call("dev", "search_multi", 2)
    assert e.value.scope == "monthly" and e.value.resets_at == "2026-12-01T00:00:00+00:00"
    _done(usage, "dev")  # one unit still fits


def test_zero_quota_blocks_everything(registry, usage):
    registry.create("dev", owner_name="Bob", device_label="codex", daily_quota=0)
    with pytest.raises(QuotaExceeded):
        usage.begin_call("dev", "search_web")


def test_errors_count_against_quota(registry, usage):
    registry.create("dev", owner_name="Bob", device_label="codex", daily_quota=1)
    uid = usage.begin_call("dev", "search_web")
    usage.finish_call(uid, ERROR, CallSummary(error_code="SEARCH_FAILED"), 5)
    with pytest.raises(QuotaExceeded):
        usage.begin_call("dev", "search_web")


def test_unlimited_and_unknown_clients(registry, usage):
    registry.create("dev", owner_name="Bob", device_label="codex")
    for _ in range(20):
        _done(usage, "dev")
    _done(usage, "unknown")


def test_quota_is_race_free(tmp_path, settings):
    db = Database(settings.database_path)
    db.migrate()
    from app.services.clients import ClientRegistry

    ClientRegistry(db, settings.token_secret).create("dev", owner_name="Bob", device_label="codex", daily_quota=5)
    usage = UsageService(db)
    ok, rejected = [], []
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait()
        try:
            ok.append(usage.begin_call("dev", "search_web"))
        except QuotaExceeded:
            rejected.append(1)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ok) == 5 and len(rejected) == 7


def test_interrupted_rows_still_count(registry, usage):
    registry.create("dev", owner_name="Bob", device_label="codex", daily_quota=1)
    usage.begin_call("dev", "search_web")  # never finished (crash)
    assert usage.mark_interrupted() == 1
    with pytest.raises(QuotaExceeded):
        usage.begin_call("dev", "search_web")


def test_summary_by_owner_and_client_with_costs(registry, usage, clock):
    registry.create("desk", owner_name="测试员", device_label="test device")
    registry.create("cc", owner_name="测试员", device_label="笔记本 Claude Code")
    registry.create("bob", owner_name="Bob", device_label="codex", daily_quota=1)

    def call(client, provider, units, cost, currency, unit="request"):
        uid = usage.begin_call(client, "search_web")
        up = usage.reserve_upstream(usage_id=uid, client_id=client, provider=provider, operation="search",
                                    request_hash="h", units=units, unit=unit, currency=currency, budgets=())
        usage.finish_upstream(up, UpstreamOutcome(status="ok", billed_units=units, estimated_cost=cost, result_count=3))
        usage.finish_call(uid, OK, CallSummary(providers=[provider], result_count=3), 10)

    call("desk", "bocha", 1, 0.036, "CNY")
    call("cc", "deepseek", 1, 0.005, "CNY")
    call("cc", "tavily", 2, None, "USD", unit="credit")
    call("bob", "anysearch", 1, 0.0, "USD")
    with pytest.raises(QuotaExceeded):
        usage.begin_call("bob", "search_web")
    clock.advance(days=1)
    call("desk", "bocha", 1, 0.036, "CNY")

    by_owner = usage.summary(by="owner", period="day")
    key = {(r["period"], r["owner"]): r for r in by_owner}
    kr = key[("2026-11-14", "测试员")]
    assert kr["calls"] == 3 and kr["cost_cny"] == pytest.approx(0.041)
    assert kr["upstream"]["tavily"] == {"calls": 1, "units": 2.0, "unit": "credit"}
    assert key[("2026-11-14", "Bob")]["rejected"] == 1 and key[("2026-11-14", "Bob")]["calls"] == 1
    assert key[("2026-11-15", "测试员")]["calls"] == 1

    monthly = usage.summary(by="client", period="month", owner_name="测试员")
    assert {(r["period"], r["client"], r["calls"]) for r in monthly} == {("2026-11", "desk", 2), ("2026-11", "cc", 2)}

    only_day2 = usage.summary(since=datetime(2026, 11, 15, tzinfo=UTC))
    assert [(r["period"], r["owner"]) for r in only_day2] == [("2026-11-15", "测试员")]
    # same data, report in UTC+8: 10:00 UTC is 18:00 local, same calendar days
    assert {r["period"] for r in usage.summary(utc_offset_hours=8)} == {"2026-11-14", "2026-11-15"}


def test_budget_reservation_counts_pending_units(db, clock):
    from app.search.config import Budget

    usage = UsageService(db, clock=clock)
    b = (Budget("units", "day", 3.0),)
    usage.reserve_upstream(usage_id=None, client_id="c", provider="tavily", operation="search",
                           request_hash="h", units=2, unit="credit", currency=None, budgets=b)
    from app.services.usage import BudgetExhausted

    with pytest.raises(BudgetExhausted):
        usage.reserve_upstream(usage_id=None, client_id="c", provider="tavily", operation="search",
                               request_hash="h", units=2, unit="credit", currency=None, budgets=b)


def test_fake_clock_default():
    assert FakeClock()().isoformat() == "2026-11-14T10:00:00+00:00"
