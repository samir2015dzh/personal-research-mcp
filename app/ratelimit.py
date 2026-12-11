"""Per-client rate limit (round 7): a token bucket per client token.

Owner-approved parameters (2026-11-16): 60 requests / minute sustained, burst
20; over the limit the request gets HTTP 429 with Retry-After.

- Keyed by the authenticated client (token), never by IP: behind the public
  entry the peer address is the reverse proxy's and several clients share one egress.
- Runs inside the bearer-auth middleware, after the token is known and before
  the MCP app sees the request, so a limited request never reaches a tool, the
  provider gateway, quota accounting or the usage tables.
- What counts: every authenticated request on the MCP listener except DELETE
  (session close: it does no work, and refusing it would leave the session
  open on the server). One MCP session costs `initialize` + the
  `notifications/initialized` POST (+ one GET if the client opens the
  server-to-client stream) on top of one request per tool call.
- Not limited: /healthz (public, answered before auth), the admin listener
  (8001, separate app with its own entry control), and research-job work done
  in the background (only the `research_start` request itself counts; the
  job's provider calls are bounded by its own budget).
- Visibility: 429s are counted per client per minute in `rate_limit_hits`
  (schema v6), shown as "24h 限速" in the admin client status and in
  `usage clients`. Counts are buffered in memory and written at most every
  FLUSH_SECONDS per process (and at shutdown / before the admin page reads
  them), so a client hammering the limit does not turn into a DB write per
  request.

Token bucket semantics: the bucket holds at most `burst` tokens and refills
at `per_minute / 60` tokens per second; each counted request takes one.
Starting from a full (idle) bucket a client can therefore send `burst`
requests at once, and sustained traffic above `per_minute` is refused once
the burst allowance is used up.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send

from app.services.database import Database
from app.services.usage import Clock, iso, system_clock

logger = logging.getLogger("app.ratelimit")

FLUSH_SECONDS = 5.0
EXEMPT_METHODS = frozenset({"DELETE"})


@dataclass
class _Bucket:
    tokens: float
    at: float


class ClientRateLimiter:
    """Token buckets per client id plus the 429 counter. Not thread-safe:
    `check` is called from the event loop only (no awaits inside)."""

    def __init__(
        self,
        db: Database,
        *,
        per_minute: int = 60,
        burst: int = 20,
        clock: Clock = system_clock,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.db = db
        self.per_minute = per_minute
        self.burst = burst
        self.rate = per_minute / 60.0  # tokens per second
        self.clock = clock
        self.monotonic = monotonic
        self._buckets: dict[str, _Bucket] = {}
        self._pending: dict[tuple[str, str], int] = {}
        self._last_flush = monotonic()
        self._logged: set[tuple[str, str]] = set()

    @property
    def enabled(self) -> bool:
        return self.per_minute > 0

    def check(self, client_id: str) -> float | None:
        """Take one token for `client_id`. None = allowed; otherwise the number
        of seconds until a token is available (the caller answers 429)."""
        if not self.enabled:
            return None
        now = self.monotonic()
        b = self._buckets.get(client_id)
        if b is None:
            b = self._buckets[client_id] = _Bucket(tokens=float(self.burst), at=now)
        else:
            b.tokens = min(float(self.burst), b.tokens + (now - b.at) * self.rate)
            b.at = now
        if b.tokens >= 1.0:
            b.tokens -= 1.0
            return None
        wait = (1.0 - b.tokens) / self.rate
        self._record(client_id)
        return wait

    # ---- 429 accounting ---------------------------------------------------------------
    def _record(self, client_id: str) -> None:
        minute = _minute(self.clock())
        key = (client_id, minute)
        self._pending[key] = self._pending.get(key, 0) + 1
        if key not in self._logged:  # one log line per client per minute, not one per request
            self._logged = {k for k in self._logged if k[1] == minute}
            self._logged.add(key)
            logger.warning("rate limited: client=%s (%d/min, burst %d)", client_id, self.per_minute, self.burst)

    def flush_due(self) -> bool:
        return bool(self._pending) and self.monotonic() - self._last_flush >= FLUSH_SECONDS

    def flush(self) -> int:
        """Write buffered 429 counts. Returns the number of hits written."""
        pending, self._pending = self._pending, {}
        self._last_flush = self.monotonic()
        if not pending:
            return 0
        try:
            with self.db.transaction() as conn:
                conn.executemany(
                    "INSERT INTO rate_limit_hits (client_id, minute, hits) VALUES (?, ?, ?) "
                    "ON CONFLICT (client_id, minute) DO UPDATE SET hits = hits + excluded.hits",
                    [(c, m, n) for (c, m), n in pending.items()],
                )
        except Exception:
            logger.exception("rate limit: could not write 429 counts (kept for the next flush)")
            for k, n in pending.items():
                self._pending[k] = self._pending.get(k, 0) + n
            return 0
        return sum(pending.values())


def _minute(now: datetime) -> str:
    return iso(now)[:16]  # UTC, "YYYY-MM-DDTHH:MM" (same prefix as the usage timestamps)


class RateLimitMiddleware:
    """Placed inside BearerAuthMiddleware: it reads the client id auth put
    into `scope["state"]`. Requests without one (the public health check)
    pass untouched."""

    def __init__(self, app: ASGIApp, limiter: ClientRateLimiter):
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client_id = (scope.get("state") or {}).get("client_id") if scope["type"] == "http" else None
        if client_id is None or scope.get("method") in EXEMPT_METHODS:
            await self.app(scope, receive, send)
            return
        wait = self.limiter.check(client_id)
        if self.limiter.flush_due():
            await anyio.to_thread.run_sync(self.limiter.flush)
        if wait is None:
            await self.app(scope, receive, send)
            return
        await _too_many_requests(send, max(1, math.ceil(wait)), self.limiter)


async def _too_many_requests(send: Send, retry_after: int, limiter: ClientRateLimiter) -> None:
    body = json.dumps(
        {
            "error": "rate_limited",
            "message": f"too many requests for this client token (limit {limiter.per_minute}/min, "
                       f"burst {limiter.burst}); retry after {retry_after} s",
            "retry_after": retry_after,
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"retry-after", str(retry_after).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
