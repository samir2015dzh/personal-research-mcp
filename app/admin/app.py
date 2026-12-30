"""Admin WebUI: provider key entry (round 3, owner 2026-11-14).

Protection (owner ruling 2026-11-14), in layers:
1. Separate listener (ADMIN_PORT). Requests are dispatched by the socket they
   arrived on (app.main), so nothing here is reachable through the MCP port,
   and the MCP bearer tokens grant nothing here. The public route to this port
   goes through the edge reverse proxy with an SSO proxy in front (configured
   at deployment).
2. Own admin password (scrypt hash in ADMIN_PASSWORD_HASH), global login
   throttling, server-side sessions (in memory: a restart logs everyone out)
   in an HttpOnly, SameSite=Strict, Secure cookie.
3. Every POST carries a per-session CSRF token; Host must be in
   ADMIN_ALLOWED_HOSTS and a present Origin must match the Host.
4. Strict security headers (CSP without scripts, no framing, no caching).
5. Trusted-edge SSO (round 10, optional): when ADMIN_EDGE_SSO_SECRET is set, a
   GET carrying `X-Edge-SSO: <secret>` (exact match) and a non-empty
   `Remote-User` gets the same server-side session a password login creates
   (CSRF token included), so a user who passed the SSO proxy does not type the admin
   password again. The edge injects the secret and strips any client-sent copy;
   the admin port is reachable only from the edge and the VM itself. Anything
   short of that -- header missing, wrong, repeated, or an empty user -- falls
   through to the password flow unchanged. It only replaces the password step:
   the Host allowlist, the Origin check and the CSRF token on every POST all
   still apply, and the login throttle neither blocks nor resets it.

What it does:
- set / replace / clear each search provider's API key and base URL. Keys are
  encrypted at rest (app.admin.secrets), applied to the running service
  immediately, never displayed again (only the last 4 characters), and never
  logged. Every change is written to the admin audit log (without values).
- create a client (one device = one token, round 4, owner 2026-11-15). The
  token is stored only as its HMAC (app.services.clients); the plaintext and a
  ready-to-import `mcpServers` install JSON appear exactly once, in the body of
  the POST response -- never in a URL, a redirect target, the session, the
  database, the audit log or the server log. The response is no-store /
  noindex; each create form carries a single-use nonce, so reloading or
  resubmitting the result page creates nothing and shows no token.
  The private-repository grant (round 12) defaults to public repositories only
  (NULL). Choosing "all private repositories" ('*') shows the risk warning right
  under that choice as soon as it is selected (CSS only, no script), and the
  create is refused -- with the warning and the reason at the same spot --
  unless the confirmation box under the warning is ticked.
- change an existing client's GitHub grant (round 13, owner 2026-11-28): one
  collapsed block per client under the status table, same three-way control and
  confirmation rule (widening to '*' only), stored through ClientRegistry.update
  like `client set --github-repos`. Refusals and the saved notice appear inside
  that client's block; each change is audited as old -> new; a form whose grant
  was changed elsewhere since it was opened is refused (409), never applied.
- change an existing client's quotas and revoke its token (0.11.0), in the same
  block: quotas go through ClientRegistry.update like `client set
  --daily-quota / --monthly-quota` (same stale-form refusal as the grant);
  revoking goes through ClientRegistry.revoke like `client revoke`, needs the
  confirmation box next to the button ticked, takes effect on the token's next
  request and cannot be undone. Both are audited with the acting session.
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from app import __version__
from app.admin.passwords import PasswordHashError, verify_password
from app.config import Settings
from app.providers import PROVIDER_NAMES, WEBUI_ONLY_KEYS
from app.services.clients import ClientError
from app.services.container import AppServices

logger = logging.getLogger("app.admin")

COOKIE = "prm_admin"
MAX_FORM_BYTES = 16 * 1024
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 10
MAX_KEY_LENGTH = 512
SECURITY_HEADERS = {
    "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    # not "no-referrer": browsers then send `Origin: null` on form POSTs, which the Origin check refuses
    "referrer-policy": "same-origin",
    "cache-control": "no-store",
    "x-robots-tag": "noindex, nofollow, noarchive",
}
# The one-time token page: belt and braces for old caches / proxies on top of no-store.
ONE_TIME_HEADERS = {
    **SECURITY_HEADERS,
    "cache-control": "no-store, no-cache, must-revalidate, private, max-age=0",
    "pragma": "no-cache",
    "expires": "0",
}


def _one_time_headers(script_nonce: str) -> dict[str, str]:
    """Allow only the per-response nonced copy button script on the one-time token page."""
    return {
        **ONE_TIME_HEADERS,
        "content-security-policy": (
            f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{script_nonce}'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        ),
    }

INSTALL_SERVER_NAME = "personalresearch"  # RikkaHub accepts only letters and digits
INSTALL_TRANSPORT = "streamable_http"
PROVIDER_LABELS = {
    "tavily": "Tavily", "anysearch": "AnySearch", "bocha": "博查 Bocha", "deepseek": "DeepSeek", "exa": "Exa",
}


@dataclass
class Session:
    csrf: str
    expires: float
    # How the session was opened: "password" or "edge-sso" (round 10), and for SSO the Remote-User.
    source: str = "password"
    user: str | None = None
    # Single-use nonce of the "create device" form; rotated on every attempt.
    create_nonce: str = ""
    # The provider whose form was submitted last (round 11): its feedback is shown
    # in its own (opened) block. The redirect URLs stay as they were.
    last_provider: str | None = None
    # Result of the last saved change to a client (grant, quotas, revocation), shown once
    # inside that client's block.
    grant_saved: tuple[str, str] | None = None

    def rotate_create_nonce(self) -> str:
        self.create_nonce = secrets.token_urlsafe(16)
        return self.create_nonce


class SessionStore:
    def __init__(self, ttl: int, clock=time.monotonic):
        self.ttl = ttl
        self.clock = clock
        self._items: dict[str, Session] = {}

    def create(self, source: str = "password", user: str | None = None) -> tuple[str, Session]:
        self._purge()
        sid = secrets.token_urlsafe(32)
        session = Session(csrf=secrets.token_urlsafe(32), expires=self.clock() + self.ttl, source=source, user=user)
        session.rotate_create_nonce()
        self._items[sid] = session
        return sid, session

    def get(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        s = self._items.get(sid)
        if s is None or s.expires <= self.clock():
            self._items.pop(sid, None)
            return None
        return s

    def drop(self, sid: str | None) -> None:
        if sid:
            self._items.pop(sid, None)

    def _purge(self) -> None:
        now = self.clock()
        for k in [k for k, v in self._items.items() if v.expires <= now]:
            del self._items[k]


class LoginThrottle:
    """Global (not per IP: behind the edge reverse proxy every request has the proxy's address)."""

    def __init__(self, max_failures: int = LOGIN_MAX_FAILURES, window: int = LOGIN_WINDOW_SECONDS, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.clock = clock
        self.failures: deque[float] = deque()

    def blocked(self) -> bool:
        now = self.clock()
        while self.failures and self.failures[0] <= now - self.window:
            self.failures.popleft()
        return len(self.failures) >= self.max_failures

    def fail(self) -> None:
        self.failures.append(self.clock())

    def reset(self) -> None:
        self.failures.clear()


EDGE_SSO_HEADER = "x-edge-sso"
EDGE_USER_HEADER = "remote-user"
EDGE_SSO_SOURCE = "edge-sso"
MAX_REMOTE_USER_LENGTH = 128


def edge_sso_user(headers: Any, secret: str) -> str | None:
    """The Remote-User of a request the trusted edge vouches for, else None.

    `headers` is a Starlette Headers object. None (= use the password flow) unless SSO is
    configured, exactly one X-Edge-SSO header equals the secret byte for byte, and exactly one
    Remote-User is present and non-empty. Header values arrive latin-1 decoded; comparing the
    raw bytes keeps "exact match" exact for any secret. A user name with control characters
    or longer than MAX_REMOTE_USER_LENGTH is refused too: it goes into logs and the audit table.
    """
    if not secret:
        return None
    sent = headers.getlist(EDGE_SSO_HEADER)
    users = headers.getlist(EDGE_USER_HEADER)
    if len(sent) != 1 or len(users) != 1:
        return None
    if not secrets.compare_digest(sent[0].encode("latin-1"), secret.encode("utf-8")):
        return None
    # The SSO proxy sends UTF-8; undo Starlette's latin-1 decoding so logs show the real name.
    user = users[0].encode("latin-1").decode("utf-8", errors="replace").strip()
    if not user or len(user) > MAX_REMOTE_USER_LENGTH or any(ord(c) < 32 or ord(c) == 127 for c in user):
        return None
    return user


def host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    host = host.strip().lower()
    for pattern in allowed:
        p = pattern.strip().lower()
        if p.endswith(":*"):
            base = p[:-2]
            if host == base or host.startswith(base + ":"):
                return True
        elif host == p:
            return True
    return False


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def install_json(url: str, token: str) -> str:
    """The `mcpServers` snippet MCP client apps import as-is."""
    return json.dumps(
        {
            "mcpServers": {
                INSTALL_SERVER_NAME: {
                    "type": INSTALL_TRANSPORT,
                    "url": url,
                    "headers": {"Authorization": f"Bearer {token}"},
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )


def _matches_token(sent: str, expected: str) -> bool:
    """Session CSRF / once tokens are ASCII; malformed Unicode is a mismatch, not a 500."""
    return sent.isascii() and secrets.compare_digest(sent, expected)


def _optional_quota(raw: str) -> int | None:
    raw = raw.strip()
    if not raw:
        return None
    if not raw.isdecimal() or len(raw) > 9:
        raise ClientError("quotas must be whole numbers (empty = unlimited)")
    return int(raw)


def build_admin_app(services: AppServices, settings: Settings | None = None) -> Starlette:
    settings = settings or services.settings
    store = services.secrets
    search = services.search
    registry = services.registry
    sessions = SessionStore(settings.admin_session_ttl_seconds)
    throttle = LoginThrottle()
    login_lock = anyio.Lock()
    try:
        from app.admin.passwords import parse_hash

        parse_hash(settings.admin_password_hash)
    except PasswordHashError as exc:
        from app.config import ConfigError

        raise ConfigError(str(exc)) from None

    def peer(request: Request) -> str:
        return request.client.host if request.client else "?"

    def respond(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status_code=status, headers=SECURITY_HEADERS)

    def set_session_cookie(r: Response, sid: str) -> None:
        r.set_cookie(
            COOKIE, sid, max_age=settings.admin_session_ttl_seconds, httponly=True,
            secure=settings.admin_cookie_secure, samesite="strict", path="/",
        )

    def redirect(path: str, cookie: tuple[str, str] | None = None, clear: bool = False) -> Response:
        r = RedirectResponse(path, status_code=303, headers=SECURITY_HEADERS)
        if cookie:
            set_session_cookie(r, cookie[1])
        if clear:
            r.delete_cookie(COOKIE, path="/", secure=settings.admin_cookie_secure, httponly=True, samesite="strict")
        return r

    def check_request(request: Request) -> Response | None:
        if not host_allowed(request.headers.get("host", ""), settings.admin_allowed_hosts):
            logger.warning("admin: rejected Host header from %s", peer(request))
            return PlainTextResponse("host not allowed", status_code=421, headers=SECURITY_HEADERS)
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin != "null":
                try:
                    origin_host = urlsplit(origin).netloc.lower()
                except ValueError:
                    origin_host = ""  # malformed origins are refused like any other mismatch
                if origin_host != request.headers.get("host", "").lower():
                    logger.warning("admin: cross-origin POST refused from %s", peer(request))
                    return PlainTextResponse("cross-origin request refused", status_code=403, headers=SECURITY_HEADERS)
            elif origin == "null":
                return PlainTextResponse("cross-origin request refused", status_code=403, headers=SECURITY_HEADERS)
        return None

    async def form(request: Request) -> dict[str, str]:
        if "application/x-www-form-urlencoded" not in request.headers.get("content-type", ""):
            return {}
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_FORM_BYTES:
                return {}
        try:
            parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True, max_num_fields=20)
        except ValueError:
            return {}  # the same refusal as a body over MAX_FORM_BYTES
        return {k: v[0] for k, v in parsed.items()}

    def current(request: Request) -> tuple[str | None, Session | None]:
        sid = request.cookies.get(COOKIE)
        return sid, sessions.get(sid)

    async def edge_sso_login(request: Request) -> tuple[str, Session] | None:
        """Round 10: open a session for a request the trusted edge vouches for (GET only)."""
        user = edge_sso_user(request.headers, settings.admin_edge_sso_secret)
        if user is None:
            return None
        sid, session = sessions.create(source=EDGE_SSO_SOURCE, user=user)
        who = peer(request)
        await anyio.to_thread.run_sync(lambda: store.audit("login", None, who, f"{EDGE_SSO_SOURCE} · {user}"))
        logger.info("admin: login ok via %s (Remote-User %s, peer %s)", EDGE_SSO_SOURCE, user, who)
        return sid, session

    # ---- pages --------------------------------------------------------------
    async def login_page(request: Request) -> Response:
        if (bad := check_request(request)) is not None:
            return bad
        if current(request)[1] is not None:
            return redirect("/")
        if edge_sso_user(request.headers, settings.admin_edge_sso_secret) is not None:
            return redirect("/")  # the index opens the SSO session (one place, one audit row)
        return respond(_page("登录", _login_form(request.query_params.get("e")), narrow=True))

    async def login(request: Request) -> Response:
        if (bad := check_request(request)) is not None:
            return bad
        if throttle.blocked():
            logger.warning("admin: login throttled (peer %s)", peer(request))
            return respond(_page("登录", _login_form("throttled"), narrow=True), 429)
        data = await form(request)
        password = data.get("password", "")
        # One guess at a time, and the limit is looked at again once it is this
        # guess's turn: checked only before the awaits above, a burst of parallel
        # requests all passed it before the first failure was counted (and each
        # ran a 32 MiB scrypt at once).
        async with login_lock:
            if throttle.blocked():
                logger.warning("admin: login throttled (peer %s)", peer(request))
                return respond(_page("登录", _login_form("throttled"), narrow=True), 429)
            ok = bool(password) and await anyio.to_thread.run_sync(
                verify_password, password, settings.admin_password_hash
            )
            if not ok:
                throttle.fail()
        if not ok:
            await anyio.to_thread.run_sync(lambda: store.audit("login_failed", None, peer(request)))
            logger.warning("admin: login failed (peer %s)", peer(request))
            return redirect("/login?e=bad")
        throttle.reset()
        sid, _ = sessions.create()
        await anyio.to_thread.run_sync(lambda: store.audit("login", None, peer(request)))
        logger.info("admin: login ok (peer %s)", peer(request))
        return redirect("/", cookie=(COOKIE, sid))

    async def logout(request: Request) -> Response:
        if (bad := check_request(request)) is not None:
            return bad
        sid, session = current(request)
        data = await form(request)
        if session is not None and _matches_token(data.get("csrf", ""), session.csrf):
            sessions.drop(sid)
        return redirect("/login", clear=True)

    async def index(request: Request) -> Response:
        if (bad := check_request(request)) is not None:
            return bad
        _, session = current(request)
        if session is None:
            opened = await edge_sso_login(request)
            if opened is None:
                return redirect("/login")
            # Render straight away instead of redirecting: a browser that drops the cookie
            # gets the page (and a fresh session next time), never a redirect loop.
            sid, session = opened
            r = await render_index(session, request.query_params.get("m"))
            set_session_cookie(r, sid)
            return r
        return await render_index(session, request.query_params.get("m"))

    async def render_index(session: Session, msg: str | None, client_error: str | None = None,
                           form_values: dict[str, str] | None = None, status: int = 200,
                           grant_error: str | None = None, grant_edit: dict[str, Any] | None = None) -> Response:
        stored = {s.provider: s for s in await anyio.to_thread.run_sync(store.load_all)}
        audit = await anyio.to_thread.run_sync(store.recent_audit)
        await anyio.to_thread.run_sync(services.rate_limiter.flush)  # show 429s buffered in memory too
        clients = await anyio.to_thread.run_sync(registry.list)
        activity = await anyio.to_thread.run_sync(lambda: services.usage.client_activity(clients))
        if grant_edit is None and session.grant_saved is not None:
            saved_id, saved_text = session.grant_saved  # shown once, in the block where it was made
            grant_edit = {"client_id": saved_id, "ok": saved_text}
        session.grant_saved = None
        card = _client_status_card(activity, clients, session.csrf, grant_edit) + _create_client_card(
            session.csrf, session.create_nonce, client_error, form_values or {}, grant_error)
        body = _settings_body(search, stored, audit, session.csrf, msg, lead=card, focus=session.last_provider,
                              session=session, client_count=len(activity))
        return respond(_page("管理", _with_footer(body)), status)

    async def create_client(request: Request) -> Response:
        if (bad := check_request(request)) is not None:
            return bad
        _, session = current(request)
        if session is None:
            return redirect("/login")
        data = await form(request)
        if not _matches_token(data.get("csrf", ""), session.csrf):
            logger.warning("admin: CSRF token mismatch (peer %s)", peer(request))
            return PlainTextResponse("invalid form token, reload the page", status_code=403, headers=SECURITY_HEADERS)
        nonce_ok = bool(session.create_nonce) and _matches_token(data.get("once", ""), session.create_nonce)
        session.rotate_create_nonce()  # single use, whatever happens next
        values = {k: data.get(k, "").strip() for k in ("client_id", "owner_name", "device_label",
                                                         "daily_quota", "monthly_quota", "github_repos",
                                                         "github_mode")}
        if not nonce_ok:
            # a reload / resubmit of the result page (or a stale tab): never re-create, never re-show
            return await render_index(session, "once", status=409)
        who = peer(request)
        try:
            grant = _grant_rule(values["github_mode"], values["github_repos"])
            if grant == "*" and data.get("confirm_all_repos") != "yes":
                raise _GrantError(ALL_REPOS_UNCONFIRMED)
        except _GrantError as exc:
            values["github_mode"] = _grant_mode(values["github_mode"], values["github_repos"])
            return await render_index(session, None, form_values=values, status=400,
                                      grant_error=str(exc))
        try:
            daily = _optional_quota(values["daily_quota"])
            monthly = _optional_quota(values["monthly_quota"])
            token = await anyio.to_thread.run_sync(
                lambda: registry.create(
                    values["client_id"], owner_name=values["owner_name"], device_label=values["device_label"],
                    daily_quota=daily, monthly_quota=monthly, github_repos=grant,
                )
            )
        except ClientError as exc:
            values["github_mode"] = _grant_mode(values["github_mode"], values["github_repos"])
            return await render_index(session, None, client_error=str(exc), form_values=values, status=400)
        client_id = values["client_id"]
        detail = (f"{client_id} · {values['owner_name']} · {values['device_label']}"
                  f" · GitHub：{_grant_label(grant)}")
        await anyio.to_thread.run_sync(lambda: store.audit("client_created", None, who, detail))
        logger.info("admin: client %s created by %s", client_id, who)
        if grant == "*":
            logger.warning("admin: client %s was granted ALL private GitHub repositories by %s", client_id, who)
        created = await anyio.to_thread.run_sync(lambda: registry.get(client_id))
        script_nonce = secrets.token_urlsafe(16)
        page = _page("设备已创建", _with_footer(_client_created_body(
            client_id, values["owner_name"], values["device_label"], daily, monthly,
            settings.mcp_public_url, token, session.csrf, created.github_repos if created else None,
            session=session, script_nonce=script_nonce,
        )))
        return HTMLResponse(page, headers=_one_time_headers(script_nonce))

    async def change_grant(request: Request) -> Response:
        """Round 13: change an existing client's GitHub grant (same rule and storage as
        `client set --github-repos`). Refusals re-render with that client's block open;
        a saved change redirects back to the block (no resubmit on reload)."""
        if (bad := check_request(request)) is not None:
            return bad
        _, session = current(request)
        if session is None:
            return redirect("/login")
        data = await form(request)
        if not _matches_token(data.get("csrf", ""), session.csrf):
            logger.warning("admin: CSRF token mismatch (peer %s)", peer(request))
            return PlainTextResponse("invalid form token, reload the page", status_code=403, headers=SECURITY_HEADERS)
        client_id = request.path_params["client_id"]
        client = await anyio.to_thread.run_sync(lambda: registry.get(client_id))
        if client is None:
            return PlainTextResponse("unknown client", status_code=404, headers=SECURITY_HEADERS)
        values = {"github_mode": data.get("github_mode", "").strip(), "github_repos": data.get("github_repos", "").strip()}
        old = client.github_repos

        async def refuse(message: str, status: int = 400) -> Response:
            values["github_mode"] = _grant_mode(values["github_mode"], values["github_repos"])
            return await render_index(session, None, status=status,
                                      grant_edit={"client_id": client_id, "values": values, "error": message})

        # The form carries the grant it was opened with: if the CLI or another tab changed it
        # since, do not overwrite blindly -- show the current one and let the admin decide again.
        if data.get("was", "") != (old or ""):
            values.update(github_mode=_grant_mode_of(old), github_repos=_grant_text(old))
            return await refuse(f"这台设备的授权已在别处被改成「{_grant_label(old)}」（CLI 或另一个页面）。"
                                "下面已换成当前值，请核对后重新提交。", status=409)
        try:
            new = _grant_rule(values["github_mode"], values["github_repos"])
        except _GrantError as exc:
            return await refuse(str(exc))
        if new == old:
            values.update(github_mode=_grant_mode_of(old), github_repos=_grant_text(old))
            return await refuse(f"授权范围没有变化（仍为「{_grant_label(old)}」）。")
        if new == "*" and data.get("confirm_all_repos") != "yes":
            return await refuse(ALL_REPOS_UNCONFIRMED)
        try:
            updated = await anyio.to_thread.run_sync(lambda: registry.update(client_id, github_repos=new))
        except ClientError as exc:  # the registry re-validates with the CLI's rules
            return await refuse(str(exc))
        who = peer(request)
        actor = actor_of(session)
        change = f"{_grant_label(old)} → {_grant_label(updated.github_repos)}"
        detail = f"{client_id} · GitHub：{change} · {actor}"
        await anyio.to_thread.run_sync(lambda: store.audit("client_grant_changed", None, who, detail))
        logger.info("admin: client %s GitHub grant changed (%s) by %s", client_id, change, who)
        if updated.github_repos == "*":
            logger.warning("admin: client %s was granted ALL private GitHub repositories by %s", client_id, who)
        session.grant_saved = (client_id, f"已保存：GitHub 授权 {change}")
        return redirect(f"/#{_client_anchor(client_id)}")

    def actor_of(session: Session) -> str:
        return f"SSO {session.user}" if session.source == EDGE_SSO_SOURCE and session.user else "口令会话"

    async def client_form(request: Request) -> Response | tuple[Session, dict[str, str], Any]:
        """The checks every per-client form shares: Host / Origin, a session, the CSRF
        token, a known client. Returns the refusal, or (session, form data, client)."""
        if (bad := check_request(request)) is not None:
            return bad
        _, session = current(request)
        if session is None:
            return redirect("/login")
        data = await form(request)
        if not _matches_token(data.get("csrf", ""), session.csrf):
            logger.warning("admin: CSRF token mismatch (peer %s)", peer(request))
            return PlainTextResponse("invalid form token, reload the page", status_code=403, headers=SECURITY_HEADERS)
        client_id = request.path_params["client_id"]
        client = await anyio.to_thread.run_sync(lambda: registry.get(client_id))
        if client is None:
            return PlainTextResponse("unknown client", status_code=404, headers=SECURITY_HEADERS)
        return session, data, client

    async def change_quota(request: Request) -> Response:
        """Change an existing client's daily / monthly quota (same rule and storage as
        `client set --daily-quota / --monthly-quota`; empty = unlimited)."""
        pre = await client_form(request)
        if isinstance(pre, Response):
            return pre
        session, data, client = pre
        client_id = client.client_id
        values = {k: data.get(k, "").strip() for k in ("daily_quota", "monthly_quota")}
        current_values = {"daily_quota": _quota_text(client.daily_quota),
                          "monthly_quota": _quota_text(client.monthly_quota)}

        async def refuse(message: str, status: int = 400, shown: dict[str, str] | None = None) -> Response:
            return await render_index(session, None, status=status, grant_edit={
                "client_id": client_id, "quota_values": shown or values, "quota_error": message})

        if not client.enabled:
            return await refuse("这枚令牌已吊销，限额不再生效，没有修改。", 409, current_values)
        # Like the grant form: never overwrite a value changed elsewhere since the form was opened.
        if (data.get("was_daily", ""), data.get("was_monthly", "")) != (
                current_values["daily_quota"], current_values["monthly_quota"]):
            return await refuse(f"这台设备的限额已在别处被改成「{_quota_label(client.daily_quota, client.monthly_quota)}」"
                                "（CLI 或另一个页面）。下面已换成当前值，请核对后重新提交。", 409, current_values)
        try:
            daily, monthly = _optional_quota(values["daily_quota"]), _optional_quota(values["monthly_quota"])
        except ClientError:
            return await refuse("限额须为非负整数，留空 = 不限。")
        if (daily, monthly) == (client.daily_quota, client.monthly_quota):
            return await refuse(f"限额没有变化（仍为「{_quota_label(daily, monthly)}」）。")
        try:
            updated = await anyio.to_thread.run_sync(
                lambda: registry.update(client_id, daily_quota=daily, monthly_quota=monthly))
        except ClientError as exc:
            return await refuse(str(exc))
        who = peer(request)
        change = (f"{_quota_label(client.daily_quota, client.monthly_quota)} → "
                  f"{_quota_label(updated.daily_quota, updated.monthly_quota)}")
        detail = f"{client_id} · 限额：{change} · {actor_of(session)}"
        await anyio.to_thread.run_sync(lambda: store.audit("client_quota_changed", None, who, detail))
        logger.info("admin: client %s quota changed (%s) by %s", client_id, change, who)
        session.grant_saved = (client_id, f"已保存：限额 {change}")
        return redirect(f"/#{_client_anchor(client_id)}")

    async def revoke_client(request: Request) -> Response:
        """Revoke an existing client's token (same storage as `client revoke`). The token
        is refused from its next request on; there is no way back but a new device."""
        pre = await client_form(request)
        if isinstance(pre, Response):
            return pre
        session, data, client = pre
        client_id = client.client_id

        async def refuse(message: str, status: int = 400) -> Response:
            return await render_index(session, None, status=status,
                                      grant_edit={"client_id": client_id, "revoke_error": message})

        if data.get("confirm_revoke") != "yes":
            return await refuse(REVOKE_UNCONFIRMED)
        try:
            await anyio.to_thread.run_sync(lambda: registry.revoke(client_id))
        except ClientError:  # revoked meanwhile (CLI or another tab)
            return await refuse("这枚令牌此前已被吊销，无需再次操作。", 409)
        who = peer(request)
        await anyio.to_thread.run_sync(
            lambda: store.audit("client_revoked", None, who, f"{client_id} · {actor_of(session)}"))
        logger.warning("admin: client %s revoked by %s", client_id, who)
        session.grant_saved = (client_id, "已吊销：这枚令牌从下一次请求起失效。")
        return redirect(f"/#{_client_anchor(client_id)}")

    async def update(request: Request) -> Response:
        if (bad := check_request(request)) is not None:
            return bad
        _, session = current(request)
        if session is None:
            return redirect("/login")
        name = request.path_params["provider"]
        if name not in PROVIDER_NAMES:
            return PlainTextResponse("unknown provider", status_code=404, headers=SECURITY_HEADERS)
        data = await form(request)
        if not _matches_token(data.get("csrf", ""), session.csrf):
            logger.warning("admin: CSRF token mismatch (peer %s)", peer(request))
            return PlainTextResponse("invalid form token, reload the page", status_code=403, headers=SECURITY_HEADERS)
        action = data.get("action", "save")
        who = peer(request)
        session.last_provider = name
        if action == "save":
            key = data.get("api_key", "").strip()
            base = data.get("base_url", "").strip()
            if not key and not base:
                return redirect("/?m=nothing")
            if key and (len(key) > MAX_KEY_LENGTH or len(key) < 8 or any(c.isspace() or ord(c) < 32 for c in key)):
                return redirect("/?m=badkey")
            if base:
                try:
                    parts = urlsplit(base)
                    port = parts.port  # also validates non-numeric / out-of-range ports
                except ValueError:
                    return redirect("/?m=badurl")
                if (parts.scheme not in ("https", "http") or not parts.hostname
                        or parts.username is not None or parts.password is not None or parts.query or parts.fragment
                        or port == 0):
                    return redirect("/?m=badurl")
            if key:
                await anyio.to_thread.run_sync(lambda: store.set_key(name, key))
                await anyio.to_thread.run_sync(lambda: store.audit("key_set", name, who))
            if base:
                await anyio.to_thread.run_sync(lambda: store.set_base_url(name, base.rstrip("/")))
                await anyio.to_thread.run_sync(lambda: store.audit("base_url_set", name, who, base.rstrip("/")))
        elif action in ("clear_key", "clear_base_url"):
            what = "key" if action == "clear_key" else "base_url"
            await anyio.to_thread.run_sync(lambda: store.clear(name, what))
            await anyio.to_thread.run_sync(lambda: store.audit(f"{what}_cleared", name, who))
        else:
            return PlainTextResponse("unknown action", status_code=400, headers=SECURITY_HEADERS)
        current_row = await anyio.to_thread.run_sync(lambda: store.get(name))
        search.apply_override(
            name,
            api_key=current_row.api_key if current_row else None,
            base_url=current_row.base_url if current_row else None,
        )
        logger.info("admin: provider %s updated (%s) by %s; key source now %s", name, action, who, search.key_source[name])
        return redirect(f"/?m=saved-{name}")

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok", headers=SECURITY_HEADERS)

    return Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/login", login_page, methods=["GET"]),
            Route("/login", login, methods=["POST"]),
            Route("/logout", logout, methods=["POST"]),
            Route("/providers/{provider}", update, methods=["POST"]),
            Route("/clients", create_client, methods=["POST"]),
            Route("/clients/{client_id}/grant", change_grant, methods=["POST"]),
            Route("/clients/{client_id}/quota", change_quota, methods=["POST"]),
            Route("/clients/{client_id}/revoke", revoke_client, methods=["POST"]),
            Route("/healthz", healthz, methods=["GET"]),
        ]
    )


# ---- HTML (no external resources; scripts forbidden except per-response nonced copy on /clients) ----

STYLE = """
:root {
  color-scheme: light;
  --bg: #f3f5f8;
  --fg: #111827;
  --muted: #5b6678;
  --subtle: #7b8698;
  --card: #ffffff;
  --surface-2: #f8fafc;
  --input-bg: #ffffff;
  --line: #e2e7ef;
  --line-strong: #cbd4e1;
  --accent: #1d4ed8;
  --accent-hover: #1e40af;
  --accent-ring: rgba(29, 78, 216, 0.16);
  --on-accent: #ffffff;
  --ok: #15803d;
  --ok-bg: #ecfdf3;
  --ok-line: #bbf7d0;
  --amber: #b45309;
  --amber-bg: #fffbeb;
  --amber-line: #fde68a;
  --warn: #b91c1c;
  --warn-bg: #fef2f2;
  --warn-line: #fecaca;
  --neutral-bg: #f1f5f9;
  --neutral-fg: #475569;
  --shadow: 0 1px 3px rgba(15, 23, 42, 0.04), 0 1px 2px rgba(15, 23, 42, 0.03);
  --scroll-shadow: rgba(15, 23, 42, 0.10);
  interpolate-size: allow-keywords;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --bg: #0f1217;
    --fg: #e7ecf3;
    --muted: #939eae;
    --subtle: #6e7a8c;
    --card: #171b22;
    --surface-2: #1d232d;
    --input-bg: #13171e;
    --line: #28303d;
    --line-strong: #374254;
    --accent: #689bff;
    --accent-hover: #82adff;
    --accent-ring: rgba(104, 155, 255, 0.22);
    --on-accent: #081120;
    --ok: #4ade80;
    --ok-bg: rgba(34, 197, 94, 0.12);
    --ok-line: rgba(74, 222, 128, 0.28);
    --amber: #fbbf24;
    --amber-bg: rgba(245, 158, 11, 0.12);
    --amber-line: rgba(251, 191, 36, 0.28);
    --warn: #f87171;
    --warn-bg: rgba(239, 68, 68, 0.12);
    --warn-line: rgba(248, 113, 113, 0.28);
    --neutral-bg: #232a36;
    --neutral-fg: #9aa6b8;
    --shadow: 0 2px 8px rgba(0, 0, 0, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.03);
    --scroll-shadow: rgba(0, 0, 0, 0.45);
  }
}
* {
  box-sizing: border-box;
  scrollbar-width: thin;
  scrollbar-color: var(--line-strong) transparent;
}
::-webkit-scrollbar { width: 7px; height: 7px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--line-strong); border-radius: 999px; }
::-webkit-scrollbar-thumb:hover { background: var(--muted); }
::-webkit-scrollbar-corner { background: transparent; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font: 14.5px/1.55 system-ui, -apple-system, "Segoe UI", "PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
}
main { max-width: 980px; margin: 0 auto; padding: 26px 18px 40px; }
main.narrow { max-width: 410px; padding-top: 9vh; }
header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 18px;
}
h1 { font-size: 21px; font-weight: 650; letter-spacing: -0.015em; margin: 0 0 6px; }
p.sub { color: var(--muted); font-size: 13.5px; line-height: 1.55; margin: 0 0 12px; }
.head-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.whoami {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--muted);
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 5px 11px;
  white-space: nowrap;
}
.whoami::before {
  content: "";
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--ok);
}
nav.jumps { display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0 0; }
nav.jumps a {
  font-size: 12.5px;
  color: var(--muted);
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 3px 11px;
  text-decoration: none;
  transition: color 0.15s ease, border-color 0.15s ease, background-color 0.15s ease;
}
nav.jumps a:hover { color: var(--fg); border-color: var(--line-strong); background: var(--surface-2); }
.card {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 12px;
  padding: 18px 20px;
  margin: 0 0 16px;
  box-shadow: var(--shadow);
}
.card-head { margin-bottom: 10px; }
.card-head > .sub { margin-bottom: 0; }
.card-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.card h2 {
  font-size: 16px;
  font-weight: 620;
  margin: 0 0 4px;
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}
.tag, .flag {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  border-radius: 999px;
  padding: 2px 9px;
  border: 1px solid transparent;
  background: var(--neutral-bg);
  color: var(--neutral-fg);
  white-space: nowrap;
}
.tag.on, .flag.ok { background: var(--ok-bg); color: var(--ok); border-color: var(--ok-line); }
.tag.on::before, .flag.ok::before, .flag.warn::before, .flag.err::before {
  content: "";
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.flag.warn { background: var(--amber-bg); color: var(--amber); border-color: var(--amber-line); }
.flag.err { background: var(--warn-bg); color: var(--warn); border-color: var(--warn-line); font-weight: 600; }
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 8px 14px; margin: 4px 0 0; align-items: center; }
dt { color: var(--muted); font-size: 13px; }
dd { margin: 0; overflow-wrap: anywhere; }
dd.copy-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 14px; }
.span-2 { grid-column: 1 / -1; }
label { display: block; font-size: 12.5px; font-weight: 500; color: var(--fg); margin: 0 0 4px; }
label span.hint { font-weight: 400; color: var(--muted); }
input[type=password], input[type=url], input[type=text], textarea {
  width: 100%;
  padding: 8px 11px;
  border: 1px solid var(--line-strong);
  border-radius: 7px;
  background: var(--input-bg);
  color: var(--fg);
  font: inherit;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
textarea {
  background: var(--surface-2);
  font: 13px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  resize: vertical;
  field-sizing: content;
}
input:hover, textarea:hover { border-color: var(--muted); }
input:focus, textarea:focus {
  outline: none;
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-ring);
}
.row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 14px; }
.row .push-right { margin-left: auto; display: flex; gap: 8px; flex-wrap: wrap; }
button, a.button {
  font: inherit;
  font-size: 13.5px;
  font-weight: 500;
  padding: 7px 15px;
  border-radius: 7px;
  border: 1px solid var(--accent);
  background: var(--accent);
  color: var(--on-accent);
  cursor: pointer;
  white-space: nowrap;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease, transform 0.08s ease;
}
button:hover, a.button:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
button:active, a.button:active { transform: translateY(1px); }
button:focus-visible, a.button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
button.ghost, button.secondary {
  background: var(--card);
  border-color: var(--line-strong);
  color: var(--fg);
}
button.ghost:hover, button.secondary:hover { background: var(--surface-2); border-color: var(--muted); }
button.sm { padding: 4px 10px; font-size: 12.5px; }
button.danger { background: transparent; border-color: var(--warn-line); color: var(--warn); }
button.danger:hover { background: var(--warn-bg); border-color: var(--warn); }
button.copied { background: var(--ok-bg) !important; border-color: var(--ok-line) !important; color: var(--ok) !important; }
.msg {
  padding: 9px 12px;
  border-radius: 8px;
  font-size: 13.5px;
  border: 1px solid var(--ok-line);
  background: var(--ok-bg);
  color: var(--ok);
  margin: 0 0 14px;
  animation: msg-in 0.2s ease-out;
}
.msg.err { border-color: var(--warn-line); background: var(--warn-bg); color: var(--warn); }
.msg.amber { border-color: var(--amber-line); background: var(--amber-bg); color: var(--amber); }
.table-wrap {
  margin-top: 10px;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  border: 1px solid var(--line);
  border-radius: 9px;
  background:
    linear-gradient(to right, var(--card) 20%, transparent),
    linear-gradient(to left, var(--card) 20%, transparent),
    radial-gradient(farthest-side at 0 50%, var(--scroll-shadow), transparent),
    radial-gradient(farthest-side at 100% 50%, var(--scroll-shadow), transparent);
  background-position: left center, right center, left center, right center;
  background-repeat: no-repeat;
  background-size: 24px 100%, 24px 100%, 10px 100%, 10px 100%;
  background-attachment: local, local, scroll, scroll;
}
table { width: 100%; border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; }
td, th { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--line); white-space: nowrap; }
th { background: var(--surface-2); color: var(--muted); font-size: 12px; font-weight: 600; }
tr:last-child td { border-bottom: 0; }
tbody tr:hover td { background: var(--surface-2); }
#clients th:nth-child(n+6):nth-child(-n+10),
#clients td:nth-child(n+6):nth-child(-n+10) { text-align: right; }
code {
  font: 12.5px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  background: var(--surface-2);
  border: 1px solid var(--line);
  border-radius: 5px;
  padding: 1px 5px;
  overflow-wrap: anywhere;
}
code.copyable { user-select: all; padding: 3px 8px; }
.fold { border-top: 1px solid var(--line); }
.fold:first-of-type { border-top: 0; margin-top: 6px; }
.fold > summary {
  list-style: none;
  cursor: pointer;
  margin: 2px -8px;
  padding: 9px 8px 9px 26px;
  border-radius: 8px;
  position: relative;
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  align-items: baseline;
  transition: background-color 0.15s ease;
}
.fold > summary:hover { background: var(--surface-2); }
.fold > summary::-webkit-details-marker { display: none; }
.fold > summary::before {
  content: "";
  position: absolute;
  left: 9px;
  top: 16px;
  width: 6px;
  height: 6px;
  border-right: 1.8px solid var(--muted);
  border-bottom: 1.8px solid var(--muted);
  transform: rotate(-45deg);
  transition: transform 0.18s cubic-bezier(0.2, 0, 0, 1), border-color 0.15s ease;
}
.fold[open] > summary::before { transform: rotate(45deg); border-color: var(--accent); }
.fold > summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.fold > summary h2 { font-size: 14.5px; font-weight: 600; margin: 0; min-width: 9.5em; }
.fold-meta {
  color: var(--muted);
  font-size: 12.5px;
  display: flex;
  flex-wrap: wrap;
  gap: 3px 16px;
  min-width: 0;
  flex: 1 1 24em;
  font-variant-numeric: tabular-nums;
}
.fold-meta span { overflow-wrap: anywhere; }
.fold-meta b { font-weight: 500; color: var(--fg); }
.fold::details-content { transition: height 0.2s ease, content-visibility 0.2s ease allow-discrete; overflow: clip; }
.fold-body { padding: 4px 0 12px 18px; }
.fold[open] .fold-panel { animation: fold-in 0.18s ease-out; }
.fold-panel { background: var(--surface-2); border: 1px solid var(--line); border-radius: 10px; padding: 14px 16px; }
.fold .msg { margin: 0 0 10px; }
.grant {
  grid-column: 1 / -1;
  border: 1px solid var(--line);
  background: var(--surface-2);
  border-radius: 9px;
  padding: 10px 12px 12px;
  margin: 2px 0 0;
  min-width: 0;
}
.grant legend { font-size: 12.5px; font-weight: 500; color: var(--fg); padding: 0 4px; margin: 0 0 4px -4px; }
/* Round 13: the real radio stays in the DOM as the label's previous sibling (keyboard,
   form value and the ~ / + rules below), but takes no room in the line, so a narrow
   screen can never wrap a radio away from its label; the dot is the label's ::before. */
.grant { position: relative; }
.grant input[type=radio] {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: 0;
  opacity: 0;
  pointer-events: none;
}
.grant label.opt { position: relative; }
.grant label.opt::before {
  content: "";
  position: absolute;
  left: 10px;
  top: 50%;
  width: 14px;
  height: 14px;
  margin-top: -7px;
  box-sizing: border-box;
  border-radius: 50%;
  border: 1.5px solid var(--line-strong);
  background: var(--card);
}
.grant input[type=radio]:checked + label.opt::before { border-color: var(--accent); background: var(--accent); box-shadow: inset 0 0 0 2.5px var(--card); }
.grant input[type=radio][value=all]:checked + label.opt::before { border-color: var(--amber); background: var(--amber); }
.grant label.opt {
  display: inline-flex;
  align-items: center;
  margin: 4px 8px 4px 0;
  padding: 6px 12px 6px 29px;
  border-radius: 7px;
  border: 1px solid var(--line-strong);
  background: var(--card);
  font-size: 13px;
  font-weight: 500;
  color: var(--fg);
  cursor: pointer;
  vertical-align: middle;
  transition: border-color 0.15s ease, background-color 0.15s ease, color 0.15s ease;
}
.grant label.opt:hover { border-color: var(--muted); }
.grant input[type=radio]:focus-visible + label.opt { outline: 2px solid var(--accent); outline-offset: 2px; }
.grant input[type=radio][value=public]:checked + label.opt,
.grant input[type=radio][value=list]:checked + label.opt { border-color: var(--accent); background: var(--accent-ring); }
.grant input[type=radio][value=all]:checked + label.opt { border-color: var(--amber); background: var(--amber-bg); color: var(--amber); }
.grant-list { display: none; margin-top: 10px; }
.grant input[type=radio][value=list]:checked ~ .grant-list { display: block; animation: fold-in 0.16s ease-out; }
.grant:has(.grant-err) .grant-list { display: block; }
.grant .msg { margin: 10px 0 0; }
.grant-edit { margin-top: 18px; border-top: 1px solid var(--line); padding-top: 14px; }
.grant-edit h3 { font-size: 14px; margin: 0 0 4px; }
.grant-edit .fold-panel .grant { margin: 0; }
.client-quota, .client-revoke { margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--line); }
.client-quota h4, .client-revoke h4 { margin: 0 0 8px; font-size: 13.5px; font-weight: 600; }
.client-revoke .confirm { display: inline-flex; align-items: center; gap: 6px; }
.grant-warn{display:none}.grant input[type=radio][value=all]:checked~.grant-warn{display:block}
.grant input[type=radio][value=all]:checked ~ .grant-warn {
  animation: msg-in 0.18s ease-out;
  border-color: var(--amber-line);
  background: var(--amber-bg);
  color: var(--amber);
}
.grant-warn strong { font-weight: 600; display: block; line-height: 1.5; }
.grant-warn label.confirm {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--fg);
  font-size: 13px;
  font-weight: 600;
  margin: 8px 0 0;
  cursor: pointer;
}
.grant-warn input[type=checkbox] { width: 15px; height: 15px; margin: 0; accent-color: var(--amber); cursor: pointer; }
footer { text-align: center; color: var(--subtle); font-size: 12.5px; margin-top: 22px; }
@keyframes fold-in { from { opacity: 0; transform: translateY(-4px); } to { opacity: 1; transform: translateY(0); } }
@keyframes msg-in { from { opacity: 0; transform: translateY(-3px); } to { opacity: 1; transform: translateY(0); } }
@media (max-width: 640px) {
  main { padding: 18px 12px 32px; }
  .card { padding: 14px; }
  .grid-2 { grid-template-columns: 1fr; }
  input[type=password], input[type=url], input[type=text], textarea { font-size: 16px; }
  .row .push-right { margin-left: 0; width: 100%; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation: none !important; transition: none !important; scroll-behavior: auto !important; }
}
"""

MESSAGES = {
    "nothing": ("没有填写任何内容。", True),
    "badkey": ("Key 格式不对（8–512 个字符，不能含空白）。", True),
    "badurl": ("基址必须是有效的 http(s) URL，不能带用户名、查询参数或片段。", True),
    "once": ("这张新建设备表单已经提交过（或页面已过期），没有再创建设备，令牌也不会再次显示。"
             "如果上次的令牌没保存下来：用 CLI 吊销那台设备后重新创建。", True),
}


# Messages that answer a provider form: shown in that provider's block.
PROVIDER_MESSAGES = ("nothing", "badkey", "badurl")

COPY_SCRIPT = (
    "document.querySelectorAll('[data-copy]').forEach(function(b){"
    "b.addEventListener('click',function(){"
    "var el=document.getElementById(b.getAttribute('data-copy'));if(!el)return;"
    "var t=el.value!==undefined?el.value:el.textContent;"
    "var done=function(){"
    "var o=b.getAttribute('data-label')||b.textContent;b.setAttribute('data-label',o);"
    "b.textContent='✓ 已复制';b.classList.add('copied');clearTimeout(b._t);"
    "b._t=setTimeout(function(){b.textContent=o;b.classList.remove('copied');},1800);"
    "};"
    "var fb=function(){"
    "var a=document.createElement('textarea');a.value=t;a.style.position='fixed';a.style.opacity='0';"
    "document.body.appendChild(a);a.focus();a.select();"
    "try{if(document.execCommand('copy'))done();}finally{document.body.removeChild(a);}"
    "};"
    "if(navigator.clipboard&&navigator.clipboard.writeText){"
    "navigator.clipboard.writeText(t).then(done,fb);}else{fb();}"
    "});});"
)


def _page(title: str, body: str, *, narrow: bool = False) -> str:
    main_cls = ' class="narrow"' if narrow else ""
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<meta name=\"robots\" content=\"noindex\"><title>{_esc(title)} · Research MCP 管理</title>"
        f"<style>{STYLE}</style></head><body><main{main_cls}>{body}</main></body></html>"
    )


def _login_form(error: str | None) -> str:
    msg = ""
    if error == "bad":
        msg = '<div class="msg err">口令不对。</div>'
    elif error == "throttled":
        msg = '<div class="msg err">失败次数过多，请 15 分钟后再试。</div>'
    return (
        '<div class="card">'
        "<h1>Research MCP 管理</h1><p class=\"sub\">供应商 Key 录入与新建设备。</p>" + msg +
        '<form method="post" action="/login"><label for="pw">管理口令</label>'
        '<input id="pw" type="password" name="password" autocomplete="current-password" required autofocus>'
        '<div class="row"><button type="submit" style="width:100%">登录</button></div></form></div>'
    )


def _fold(fold_id: str, summary: str, body: str, *, open_: bool = False) -> str:
    """A collapsible block (round 11): `summary` (HTML) is always visible, `body`
    (HTML) only once opened. Native <details>, so it works without scripts
    (the CSP allows none) and with the keyboard. Reusable for other long
    admin sections; `fold_id` becomes the element id (a link target)."""
    return (
        f'<details class="fold" id="{_esc(fold_id)}"{" open" if open_ else ""}>'
        f'<summary>{summary}</summary><div class="fold-body">{body}</div></details>'
    )


def _session_badge(session: Session | None) -> str:
    if session is None:
        return ""
    if session.source == EDGE_SSO_SOURCE and session.user:
        return (
            f'<span class="whoami" title="经可信边缘 SSO 登录；在此点退出仅清除本应用会话">'
            f"SSO · {_esc(session.user)}</span>"
        )
    return '<span class="whoami">口令会话</span>'


def _settings_body(search: Any, stored: dict[str, Any], audit: list[dict[str, Any]], csrf: str, msg: str | None,
                   lead: str = "", focus: str | None = None, *, session: Session | None = None,
                   client_count: int | None = None) -> str:
    """Providers first, as collapsed blocks (round 11): at 1080p every
    provider's summary row is on the first screen; then `lead` (client status,
    new device) and the audit log."""
    clients_nav = f"客户端状态 ({client_count})" if client_count is not None else "客户端状态"
    out = [
        "<header><div><h1>Research MCP 管理</h1>"
        "<p class=\"sub\">新建设备（一次性安装 JSON）与供应商 Key。在这里录入的 Key 加密存在服务端，优先于 .env，保存后立即生效、无需重启；"
        "Key 保存后不再显示，只显示末 4 位。</p>"
        '<nav class="jumps">'
        '<a href="#providers">供应商 Key</a>'
        f'<a href="#clients">{_esc(clients_nav)}</a>'
        '<a href="#new-client">新建设备</a>'
        '<a href="#audit">最近操作</a>'
        "</nav></div>"
        '<div class="head-actions">' + _session_badge(session) +
        f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{_esc(csrf)}">'
        '<button class="ghost" type="submit">退出</button></form></div></header>'
    ]
    # Feedback on a provider form goes into that provider's block (opened); the rest stays on top.
    saved = msg[6:] if msg and msg.startswith("saved-") and msg[6:] in PROVIDER_NAMES else None
    feedback_for = saved or (focus if msg in PROVIDER_MESSAGES and focus in PROVIDER_NAMES else None)
    if msg and feedback_for is None and msg in MESSAGES:  # e.g. no provider form submitted in this session
        text, err = MESSAGES[msg]
        out.append(f'<div class="msg{" err" if err else ""}">{_esc(text)}</div>')
    folds = []
    for name in PROVIDER_NAMES:
        s = stored.get(name)
        configured = search.providers[name].configured()
        src = {"webui": "管理页", "env": ".env", "none": "未配置"}[search.key_source[name]]
        hint = s.key_hint if s and s.api_key else None
        warn = ""
        webui_only = name in WEBUI_ONLY_KEYS
        fallback_text = "该供应商只认管理页 Key，当前停用" if webui_only else "当前已回落到 .env"
        if s and s.decrypt_failed:
            warn = f'<div class="msg err">库里存的 Key 解不开（MCP_SECRETS_KEY 缺失或已更换），{fallback_text}。请重新录入。</div>'
        if webui_only:
            warn += ('<p class="sub">按需供应商：不在任何默认路由、回退链、主题扇出或默认读取链里，'
                     '只在客户端点名时调用；Key 只能在这里录入（.env 里的不读）。</p>')
        base = search.providers[name].settings.base_url
        base_src = "管理页" if search.base_url_source[name] == "webui" else "配置文件 / .env"
        feedback = ""
        if feedback_for == name:
            if saved:
                feedback = f'<div class="msg">✓ 已保存：{_esc(PROVIDER_LABELS[name])}，已对运行中的服务生效。</div>'
            else:
                text, err = MESSAGES[msg or ""]
                feedback = f'<div class="msg{" err" if err else ""}">{_esc(text)}</div>'
        summary = (
            f'<h2>{_esc(PROVIDER_LABELS[name])}'
            f'<span class="tag{" on" if configured else ""}">{"已配置" if configured else "未配置"}</span></h2>'
            '<span class="fold-meta">'
            f"<span>Key 来源 <b>{_esc(src)}{(' · ' + _esc(hint)) if hint else ''}</b></span>"
            f"<span>API 基址 <code>{_esc(base)}</code>（{_esc(base_src)}）</span>"
            f"<span>最近修改 <b>{_esc(s.updated_at) if s else '—'}</b></span>"
            + ('<span class="flag err">Key 解不开</span>' if s and s.decrypt_failed else "")
            + "</span>"
        )
        danger_btns = (
            (f'<button class="danger" type="submit" name="action" value="clear_key">'
             f'删除管理页 Key（{"删除后停用" if webui_only else "回落 .env"}）</button>'
             if s and (s.api_key or s.decrypt_failed) else "")
            + ('<button class="danger" type="submit" name="action" value="clear_base_url">恢复默认基址</button>'
               if s and s.base_url else "")
        )
        body = (
            '<div class="fold-panel">'
            + feedback + warn
            + f'<form method="post" action="/providers/{name}"><input type="hidden" name="csrf" value="{_esc(csrf)}">'
            '<div class="grid-2">'
            f'<div><label for="k-{name}">新 Key <span class="hint">· 留空 = 不改</span></label>'
            f'<input id="k-{name}" type="password" name="api_key" autocomplete="off" spellcheck="false"></div>'
            f'<div><label for="b-{name}">API 基址 <span class="hint">· 留空 = 不改{"；经网关接入时填网关地址" if name == "tavily" else ""}</span></label>'
            f'<input id="b-{name}" type="url" name="base_url" autocomplete="off" placeholder="{_esc(base)}"></div>'
            "</div>"
            '<div class="row"><button type="submit" name="action" value="save">保存</button>'
            + (f'<span class="push-right">{danger_btns}</span>' if danger_btns else "")
            + "</div></form></div>"
        )
        folds.append(_fold(f"p-{name}", summary, body, open_=feedback_for == name))
    out.append(
        '<section class="card" id="providers"><div class="card-head"><h2>供应商 Key</h2>'
        '<p class="sub">点一家展开编辑；收起时只显示摘要。</p></div>' + "".join(folds) + "</section>"
    )
    out.append(lead)
    rows = "".join(
        f"<tr><td>{_esc(a['created_at'])}</td><td><code>{_esc(a['action'])}</code></td><td>{_esc(a['provider'] or '')}</td>"
        f"<td>{_esc(a['peer'] or '')}</td><td>{_esc(a['detail'] or '')}</td></tr>"
        for a in audit
    )
    out.append(
        '<section class="card" id="audit"><div class="card-head"><h2>最近操作</h2></div>'
        '<div class="table-wrap"><table><thead><tr><th>时间 (UTC)</th><th>操作</th><th>供应商</th>'
        f"<th>来源地址</th><th>说明</th></tr></thead><tbody>{rows or '<tr><td colspan=5>暂无</td></tr>'}</tbody></table></div></section>"
    )
    return "".join(out)


FLAG_LABELS = {
    "ok": ("正常", "ok"),
    "errors": ("近 24 小时错误偏多", "err"),
    "stale": ("7 天未见", "warn"),
    "never_seen": ("从未使用", "warn"),
    "revoked": ("已吊销", ""),
}


def _client_status_card(activity: list[dict[str, Any]], clients: list[Any] | None = None, csrf: str = "",
                        grant_edit: dict[str, Any] | None = None) -> str:
    """Round 6 (adapted §二): every token's last_seen and recent errors, with a flag.
    Round 13: plus each token's GitHub grant, and the blocks that change it."""
    grants = {c.client_id: c.github_repos for c in clients or []}
    rows = []
    for a in sorted(activity, key=lambda r: (r["flag"] == "ok", r["flag"] == "revoked", r["client_id"])):
        label, cls = FLAG_LABELS.get(a["flag"], (a["flag"], ""))
        last = a["last_error"]
        last_text = f'<code>{_esc(f"{last["at"]} · {last["tool"]} · {last["code"]}")}</code>' if last else "—"
        rows.append(
            f'<tr><td><span class="flag {cls}">{_esc(label)}</span></td><td><code>{_esc(a["client_id"])}</code></td>'
            f'<td>{_esc(a["owner_name"] or "")}</td><td>{_esc(a["device_label"] or "")}</td>'
            f'<td class="grant-cell">{_esc(_grant_label(grants.get(a["client_id"])))}</td>'
            f'<td>{_esc(a["last_seen"] or "—")}</td><td>{a["calls_24h"]}</td><td>{a["errors_24h"]}</td>'
            f'<td>{a["rejected_24h"]}</td><td>{a["rate_limited_24h"]}</td><td>{a["errors_7d"]}</td>'
            f"<td>{last_text}</td></tr>"
        )
    return (
        '<section class="card" id="clients"><div class="card-head"><h2>客户端状态</h2>'
        '<p class="sub">每枚令牌最近一次使用与近期错误（时间为 UTC）。「错误」= 工具调用失败；「拒绝」= 超出令牌限额；'
        '「限速」= 超出每令牌请求速率被回 429 的次数。'
        '7 天未用或 24 小时内错误过半 / ≥5 次会标出。</p></div>'
        '<div class="table-wrap"><table><thead><tr><th>状态</th><th>设备 ID</th><th>使用者</th><th>设备</th><th>GitHub 授权</th><th>最近使用</th><th>24h 调用</th>'
        '<th>24h 错误</th><th>24h 拒绝</th><th>24h 限速</th><th>7 天错误</th><th>最近一次错误</th></tr></thead><tbody>'
        + ("".join(rows) or '<tr><td colspan=12>还没有令牌</td></tr>') + "</tbody></table></div>"
        + _grant_edit_section(clients or [], csrf, grant_edit) + "</section>"
    )


def _with_footer(body: str) -> str:
    return body + f'<footer>personal-research-mcp {_esc(__version__)}</footer>'


ALL_REPOS_RISK = (
    "风险：选「全部私人仓」后，这枚令牌可以经服务器的 GitHub 令牌读取它能读到的全部私人仓——"
    "代码、提交、PR、Issue、Release、Wiki 都在内，服务器令牌今后能读到的新仓也自动包含。"
    "设备丢失或令牌泄露时，这些仓会一直暴露到你吊销这枚令牌为止。能用「指定仓库」就不要用全部。"
)
ALL_REPOS_UNCONFIRMED = "选了「全部私人仓」但没有勾选下面的风险确认。请读完风险说明并勾选确认，或改选「指定仓库」/「只读公开仓」。"


class _GrantError(ValueError):
    pass


def _grant_rule(mode: str, text: str) -> str | None:
    """The github_repos rule chosen in the create form (NULL = public repositories only).

    `mode` is the radio choice; an empty mode (a form from before round 12) falls back
    to reading the text field alone, the pre-round-12 behaviour.
    """
    from app.github.service import normalize_repo_rule

    if mode == "public":
        if text and text.lower() not in ("none", "public"):
            raise _GrantError("选了「只读公开仓」却填了仓库范围：要授权指定仓请改选「指定仓库」，否则清空该栏。")
        return None
    if mode == "all":
        return "*"
    if mode not in ("", "list"):
        raise _GrantError("未知的 GitHub 授权选项，请刷新页面后重试。")
    try:
        rule = normalize_repo_rule(text)
    except ValueError as exc:
        raise _GrantError(str(exc)) from None
    if mode == "list" and rule is None:
        raise _GrantError("选了「指定仓库」但没填仓库范围（owner/repo 或 owner/*，逗号分隔）。")
    return rule


def _grant_mode(mode: str, text: str) -> str:
    """The radio to show checked when the form is re-filled after a refusal."""
    if mode in ("public", "list", "all"):
        return mode
    raw = text.strip()
    if raw in ("*", "all"):
        return "all"
    return "list" if raw and raw.lower() not in ("none", "public") else "public"


def _grant_label(rule: str | None) -> str:
    return "只读公开仓" if not rule else ("全部私人仓" if rule == "*" else rule)


def _grant_fieldset(values: dict[str, str], error: str | None, *, prefix: str = "gh", field_id: str = "grant",
                    text_id: str = "c-github_repos", verb: str = "没有创建",
                    public_label: str = "只读公开仓（默认）") -> str:
    """The three-way grant control (round 12), shared by the create form and, since
    round 13, by each existing client's edit form. Element ids carry `prefix` so
    several controls can sit on one page; the CSS keys off classes and radio values."""
    mode = _grant_mode(values.get("github_mode", ""), values.get("github_repos", ""))

    def radio(value: str, label: str) -> str:
        checked = " checked" if mode == value else ""
        return (f'<input type="radio" id="{prefix}-{value}" name="github_mode" value="{value}"{checked}>'
                f'<label class="opt" for="{prefix}-{value}">{_esc(label)}</label>')

    err = f'<div class="msg err grant-err">{_esc(verb)}：{_esc(error)}</div>' if error else ""
    return (
        f'<fieldset class="grant" id="{field_id}"><legend>可读的 GitHub 私人仓</legend>'
        + radio("public", public_label) + radio("list", "指定仓库") + radio("all", "全部私人仓")
        + f'<div class="grant-list"><label for="{text_id}">指定仓库的范围 '
        '<span class="hint">· owner/repo 或 owner/*，逗号分隔</span></label>'
        f'<input id="{text_id}" type="text" name="github_repos" value="{_esc(values.get("github_repos", ""))}" '
        'placeholder="owner/repo, owner/*" autocomplete="off" spellcheck="false"></div>'
        + err
        + f'<div class="msg err grant-warn"><strong>{_esc(ALL_REPOS_RISK)}</strong>'
        '<label class="confirm"><input type="checkbox" name="confirm_all_repos" value="yes"> '
        '我已了解上述风险，确认授予全部私人仓</label></div>'
        "</fieldset>"
    )


def _grant_text(rule: str | None) -> str:
    """The scope box's content for a stored rule ('' unless it is a repository list)."""
    return rule if rule and rule != "*" else ""


def _grant_mode_of(rule: str | None) -> str:
    return "public" if not rule else ("all" if rule == "*" else "list")


def _client_anchor(client_id: str) -> str:
    return f"cg-{client_id}"


REVOKE_UNCONFIRMED = "没有吊销：请先勾选按钮旁的确认框。吊销后这枚令牌立即失效，且不能恢复。"


def _quota_text(value: int | None) -> str:
    """A quota as its form field shows it ('' = unlimited)."""
    return "" if value is None else str(value)


def _quota_label(daily: int | None, monthly: int | None) -> str:
    return f"每日 {'不限' if daily is None else daily} / 每月 {'不限' if monthly is None else monthly}"


def _quota_form(c: Any, csrf: str, anchor: str, mine: dict[str, Any] | None) -> str:
    cid = c.client_id
    values = (mine or {}).get("quota_values") or {"daily_quota": _quota_text(c.daily_quota),
                                                  "monthly_quota": _quota_text(c.monthly_quota)}
    error = (mine or {}).get("quota_error")
    err = f'<div class="msg err quota-err">没有修改：{_esc(error)}</div>' if error else ""

    def box(name: str, label: str) -> str:
        return (f'<div><label for="q-{_esc(cid)}-{name}">{label} <span class="hint">· 留空 = 不限</span></label>'
                f'<input id="q-{_esc(cid)}-{name}" type="text" name="{name}" value="{_esc(values.get(name, ""))}" '
                'inputmode="numeric" pattern="[0-9]*" autocomplete="off" spellcheck="false"></div>')

    return (
        f'<form class="client-quota" method="post" action="/clients/{_esc(cid)}/quota#{_esc(anchor)}" autocomplete="off">'
        f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
        f'<input type="hidden" name="was_daily" value="{_esc(_quota_text(c.daily_quota))}">'
        f'<input type="hidden" name="was_monthly" value="{_esc(_quota_text(c.monthly_quota))}">'
        '<h4>调用限额</h4>' + err
        + '<div class="grid-2">' + box("daily_quota", "每日次数") + box("monthly_quota", "每月次数") + "</div>"
        '<div class="row"><button type="submit">保存限额</button></div></form>'
    )


def _revoke_form(c: Any, csrf: str, anchor: str, mine: dict[str, Any] | None) -> str:
    cid = c.client_id
    error = (mine or {}).get("revoke_error")
    err = f'<div class="msg err revoke-err">{_esc(error)}</div>' if error else ""
    return (
        f'<form class="client-revoke" method="post" action="/clients/{_esc(cid)}/revoke#{_esc(anchor)}" autocomplete="off">'
        f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
        '<h4>吊销令牌</h4>' + err
        + '<p class="sub">设备丢失、令牌泄露或不再使用时吊销。这枚令牌从下一次请求起失效，不能恢复；'
        '要再用这台设备须新建。它已经在跑的研究任务会按预算跑完，但结果取不回。</p>'
        f'<div class="row"><label class="confirm" for="rv-{_esc(cid)}">'
        f'<input id="rv-{_esc(cid)}" type="checkbox" name="confirm_revoke" value="yes" required> '
        '我确认吊销这枚令牌</label>'
        '<span class="push-right"><button type="submit" class="danger">吊销</button></span></div></form>'
    )


def _grant_edit_section(clients: list[Any], csrf: str, edit: dict[str, Any] | None) -> str:
    """Round 13: one collapsed block per existing client to change its GitHub grant.

    `edit` (optional) is the block to open: {"client_id", "values", "error"} after a
    refused change, or {"client_id", "ok"} after a saved one. The form posts back to
    its own block (`#cg-<id>`), and every result -- refusal or success -- is shown
    inside that block, where the change was made."""
    if not clients:
        return ""
    blocks = []
    for c in clients:
        cid = c.client_id
        mine = edit if edit and edit.get("client_id") == cid else None
        values = (mine or {}).get("values") or {"github_mode": _grant_mode_of(c.github_repos),
                                                "github_repos": _grant_text(c.github_repos)}
        ok = (mine or {}).get("ok")
        ok_html = f'<div class="msg grant-ok">{_esc(ok)}</div>' if ok else ""
        anchor = _client_anchor(cid)
        state = '<span class="tag">已吊销</span>' if not c.enabled else ""
        summary = (
            f'<h2><code>{_esc(cid)}</code></h2><span class="fold-meta">'
            f'<span>{_esc(c.owner_name or "")} · {_esc(c.device_label or "")}</span>'
            f'<span>GitHub：<b class="grant-now">{_esc(_grant_label(c.github_repos))}</b></span>'
            f'<span>限额：<b class="quota-now">{_esc(_quota_label(c.daily_quota, c.monthly_quota))}</b></span>'
            f'{state}</span>'
        )
        # Quotas and revocation only make sense for a token that still works.
        if c.enabled:
            more = _quota_form(c, csrf, anchor, mine) + _revoke_form(c, csrf, anchor, mine)
        else:
            # ...but a form from a stale tab can still arrive: its refusal is shown all the same.
            late = (mine or {}).get("quota_error") or (mine or {}).get("revoke_error")
            more = f'<div class="msg err">{_esc(late)}</div>' if late else ""
        body = (
            '<div class="fold-panel">' + ok_html
            + f'<form method="post" action="/clients/{_esc(cid)}/grant#{_esc(anchor)}" autocomplete="off">'
            f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
            f'<input type="hidden" name="was" value="{_esc(c.github_repos or "")}">'
            + _grant_fieldset(values, (mine or {}).get("error"), prefix=f"g-{cid}", field_id=f"grant-{cid}",
                              text_id=f"g-{cid}-repos", verb="没有修改", public_label="只读公开仓")
            + '<div class="row"><button type="submit">保存授权</button></div></form>' + more + "</div>"
        )
        blocks.append(_fold(anchor, summary, body, open_=mine is not None))
    return (
        '<div class="grant-edit" id="client-grants"><h3>管理设备：GitHub 授权、限额与吊销</h3>'
        '<p class="sub">点开某个设备即可修改它可读的 GitHub 私人仓范围，规则与新建设备相同；'
        '改为「全部私人仓」须当场勾选风险确认，收窄或改指定仓库不需要。同一处还可以改调用限额、吊销令牌。'
        '与服务器 CLI <code>client set</code> / <code>client revoke</code> 用同一套校验与存储，'
        '每次修改都记入下方「最近操作」。</p>'
        + "".join(blocks) + "</div>"
    )


def _create_client_card(csrf: str, nonce: str, error: str | None, values: dict[str, str],
                        grant_error: str | None = None) -> str:
    def field(name: str, label: str, hint: str = "", *, required: bool = True, numeric: bool = False,
              span2: bool = False, placeholder: str = "") -> str:
        attrs = " required" if required else ""
        attrs += ' inputmode="numeric" pattern="[0-9]*"' if numeric else ""
        if placeholder:
            attrs += f' placeholder="{_esc(placeholder)}"'
        cls = ' class="span-2"' if span2 else ""
        hint_html = f' <span class="hint">· {_esc(hint)}</span>' if hint else ""
        return (
            f'<div{cls}><label for="c-{name}">{_esc(label)}{hint_html}</label>'
            f'<input id="c-{name}" type="text" name="{name}" value="{_esc(values.get(name, ""))}" '
            f'autocomplete="off" spellcheck="false"{attrs}></div>'
        )

    err = f'<div class="msg err">没有创建：{_esc(error)}</div>' if error else ""
    return (
        '<section class="card" id="new-client"><div class="card-head"><h2>新建设备</h2>'
        '<p class="sub">一台设备 / 一个客户端一枚令牌。创建成功后页面会一次性显示可直接导入的安装 JSON（含令牌明文），'
        '离开或刷新就再也看不到——服务端只存令牌的哈希。</p></div>' + err +
        f'<form method="post" action="/clients" autocomplete="off"><input type="hidden" name="csrf" value="{_esc(csrf)}">'
        f'<input type="hidden" name="once" value="{_esc(nonce)}">'
        '<div class="grid-2">'
        + field("client_id", "设备 ID", "小写字母、数字、. _ -", placeholder="如 phone-alice")
        + field("owner_name", "使用者", "归属人", placeholder="如 alice")
        + field("device_label", "设备说明", "用途或客户端名称", span2=True, placeholder="如 alice 的手机 RikkaHub")
        + field("daily_quota", "每日调用上限", "留空 = 不限", required=False, numeric=True, placeholder="不限")
        + field("monthly_quota", "每月调用上限", "留空 = 不限", required=False, numeric=True, placeholder="不限")
        + _grant_fieldset(values, grant_error)
        + "</div>"
        '<div class="row"><button type="submit">创建并显示安装 JSON</button></div></form></section>'
    )


def _client_created_body(client_id: str, owner: str, device: str, daily: int | None, monthly: int | None,
                         url: str, token: str, csrf: str, github_repos: str | None = None, *,
                         session: Session | None = None, script_nonce: str | None = None) -> str:
    snippet = install_json(url, token)
    quota = f"每日 {daily if daily is not None else '不限'} · 每月 {monthly if monthly is not None else '不限'}"
    quota += f" · GitHub：{_grant_label(github_repos)}"
    script_tag = f'<script nonce="{_esc(script_nonce)}">{COPY_SCRIPT}</script>' if script_nonce else ""
    return (
        "<header><div><h1>设备已创建</h1>"
        f'<p class="sub">{_esc(client_id)} · {_esc(owner)} · {_esc(device)} · {_esc(quota)}</p></div>'
        '<div class="head-actions">' + _session_badge(session) +
        f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{_esc(csrf)}">'
        '<button class="ghost" type="submit">退出</button></form></div></header>'
        '<div class="msg err"><strong>只显示这一次。</strong>令牌明文不在服务端保存，离开、刷新或返回这页后都无法再取回；'
        '丢了只能吊销后重建。请现在复制保存。</div>'
        '<section class="card"><div class="card-head"><h2>安装 JSON</h2>'
        '<p class="sub">两种用法：整段贴给桌面端的模型，让它写进自己的 MCP 配置；或在手机端 App 里用「导入」粘贴。'
        f'服务器名 <code>{INSTALL_SERVER_NAME}</code>、传输 <code>{INSTALL_TRANSPORT}</code> 照写，不要改成带连字符的名字。</p></div>'
        '<div class="card-bar"><label for="install" style="margin:0">一键复制，或在文本框内长按 / 全选复制</label>'
        '<button type="button" class="copy-btn" data-copy="install">复制安装 JSON</button></div>'
        f'<textarea id="install" readonly rows="13" spellcheck="false" wrap="soft">{_esc(snippet)}</textarea>'
        '</section>'
        '<section class="card"><div class="card-head"><h2>分项</h2></div><dl>'
        f'<dt>URL</dt><dd class="copy-row"><code id="cp-url" class="copyable">{_esc(url)}</code>'
        '<button type="button" class="secondary sm copy-btn" data-copy="cp-url">复制</button></dd>'
        f'<dt>请求头</dt><dd class="copy-row"><code id="cp-hdr" class="copyable">Authorization: Bearer {_esc(token)}</code>'
        '<button type="button" class="secondary sm copy-btn" data-copy="cp-hdr">复制</button></dd>'
        f"<dt>传输</dt><dd><code>streamable-http</code></dd></dl></section>"
        '<div class="row"><a class="button" href="/">我已保存，返回管理页</a></div>'
        + script_tag
    )
