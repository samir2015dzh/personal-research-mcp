"""Admin WebUI (round 3): password, sessions, CSRF / Host / Origin checks,
encrypted key storage, live key swap, fallback to .env, port isolation."""

from __future__ import annotations

import dataclasses
import html as _html
import json as _json
import logging
import re

import httpx2
import pytest
from cryptography.fernet import Fernet

from app.admin.app import build_admin_app
from app.admin.passwords import PasswordHashError, hash_password, parse_hash, verify_password
from app.config import ConfigError, load_settings
from app.main import PortDispatcher, create_app
from app.providers.base import SearchRequest
from app.services.container import build_services
from tests.conftest import TEST_KEYS, make_search_config

pytestmark = pytest.mark.anyio

PASSWORD = "correct horse battery staple"
NEW_KEY = "tvly-NEWKEY-from-webui-9876"
ADMIN = "https://admin.test:8001"


@pytest.fixture(scope="module")
def pw_hash() -> str:
    return hash_password(PASSWORD, n=2**14)


@pytest.fixture
def admin_settings(settings, pw_hash):
    return dataclasses.replace(
        settings,
        admin_password_hash=pw_hash,
        secrets_key=Fernet.generate_key().decode(),
        admin_allowed_hosts=("admin.test:*",),
    )


@pytest.fixture
def admin_services(admin_settings, upstream, web, clock):
    return build_services(
        admin_settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
        web_transport=web.transport, resolver=web.resolve,
    )


def client_for(app, base=ADMIN):
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=base, follow_redirects=False)


async def login(c, password=PASSWORD):
    return await c.post("/login", data={"password": password})


def csrf_of(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


async def logged_in(services):
    c = client_for(build_admin_app(services))
    r = await login(c)
    assert r.status_code == 303 and r.headers["location"] == "/"
    page = (await c.get("/")).text
    return c, csrf_of(page)


# ---- passwords & settings --------------------------------------------------------

def test_password_hash_roundtrip_and_validation(pw_hash):
    assert verify_password(PASSWORD, pw_hash) and not verify_password(PASSWORD + "x", pw_hash)
    assert "$" not in pw_hash and pw_hash.startswith("scrypt:16384:8:1:")
    with pytest.raises(PasswordHashError):
        hash_password("short")
    for bad in ("plain", "scrypt:1024:8:1:aaaa:bbbb", "bcrypt:x:y:z:a:b", "scrypt:16384:8:1:!!:??"):
        with pytest.raises(PasswordHashError):
            parse_hash(bad)


def test_admin_settings_validation(pw_hash):
    base = {"MCP_CLIENT_TOKEN_SECRET": "x" * 40}
    assert not load_settings(base).admin_enabled
    with pytest.raises(ConfigError, match="both"):
        load_settings({**base, "ADMIN_PASSWORD_HASH": pw_hash}).validate_for_serving()
    with pytest.raises(ConfigError, match="both"):
        load_settings({**base, "MCP_SECRETS_KEY": Fernet.generate_key().decode()}).validate_for_serving()
    s = load_settings({**base, "ADMIN_PASSWORD_HASH": pw_hash, "MCP_SECRETS_KEY": "k", "ADMIN_PORT": "8000"})
    with pytest.raises(ConfigError, match="differ"):
        s.validate_for_serving()
    s = load_settings({**base, "ADMIN_PASSWORD_HASH": pw_hash, "MCP_SECRETS_KEY": "k",
                       "ADMIN_ALLOWED_HOSTS": "a.example:2100", "ADMIN_COOKIE_SECURE": "false"})
    assert s.admin_enabled and s.admin_port == 8001 and s.admin_allowed_hosts == ("a.example:2100",)
    assert not s.admin_cookie_secure


def test_bad_secrets_key_or_hash_fail_fast(admin_settings, upstream):
    with pytest.raises(ConfigError, match="Fernet"):
        build_services(dataclasses.replace(admin_settings, secrets_key="not-a-key"), search_config=make_search_config())
    services = build_services(admin_settings, search_config=make_search_config())
    services.settings = dataclasses.replace(admin_settings, admin_password_hash="nope")
    with pytest.raises(ConfigError):
        build_admin_app(services)


# ---- authentication -------------------------------------------------------------

async def test_pages_require_login(admin_services):
    c = client_for(build_admin_app(admin_services))
    r = await c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert admin_services.search.key_source["tavily"] == "env"
    r = await c.get("/login")
    assert r.status_code == 200 and 'type="password"' in r.text


async def test_login_cookie_flags_and_audit(admin_services):
    c = client_for(build_admin_app(admin_services))
    r = await login(c, "wrong password here")
    assert r.headers["location"] == "/login?e=bad" and "set-cookie" not in r.headers
    r = await login(c)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie and "path=/" in cookie
    assert [a["action"] for a in admin_services.secrets.recent_audit()] == ["login", "login_failed"]


async def test_security_headers(admin_services):
    c, _ = await logged_in(admin_services)
    r = await c.get("/")
    assert "default-src 'none'" in r.headers["content-security-policy"] and "<script" not in r.text
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    # "no-referrer" would make browsers send `Origin: null` on the forms' POSTs (refused below)
    assert r.headers["referrer-policy"] == "same-origin"


async def test_login_throttle(admin_services):
    c = client_for(build_admin_app(admin_services))
    for _ in range(10):
        await login(c, "wrong password here")
    r = await login(c)  # right password, but throttled
    assert r.status_code == 429 and "set-cookie" not in r.headers


async def test_logout_ends_session(admin_services):
    c, csrf = await logged_in(admin_services)
    await c.post("/logout", data={"csrf": csrf})
    r = await c.get("/")
    assert r.status_code == 303


async def test_host_and_origin_checks(admin_services):
    c, csrf = await logged_in(admin_services)
    r = await c.get("/", headers={"host": "evil.example"})
    assert r.status_code == 421
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": csrf},
                     headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": csrf}, headers={"origin": "null"})
    assert r.status_code == 403
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": "forged"})
    assert r.status_code == 403
    assert admin_services.search.key_source["tavily"] == "env"


# ---- key management -------------------------------------------------------------

async def test_set_key_encrypted_live_and_never_shown(admin_services, upstream, caplog):
    c, csrf = await logged_in(admin_services)
    with caplog.at_level(logging.DEBUG):
        r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "base_url": "", "csrf": csrf,
                                                     "action": "save"}, headers={"origin": ADMIN.rsplit(":", 1)[0] + ":8001"})
    assert r.status_code == 303 and r.headers["location"] == "/?m=saved-tavily"
    page = (await c.get(r.headers["location"])).text
    assert NEW_KEY not in page and "…9876" in page and "管理页" in page
    with admin_services.db.connection() as conn:
        row = dict(conn.execute("SELECT * FROM provider_secrets WHERE provider = 'tavily'").fetchone())
    assert NEW_KEY not in str(row) and row["key_hint"] == "…9876" and row["api_key_enc"].startswith("gAAAA")
    assert admin_services.search.key_source["tavily"] == "webui"
    # the running service uses it immediately
    await admin_services.search.search("general", SearchRequest("q"), allow_fallback=False)
    req = [r for p, _, _, r in upstream.requests if p == "tavily"][-1]
    assert req.headers["authorization"] == f"Bearer {NEW_KEY}"
    # ... and so does the Web Reader (shared provider objects)
    assert admin_services.reader.gateway.providers["tavily"].settings.api_key == NEW_KEY
    assert NEW_KEY not in caplog.text
    audit = admin_services.secrets.recent_audit()
    assert audit[0]["action"] == "key_set" and NEW_KEY not in str(audit)


async def test_clear_key_falls_back_to_env(admin_services):
    c, csrf = await logged_in(admin_services)
    await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": csrf})
    await c.post("/providers/tavily", data={"action": "clear_key", "csrf": csrf})
    assert admin_services.search.providers["tavily"].settings.api_key == TEST_KEYS["TAVILY_API_KEY"]
    assert admin_services.search.key_source["tavily"] == "env"
    assert admin_services.secrets.load_all() == []


async def test_exa_key_only_through_the_webui(admin_services, upstream):
    """Round 8: Exa's key enters only here; deleting it disables Exa (no .env fallback)."""
    page = (await (await logged_in(admin_services))[0].get("/")).text
    assert "<h2>Exa" in page and "按需供应商" in page
    assert not admin_services.search.providers["exa"].configured()
    c, csrf = await logged_in(admin_services)
    await c.post("/providers/exa", data={"api_key": "exa-from-webui-1234", "csrf": csrf, "action": "save"})
    assert admin_services.search.providers["exa"].configured()
    assert admin_services.search.key_source["exa"] == "webui"
    await admin_services.search.search("general", SearchRequest("q"), preferred_provider="exa", allow_fallback=False)
    req = [r for p, _, _, r in upstream.requests if p == "exa"][-1]
    assert req.headers["authorization"] == "Bearer exa-from-webui-1234"
    page = (await c.get("/")).text
    assert "删除管理页 Key（删除后停用）" in page and "exa-from-webui-1234" not in page
    await c.post("/providers/exa", data={"action": "clear_key", "csrf": csrf})
    assert not admin_services.search.providers["exa"].configured()
    assert admin_services.search.key_source["exa"] == "none"


async def test_key_for_provider_missing_in_env(make_services, admin_settings, upstream, web, clock):
    services = build_services(
        admin_settings, search_config=make_search_config(keys={}), transport=upstream.transport, clock=clock,
        web_transport=web.transport, resolver=web.resolve,
    )
    assert not services.search.providers["bocha"].configured()
    c, csrf = await logged_in(services)
    await c.post("/providers/bocha", data={"api_key": "sk-bocha-from-webui", "csrf": csrf})
    assert services.search.providers["bocha"].configured()
    out = await services.search.search("chinese", SearchRequest("个人所得税 专项附加扣除"), allow_fallback=False)
    assert out.attempts[0].ok


async def test_base_url_override(admin_services, upstream):
    upstream.on("tavily.gateway.example", "/api/search", "tavily_search.json")
    c, csrf = await logged_in(admin_services)
    r = await c.post("/providers/tavily", data={"base_url": "https://tavily.gateway.example/api/", "csrf": csrf})
    assert r.headers["location"] == "/?m=saved-tavily"
    await admin_services.search.search("general", SearchRequest("q2"), allow_fallback=False)
    assert upstream.requests[-1][3].url == "https://tavily.gateway.example/api/search"
    assert admin_services.search.base_url_source["tavily"] == "webui"
    await c.post("/providers/tavily", data={"action": "clear_base_url", "csrf": csrf})
    assert admin_services.search.providers["tavily"].settings.base_url == "https://api.tavily.com"


@pytest.mark.parametrize(
    ("data", "msg"),
    [({"api_key": "short"}, "badkey"), ({"api_key": "has space inside key"}, "badkey"),
     ({"base_url": "ftp://x.example"}, "badurl"), ({"base_url": "https://u:p@x.example"}, "badurl"),
     ({"base_url": "https://x.example/#fragment"}, "badurl"),
     ({"base_url": "https://[broken"}, "badurl"),
     ({"base_url": "https://x.example:not-a-port"}, "badurl"),
     ({"base_url": "https://x.example:99999"}, "badurl"),
     ({"base_url": "https://x.example:0"}, "badurl"),
     ({"base_url": "https://:password@x.example"}, "badurl"),
     ({}, "nothing")],
)
async def test_input_validation(admin_services, data, msg):
    c, csrf = await logged_in(admin_services)
    r = await c.post("/providers/tavily", data={**data, "csrf": csrf})
    assert r.headers["location"] == f"/?m={msg}"
    assert admin_services.secrets.load_all() == []


async def test_unknown_provider_and_action(admin_services):
    c, csrf = await logged_in(admin_services)
    assert (await c.post("/providers/google", data={"api_key": NEW_KEY, "csrf": csrf})).status_code == 404
    assert (await c.post("/providers/tavily", data={"action": "drop_db", "csrf": csrf})).status_code == 400


async def test_stored_key_survives_restart_and_wrong_secret_falls_back(admin_settings, admin_services, upstream):
    c, csrf = await logged_in(admin_services)
    await c.post("/providers/deepseek", data={"api_key": "sk-deepseek-webui-1234", "csrf": csrf})
    again = build_services(admin_settings, search_config=make_search_config())
    assert again.search.providers["deepseek"].settings.api_key == "sk-deepseek-webui-1234"
    assert again.search.key_source["deepseek"] == "webui"
    rotated = dataclasses.replace(admin_settings, secrets_key=Fernet.generate_key().decode())
    other = build_services(rotated, search_config=make_search_config())
    assert other.search.providers["deepseek"].settings.api_key == TEST_KEYS["DEEPSEEK_API_KEY"]
    assert other.search.key_source["deepseek"] == "env"
    c2, _ = await logged_in(other)
    assert "解不开" in (await c2.get("/")).text


# ---- port isolation --------------------------------------------------------------

async def test_ports_are_isolated(admin_settings, admin_services):
    app = create_app(admin_settings, admin_services)
    assert isinstance(app, PortDispatcher)
    admin = client_for(app, "https://admin.test:8001")
    assert (await admin.get("/login")).status_code == 200
    assert (await admin.post("/mcp", json={})).status_code in (404, 405)  # no MCP endpoint here
    mcp = client_for(app, "http://127.0.0.1:8000")
    r = await mcp.get("/login")
    assert r.status_code == 401  # MCP port: bearer required, no admin pages
    assert (await mcp.get("/healthz")).status_code == 200


async def test_admin_disabled_without_settings(settings, services):
    app = create_app(settings, services)
    assert not isinstance(app, PortDispatcher)


def test_cli_admin_commands(monkeypatch, capsys):
    from app import cli

    assert cli.main(["admin", "gen-secrets-key"]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("MCP_SECRETS_KEY=")
    Fernet(line.split("=", 1)[1].encode())  # valid key
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["admin", "hash-password"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("ADMIN_PASSWORD_HASH=scrypt:") and verify_password(PASSWORD, out.split("=", 1)[1])
    answers = iter([PASSWORD, PASSWORD + "x"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["admin", "hash-password"]) == 2


# ---- new device + one-time install JSON (round 4) ---------------------------------

def once_of(page: str) -> str:
    return re.search(r'name="once" value="([^"]+)"', page).group(1)


def install_of(page: str) -> dict:
    raw = re.search(r'<textarea id="install"[^>]*>(.*?)</textarea>', page, re.S).group(1)
    return _json.loads(_html.unescape(raw))


DEVICE = {"client_id": "phone-test", "owner_name": "测试员", "device_label": "测试员的测试手机",
          "daily_quota": "", "monthly_quota": "500", "github_repos": ""}


async def new_device_form(c):
    page = (await c.get("/")).text
    return {"csrf": csrf_of(page), "once": once_of(page)}


async def test_create_client_shows_install_json_once(admin_services, caplog):
    c, _ = await logged_in(admin_services)
    form = {**await new_device_form(c), **DEVICE}
    with caplog.at_level(logging.DEBUG):
        r = await c.post("/clients", data=form)
    assert r.status_code == 200
    cfg = install_of(r.text)
    server = cfg["mcpServers"]["personalresearch"]
    assert server["type"] == "streamable_http" and server["url"] == "http://127.0.0.1:8000/mcp"
    token = server["headers"]["Authorization"].removeprefix("Bearer ")
    assert token.startswith("prm_") and len(token) > 40
    # the token works, and is stored only as its HMAC
    client = admin_services.registry.authenticate(token)
    assert client is not None and client.client_id == "phone-test"
    assert (client.owner_name, client.device_label, client.daily_quota, client.monthly_quota) == (
        "测试员", "测试员的测试手机", None, 500)
    with admin_services.db.connection() as conn:
        dump = str([dict(r) for r in conn.execute("SELECT * FROM clients").fetchall()])
        audit_dump = str([dict(r) for r in conn.execute("SELECT * FROM admin_audit").fetchall()])
    assert token not in dump and token not in audit_dump and token not in caplog.text
    assert admin_services.secrets.recent_audit()[0]["action"] == "client_created"
    assert "phone-test" in admin_services.secrets.recent_audit()[0]["detail"]
    # never cacheable / indexable; token not in a URL or redirect
    assert "no-store" in r.headers["cache-control"] and r.headers["pragma"] == "no-cache"
    assert "noindex" in r.headers["x-robots-tag"] and 'name="robots" content="noindex"' in r.text
    assert "location" not in r.headers and token not in str(r.url)
    csp = r.headers["content-security-policy"]
    nonce_match = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", csp)
    assert "default-src 'none'" in csp and nonce_match is not None
    assert re.findall(r"<script[^>]*>", r.text) == [f'<script nonce="{nonce_match.group(1)}">']
    assert 'data-copy="install"' in r.text and "复制安装 JSON" in r.text and "只显示这一次" in r.text



async def test_reload_or_resubmit_never_reshows_or_recreates(admin_services):
    c, _ = await logged_in(admin_services)
    form = {**await new_device_form(c), **DEVICE}
    first = await c.post("/clients", data=form)
    token = install_of(first.text)["mcpServers"]["personalresearch"]["headers"]["Authorization"]
    # browser "reload" of the result page = the same POST again
    again = await c.post("/clients", data=form)
    assert again.status_code == 409 and "已经提交过" in again.text
    assert token not in again.text and 'id="install"' not in again.text
    # ... even with a different device id (stale form / replay): the nonce is single-use
    replay = await c.post("/clients", data={**form, "client_id": "phone-test-2"})
    assert replay.status_code == 409 and admin_services.registry.get("phone-test-2") is None
    # the management page afterwards does not have it either
    index = (await c.get("/")).text
    assert token.removeprefix("Bearer ") not in index
    assert [x.client_id for x in admin_services.registry.list()] == ["phone-test"]


@pytest.mark.parametrize(
    ("override", "fragment"),
    [({"client_id": "Bad ID"}, "client_id must be"), ({"owner_name": ""}, "owner_name is required"),
     ({"device_label": "x" * 65}, "device_label must be"), ({"daily_quota": "-1"}, "whole numbers"),
     ({"daily_quota": "²"}, "whole numbers"),
     ({"monthly_quota": "ten"}, "whole numbers"), ({"github_repos": "not/a/repo"}, "owner/repo")],
)
async def test_create_client_validation(admin_services, override, fragment):
    c, _ = await logged_in(admin_services)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, **override})
    assert r.status_code == 400 and "没有创建" in r.text and _html.escape(fragment) in r.text
    assert 'id="install"' not in r.text and admin_services.registry.list() == []
    # the form is re-filled and carries a fresh nonce, so a corrected submit works
    fixed = await c.post("/clients", data={"csrf": csrf_of(r.text), "once": once_of(r.text), **DEVICE})
    assert fixed.status_code == 200 and admin_services.registry.get("phone-test") is not None


async def test_create_client_duplicate_id(admin_services):
    admin_services.registry.create("phone-test", owner_name="测试员", device_label="旧手机")
    c, _ = await logged_in(admin_services)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE})
    assert r.status_code == 400 and "already exists" in r.text and 'id="install"' not in r.text
    assert admin_services.registry.get("phone-test").device_label == "旧手机"


async def test_create_client_requires_login_csrf_and_same_origin(admin_services):
    anon = client_for(build_admin_app(admin_services))
    r = await anon.post("/clients", data=DEVICE)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    c, _ = await logged_in(admin_services)
    form = await new_device_form(c)
    assert (await c.post("/clients", data={**form, **DEVICE, "csrf": "forged"})).status_code == 403
    r = await c.post("/clients", data={**form, **DEVICE}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert admin_services.registry.list() == []


async def test_install_json_uses_configured_public_url(admin_settings, upstream, web, clock):
    settings = dataclasses.replace(admin_settings, mcp_public_url="https://mcp.example.test/mcp")
    services = build_services(settings, search_config=make_search_config(), transport=upstream.transport,
                              clock=clock, web_transport=web.transport, resolver=web.resolve)
    c, _ = await logged_in(services)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE})
    assert install_of(r.text)["mcpServers"]["personalresearch"]["url"] == "https://mcp.example.test/mcp"


def test_public_url_setting():
    base = {"MCP_CLIENT_TOKEN_SECRET": "x" * 40}
    assert load_settings(base).mcp_public_url == "http://127.0.0.1:8000/mcp"
    assert load_settings({**base, "MCP_PUBLIC_URL": "https://a.example:2100/mcp"}).mcp_public_url == (
        "https://a.example:2100/mcp")
    for bad in ("ftp://a.example/mcp", "https://u:p@a.example/mcp", "not a url", "https://a.example/mcp?x=1"):
        with pytest.raises(ConfigError, match="MCP_PUBLIC_URL"):
            load_settings({**base, "MCP_PUBLIC_URL": bad})


def grant_block(page: str) -> str:
    return re.search(r'<fieldset class="grant" id="grant">(.*?)</fieldset>', page, re.S).group(1)


def checked_mode(page: str) -> str:
    return re.search(r'name="github_mode" value="([a-z]+)" checked', page).group(1)


async def test_github_grant_defaults_to_public_only(admin_services):
    """Round 12: the default grant is NULL (public repositories only)."""
    c, _ = await logged_in(admin_services)
    page = (await c.get("/")).text
    assert checked_mode(page) == "public"
    assert page.count('name="github_mode"') == 3
    form = {**await new_device_form(c), **DEVICE}
    r = await c.post("/clients", data={**form, "github_mode": "public"})
    assert r.status_code == 200 and "GitHub：只读公开仓" in r.text
    assert admin_services.registry.get("phone-test").github_repos is None
    assert "GitHub：只读公开仓" in admin_services.secrets.recent_audit()[0]["detail"]


async def test_all_repos_risk_warning_sits_at_the_choice(admin_services):
    """The warning is part of the grant control itself and appears the moment "all" is
    selected (CSS sibling rule, no script), not after submitting and not elsewhere."""
    from app.admin.app import ALL_REPOS_RISK, STYLE

    c, _ = await logged_in(admin_services)
    page = (await c.get("/")).text
    block = grant_block(page)
    risk = _html.escape(ALL_REPOS_RISK)
    assert page.count(risk) == 1 and risk in block
    # order inside the fieldset: the "all" radio, then (as a later sibling) the warning + its confirm box
    assert block.index('id="gh-all"') < block.index('class="msg err grant-warn"') < block.index(
        'name="confirm_all_repos"')
    # round 13: keyed off the radio value, not an id, so every grant control on the page works
    assert ".grant-warn{display:none}" in STYLE and (
        ".grant input[type=radio][value=all]:checked~.grant-warn{display:block}" in STYLE)
    assert "<script" not in page


async def test_all_repos_refused_until_confirmed_at_the_same_spot(admin_services, caplog):
    c, _ = await logged_in(admin_services)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "github_mode": "all"})
    assert r.status_code == 400 and admin_services.registry.list() == [] and 'id="install"' not in r.text
    block = grant_block(r.text)
    # the refusal is inside the grant control, next to the warning -- not at the top of the card
    assert "没有创建" in block and "没有勾选下面的风险确认" in block
    assert "没有创建" not in r.text.split('<fieldset class="grant"')[0]
    assert checked_mode(r.text) == "all" and 'name="confirm_all_repos" value="yes" checked' not in r.text
    assert _html.escape(DEVICE["device_label"]) in r.text  # the rest of the form is re-filled
    # a ticked box that is not exactly "yes" does not count
    r = await c.post("/clients", data={"csrf": csrf_of(r.text), "once": once_of(r.text), **DEVICE,
                                       "github_mode": "all", "confirm_all_repos": "on"})
    assert r.status_code == 400 and admin_services.registry.list() == []
    with caplog.at_level(logging.WARNING, logger="app.admin"):
        r = await c.post("/clients", data={"csrf": csrf_of(r.text), "once": once_of(r.text), **DEVICE,
                                           "github_mode": "all", "confirm_all_repos": "yes"})
    assert r.status_code == 200 and "GitHub：全部私人仓" in r.text
    assert admin_services.registry.get("phone-test").github_repos == "*"
    assert "GitHub：全部私人仓" in admin_services.secrets.recent_audit()[0]["detail"]
    assert "granted ALL private GitHub repositories" in caplog.text


async def test_legacy_text_all_also_needs_confirmation(admin_services):
    """A form without the radio (an old tab) that types `all` / `*` is held to the same rule."""
    c, _ = await logged_in(admin_services)
    for typed in ("all", "*"):
        r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "github_repos": typed})
        assert r.status_code == 400 and "没有勾选下面的风险确认" in grant_block(r.text)
        assert checked_mode(r.text) == "all" and admin_services.registry.list() == []
    # "list" with `all` typed in the scope box is still everything: same confirmation
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "github_mode": "list",
                                       "github_repos": "all"})
    assert r.status_code == 400 and "没有勾选下面的风险确认" in grant_block(r.text)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "github_repos": "all",
                                       "confirm_all_repos": "yes"})
    assert r.status_code == 200 and admin_services.registry.get("phone-test").github_repos == "*"


async def test_listed_repos_grant(admin_services):
    c, _ = await logged_in(admin_services)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "github_mode": "list",
                                       "github_repos": "Owner/Repo, owner/*"})
    assert r.status_code == 200 and admin_services.registry.get("phone-test").github_repos == "owner/repo,owner/*"
    assert "全部私人仓" not in r.text


@pytest.mark.parametrize(
    ("override", "fragment"),
    [({"github_mode": "list", "github_repos": ""}, "没填仓库范围"),
     ({"github_mode": "list", "github_repos": "not/a/repo"}, "owner/repo"),
     ({"github_mode": "public", "github_repos": "owner/repo"}, "却填了仓库范围"),
     ({"github_mode": "everything"}, "未知的 GitHub 授权选项")],
)
async def test_grant_errors_are_shown_in_the_grant_control(admin_services, override, fragment):
    c, _ = await logged_in(admin_services)
    r = await c.post("/clients", data={**await new_device_form(c), **DEVICE, **override})
    assert r.status_code == 400 and admin_services.registry.list() == []
    assert _html.escape(fragment) in grant_block(r.text)


async def test_client_status_card(admin_services, clock):
    """Round 6 (adapted §二): last_seen and recent errors of every token are visible."""
    reg = admin_services.registry
    reg.create("test-client", owner_name="测试员", device_label="test device")
    reg.create("test-phone", owner_name="测试员", device_label="手机 RikkaHub")
    with admin_services.db.connection() as conn:
        conn.execute("UPDATE clients SET last_seen = '2026-11-14T09:59:00+00:00' WHERE client_id = 'test-client'")
    for _ in range(5):
        uid = admin_services.usage.begin_call("test-client", "read_url")
        with admin_services.db.connection() as conn:
            conn.execute("UPDATE usage SET status = 'error', error_code = 'READ_FAILED' WHERE id = ?", (uid,))
    c, _ = await logged_in(admin_services)
    page = (await c.get("/")).text
    assert "客户端状态" in page and "2026-11-14T09:59:00+00:00" in page
    assert "近 24 小时错误偏多" in page and "read_url · READ_FAILED" in page
    assert "从未使用" in page  # test-phone
    assert "prm_" not in page  # never a token


async def test_client_status_shows_rate_limited_and_admin_port_is_not_limited(admin_services):
    """Round 7: 429s per token are visible in the client status (buffered
    counts are flushed before the page reads them); the admin listener does
    not go through the per-client limit."""
    admin_services.registry.create("test-client", owner_name="测试员", device_label="test device")
    for _ in range(23):
        admin_services.rate_limiter.check("test-client")  # 20 pass, 3 limited (still in memory)
    c, _ = await logged_in(admin_services)
    pages = [await c.get("/") for _ in range(30)]
    assert all(p.status_code == 200 for p in pages)
    page = pages[-1].text
    assert "<th>24h 限速</th>" in page
    row = next(r for r in page.split("<tr>") if "test-client" in r)
    cells = [x.split("</td>")[0] for x in row.split("<td>")[1:]]
    assert cells[8] == "3"  # flag, id, owner, device, last_seen, calls, errors, rejected, rate limited


# ---- trusted-edge SSO (round 10) --------------------------------------------------

SSO_SECRET = "edge-sso-test-secret-0123456789abcdef"
SSO = {"x-edge-sso": SSO_SECRET, "remote-user": "alice"}


@pytest.fixture
def sso_services(admin_settings, upstream, web, clock):
    settings = dataclasses.replace(admin_settings, admin_edge_sso_secret=SSO_SECRET)
    return build_services(
        settings, search_config=make_search_config(), transport=upstream.transport, clock=clock,
        web_transport=web.transport, resolver=web.resolve,
    )


def test_edge_sso_setting():
    base = {"MCP_CLIENT_TOKEN_SECRET": "x" * 40}
    assert load_settings(base).admin_edge_sso_secret == ""
    s = load_settings({**base, "ADMIN_EDGE_SSO_SECRET": f"  {SSO_SECRET}\n"})
    assert s.admin_edge_sso_secret == SSO_SECRET
    assert SSO_SECRET not in repr(s)


async def test_edge_sso_opens_a_session_without_the_password(sso_services, caplog):
    """Acceptance 1: right secret + non-empty Remote-User -> straight into the admin home;
    the session cookie then works on its own, POSTs included (CSRF still enforced)."""
    c = client_for(build_admin_app(sso_services))
    with caplog.at_level(logging.INFO, logger="app.admin"):
        r = await c.get("/", headers=SSO)
    assert r.status_code == 200 and "新建设备" in r.text and 'name="password"' not in r.text
    cookie = r.headers["set-cookie"].lower()
    assert cookie.startswith("prm_admin=")
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie and "path=/" in cookie
    assert r.headers["cache-control"] == "no-store"
    csrf = csrf_of(r.text)
    # the server log tells SSO sessions apart (Remote-User + edge-sso) and never shows the secret
    assert "via edge-sso (Remote-User alice" in caplog.text and SSO_SECRET not in caplog.text
    audit = sso_services.secrets.recent_audit()
    assert [(a["action"], a["detail"]) for a in audit] == [("login", "edge-sso · alice")]

    # later requests: the cookie alone, no edge headers
    page = await c.get("/")
    assert page.status_code == 200 and csrf_of(page.text) == csrf
    assert len(sso_services.secrets.recent_audit()) == 1  # no new session per request
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": "forged"})
    assert r.status_code == 403 and sso_services.search.key_source["tavily"] == "env"
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": csrf})
    assert r.status_code == 303 and r.headers["location"] == "/?m=saved-tavily"
    assert sso_services.search.key_source["tavily"] == "webui"
    # the login page sends a signed-in browser home, as after a password login
    r = await c.get("/login")
    assert r.status_code == 303 and r.headers["location"] == "/"


async def test_edge_sso_login_page_goes_home(sso_services):
    c = client_for(build_admin_app(sso_services))
    r = await c.get("/login", headers=SSO)
    assert r.status_code == 303 and r.headers["location"] == "/" and "set-cookie" not in r.headers
    r = await c.get("/", headers=SSO)
    assert r.status_code == 200 and "set-cookie" in r.headers


@pytest.mark.parametrize("headers", [
    pytest.param({"x-edge-sso": SSO_SECRET + "x", "remote-user": "alice"}, id="wrong-secret"),
    pytest.param({"x-edge-sso": SSO_SECRET[:-1], "remote-user": "alice"}, id="secret-prefix"),
    pytest.param({"x-edge-sso": SSO_SECRET.upper(), "remote-user": "alice"}, id="secret-case"),
    pytest.param({"x-edge-sso": "", "remote-user": "alice"}, id="empty-secret-header"),
    pytest.param({"remote-user": "alice"}, id="no-secret-header"),
    pytest.param({"x-edge-sso": SSO_SECRET}, id="no-remote-user"),
    pytest.param({"x-edge-sso": SSO_SECRET, "remote-user": ""}, id="empty-remote-user"),
    pytest.param({"x-edge-sso": SSO_SECRET, "remote-user": "   "}, id="blank-remote-user"),
    pytest.param({"x-edge-sso": SSO_SECRET, "remote-user": "a\x01b"}, id="control-char-user"),
    pytest.param({"x-edge-sso": SSO_SECRET, "remote-user": "a" * 129}, id="overlong-user"),
    pytest.param({"x-edge-s": SSO_SECRET, "remote-user": "alice"}, id="misspelt-header"),
])
async def test_edge_sso_anything_less_falls_back_to_the_password(sso_services, headers):
    """Acceptance 2: wrong / missing secret or empty Remote-User -> the password form, no error,
    no hint of a difference."""
    c = client_for(build_admin_app(sso_services))
    plain_login = await client_for(build_admin_app(sso_services)).get("/login")
    r = await c.get("/", headers=headers)
    assert r.status_code == 303 and r.headers["location"] == "/login" and "set-cookie" not in r.headers
    r = await c.get("/login", headers=headers)
    assert r.status_code == 200 and 'name="password"' in r.text and "set-cookie" not in r.headers
    assert r.text == plain_login.text
    assert sso_services.secrets.recent_audit() == []
    # and the password still works for that browser
    assert (await login(c)).headers["location"] == "/"


async def test_edge_sso_repeated_headers_are_refused(sso_services):
    """The edge sets each header exactly once; two copies mean someone else added one."""
    app = build_admin_app(sso_services)
    for raw in (
        [(b"x-edge-sso", SSO_SECRET.encode()), (b"x-edge-sso", SSO_SECRET.encode()), (b"remote-user", b"alice")],
        [(b"x-edge-sso", SSO_SECRET.encode()), (b"remote-user", b"alice"), (b"remote-user", b"mallory")],
    ):
        c = client_for(app)
        r = await c.get("/", headers=httpx2.Headers(raw))
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert sso_services.secrets.recent_audit() == []


async def test_edge_sso_utf8_remote_user(sso_services, caplog):
    c = client_for(build_admin_app(sso_services))
    raw = [(b"x-edge-sso", SSO_SECRET.encode()), (b"remote-user", "测试员".encode("utf-8"))]
    with caplog.at_level(logging.INFO, logger="app.admin"):
        r = await c.get("/", headers=httpx2.Headers(raw))
    assert r.status_code == 200 and "Remote-User 测试员" in caplog.text
    assert sso_services.secrets.recent_audit()[0]["detail"] == "edge-sso · 测试员"


async def test_edge_sso_off_when_secret_unset(admin_services):
    """Acceptance 4: no ADMIN_EDGE_SSO_SECRET -> the headers do nothing (an empty header
    cannot match an empty secret either)."""
    assert admin_services.settings.admin_edge_sso_secret == ""
    c = client_for(build_admin_app(admin_services))
    for headers in (SSO, {"x-edge-sso": "", "remote-user": "alice"}):
        r = await c.get("/", headers=headers)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        r = await c.get("/login", headers=headers)
        assert r.status_code == 200 and 'name="password"' in r.text
    assert admin_services.secrets.recent_audit() == []


async def test_edge_sso_keeps_host_origin_and_csrf_checks(sso_services):
    """Nothing else is loosened: Host allowlist, cross-origin refusal, and a POST never
    opens a session by itself (it has no CSRF token to show)."""
    c = client_for(build_admin_app(sso_services))
    r = await c.get("/", headers={**SSO, "host": "wrong.example.com"})
    assert r.status_code == 421 and "set-cookie" not in r.headers
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": "x"}, headers=SSO)
    assert r.status_code == 303 and r.headers["location"] == "/login" and "set-cookie" not in r.headers
    r = await c.post("/clients", data=DEVICE, headers=SSO)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert sso_services.search.key_source["tavily"] == "env" and sso_services.registry.list() == []
    csrf = csrf_of((await c.get("/", headers=SSO)).text)
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": csrf},
                     headers={**SSO, "origin": "https://evil.example"})
    assert r.status_code == 403
    r = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": "forged"}, headers=SSO)
    assert r.status_code == 403
    assert sso_services.search.key_source["tavily"] == "env"


async def test_edge_sso_does_not_touch_the_login_throttle(sso_services):
    """The throttle counts password failures only: SSO is neither blocked by it nor resets it."""
    c = client_for(build_admin_app(sso_services))
    for _ in range(10):
        await login(c, "wrong password here")
    assert (await login(c)).status_code == 429
    r = await client_for(c._transport.app).get("/", headers=SSO)
    assert r.status_code == 200
    assert (await login(c)).status_code == 429  # still throttled after the SSO login


async def test_edge_sso_logout_and_password_flow_unchanged(sso_services):
    """Acceptance 3 (alongside the untouched tests above): password login / logout work as
    before with SSO configured; logout ends an SSO session too."""
    c, csrf = await logged_in(sso_services)
    await c.post("/logout", data={"csrf": csrf})
    assert (await c.get("/")).status_code == 303
    s = client_for(build_admin_app(sso_services))
    csrf = csrf_of((await s.get("/", headers=SSO)).text)
    r = await s.post("/logout", data={"csrf": csrf})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = await s.get("/")  # cookie gone, no edge headers -> login again
    assert r.status_code == 303 and r.headers["location"] == "/login"


# ---- round 11: providers as collapsible blocks ------------------------------------

def _folds(page: str) -> dict[str, tuple[bool, str, str]]:
    """provider -> (open, summary HTML, body HTML) for every provider block."""
    out = {}
    for m in re.finditer(r'<details class="fold" id="p-([a-z]+)"( open)?><summary>(.*?)</summary>'
                         r'<div class="fold-body">(.*?)</div></details>', page, re.S):
        out[m.group(1)] = (bool(m.group(2)), m.group(3), m.group(4))
    return out


async def test_providers_are_collapsed_summaries_at_the_top(admin_services):
    from app.providers import PROVIDER_NAMES

    c, _ = await logged_in(admin_services)
    page = (await c.get("/")).text
    folds = _folds(page)
    assert list(folds) == list(PROVIDER_NAMES) and not any(o for o, _s, _b in folds.values())  # all collapsed
    # The provider list comes before the client status and new-device cards and the audit log.
    assert page.index('id="providers"') < page.index("<h2>客户端状态") < page.index("<h2>新建设备") \
        < page.index("<h2>最近操作")
    _open, summary, body = folds["tavily"]
    # Summary row: name, configured state, key source, base URL, last modified.
    for text in ("<h2>Tavily", "已配置", "Key 来源", ".env", "API 基址", "https://api.tavily.com", "最近修改"):
        assert text in summary
    # The editing area is in the body, unchanged: same endpoint, fields and token.
    assert 'action="/providers/tavily"' in body and 'name="api_key"' in body and 'name="base_url"' in body
    assert 'name="csrf"' in body and 'value="save"' in body
    assert "按需供应商" in folds["exa"][2]


async def test_save_feedback_is_in_the_providers_own_open_block(admin_services):
    c, csrf = await logged_in(admin_services)
    r = await c.post("/providers/bocha", data={"api_key": "sk-bocha-from-webui-5678", "csrf": csrf})
    assert r.headers["location"] == "/?m=saved-bocha"  # redirects unchanged
    folds = _folds((await c.get(r.headers["location"])).text)
    opened = [name for name, (o, _s, _b) in folds.items() if o]
    assert opened == ["bocha"]
    _o, summary, body = folds["bocha"]
    assert "已保存：博查 Bocha" in body and "管理页 · …5678" in summary  # summary refreshed at once
    assert re.search(r"最近修改 <b>\d{4}-\d\d-\d\dT", summary)


async def test_validation_error_is_in_the_submitted_providers_block(admin_services):
    c, csrf = await logged_in(admin_services)
    r = await c.post("/providers/deepseek", data={"api_key": "short", "csrf": csrf})
    assert r.headers["location"] == "/?m=badkey"
    page = (await c.get(r.headers["location"])).text
    folds = _folds(page)
    assert [n for n, (o, _s, _b) in folds.items() if o] == ["deepseek"]
    assert "Key 格式不对" in folds["deepseek"][2] and page.count("Key 格式不对") == 1


async def test_provider_message_without_a_submitted_form_stays_on_top(admin_services):
    c, _ = await logged_in(admin_services)
    page = (await c.get("/?m=badurl")).text
    assert "基址必须是有效的 http(s) URL" in page and not any(o for o, _s, _b in _folds(page).values())
    assert page.index("基址必须是有效的 http(s) URL") < page.index('id="providers"')


def test_fold_helper_is_reusable():
    from app.admin.app import _fold

    closed = _fold("x-1", "<b>title</b>", "<p>body</p>")
    assert closed == ('<details class="fold" id="x-1"><summary><b>title</b></summary>'
                      '<div class="fold-body"><p>body</p></div></details>')
    assert _fold('a"b', "s", "b", open_=True).startswith('<details class="fold" id="a&quot;b" open>')


@pytest.mark.parametrize("path", ["/providers/tavily", "/clients"])
async def test_unicode_csrf_is_refused_without_server_error(admin_services, path):
    c, _ = await logged_in(admin_services)
    response = await c.post(path, data={"csrf": "非 ASCII", "api_key": NEW_KEY, **DEVICE})
    assert response.status_code == 403
    assert admin_services.secrets.load_all() == [] and admin_services.registry.list() == []


async def test_unicode_create_nonce_is_a_replay_refusal(admin_services):
    c, csrf = await logged_in(admin_services)
    response = await c.post("/clients", data={**DEVICE, "csrf": csrf, "once": "非 ASCII"})
    assert response.status_code == 409
    assert admin_services.registry.list() == [] and 'id="install"' not in response.text


async def test_unicode_logout_csrf_does_not_drop_the_session(admin_services):
    c, _ = await logged_in(admin_services)
    sid = c.cookies.get("prm_admin")
    response = await c.post("/logout", data={"csrf": "非 ASCII"})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert (await c.get("/", headers={"cookie": f"prm_admin={sid}"})).status_code == 200


async def test_malformed_origin_is_a_cross_origin_refusal(admin_services):
    c, csrf = await logged_in(admin_services)
    response = await c.post("/providers/tavily", data={"api_key": NEW_KEY, "csrf": csrf},
                            headers={"origin": "https://[broken"})
    assert response.status_code == 403 and admin_services.secrets.load_all() == []


async def test_excess_form_fields_are_refused_without_server_error(admin_services):
    c, csrf = await logged_in(admin_services)
    response = await c.post("/providers/tavily", data={"csrf": csrf, "api_key": NEW_KEY,
                                                      **{f"extra{i}": "x" for i in range(21)}})
    assert response.status_code == 403 and admin_services.secrets.load_all() == []
    anon = client_for(build_admin_app(admin_services))
    response = await anon.post("/login", data={"password": PASSWORD,
                                              **{f"extra{i}": "x" for i in range(21)}})
    assert response.status_code == 303 and response.headers["location"] == "/login?e=bad"


def test_decimal_unicode_quotas_remain_supported():
    from app.admin.app import _optional_quota

    assert _optional_quota("١٢") == 12
    assert _optional_quota("") is None and _optional_quota("0") == 0


async def test_one_time_page_rotates_script_nonce_and_other_pages_stay_script_free(admin_services):
    c, _ = await logged_in(admin_services)
    r1 = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "client_id": "dev-1"})
    r2 = await c.post("/clients", data={**await new_device_form(c), **DEVICE, "client_id": "dev-2"})
    n1 = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", r1.headers["content-security-policy"]).group(1)
    n2 = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", r2.headers["content-security-policy"]).group(1)
    assert n1 != n2
    assert 'data-copy="cp-url"' in r1.text and 'data-copy="cp-hdr"' in r1.text
    home = await c.get("/")
    assert "<script" not in home.text and "script-src" not in home.headers["content-security-policy"]
    anon_login = await client_for(build_admin_app(admin_services)).get("/login")
    assert "<script" not in anon_login.text and "script-src" not in anon_login.headers["content-security-policy"]
    assert '<main class="narrow">' in anon_login.text


async def test_header_session_badge_and_responsive_ui_tokens(sso_services):
    from app.admin.app import STYLE

    assert "color-scheme: light" in STYLE and "color-scheme: dark" in STYLE
    assert "prefers-reduced-motion: reduce" in STYLE
    assert ".grant input[type=radio][value=list]:checked ~ .grant-list" in STYLE
    sso_client = client_for(build_admin_app(sso_services))
    sso_home = (await sso_client.get("/", headers=SSO)).text
    assert "SSO · alice" in sso_home and 'class="table-wrap"' in sso_home
    pw_client, _ = await logged_in(sso_services)
    pw_home = (await pw_client.get("/")).text
    assert "口令会话" in pw_home


# ---- round 13: change an existing client's GitHub grant ---------------------------

PRIVATE = "acme/secret-repo"


def grant_fold(page: str, client_id: str) -> re.Match:
    m = re.search(rf'<details class="fold" id="cg-{re.escape(client_id)}"( open)?><summary>(.*?)</summary>'
                  r'<div class="fold-body">(.*?)</div></details>', page, re.S)
    assert m, f"no grant block for {client_id}"
    return m


def edit_form(page: str, client_id: str) -> dict[str, str]:
    body = grant_fold(page, client_id).group(3)
    return {"csrf": csrf_of(body), "was": _html.unescape(re.search(r'name="was" value="([^"]*)"', body).group(1))}


def can_read_private(services, client_id: str) -> bool:
    from app.github.service import repo_allowed

    return repo_allowed(services.github.repo_rule(client_id), PRIVATE)


def audit_rows(services, action="client_grant_changed"):
    return [a["detail"] for a in services.secrets.recent_audit() if a["action"] == action]


@pytest.fixture
def two_clients(admin_services):
    admin_services.registry.create("phone-a", owner_name="测试员", device_label="手机 A")
    admin_services.registry.create("desk-b", owner_name="测试员", device_label="Desktop B", github_repos="acme/*")
    return admin_services


async def test_clients_table_shows_grants_and_one_closed_block_each(two_clients):
    c, _ = await logged_in(two_clients)
    page = (await c.get("/")).text
    cells = re.findall(r'<td class="grant-cell">(.*?)</td>', page)
    assert sorted(cells) == ["acme/*", "只读公开仓"]
    a, b = grant_fold(page, "phone-a"), grant_fold(page, "desk-b")
    assert a.group(1) is None and b.group(1) is None  # collapsed until clicked
    assert 'value="public" checked' in a.group(3) and 'value="list" checked' in b.group(3)
    assert 'value="acme/*"' in b.group(3) and "GitHub：<b class=\"grant-now\">acme/*</b>" in b.group(2)
    # each block's grant control has its own ids, so the labels toggle the right radios
    assert 'id="g-phone-a-all"' in a.group(3) and 'for="g-phone-a-all"' in a.group(3)
    assert 'id="g-desk-b-all"' in b.group(3) and page.count('id="g-phone-a-all"') == 1
    # the round-12 create form keeps its own ids
    assert 'id="gh-all"' in grant_block(page)


async def test_widening_to_all_needs_the_confirmation_in_place(two_clients, caplog):
    c, _ = await logged_in(two_clients)
    page = (await c.get("/")).text
    form = edit_form(page, "phone-a")
    assert not can_read_private(two_clients, "phone-a")
    r = await c.post("/clients/phone-a/grant", data={**form, "github_mode": "all"})
    assert r.status_code == 400 and two_clients.registry.get("phone-a").github_repos is None
    fold = grant_fold(r.text, "phone-a")
    assert fold.group(1) == " open"  # the result is in the block where the change was made
    assert "没有修改" in fold.group(3) and "没有勾选下面的风险确认" in fold.group(3)
    assert 'value="all" checked' in fold.group(3)
    assert "没有勾选" not in r.text.split('id="cg-phone-a"')[0]  # ... and nowhere before it
    assert grant_fold(r.text, "desk-b").group(1) is None and audit_rows(two_clients) == []
    with caplog.at_level(logging.WARNING, logger="app.admin"):
        r = await c.post("/clients/phone-a/grant",
                         data={**form, "github_mode": "all", "confirm_all_repos": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/#cg-phone-a"
    assert two_clients.registry.get("phone-a").github_repos == "*" and can_read_private(two_clients, "phone-a")
    assert audit_rows(two_clients) == ["phone-a · GitHub：只读公开仓 → 全部私人仓 · 口令会话"]
    assert "granted ALL private GitHub repositories" in caplog.text
    # the success message is shown once, inside that client's (opened) block; the list shows the new range
    page = (await c.get("/")).text
    fold = grant_fold(page, "phone-a")
    assert fold.group(1) == " open" and "已保存：GitHub 授权 只读公开仓 → 全部私人仓" in fold.group(3)
    assert '<td class="grant-cell">全部私人仓</td>' in page
    again = (await c.get("/")).text
    assert "已保存" not in again and grant_fold(again, "phone-a").group(1) is None


async def test_narrowing_and_list_edits_need_no_confirmation(two_clients):
    two_clients.registry.update("phone-a", github_repos="*")
    c, _ = await logged_in(two_clients)
    form = edit_form((await c.get("/")).text, "phone-a")
    assert form["was"] == "*"
    r = await c.post("/clients/phone-a/grant", data={**form, "github_mode": "list", "github_repos": "acme/one"})
    assert r.status_code == 303 and two_clients.registry.get("phone-a").github_repos == "acme/one"
    form = edit_form((await c.get("/")).text, "phone-a")
    r = await c.post("/clients/phone-a/grant", data={**form, "github_mode": "list", "github_repos": "acme/one, acme/two"})
    assert r.status_code == 303 and two_clients.registry.get("phone-a").github_repos == "acme/one,acme/two"
    form = edit_form((await c.get("/")).text, "phone-a")
    r = await c.post("/clients/phone-a/grant", data={**form, "github_mode": "public"})
    assert r.status_code == 303 and two_clients.registry.get("phone-a").github_repos is None
    assert not can_read_private(two_clients, "phone-a")
    assert audit_rows(two_clients) == [  # newest first
        "phone-a · GitHub：acme/one,acme/two → 只读公开仓 · 口令会话",
        "phone-a · GitHub：acme/one → acme/one,acme/two · 口令会话",
        "phone-a · GitHub：全部私人仓 → acme/one · 口令会话",
    ]


async def test_acceptance_path_null_all_null(two_clients):
    """The ticket's acceptance run, at unit level: NULL refused -> '*' allowed -> NULL refused again,
    with one audit row per change naming the old and the new range."""
    c, _ = await logged_in(two_clients)
    assert not can_read_private(two_clients, "phone-a")
    form = edit_form((await c.get("/")).text, "phone-a")
    await c.post("/clients/phone-a/grant", data={**form, "github_mode": "all", "confirm_all_repos": "yes"})
    assert can_read_private(two_clients, "phone-a")
    form = edit_form((await c.get("/")).text, "phone-a")
    await c.post("/clients/phone-a/grant", data={**form, "github_mode": "public"})
    assert not can_read_private(two_clients, "phone-a")
    assert audit_rows(two_clients) == ["phone-a · GitHub：全部私人仓 → 只读公开仓 · 口令会话",
                                       "phone-a · GitHub：只读公开仓 → 全部私人仓 · 口令会话"]


@pytest.mark.parametrize("raw", ["Acme/Repo, acme/*", "acme/repo,acme/repo", "OWNER/x.y-z_1"])
async def test_same_validation_and_storage_as_cli_set(two_clients, raw):
    """`client set --github-repos` goes through ClientRegistry.update; so does the WebUI."""
    two_clients.registry.create("cli-twin", owner_name="x", device_label="y")
    two_clients.registry.update("cli-twin", github_repos=raw)
    c, _ = await logged_in(two_clients)
    form = edit_form((await c.get("/")).text, "phone-a")
    r = await c.post("/clients/phone-a/grant", data={**form, "github_mode": "list", "github_repos": raw})
    assert r.status_code == 303
    assert two_clients.registry.get("phone-a").github_repos == two_clients.registry.get("cli-twin").github_repos


async def test_invalid_scope_gives_the_cli_error_in_place(two_clients):
    from app.services.clients import ClientError

    with pytest.raises(ClientError) as cli_error:
        two_clients.registry.update("desk-b", github_repos="not/a/repo")
    c, _ = await logged_in(two_clients)
    form = edit_form((await c.get("/")).text, "phone-a")
    r = await c.post("/clients/phone-a/grant", data={**form, "github_mode": "list", "github_repos": "not/a/repo"})
    assert r.status_code == 400 and two_clients.registry.get("phone-a").github_repos is None
    fold = grant_fold(r.text, "phone-a")
    assert _html.escape(str(cli_error.value)) in fold.group(3) and 'value="not/a/repo"' in fold.group(3)


@pytest.mark.parametrize(
    ("override", "fragment"),
    [({"github_mode": "list", "github_repos": ""}, "没填仓库范围"),
     ({"github_mode": "public", "github_repos": "acme/x"}, "却填了仓库范围"),
     ({"github_mode": "everything"}, "未知的 GitHub 授权选项"),
     ({"github_mode": "public"}, "授权范围没有变化")],
)
async def test_edit_refusals_are_shown_in_that_block(two_clients, override, fragment):
    c, _ = await logged_in(two_clients)
    form = edit_form((await c.get("/")).text, "phone-a")
    r = await c.post("/clients/phone-a/grant", data={**form, **override})
    assert r.status_code == 400 and two_clients.registry.get("phone-a").github_repos is None
    fold = grant_fold(r.text, "phone-a")
    assert fold.group(1) == " open" and _html.escape(fragment) in fold.group(3)
    assert audit_rows(two_clients) == []


async def test_stale_form_never_overwrites_a_change_made_elsewhere(two_clients):
    c, _ = await logged_in(two_clients)
    form = edit_form((await c.get("/")).text, "desk-b")
    assert form["was"] == "acme/*"
    two_clients.registry.update("desk-b", github_repos="acme/only-this")  # e.g. `client set` on the server
    r = await c.post("/clients/desk-b/grant", data={**form, "github_mode": "all", "confirm_all_repos": "yes"})
    assert r.status_code == 409 and two_clients.registry.get("desk-b").github_repos == "acme/only-this"
    fold = grant_fold(r.text, "desk-b")
    assert "已在别处被改成「acme/only-this」" in fold.group(3)
    assert 'value="list" checked' in fold.group(3) and 'value="acme/only-this"' in fold.group(3)
    assert 'name="was" value="acme/only-this"' in fold.group(3)  # a fresh submit from here works
    r = await c.post("/clients/desk-b/grant", data={**edit_form(r.text, "desk-b"), "github_mode": "public"})
    assert r.status_code == 303 and two_clients.registry.get("desk-b").github_repos is None


async def test_grant_change_requires_login_csrf_origin_and_a_known_client(two_clients):
    anon = client_for(build_admin_app(two_clients))
    r = await anon.post("/clients/phone-a/grant", data={"github_mode": "all", "confirm_all_repos": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    c, _ = await logged_in(two_clients)
    form = edit_form((await c.get("/")).text, "phone-a")
    good = {**form, "github_mode": "all", "confirm_all_repos": "yes"}
    assert (await c.post("/clients/phone-a/grant", data={**good, "csrf": "forged"})).status_code == 403
    r = await c.post("/clients/phone-a/grant", data=good, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert (await c.post("/clients/nobody/grant", data=good)).status_code == 404
    assert two_clients.registry.get("phone-a").github_repos is None and audit_rows(two_clients) == []


async def test_grant_change_audit_names_the_sso_user(sso_services):
    sso_services.registry.create("phone-a", owner_name="测试员", device_label="手机 A")
    c = client_for(build_admin_app(sso_services))
    page = (await c.get("/", headers=SSO)).text
    r = await c.post("/clients/phone-a/grant", data={**edit_form(page, "phone-a"), "github_mode": "list",
                                                     "github_repos": "acme/x"})
    assert r.status_code == 303
    assert audit_rows(sso_services) == ["phone-a · GitHub：只读公开仓 → acme/x · SSO alice"]


async def test_revoked_client_block_is_marked(two_clients):
    two_clients.registry.revoke("desk-b")
    c, _ = await logged_in(two_clients)
    assert "已吊销" in grant_fold((await c.get("/")).text, "desk-b").group(2)


# ---- 0.11.0: change quotas and revoke a token from the client's block -----------------

def quota_form(page: str, client_id: str) -> dict[str, str]:
    body = grant_fold(page, client_id).group(3)
    form = re.search(r'<form class="client-quota".*?</form>', body, re.S).group(0)
    return {"csrf": csrf_of(form),
            "was_daily": re.search(r'name="was_daily" value="([^"]*)"', form).group(1),
            "was_monthly": re.search(r'name="was_monthly" value="([^"]*)"', form).group(1)}


async def test_quota_change_saves_audits_and_shows_in_the_block(two_clients):
    c, _ = await logged_in(two_clients)
    page = (await c.get("/")).text
    assert '限额：<b class="quota-now">每日 不限 / 每月 不限</b>' in grant_fold(page, "phone-a").group(2)
    form = quota_form(page, "phone-a")
    r = await c.post("/clients/phone-a/quota", data={**form, "daily_quota": "50", "monthly_quota": ""})
    assert r.status_code == 303 and r.headers["location"] == "/#cg-phone-a"
    got = two_clients.registry.get("phone-a")
    assert (got.daily_quota, got.monthly_quota) == (50, None)
    assert audit_rows(two_clients, "client_quota_changed") == [
        "phone-a · 限额：每日 不限 / 每月 不限 → 每日 50 / 每月 不限 · 口令会话"]
    page = (await c.get("/")).text
    fold = grant_fold(page, "phone-a")
    assert fold.group(1) and "已保存：限额" in fold.group(3) and "每日 50 / 每月 不限" in fold.group(2)
    assert "已保存：限额" not in (await c.get("/")).text  # shown once
    # the quota is the one the tools enforce (same column the CLI writes)
    assert quota_form(page, "phone-a")["was_daily"] == "50"


@pytest.mark.parametrize(("fields", "status", "fragment"), [
    ({"daily_quota": "-1", "monthly_quota": ""}, 400, "非负整数"),
    ({"daily_quota": "1.5", "monthly_quota": ""}, 400, "非负整数"),
    ({"daily_quota": "", "monthly_quota": "lots"}, 400, "非负整数"),
    ({"daily_quota": "", "monthly_quota": ""}, 400, "限额没有变化"),
])
async def test_quota_change_refusals_stay_in_the_block(two_clients, fields, status, fragment):
    c, _ = await logged_in(two_clients)
    form = quota_form((await c.get("/")).text, "phone-a")
    r = await c.post("/clients/phone-a/quota", data={**form, **fields})
    assert r.status_code == status
    fold = grant_fold(r.text, "phone-a")
    assert fold.group(1) and fragment in fold.group(3) and "quota-err" in fold.group(3)
    assert grant_fold(r.text, "desk-b").group(1) is None
    got = two_clients.registry.get("phone-a")
    assert (got.daily_quota, got.monthly_quota) == (None, None)
    assert audit_rows(two_clients, "client_quota_changed") == []


async def test_quota_form_opened_before_a_cli_change_is_refused(two_clients):
    c, _ = await logged_in(two_clients)
    form = quota_form((await c.get("/")).text, "phone-a")
    two_clients.registry.update("phone-a", daily_quota=7)  # the CLI, meanwhile
    r = await c.post("/clients/phone-a/quota", data={**form, "daily_quota": "500", "monthly_quota": ""})
    assert r.status_code == 409 and "已在别处被改成" in r.text
    assert two_clients.registry.get("phone-a").daily_quota == 7
    assert quota_form(r.text, "phone-a")["was_daily"] == "7"  # the form now carries the current value


async def test_revoke_needs_the_confirmation_then_the_token_stops_working(two_clients):
    token = two_clients.registry.create("tablet-c", owner_name="测试员", device_label="平板 C")
    assert two_clients.registry.authenticate(token) is not None
    c, csrf = await logged_in(two_clients)
    r = await c.post("/clients/tablet-c/revoke", data={"csrf": csrf})
    assert r.status_code == 400
    fold = grant_fold(r.text, "tablet-c")
    assert fold.group(1) and "没有吊销" in fold.group(3)
    assert two_clients.registry.authenticate(token) is not None and audit_rows(two_clients, "client_revoked") == []

    r = await c.post("/clients/tablet-c/revoke", data={"csrf": csrf, "confirm_revoke": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/#cg-tablet-c"
    assert two_clients.registry.authenticate(token) is None
    assert not two_clients.registry.get("tablet-c").enabled
    assert audit_rows(two_clients, "client_revoked") == ["tablet-c · 口令会话"]
    page = (await c.get("/")).text
    fold = grant_fold(page, "tablet-c")
    assert fold.group(1) and "已吊销：这枚令牌从下一次请求起失效" in fold.group(3)
    # a revoked token has nothing left to revoke or meter: those two forms are gone, others keep theirs
    assert "client-revoke" not in fold.group(3) and "client-quota" not in fold.group(3)
    assert "client-revoke" in grant_fold(page, "phone-a").group(3)
    # revoking again (a stale tab) changes nothing and says so
    r = await c.post("/clients/tablet-c/revoke", data={"csrf": csrf, "confirm_revoke": "yes"})
    assert r.status_code == 409 and "此前已被吊销" in r.text
    assert audit_rows(two_clients, "client_revoked") == ["tablet-c · 口令会话"]
    r = await c.post("/clients/tablet-c/quota", data={"csrf": csrf, "was_daily": "", "was_monthly": "",
                                                       "daily_quota": "5", "monthly_quota": ""})
    assert r.status_code == 409 and two_clients.registry.get("tablet-c").daily_quota is None


@pytest.mark.parametrize("action", ["quota", "revoke"])
async def test_quota_and_revoke_require_login_csrf_origin_and_a_known_client(two_clients, action):
    good = {"confirm_revoke": "yes", "was_daily": "", "was_monthly": "", "daily_quota": "9", "monthly_quota": ""}
    anon = client_for(build_admin_app(two_clients))
    r = await anon.post(f"/clients/phone-a/{action}", data=good)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    c, csrf = await logged_in(two_clients)
    assert (await c.post(f"/clients/phone-a/{action}", data={**good, "csrf": "forged"})).status_code == 403
    r = await c.post(f"/clients/phone-a/{action}", data={**good, "csrf": csrf}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert (await c.post(f"/clients/nobody/{action}", data={**good, "csrf": csrf})).status_code == 404
    got = two_clients.registry.get("phone-a")
    assert got.enabled and got.daily_quota is None


async def test_revoke_audit_names_the_sso_user(sso_services):
    sso_services.registry.create("phone-a", owner_name="测试员", device_label="手机 A")
    c = client_for(build_admin_app(sso_services))
    page = (await c.get("/", headers=SSO)).text
    r = await c.post("/clients/phone-a/revoke", data={"csrf": csrf_of(page), "confirm_revoke": "yes"})
    assert r.status_code == 303
    assert audit_rows(sso_services, "client_revoked") == ["phone-a · SSO alice"]


# ---- 0.12.0 --------------------------------------------------------------------------------

async def test_login_throttle_holds_against_a_parallel_burst(admin_services, monkeypatch):
    """The limit was checked before the awaits and the failure counted after
    them: 60 parallel guesses were all verified (10 allowed), and the right
    password hidden in such a burst logged in."""
    import anyio

    import app.admin.app as mod

    verified = []
    real = mod.verify_password

    def counting(password, stored):
        verified.append(password)
        return real(password, stored)

    monkeypatch.setattr(mod, "verify_password", counting)
    c = client_for(build_admin_app(admin_services))
    statuses, cookies = [], []

    async def one(i):
        r = await login(c, PASSWORD if i == 39 else f"wrong guess number {i}")
        statuses.append(r.status_code)
        if "set-cookie" in r.headers:
            cookies.append(i)

    async with anyio.create_task_group() as tg:
        for i in range(40):
            tg.start_soon(one, i)
    assert len(verified) == 10 and statuses.count(429) == 30 and not cookies
