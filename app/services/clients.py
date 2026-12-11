"""Client registry: issue, look up and revoke per-client bearer tokens.

Tokens are random (256 bits) and shown exactly once at creation. Only an
HMAC-SHA256 of the token, keyed with MCP_CLIENT_TOKEN_SECRET, is stored, so a
leaked database alone does not yield usable tokens. Changing the secret
invalidates every issued token.

Since schema v2 every token belongs to a person (`owner_name`) and a device or
client app (`device_label`) -- one token per device -- and can carry daily /
monthly call quotas (NULL = unlimited).

Since schema v4 a client can be granted private GitHub repositories
(`github_repos`: NULL = public repositories only, '*' = everything the
server's GITHUB_TOKEN can read, or `owner/repo,owner/*`; plan-original 5.8).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.services.database import Database, utcnow

TOKEN_PREFIX = "prm_"
CLIENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_LABEL_LENGTH = 64

# Sentinel for "leave this field unchanged" in update().
UNCHANGED = object()


class ClientError(ValueError):
    pass


@dataclass(frozen=True)
class Client:
    client_id: str
    enabled: bool
    permission_scope: str
    note: str | None
    created_at: str
    last_seen: str | None
    revoked_at: str | None
    owner_name: str | None = None
    device_label: str | None = None
    daily_quota: int | None = None
    monthly_quota: int | None = None
    github_repos: str | None = None


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str, secret: str) -> str:
    if not secret:
        raise ClientError("token secret is empty")
    return hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def _row_to_client(row) -> Client:
    return Client(
        client_id=row["client_id"],
        enabled=bool(row["enabled"]),
        permission_scope=row["permission_scope"],
        note=row["note"],
        created_at=row["created_at"],
        last_seen=row["last_seen"],
        revoked_at=row["revoked_at"],
        owner_name=row["owner_name"],
        device_label=row["device_label"],
        daily_quota=row["daily_quota"],
        monthly_quota=row["monthly_quota"],
        github_repos=row["github_repos"] if "github_repos" in row.keys() else None,
    )


def _repos(value: str | None) -> str | None:
    from app.github.service import normalize_repo_rule

    try:
        return normalize_repo_rule(value)
    except ValueError as exc:
        raise ClientError(str(exc)) from None


def _label(value: str | None, what: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ClientError(f"{what} is required")
    if len(text) > MAX_LABEL_LENGTH or any(ord(c) < 32 for c in text):
        raise ClientError(f"{what} must be 1-{MAX_LABEL_LENGTH} printable characters")
    return text


def _quota(value: int | None, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ClientError(f"{what} must be a non-negative integer or unset")
    return value


class ClientRegistry:
    def __init__(self, db: Database, secret: str, last_seen_interval_seconds: int = 60):
        self.db = db
        self.secret = secret
        self.last_seen_interval = timedelta(seconds=max(0, last_seen_interval_seconds))

    def create(
        self,
        client_id: str,
        *,
        owner_name: str,
        device_label: str,
        note: str | None = None,
        daily_quota: int | None = None,
        monthly_quota: int | None = None,
        github_repos: str | None = None,
    ) -> str:
        """Register a client and return its plaintext token (shown once, never stored)."""
        if not CLIENT_ID_RE.match(client_id):
            raise ClientError(
                "client_id must be 1-64 chars of lowercase letters, digits, '.', '_' or '-'"
            )
        owner = _label(owner_name, "owner_name")
        device = _label(device_label, "device_label")
        daily = _quota(daily_quota, "daily_quota")
        monthly = _quota(monthly_quota, "monthly_quota")
        repos = _repos(github_repos)
        token = generate_token()
        with self.db.transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
            if exists:
                raise ClientError(f"client {client_id!r} already exists")
            conn.execute(
                "INSERT INTO clients (client_id, token_hash, enabled, note, created_at, "
                "owner_name, device_label, daily_quota, monthly_quota, github_repos) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (client_id, hash_token(token, self.secret), note, utcnow(), owner, device, daily, monthly, repos),
            )
        return token

    def update(
        self,
        client_id: str,
        *,
        owner_name=UNCHANGED,
        device_label=UNCHANGED,
        daily_quota=UNCHANGED,
        monthly_quota=UNCHANGED,
        github_repos=UNCHANGED,
    ) -> Client:
        sets: list[str] = []
        args: list[object] = []
        if owner_name is not UNCHANGED:
            sets.append("owner_name = ?")
            args.append(_label(owner_name, "owner_name"))
        if device_label is not UNCHANGED:
            sets.append("device_label = ?")
            args.append(_label(device_label, "device_label"))
        if daily_quota is not UNCHANGED:
            sets.append("daily_quota = ?")
            args.append(_quota(daily_quota, "daily_quota"))
        if monthly_quota is not UNCHANGED:
            sets.append("monthly_quota = ?")
            args.append(_quota(monthly_quota, "monthly_quota"))
        if github_repos is not UNCHANGED:
            sets.append("github_repos = ?")
            args.append(_repos(github_repos))
        if not sets:
            raise ClientError("nothing to update")
        with self.db.connection() as conn:
            cur = conn.execute(
                f"UPDATE clients SET {', '.join(sets)} WHERE client_id = ?", (*args, client_id)
            )
            if cur.rowcount == 0:
                raise ClientError(f"client {client_id!r} not found")
        client = self.get(client_id)
        assert client is not None
        return client

    def github_repos(self, client_id: str) -> str | None:
        """The private-repository grant of an enabled client (None = public only)."""
        client = self.get(client_id)
        return client.github_repos if client and client.enabled else None

    def get(self, client_id: str) -> Client | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        return _row_to_client(row) if row else None

    def revoke(self, client_id: str) -> None:
        with self.db.connection() as conn:
            cur = conn.execute(
                "UPDATE clients SET enabled = 0, revoked_at = ? WHERE client_id = ? AND enabled = 1",
                (utcnow(), client_id),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT enabled FROM clients WHERE client_id = ?", (client_id,)
                ).fetchone()
                if row is None:
                    raise ClientError(f"client {client_id!r} not found")
                raise ClientError(f"client {client_id!r} is already revoked")

    def revoke_owner(self, owner_name: str) -> list[str]:
        """Revoke every active token of one person; returns the revoked client ids."""
        owner = _label(owner_name, "owner_name")
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT client_id FROM clients WHERE owner_name = ? AND enabled = 1 ORDER BY client_id",
                (owner,),
            ).fetchall()
            ids = [r["client_id"] for r in rows]
            if ids:
                conn.execute(
                    "UPDATE clients SET enabled = 0, revoked_at = ? WHERE owner_name = ? AND enabled = 1",
                    (utcnow(), owner),
                )
            elif not conn.execute(
                "SELECT 1 FROM clients WHERE owner_name = ?", (owner,)
            ).fetchone():
                raise ClientError(f"no clients belong to {owner!r}")
        return ids

    def list(self, owner_name: str | None = None) -> list[Client]:
        with self.db.connection() as conn:
            if owner_name is None:
                rows = conn.execute(
                    "SELECT * FROM clients ORDER BY owner_name IS NULL, owner_name, client_id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM clients WHERE owner_name = ? ORDER BY client_id", (owner_name,)
                ).fetchall()
        return [_row_to_client(r) for r in rows]

    def authenticate(self, token: str) -> Client | None:
        """Return the enabled client owning `token`, or None. Updates last_seen (throttled)."""
        if not token or not token.startswith(TOKEN_PREFIX):
            return None
        token_hash = hash_token(token, self.secret)
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM clients WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if row is None or not hmac.compare_digest(row["token_hash"], token_hash):
                return None
            client = _row_to_client(row)
            if not client.enabled:
                return None
            if self._last_seen_stale(client.last_seen):
                now = utcnow()
                conn.execute(
                    "UPDATE clients SET last_seen = ? WHERE client_id = ?", (now, client.client_id)
                )
        return client

    def _last_seen_stale(self, last_seen: str | None) -> bool:
        if last_seen is None:
            return True
        try:
            seen = datetime.fromisoformat(last_seen)
        except ValueError:
            return True
        return datetime.now(UTC) - seen >= self.last_seen_interval
