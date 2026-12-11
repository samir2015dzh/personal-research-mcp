"""Round 6 (M6) security review, as executable checks: the unauthenticated
surface, the two listeners and their bindings, the container, and that the
SSRF regression suite is still in place. (Per-client rate limiting: see the
round-6 delivery record -- the app has per-token day / month quotas, no
per-minute limit; reverse-proxy-side limits are deployment configuration.)"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import httpx2
import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from app.admin.passwords import hash_password
from app.main import create_app
from tests.conftest import make_search_config

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[2]
MCP = "http://127.0.0.1:8000"


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE", "PUT"])
@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/", "/login", "/clients", "/providers/tavily", "/admin",
                                  "/healthz/../mcp", "/MCP", "/docs", "/openapi.json", "/.env"])
def test_unauthenticated_requests_get_401_everywhere_but_healthz(app, method, path):
    with TestClient(app, base_url=MCP) as c:
        r = c.request(method, path)
    assert r.status_code == 401, (method, path, r.status_code)
    assert "prm_" not in r.text and "Traceback" not in r.text


def test_healthz_says_nothing_sensitive(app):
    with TestClient(app, base_url=MCP) as c:
        body = c.get("/healthz").json()
    assert set(body) == {"status", "version", "database", "schema_version"}


async def test_listeners_are_separated_by_socket_port(settings, upstream, web, clock):
    """Admin routes never answer on 8000, MCP never on 8001 (dispatch by the
    socket's own port, not by any header)."""
    s = dataclasses.replace(settings, admin_password_hash=hash_password("correct horse battery", n=2**14),
                            secrets_key=Fernet.generate_key().decode(), admin_allowed_hosts=("admin.test:*",))
    from app.services.container import build_services

    services = build_services(s, search_config=make_search_config(), transport=upstream.transport, clock=clock,
                              web_transport=web.transport, resolver=web.resolve)
    app = create_app(s, services=services)

    async def get(port: int, path: str, host: str) -> httpx2.Response:
        transport = httpx2.ASGITransport(app=app, client=("10.20.30.9", 5555))
        async with httpx2.AsyncClient(transport=transport, base_url=f"http://{host}:{port}") as c:
            # ASGITransport derives scope["server"] from the URL: the port is the socket port here.
            return await c.get(path)

    assert (await get(8000, "/login", "admin.test")).status_code == 401  # admin page not on the MCP port
    assert (await get(8001, "/login", "admin.test")).status_code == 200
    assert (await get(8001, "/mcp", "admin.test")).status_code == 404  # MCP not on the admin port
    assert (await get(8001, "/healthz", "admin.test")).status_code == 200


def _compose() -> str:
    return (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def test_compose_binds_only_loopback_and_the_lan_address():
    ports = re.findall(r'^\s*-\s*"([^"]+:\d+:\d+)"\s*$', _compose(), re.MULTILINE)
    assert len(ports) == 4
    for mapping in ports:
        host = mapping.rsplit(":", 2)[0]
        assert host == "127.0.0.1" or host.startswith("${LAN_BIND_IP:?"), mapping
    assert "0.0.0.0:" not in _compose()
    assert sorted(m.rsplit(":", 1)[1] for m in ports) == ["8000", "8000", "8001", "8001"]


def test_compose_caps_container_logs_and_memory():
    text = _compose()
    assert re.search(r"logging:\s*\n\s*driver: json-file\s*\n\s*options:\s*\n\s*max-size: \"10m\"\s*\n\s*"
                     r"max-file: \"5\"", text)
    assert "mem_limit: 2g" in text


def test_container_runs_as_non_root_without_secrets():
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^USER prm$", docker, re.MULTILINE)
    assert not re.search(r"(?i)(api_key|token|secret|password)\s*=", docker)
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert {".env", ".env.*", "data", "logs"} <= set(ignore)


def test_env_example_has_no_values_for_secrets():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ("TAVILY_API_KEY", "ANYSEARCH_API_KEY", "BOCHA_API_KEY", "DEEPSEEK_API_KEY", "GITHUB_TOKEN",
                 "ADMIN_PASSWORD_HASH", "MCP_SECRETS_KEY", "OUTBOUND_PROXY"):
        assert re.search(rf"^{name}=$", text, re.MULTILINE), name


def test_ssrf_regression_suite_is_in_place():
    """The SSRF cases live in test_url_security.py / test_reader.py; this guards
    against them being dropped. (They run in the same suite.)"""
    sec = (ROOT / "tests/unit/test_url_security.py").read_text(encoding="utf-8")
    reader = (ROOT / "tests/unit/test_reader.py").read_text(encoding="utf-8")
    for needle in ("169.254.169.254", "127.0.0.1", "::1", "10.", "192.168.", "rebinding"):
        assert needle in sec + reader, needle
    for case in ("test_redirect_into_private_space_blocked", "test_dns_rebinding_answer_blocked_before_any_request",
                 "test_read_url_tool_blocked_url"):
        assert f"def {case}" in reader, case
