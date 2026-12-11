"""Bearer-token authentication as a plain ASGI middleware.

Every HTTP request except the public health check must carry
`Authorization: Bearer <client token>`. Unknown, malformed and revoked tokens
all get the same 401 so the response does not reveal which case applied.
The authenticated client id is placed in `scope["state"]["client_id"]` for
logging. Tokens are never logged.
"""

from __future__ import annotations

import json
import logging

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send

from app.services.clients import ClientRegistry

logger = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({"/healthz"})


def _extract_bearer(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            try:
                text = value.decode("latin-1").strip()
            except UnicodeDecodeError:  # pragma: no cover - latin-1 never fails
                return None
            scheme, _, credentials = text.partition(" ")
            if scheme.lower() != "bearer":
                return None
            return credentials.strip() or None
    return None


class BearerAuthMiddleware:
    def __init__(self, app: ASGIApp, registry: ClientRegistry):
        self.app = app
        self.registry = registry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        token = _extract_bearer(scope)
        client = None
        if token is not None:
            client = await anyio.to_thread.run_sync(self.registry.authenticate, token)
        if client is None:
            peer = scope.get("client") or ("?", 0)
            logger.warning(
                "auth rejected: path=%s peer=%s reason=%s",
                scope.get("path"),
                peer[0],
                "missing_or_malformed" if token is None else "invalid_or_revoked",
            )
            await _unauthorized(send)
            return

        scope.setdefault("state", {})["client_id"] = client.client_id
        await self.app(scope, receive, send)


async def _unauthorized(send: Send) -> None:
    body = json.dumps(
        {"error": "unauthorized", "message": "missing, invalid or revoked bearer token"}
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="personal-research-mcp"'),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
