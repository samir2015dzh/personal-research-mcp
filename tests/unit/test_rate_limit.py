"""Round 7: per-client rate limit (token bucket per client token, 60/min,
burst 20, HTTP 429 + Retry-After), checked against the work order's acceptance list:
steady 61/min is limited, a burst of 21 is limited, a 429 carries
Retry-After and books no usage, two tokens do not affect each other, and
/healthz is never limited."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from app.config import ConfigError, load_settings
from app.main import create_app
from app.ratelimit import ClientRateLimiter

BASE = "http://127.0.0.1:8000"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "0"}},
}


class FakeMonotonic:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def limiter(db, clock, per_minute=60, burst=20) -> tuple[ClientRateLimiter, FakeMonotonic]:
    mono = FakeMonotonic()
    return ClientRateLimiter(db, per_minute=per_minute, burst=burst, clock=clock, monotonic=mono), mono


def hits(db) -> dict[str, int]:
    with db.connection() as conn:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT client_id, SUM(hits) FROM rate_limit_hits GROUP BY client_id")}


# ---- the bucket ---------------------------------------------------------------------------

def test_burst_of_21_is_limited(db, clock):
    rl, _ = limiter(db, clock)
    out = [rl.check("a") for _ in range(21)]
    assert out[:20] == [None] * 20
    assert out[20] == pytest.approx(1.0)  # one token refills in 1 s at 60/min


def test_steady_61_per_minute_is_limited_and_60_is_not(db, clock):
    """After the burst allowance is used up, the refill rate (60/min) is the
    ceiling: 60 evenly spaced requests a minute always pass, 61 do not."""
    for per_min, expect_refused in ((60, False), (61, True)):
        rl, mono = limiter(db, clock)
        for _ in range(20):  # drain the burst
            assert rl.check("a") is None
        refused = 0
        for _ in range(per_min * 10):  # ten minutes at a steady rate
            mono.t += 60.0 / per_min
            refused += rl.check("a") is not None
        assert (refused > 0) is expect_refused, (per_min, refused)
        if expect_refused:
            assert refused == pytest.approx(10, abs=1)  # one over the limit per minute


def test_refill_is_capped_at_burst(db, clock):
    rl, mono = limiter(db, clock)
    mono.t += 3600  # idle for an hour: still only 20 at once
    assert [rl.check("a") for _ in range(21)].count(None) == 20


def test_retry_after_follows_the_rate(db, clock):
    rl, mono = limiter(db, clock, per_minute=6, burst=1)
    assert rl.check("a") is None
    assert rl.check("a") == pytest.approx(10.0)
    mono.t += 4
    assert rl.check("a") == pytest.approx(6.0)
    mono.t += 6
    assert rl.check("a") is None


def test_tokens_are_independent(db, clock):
    rl, _ = limiter(db, clock)
    assert all(rl.check("a") is None for _ in range(20)) and rl.check("a") is not None
    assert all(rl.check("b") is None for _ in range(20))


def test_disabled_never_limits(db, clock):
    rl, _ = limiter(db, clock, per_minute=0)
    assert not rl.enabled and all(rl.check("a") is None for _ in range(500))


def test_429s_are_counted_per_minute_and_flushed_in_batches(db, clock):
    rl, mono = limiter(db, clock, burst=1)
    rl.check("a")
    for _ in range(5):
        rl.check("a")
    assert hits(db) == {} and not rl.flush_due()  # buffered, not one write per 429
    mono.t += 5
    assert rl.flush_due() and rl.flush() == 5
    assert hits(db) == {"a": 5}
    clock.advance(minutes=1)
    assert rl.check("a") is None  # the 5 s above refilled the (size 1) bucket
    rl.check("a")
    rl.check("a")
    rl.flush()
    with db.connection() as conn:
        rows = conn.execute("SELECT minute, hits FROM rate_limit_hits ORDER BY minute").fetchall()
    assert [tuple(r) for r in rows] == [("2026-11-14T10:00", 5), ("2026-11-14T10:01", 2)]


def test_client_status_shows_429s_of_the_last_24h(services, registry, clock):
    registry.create("test-client", owner_name="t", device_label="d")
    registry.create("test-phone", owner_name="t", device_label="d")
    rl = services.rate_limiter
    for _ in range(25):
        rl.check("test-client")
    rl.flush()
    rows = {r["client_id"]: r for r in services.usage.client_activity(registry.list())}
    assert rows["test-client"]["rate_limited_24h"] == 5
    assert rows["test-phone"]["rate_limited_24h"] == 0
    clock.advance(hours=25)
    rows = {r["client_id"]: r for r in services.usage.client_activity(registry.list())}
    assert rows["test-client"]["rate_limited_24h"] == 0


def test_settings():
    s = load_settings({})
    assert (s.client_rate_per_minute, s.client_rate_burst) == (60, 20)  # owner-approved defaults
    s = load_settings({"CLIENT_RATE_LIMIT_PER_MINUTE": "0", "CLIENT_RATE_LIMIT_BURST": "5"})
    assert (s.client_rate_per_minute, s.client_rate_burst) == (0, 5)
    for bad in ({"CLIENT_RATE_LIMIT_PER_MINUTE": "-1"}, {"CLIENT_RATE_LIMIT_BURST": "0"},
                {"CLIENT_RATE_LIMIT_BURST": "x"}):
        with pytest.raises(ConfigError):
            load_settings(bad)


# ---- over HTTP ---------------------------------------------------------------------------

@pytest.fixture
def http(make_services, settings, registry, upstream):
    """App with a frozen limiter clock, so the burst test does not depend on
    how fast the requests run."""
    services = make_services()
    mono = FakeMonotonic()
    services.rate_limiter.monotonic = mono
    services.rate_limiter._last_flush = mono()
    tokens = {name: registry.create(name, owner_name="t", device_label="pytest") for name in ("a", "b")}
    with TestClient(create_app(settings, services), base_url=BASE) as c:
        yield c, services, tokens, mono


def _post(c, token, body, session=None):
    headers = {**HEADERS, "Authorization": f"Bearer {token}"}
    if session:
        headers["mcp-session-id"] = session
        headers["mcp-protocol-version"] = "2025-06-18"
    return c.post("/mcp", json=body, headers=headers)


def _open_session(c, token) -> str:
    r = _post(c, token, INIT)
    assert r.status_code == 200, r.text
    session = r.headers["mcp-session-id"]
    assert _post(c, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session).status_code == 202
    return session


def _tool_result(r) -> dict:
    for line in r.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return r.json()


def _usage_rows(services) -> int:
    with services.db.connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]


def test_http_burst_429_with_retry_after_and_no_usage(http, upstream):
    c, services, tokens, mono = http
    session = _open_session(c, tokens["a"])  # 2 requests of the 20
    statuses = []
    for i in range(19):
        r = _post(c, tokens["a"], {"jsonrpc": "2.0", "id": 10 + i, "method": "tools/call",
                                   "params": {"name": "search_web", "arguments": {"query": f"rate limit q{i}"}}},
                  session)
        statuses.append(r.status_code)
        if r.status_code == 200:
            assert _tool_result(r)["result"]["isError"] is False
    assert statuses == [200] * 18 + [429]  # the 21st request of the burst
    assert r.headers["retry-after"] == "1"
    assert r.json() == {"error": "rate_limited", "retry_after": 1,
                        "message": "too many requests for this client token (limit 60/min, burst 20); "
                                   "retry after 1 s"}
    # The 429 reached no tool: 18 usage rows, 18 upstream searches (distinct queries, no cache).
    assert _usage_rows(services) == 18 and len(upstream.calls("tavily", "/search")) == 18
    for _ in range(5):
        assert _post(c, tokens["a"], INIT).status_code == 429
    assert _usage_rows(services) == 18 and len(upstream.calls("tavily", "/search")) == 18
    # Another token is unaffected; /healthz is never limited; session close is not refused.
    assert _post(c, tokens["b"], INIT).status_code == 200
    assert all(c.get("/healthz").status_code == 200 for _ in range(30))
    r = c.delete("/mcp", headers={"Authorization": f"Bearer {tokens['a']}", "mcp-session-id": session,
                                  "mcp-protocol-version": "2025-06-18"})
    assert r.status_code != 429
    # One second later one more request fits.
    mono.t += 1.0
    assert _post(c, tokens["a"], INIT).status_code == 200
    assert _post(c, tokens["a"], INIT).status_code == 429
    services.rate_limiter.flush()
    assert hits(services.db) == {"a": 7}


def test_unauthenticated_requests_get_401_not_429(http):
    c, _services, _tokens, _mono = http
    for _ in range(30):
        assert c.post("/mcp", json=INIT, headers=HEADERS).status_code == 401


def test_limit_can_be_turned_off(make_services, settings, registry):
    services = make_services()
    off = replace(settings, client_rate_per_minute=0)
    services.rate_limiter.per_minute = 0
    token = registry.create("a", owner_name="t", device_label="d")
    with TestClient(create_app(off, services), base_url=BASE) as c:
        assert all(_post(c, token, INIT).status_code == 200 for _ in range(30))
