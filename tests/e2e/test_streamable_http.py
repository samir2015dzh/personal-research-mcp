"""End-to-end: a real uvicorn server on a free port, a real MCP client over
streamable-http with a Bearer header — the M1 acceptance path
("an external MCP client can connect and list the tools")."""

from __future__ import annotations

import json
import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.main import create_app
from app.tools import EXPECTED_TOOLS

pytestmark = pytest.mark.anyio


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(settings, make_services):
    port = _free_port()
    app = create_app(settings, services=make_services())
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not srv.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(timeout=10)


async def _session_call(base: str, token: str, tool: str, args: dict):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(tool, args)


async def _list_tools(base: str, token: str) -> list[str]:
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                call = await session.call_tool("research_status", {"job_id": "rj_nope"})
                assert call.is_error and "JOB_NOT_FOUND" in call.content[0].text
                return [t.name for t in tools.tools]


async def test_client_connects_and_lists_tools(server, registry):
    token = registry.create("test-client", owner_name="tester", device_label="pytest")
    names = await _list_tools(server, token)
    assert sorted(names) == sorted(EXPECTED_TOOLS)
    assert registry.list()[0].last_seen is not None


async def test_two_clients_independent_tokens(server, registry):
    t1 = registry.create("test-client", owner_name="tester", device_label="pytest")
    t2 = registry.create("claude-code", owner_name="tester", device_label="pytest")
    assert len(await _list_tools(server, t1)) == 21
    assert len(await _list_tools(server, t2)) == 21
    registry.revoke("claude-code")
    assert len(await _list_tools(server, t1)) == 21
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {t2}"}) as http:
        r = await http.post(f"{server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401


async def test_health_over_real_http(server):
    async with httpx2.AsyncClient() as http:
        r = await http.get(f"{server}/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


async def test_search_over_http_is_attributed_and_quota_enforced(server, registry, upstream, db):
    """M2 path end to end: bearer token -> per-token quota -> router -> (fake)
    upstream -> usage rows attributed to the right person x device."""
    limited = registry.create("bob-codex", owner_name="Bob", device_label="codex", daily_quota=1)
    free = registry.create("test-client", owner_name="测试员", device_label="test device")

    first = await _session_call(server, limited, "search_web", {"query": "python asyncio taskgroup"})
    assert not first.is_error and json.loads(first.content[0].text)["result_count"] == 5
    second = await _session_call(server, limited, "search_web", {"query": "python asyncio taskgroup"})
    assert second.is_error and '"QUOTA_EXCEEDED"' in second.content[0].text
    assert len(upstream.calls("tavily")) == 1  # the rejected call never reached a provider

    third = await _session_call(server, free, "search_chinese", {"query": "个人所得税 专项附加扣除"})
    assert not third.is_error

    with db.connection() as conn:
        rows = [tuple(r) for r in conn.execute(
            "SELECT u.client_id, c.owner_name, u.tool, u.status, u.providers FROM usage u "
            "JOIN clients c USING (client_id) ORDER BY u.id")]
    assert rows == [
        ("bob-codex", "Bob", "search_web", "ok", "tavily"),
        ("bob-codex", "Bob", "search_web", "quota_exceeded", None),
        ("test-client", "测试员", "search_chinese", "ok", "bocha"),
    ]


async def test_restore_drill_client_against_a_real_server(server, registry, upstream):
    """Round 6: `ops drill-call` (used by deploy/restore-drill.sh): 401 without a
    token, then initialize + list tools + one tool call with it."""
    from app import ops

    token = registry.create("restore-drill", owner_name="drill", device_label="pytest")
    out = await ops.drill_call(f"{server}/mcp", token, "search_web", {"query": "python asyncio taskgroup"})
    assert out["ok"] and out["without_token_status"] == 401 and out["tools"] == 21
    assert out["tool_is_error"] is False and out["tool_summary"]["result_count"] == 5
    bad = await ops.drill_call(f"{server}/mcp", token, "github_get_repo", {"owner": "o", "repo": "r"})
    assert not bad["ok"] and bad["tool_summary"]["error"] == "GITHUB_NOT_CONFIGURED"
    offline = await ops.drill_call(f"{server}/mcp", token, "github_get_repo", {"owner": "o", "repo": "r"},
                                   expect_tool_error=True)
    assert offline["ok"]
async def test_research_job_over_http_runs_in_the_server_loop(server, registry, upstream):
    """M5: a job started over streamable-http runs as a task of the server's
    own event loop (lifespan) and its evidence is readable by its token only."""
    import anyio

    owner = registry.create("test-client", owner_name="tester", device_label="pytest")
    other = registry.create("claude-code", owner_name="tester", device_label="pytest")
    started = await _session_call(server, owner, "research_start",
                                  {"topic": "python asyncio taskgroup", "read": "none"})
    assert not started.is_error
    job_id = json.loads(started.content[0].text)["job_id"]
    with anyio.fail_after(10):
        while True:
            st = json.loads((await _session_call(server, owner, "research_status", {"job_id": job_id}))
                            .content[0].text)
            if st["status"] not in ("queued", "running"):
                break
            await anyio.sleep(0.05)
    assert st["status"] == "done" and st["stop_reason"] == "completed"
    result = json.loads((await _session_call(server, owner, "research_result", {"job_id": job_id})).content[0].text)
    assert result["ledger"]["calls_total"] == 3 and result["sources"]  # topic: three providers (round 9)
    denied = await _session_call(server, other, "research_result", {"job_id": job_id})
    assert denied.is_error and "JOB_NOT_FOUND" in denied.content[0].text


@pytest.fixture
def two_port_server(settings, make_services, registry):
    """Real uvicorn on two sockets (MCP + admin), as app.main runs it."""
    import dataclasses

    from cryptography.fernet import Fernet

    from app.admin.passwords import hash_password
    from app.main import _bind

    mcp_port, admin_port = _free_port(), _free_port()
    s = dataclasses.replace(
        settings, port=mcp_port, admin_port=admin_port,
        admin_password_hash=hash_password("correct horse battery staple", n=2**14),
        secrets_key=Fernet.generate_key().decode(), admin_allowed_hosts=("127.0.0.1:*",),
        admin_cookie_secure=False,
    )
    app = create_app(s, services=make_services())
    srv = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    sockets = [_bind("127.0.0.1", mcp_port), _bind("127.0.0.1", admin_port)]
    thread = threading.Thread(target=srv.run, kwargs={"sockets": sockets}, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not srv.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{mcp_port}", f"http://127.0.0.1:{admin_port}"
    srv.should_exit = True
    thread.join(timeout=10)


async def test_mcp_and_admin_on_separate_ports(two_port_server, registry):
    mcp_base, admin_base = two_port_server
    token = registry.create("e2e-two-port", owner_name="o", device_label="d")
    assert len(await _list_tools(mcp_base, token)) == len(EXPECTED_TOOLS)
    async with httpx2.AsyncClient() as http:
        assert (await http.get(f"{mcp_base}/login")).status_code == 401
        assert (await http.get(f"{admin_base}/login")).status_code == 200
        r = await http.post(f"{admin_base}/mcp", headers={"Authorization": f"Bearer {token}"}, json={})
        assert r.status_code in (404, 405)
        r = await http.post(f"{admin_base}/login", data={"password": "correct horse battery staple"})
        assert r.status_code == 303 and "prm_admin=" in r.headers["set-cookie"]
