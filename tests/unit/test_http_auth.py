"""HTTP-level checks of the auth middleware, health check and host validation."""

from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from app import __version__
from app.config import ConfigError
from app.main import create_app
from app.services.database import SCHEMA_VERSION

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
BASE = "http://127.0.0.1:8000"


@pytest.fixture
def app(settings):
    return create_app(settings)


def test_create_app_requires_secret(settings):
    with pytest.raises(ConfigError):
        create_app(replace(settings, token_secret=""))


def test_healthz_is_public(app):
    with TestClient(app, base_url=BASE) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "version": __version__,  # the package version, not a literal that each release has to chase
        "database": "ok",
        "schema_version": SCHEMA_VERSION,
    }  # public endpoint: no provider/key status here (see `python -m app.cli providers status`)


@pytest.mark.parametrize(
    "auth",
    [None, "Bearer", "Bearer ", "Basic dXNlcjpwYXNz", "Bearer prm_wrong", "Token prm_x"],
)
def test_mcp_requires_valid_bearer(app, auth):
    headers = dict(HEADERS)
    if auth is not None:
        headers["Authorization"] = auth
    with TestClient(app, base_url=BASE) as c:
        r = c.post("/mcp", json=INIT, headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert r.json()["error"] == "unauthorized"


def test_unknown_paths_also_require_auth(app):
    with TestClient(app, base_url=BASE) as c:
        assert c.get("/").status_code == 401
        assert c.get("/healthz/../mcp").status_code in (401, 404)


def test_revoked_token_rejected(app, registry):
    token = registry.create("codex", owner_name="tester", device_label="pytest")
    registry.revoke("codex")
    with TestClient(app, base_url=BASE) as c:
        r = c.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_valid_token_initializes(app, registry):
    token = registry.create("desk", owner_name="tester", device_label="pytest")
    with TestClient(app, base_url=BASE) as c:
        r = c.post(
            "/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"}
        )
    assert r.status_code == 200
    assert "mcp-session-id" in r.headers
    assert registry.list()[0].last_seen is not None


def test_unlisted_host_rejected_after_auth(app, registry):
    token = registry.create("desk", owner_name="tester", device_label="pytest")
    with TestClient(app, base_url="http://evil.example:8000") as c:
        r = c.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 421


def test_configured_public_host_accepted(settings, registry):
    app = create_app(replace(settings, allowed_hosts=("mcp.example.com",)))
    token = registry.create("desk", owner_name="tester", device_label="pytest")
    with TestClient(app, base_url="https://mcp.example.com") as c:
        r = c.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 200
