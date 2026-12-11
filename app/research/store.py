"""SQLite persistence of research jobs (schema v5): job rows, evidence rows,
the per-job ledger (straight from usage_upstream) and retention."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from app.services.database import Database
from app.services.usage import iso

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
FINAL = (DONE, FAILED, CANCELLED)

_PROGRESS_FIELDS = (
    "queries_done", "reads_done", "calls_used", "credits_used", "sources_count", "package_chars",
)


def _loads(value: str | None) -> Any:
    return json.loads(value) if value else None


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class ResearchStore:
    def __init__(self, db: Database):
        self.db = db

    # ---- jobs ---------------------------------------------------------------------
    def create(
        self, *, job_id: str, client_id: str, mode: str, request: dict[str, Any], limits: dict[str, Any],
        queries_total: int, now: datetime,
    ) -> None:
        with self.db.connection() as conn:
            conn.execute(
                "INSERT INTO research_jobs (job_id, client_id, status, mode, request_json, limits_json, "
                "queries_total, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, client_id, QUEUED, mode, _dumps(request), _dumps(limits), queries_total, iso(now)),
            )

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM research_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _job(row) if row is not None else None

    def claim_next(self, now: datetime) -> dict[str, Any] | None:
        """Move the oldest queued job to running and return it."""
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT job_id FROM research_jobs WHERE status = ? ORDER BY created_at, rowid LIMIT 1", (QUEUED,)
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE research_jobs SET status = ?, started_at = ? WHERE job_id = ?",
                (RUNNING, iso(now), row["job_id"]),
            )
            job = conn.execute("SELECT * FROM research_jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
        return _job(job)

    def queue_position(self, job: dict[str, Any]) -> int:
        """1 = next to start."""
        with self.db.connection() as conn:
            ahead = conn.execute(
                "SELECT COUNT(*) FROM research_jobs WHERE status = ? AND (created_at < ? OR "
                "(created_at = ? AND rowid < (SELECT rowid FROM research_jobs WHERE job_id = ?)))",
                (QUEUED, job["created_at"], job["created_at"], job["job_id"]),
            ).fetchone()[0]
        return int(ahead) + 1

    def count(self, status: str) -> int:
        with self.db.connection() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM research_jobs WHERE status = ?", (status,)).fetchone()[0])

    def list(self, *, client_id: str | None = None, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        where, args = ["1 = 1"], []
        if client_id:
            where.append("client_id = ?")
            args.append(client_id)
        if status:
            where.append("status = ?")
            args.append(status)
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM research_jobs WHERE {' AND '.join(where)} ORDER BY created_at DESC, rowid DESC "
                "LIMIT ?", (*args, limit),
            ).fetchall()
        return [_job(r) for r in rows]

    def set_usage(self, job_id: str, usage_id: int) -> None:
        with self.db.connection() as conn:
            conn.execute("UPDATE research_jobs SET usage_id = ? WHERE job_id = ?", (usage_id, job_id))

    def progress(self, job_id: str, **fields: Any) -> None:
        unknown = set(fields) - set(_PROGRESS_FIELDS) - {"queries_json"}
        if unknown:
            raise ValueError(f"not progress fields: {sorted(unknown)}")
        if "queries_json" in fields:
            fields["queries_json"] = _dumps(fields["queries_json"])
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.db.connection() as conn:
            conn.execute(f"UPDATE research_jobs SET {sets} WHERE job_id = ?", (*fields.values(), job_id))

    def cancel_requested(self, job_id: str) -> bool:
        with self.db.connection() as conn:
            row = conn.execute("SELECT cancel_requested FROM research_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return bool(row and row["cancel_requested"])

    def request_cancel(self, job_id: str, now: datetime, retention: timedelta) -> str | None:
        """Queued: cancelled at once. Running: flagged (the worker stops it).
        Returns the status after the request, or None when already final."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT status FROM research_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None or row["status"] in FINAL:
                return None
            if row["status"] == QUEUED:
                conn.execute(
                    "UPDATE research_jobs SET status = ?, stop_reason = 'cancelled', cancel_requested = 1, "
                    "finished_at = ?, expires_at = ? WHERE job_id = ?",
                    (CANCELLED, iso(now), iso(now + retention), job_id),
                )
                return CANCELLED
            conn.execute("UPDATE research_jobs SET cancel_requested = 1 WHERE job_id = ?", (job_id,))
            return RUNNING

    def finish(
        self, job_id: str, *, status: str, stop_reason: str, budget_limit: str | None, error: dict[str, Any] | None,
        queries: list[dict[str, Any]] | None, ledger: dict[str, Any], counters: dict[str, Any], now: datetime,
        retention: timedelta,
    ) -> None:
        with self.db.connection() as conn:
            conn.execute(
                "UPDATE research_jobs SET status = ?, stop_reason = ?, budget_limit = ?, error_json = ?, "
                "queries_json = COALESCE(?, queries_json), ledger_json = ?, finished_at = ?, expires_at = ?, "
                "queries_done = ?, reads_done = ?, calls_used = ?, credits_used = ?, sources_count = ?, "
                "package_chars = ? WHERE job_id = ?",
                (
                    status, stop_reason, budget_limit, _dumps(error) if error else None,
                    _dumps(queries) if queries is not None else None, _dumps(ledger), iso(now),
                    iso(now + retention), counters["queries_done"], counters["reads_done"],
                    counters["calls_used"], counters["credits_used"], counters["sources_count"],
                    counters["package_chars"], job_id,
                ),
            )

    def interrupted(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT * FROM research_jobs WHERE status = ?", (RUNNING,)).fetchall()
        return [_job(r) for r in rows]

    def purge_expired(self, now: datetime) -> int:
        """Delete finished jobs past their retention (their sources go with them)."""
        with self.db.connection() as conn:
            return conn.execute(
                "DELETE FROM research_jobs WHERE expires_at IS NOT NULL AND expires_at <= ?", (iso(now),)
            ).rowcount

    # ---- evidence -----------------------------------------------------------------
    def add_sources(self, job_id: str, sources: list[dict[str, Any]]) -> None:
        with self.db.transaction() as conn:
            conn.executemany(
                "INSERT INTO research_sources (job_id, seq, url, source_json) VALUES (?, ?, ?, ?)",
                [(job_id, s["seq"], s["url"], _dumps(s)) for s in sources],
            )

    def update_source(self, job_id: str, source: dict[str, Any], content: str | None) -> None:
        with self.db.connection() as conn:
            conn.execute(
                "UPDATE research_sources SET source_json = ?, content = ?, content_chars = ? "
                "WHERE job_id = ? AND seq = ?",
                (_dumps(source), content, len(content or ""), job_id, source["seq"]),
            )

    def sources_page(
        self, job_id: str, start: int, page_chars: int, include_content: bool
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Sources from seq `start` on, until `page_chars` characters of content
        are on the page (at least one source per page). Returns (sources, next_seq)."""
        out: list[dict[str, Any]] = []
        used = 0
        content_columns = (
            "content, content_chars" if include_content else "NULL AS content, 0 AS content_chars"
        )
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT seq, source_json, {content_columns} FROM research_sources "
                "WHERE job_id = ? AND seq >= ? ORDER BY seq",
                (job_id, start),
            )
            for row in rows:
                chars = row["content_chars"] if include_content else 0
                if out and used + chars > page_chars:
                    return out, int(row["seq"])
                source = json.loads(row["source_json"])
                if include_content and source.get("read"):
                    source["read"]["content"] = row["content"]
                out.append(source)
                used += chars
        return out, None

    # ---- ledger -------------------------------------------------------------------
    def ledger(self, usage_id: int | None) -> dict[str, Any]:
        """Every upstream row booked for the job, grouped per provider.
        `calls` = requests actually sent (cache hits excluded)."""
        providers: dict[str, dict[str, Any]] = {}
        costs: dict[str, float] = {}
        credits = 0.0
        if usage_id is not None:
            with self.db.connection() as conn:
                rows = conn.execute(
                    "SELECT provider, operation, cache_hit, status, unit, currency, COUNT(*) AS n, "
                    "COALESCE(SUM(billed_units), 0) AS units, SUM(estimated_cost) AS cost "
                    "FROM usage_upstream WHERE usage_id = ? "
                    "GROUP BY provider, operation, cache_hit, status, unit, currency ORDER BY provider",
                    (usage_id,),
                ).fetchall()
            for r in rows:
                p = providers.setdefault(
                    r["provider"],
                    {"calls": 0, "errors": 0, "cache_hits": 0, "by_operation": {}, "billed_units": 0.0,
                     "unit": None, "estimated_cost": None, "currency": None},
                )
                n = int(r["n"])
                if r["cache_hit"]:
                    p["cache_hits"] += n
                    continue
                p["calls"] += n
                p["by_operation"][r["operation"]] = p["by_operation"].get(r["operation"], 0) + n
                if r["status"] != "ok":
                    p["errors"] += n
                p["billed_units"] = round(p["billed_units"] + float(r["units"]), 6)
                p["unit"] = p["unit"] or r["unit"]
                p["currency"] = p["currency"] or r["currency"]
                if r["cost"] is not None:
                    p["estimated_cost"] = round((p["estimated_cost"] or 0.0) + float(r["cost"]), 6)
                    if r["currency"]:
                        costs[r["currency"]] = round(costs.get(r["currency"], 0.0) + float(r["cost"]), 6)
                if r["unit"] == "credit":
                    credits += float(r["units"])
        return {
            "providers": providers,
            "calls_total": sum(p["calls"] for p in providers.values()),
            "cache_hits_total": sum(p["cache_hits"] for p in providers.values()),
            "credits_booked": round(credits, 6),
            "estimated_cost": costs,
        }


def _job(row: Any) -> dict[str, Any]:
    job = dict(row)
    for key in ("request_json", "limits_json", "error_json", "queries_json", "ledger_json"):
        job[key.removesuffix("_json")] = _loads(job.pop(key))
    job["cancel_requested"] = bool(job["cancel_requested"])
    return job
