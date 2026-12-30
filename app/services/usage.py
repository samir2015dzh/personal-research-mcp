"""Usage accounting, per-token quotas and per-provider budgets (schema v2).

Two tables:
- `usage`: one row per MCP tool call (who, which tool, outcome, cost summary).
  Per-token quotas count `quota_units` of every row except rejected ones.
- `usage_upstream`: one row per upstream provider call or local cache hit,
  linked to its `usage` row. Provider budgets (e.g. Tavily credits / day) are
  counted from here, so they survive restarts.

Quota and budget checks are check-and-reserve inside one BEGIN IMMEDIATE
transaction: the row is written as `pending` before any upstream call, so two
concurrent calls cannot both take the last slot. All timestamps are UTC ISO
8601 strings in one format, so they compare as text.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from app.services.database import Database

Clock = Callable[[], datetime]

# usage.status values
PENDING = "pending"
OK = "ok"
ERROR = "error"
QUOTA_EXCEEDED = "quota_exceeded"
INTERRUPTED = "interrupted"  # was pending when the server restarted
CANCELLED = "cancelled"  # the client cancelled / dropped the call before it finished
NOT_IMPLEMENTED = "not_implemented"

# usage_upstream.status values
UP_PENDING = "pending"
UP_OK = "ok"
UP_ERROR = "error"
UP_CACHE_HIT = "cache_hit"
UP_CANCELLED = "cancelled"  # the caller went away while the request was in flight


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def system_clock() -> datetime:
    return datetime.now(UTC)


def window_start(window: str, now: datetime, *, seconds: int | None = None, utc_offset_hours: float = 0.0) -> datetime:
    """Start (UTC) of the window containing `now`."""
    if window == "rolling":
        return now - timedelta(seconds=seconds or 0)
    tz = timezone(timedelta(hours=utc_offset_hours))
    local = now.astimezone(tz)
    if window == "hour":
        start = local.replace(minute=0, second=0, microsecond=0)
    elif window == "day":
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif window == "month":
        start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        raise ValueError(f"unknown window {window!r}")
    return start.astimezone(UTC)


def window_end(window: str, start: datetime, utc_offset_hours: float = 0.0) -> datetime:
    tz = timezone(timedelta(hours=utc_offset_hours))
    local = start.astimezone(tz)
    if window == "hour":
        return (local + timedelta(hours=1)).astimezone(UTC)
    if window == "day":
        return (local + timedelta(days=1)).astimezone(UTC)
    if window == "month":
        year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
        return local.replace(year=year, month=month).astimezone(UTC)
    raise ValueError(f"no fixed end for window {window!r}")


class QuotaExceeded(Exception):
    def __init__(self, client_id: str, scope: str, limit: int, used: int, resets_at: str, usage_id: int):
        self.client_id = client_id
        self.scope = scope
        self.limit = limit
        self.used = used
        self.resets_at = resets_at
        self.usage_id = usage_id
        super().__init__(f"{client_id}: {scope} quota {limit} reached")

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": "QUOTA_EXCEEDED",
            "scope": self.scope,
            "limit": self.limit,
            "used": self.used,
            "resets_at": self.resets_at,
            "message": f"this token's {self.scope} call quota ({self.limit}) is used up; resets at {self.resets_at}",
        }


class BudgetExhausted(Exception):
    def __init__(self, provider: str, budget: str, used: float, limit: float):
        self.provider = provider
        self.budget = budget
        self.used = used
        self.limit = limit
        super().__init__(f"{provider}: budget {budget} exhausted ({used:g}/{limit:g})")


@dataclass
class UpstreamOutcome:
    status: str
    http_status: int | None = None
    error_code: str | None = None
    latency_ms: int | None = None
    result_count: int | None = None
    billed_units: float = 0.0
    estimated_cost: float | None = None


@dataclass
class CallSummary:
    providers: list[str] = field(default_factory=list)
    result_count: int | None = None
    cache_hit: bool = False
    error_code: str | None = None


class UsageService:
    def __init__(self, db: Database, clock: Clock = system_clock, quota_utc_offset_hours: float = 0.0):
        self.db = db
        self.clock = clock
        self.quota_utc_offset_hours = quota_utc_offset_hours

    # ---- tool calls ---------------------------------------------------------
    def begin_call(self, client_id: str, tool: str, quota_units: int = 1) -> int:
        """Check the token's quotas and reserve a usage row. Raises QuotaExceeded
        (after recording a rejected row) when a quota would be exceeded."""
        now = self.clock()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT daily_quota, monthly_quota FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
            breach: tuple[str, int, int, str] | None = None
            if row is not None:
                for scope, limit in (("daily", row["daily_quota"]), ("monthly", row["monthly_quota"])):
                    if limit is None:
                        continue
                    window = "day" if scope == "daily" else "month"
                    start = window_start(window, now, utc_offset_hours=self.quota_utc_offset_hours)
                    used = int(
                        conn.execute(
                            "SELECT COALESCE(SUM(quota_units), 0) FROM usage "
                            "WHERE client_id = ? AND created_at >= ? AND status != ?",
                            (client_id, iso(start), QUOTA_EXCEEDED),
                        ).fetchone()[0]
                    )
                    if used + quota_units > limit:
                        end = window_end(window, start, self.quota_utc_offset_hours)
                        breach = (scope, int(limit), used, iso(end))
                        break
            status = QUOTA_EXCEEDED if breach else PENDING
            cur = conn.execute(
                "INSERT INTO usage (created_at, client_id, tool, status, quota_units, error_code, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    iso(now),
                    client_id,
                    tool,
                    status,
                    quota_units,
                    "QUOTA_EXCEEDED" if breach else None,
                    iso(now) if breach else None,
                ),
            )
            usage_id = int(cur.lastrowid)
        if breach:
            scope, limit, used, resets_at = breach
            raise QuotaExceeded(client_id, scope, limit, used, resets_at, usage_id)
        return usage_id

    def finish_call(self, usage_id: int, status: str, summary: CallSummary, latency_ms: int) -> None:
        now = self.clock()
        with self.db.transaction() as conn:
            costs = conn.execute(
                "SELECT currency, SUM(estimated_cost) AS total FROM usage_upstream "
                "WHERE usage_id = ? AND estimated_cost IS NOT NULL GROUP BY currency",
                (usage_id,),
            ).fetchall()
            by_currency = {r["currency"]: float(r["total"]) for r in costs}
            conn.execute(
                "UPDATE usage SET status = ?, finished_at = ?, providers = ?, result_count = ?, "
                "cache_hit = ?, cost_cny = ?, cost_usd = ?, latency_ms = ?, error_code = ? WHERE id = ?",
                (
                    status,
                    iso(now),
                    ",".join(summary.providers) or None,
                    summary.result_count,
                    1 if summary.cache_hit else 0,
                    by_currency.get("CNY"),
                    by_currency.get("USD"),
                    latency_ms,
                    summary.error_code,
                    usage_id,
                ),
            )

    def mark_interrupted(self) -> int:
        """At startup: rows left pending by a crash stay counted, but are labelled."""
        with self.db.transaction() as conn:
            n = conn.execute(
                "UPDATE usage SET status = ? WHERE status = ?", (INTERRUPTED, PENDING)
            ).rowcount
            conn.execute(
                "UPDATE usage_upstream SET status = ? WHERE status = ?", (INTERRUPTED, UP_PENDING)
            )
        return n

    # ---- upstream calls -----------------------------------------------------
    def reserve_upstream(
        self,
        *,
        usage_id: int | None,
        client_id: str,
        provider: str,
        operation: str,
        request_hash: str,
        units: float,
        unit: str,
        currency: str | None,
        budgets: tuple[Any, ...],  # app.search.config.Budget
        limit_factor: float = 1.0,
    ) -> int:
        """Check the provider's budgets and reserve `units`. Raises BudgetExhausted.
        `limit_factor` < 1 lets a caller use only that share of each limit
        (research jobs leave the rest of every window to ordinary tools)."""
        now = self.clock()
        with self.db.transaction() as conn:
            for b in budgets:
                start = window_start(b.window, now, seconds=b.seconds, utc_offset_hours=b.utc_offset_hours)
                if b.metric == "requests":
                    used = float(
                        conn.execute(
                            "SELECT COUNT(*) FROM usage_upstream WHERE provider = ? AND cache_hit = 0 "
                            "AND created_at >= ?",
                            (provider, iso(start)),
                        ).fetchone()[0]
                    )
                    need = 1.0
                else:
                    used = float(
                        conn.execute(
                            "SELECT COALESCE(SUM(billed_units), 0) FROM usage_upstream "
                            "WHERE provider = ? AND cache_hit = 0 AND created_at >= ?",
                            (provider, iso(start)),
                        ).fetchone()[0]
                    )
                    need = units
                limit = b.limit * limit_factor
                if used + need > limit:
                    raise BudgetExhausted(provider, b.describe(), used, limit)
            cur = conn.execute(
                "INSERT INTO usage_upstream (usage_id, created_at, client_id, provider, operation, status, "
                "cache_hit, request_hash, billed_units, unit, currency) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (usage_id, iso(now), client_id, provider, operation, UP_PENDING, request_hash, units, unit, currency),
            )
            return int(cur.lastrowid)

    def discard_upstream(self, upstream_id: int) -> None:
        """Take back a reservation whose call is not going to be sent."""
        with self.db.write() as conn:
            conn.execute("DELETE FROM usage_upstream WHERE id = ? AND status = ?", (upstream_id, UP_PENDING))

    def finish_upstream(self, upstream_id: int, outcome: UpstreamOutcome) -> None:
        with self.db.write() as conn:
            conn.execute(
                "UPDATE usage_upstream SET status = ?, http_status = ?, error_code = ?, latency_ms = ?, "
                "result_count = ?, billed_units = ?, estimated_cost = ? WHERE id = ?",
                (
                    outcome.status,
                    outcome.http_status,
                    outcome.error_code,
                    outcome.latency_ms,
                    outcome.result_count,
                    outcome.billed_units,
                    outcome.estimated_cost,
                    upstream_id,
                ),
            )

    def record_cache_hit(
        self, *, usage_id: int | None, client_id: str, provider: str, operation: str, request_hash: str, result_count: int
    ) -> None:
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO usage_upstream (usage_id, created_at, client_id, provider, operation, status, "
                "cache_hit, request_hash, result_count, billed_units, estimated_cost) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 0, 0)",
                (usage_id, iso(self.clock()), client_id, provider, operation, UP_CACHE_HIT, request_hash, result_count),
            )

    def budget_status(self, provider: str, budgets: tuple[Any, ...]) -> list[dict[str, Any]]:
        now = self.clock()
        out = []
        with self.db.connection() as conn:
            for b in budgets:
                start = window_start(b.window, now, seconds=b.seconds, utc_offset_hours=b.utc_offset_hours)
                if b.metric == "requests":
                    used = conn.execute(
                        "SELECT COUNT(*) FROM usage_upstream WHERE provider = ? AND cache_hit = 0 AND created_at >= ?",
                        (provider, iso(start)),
                    ).fetchone()[0]
                else:
                    used = conn.execute(
                        "SELECT COALESCE(SUM(billed_units), 0) FROM usage_upstream "
                        "WHERE provider = ? AND cache_hit = 0 AND created_at >= ?",
                        (provider, iso(start)),
                    ).fetchone()[0]
                out.append({"budget": b.describe(), "used": float(used), "limit": float(b.limit), "since": iso(start)})
        return out

    # ---- reporting ------------------------------------------------------------
    def summary(
        self,
        *,
        by: str = "owner",
        period: str = "day",
        since: datetime | None = None,
        until: datetime | None = None,
        owner_name: str | None = None,
        client_id: str | None = None,
        utc_offset_hours: float | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate calls and estimated cost per (period, owner|client)."""
        if by not in ("owner", "client"):
            raise ValueError("by must be 'owner' or 'client'")
        if period not in ("day", "month"):
            raise ValueError("period must be 'day' or 'month'")
        offset = self.quota_utc_offset_hours if utc_offset_hours is None else utc_offset_hours
        tz = timezone(timedelta(hours=offset))
        where = ["1 = 1"]
        args: list[Any] = []
        if since is not None:
            where.append("u.created_at >= ?")
            args.append(iso(since))
        if until is not None:
            where.append("u.created_at < ?")
            args.append(iso(until))
        if owner_name is not None:
            where.append("c.owner_name = ?")
            args.append(owner_name)
        if client_id is not None:
            where.append("u.client_id = ?")
            args.append(client_id)
        sql = (
            "SELECT u.id, u.created_at, u.client_id, u.status, u.quota_units, u.cache_hit, "
            "u.cost_cny, u.cost_usd, c.owner_name, c.device_label "
            "FROM usage u LEFT JOIN clients c ON c.client_id = u.client_id "
            f"WHERE {' AND '.join(where)} ORDER BY u.created_at"
        )
        up_sql = (
            "SELECT provider, unit, SUM(billed_units) AS units, COUNT(*) AS calls FROM usage_upstream "
            "WHERE cache_hit = 0 AND usage_id IN ({ids}) GROUP BY provider, unit"
        )
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        ids_by_group: dict[tuple[str, str], list[int]] = {}
        with self.db.connection() as conn:
            for r in conn.execute(sql, args).fetchall():
                local = datetime.fromisoformat(r["created_at"]).astimezone(tz)
                key_period = local.strftime("%Y-%m-%d" if period == "day" else "%Y-%m")
                who = (r["owner_name"] or "(no owner)") if by == "owner" else r["client_id"]
                g = groups.setdefault(
                    (key_period, who),
                    {
                        "period": key_period,
                        by: who,
                        "calls": 0,
                        "quota_units": 0,
                        "errors": 0,
                        "rejected": 0,
                        "cache_hits": 0,
                        "cost_cny": 0.0,
                        "cost_usd": 0.0,
                        "upstream": {},
                    },
                )
                if r["status"] == QUOTA_EXCEEDED:
                    g["rejected"] += 1
                    continue
                g["calls"] += 1
                g["quota_units"] += r["quota_units"]
                g["errors"] += 1 if r["status"] == ERROR else 0
                g["cache_hits"] += 1 if r["cache_hit"] else 0
                g["cost_cny"] += r["cost_cny"] or 0.0
                g["cost_usd"] += r["cost_usd"] or 0.0
                ids_by_group.setdefault((key_period, who), []).append(int(r["id"]))
            for key, ids in ids_by_group.items():
                for chunk_start in range(0, len(ids), 500):
                    chunk = ids[chunk_start : chunk_start + 500]
                    q = up_sql.format(ids=",".join("?" * len(chunk)))
                    for p in conn.execute(q, chunk).fetchall():
                        entry = groups[key]["upstream"].setdefault(
                            p["provider"], {"calls": 0, "units": 0.0, "unit": p["unit"]}
                        )
                        entry["calls"] += int(p["calls"])
                        entry["units"] += float(p["units"] or 0)
        return [groups[k] for k in sorted(groups)]

    def client_activity(self, clients: list[Any], *, stale_days: int = 7) -> list[dict[str, Any]]:
        """Per token: last seen, calls / errors / quota rejections in the last
        24 h, errors in the last 7 days, the latest error, and a status flag
        (adapted §二: abnormal last_seen must be visible). `clients` are
        app.services.clients.Client records."""
        now = self.clock()
        day, week = iso(now - timedelta(days=1)), iso(now - timedelta(days=7))
        with self.db.connection() as conn:
            stats = {
                r["client_id"]: dict(r)
                for r in conn.execute(
                    "SELECT client_id, "
                    "SUM(CASE WHEN created_at >= ? AND status != ? THEN 1 ELSE 0 END) AS calls_24h, "
                    "SUM(CASE WHEN created_at >= ? AND status = ? THEN 1 ELSE 0 END) AS errors_24h, "
                    "SUM(CASE WHEN created_at >= ? AND status = ? THEN 1 ELSE 0 END) AS rejected_24h, "
                    "SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS errors_7d "
                    "FROM usage WHERE created_at >= ? GROUP BY client_id",
                    (day, QUOTA_EXCEEDED, day, ERROR, day, QUOTA_EXCEEDED, ERROR, week),
                )
            }
            limited = {
                r["client_id"]: int(r["hits"] or 0)
                for r in conn.execute(
                    "SELECT client_id, SUM(hits) AS hits FROM rate_limit_hits WHERE minute >= ? GROUP BY client_id",
                    (day[:16],),
                )
            }
            last_errors = {
                r["client_id"]: (r["created_at"], r["tool"], r["error_code"])
                for r in conn.execute(
                    "SELECT u.client_id, u.created_at, u.tool, u.error_code FROM usage u JOIN ("
                    "SELECT client_id, MAX(id) AS id FROM usage WHERE status = ? AND created_at >= ? "
                    "GROUP BY client_id) m ON m.id = u.id",
                    (ERROR, week),
                )
            }
        out = []
        stale_before = iso(now - timedelta(days=stale_days))
        for c in clients:
            s = stats.get(c.client_id, {})
            calls, errors = int(s.get("calls_24h") or 0), int(s.get("errors_24h") or 0)
            if not c.enabled:
                flag = "revoked"
            elif c.last_seen is None:
                flag = "never_seen"
            elif c.last_seen < stale_before:
                flag = "stale"
            elif errors >= 5 or (calls >= 4 and errors * 2 >= calls):
                flag = "errors"
            else:
                flag = "ok"
            last = last_errors.get(c.client_id)
            out.append({
                "client_id": c.client_id, "owner_name": c.owner_name, "device_label": c.device_label,
                "enabled": c.enabled, "last_seen": c.last_seen, "calls_24h": calls, "errors_24h": errors,
                "rejected_24h": int(s.get("rejected_24h") or 0), "errors_7d": int(s.get("errors_7d") or 0),
                "rate_limited_24h": limited.get(c.client_id, 0),
                "last_error": None if last is None else {"at": last[0], "tool": last[1], "code": last[2]},
                "flag": flag,
            })
        return out

    def recent(self, *, client_id: str | None = None, owner_name: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        where, args = ["1 = 1"], []
        if client_id:
            where.append("u.client_id = ?")
            args.append(client_id)
        if owner_name:
            where.append("c.owner_name = ?")
            args.append(owner_name)
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT u.*, c.owner_name FROM usage u LEFT JOIN clients c ON c.client_id = u.client_id "
                f"WHERE {' AND '.join(where)} ORDER BY u.id DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [dict(r) for r in rows]


class Stopwatch:
    def __init__(self) -> None:
        self.started = time.monotonic()

    def ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)
