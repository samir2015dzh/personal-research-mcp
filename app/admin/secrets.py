"""Provider keys entered in the admin WebUI, stored server-side (schema v3).

- Keys are encrypted with Fernet (AES-128-CBC + HMAC-SHA256) under
  MCP_SECRETS_KEY from .env, so a copy of the database or its backup alone
  does not reveal them. Only the last 4 characters are kept in clear, for
  display. Base URLs are not secret and are stored as-is.
- Precedence: a value stored here overrides the same provider's .env value;
  clearing it falls back to .env again. Changes apply immediately to the
  running service (no restart, no .env edit).
- Keys are never logged, never returned by the WebUI, never written to the
  audit log.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.config import ConfigError
from app.services.database import Database

logger = logging.getLogger("app.admin.secrets")


class SecretsKeyError(ConfigError):
    pass


@dataclass(frozen=True)
class StoredProvider:
    provider: str
    api_key: str | None  # decrypted; None when not stored (or undecryptable)
    key_hint: str | None
    base_url: str | None
    updated_at: str
    decrypt_failed: bool = False


def make_fernet(key: str) -> Fernet:
    try:
        return Fernet(key.strip().encode("ascii"))
    except (ValueError, TypeError) as exc:
        raise SecretsKeyError(
            "MCP_SECRETS_KEY must be a Fernet key (generate: python -m app.cli admin gen-secrets-key)"
        ) from exc


def key_hint(api_key: str) -> str:
    return "…" + api_key[-4:] if len(api_key) >= 8 else "…"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class SecretStore:
    def __init__(self, db: Database, secrets_key: str):
        self.db = db
        self.fernet = make_fernet(secrets_key) if secrets_key else None

    def load_all(self) -> list[StoredProvider]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT * FROM provider_secrets ORDER BY provider").fetchall()
        out = []
        for r in rows:
            api_key, failed = None, False
            if r["api_key_enc"]:
                if self.fernet is None:
                    failed = True
                else:
                    try:
                        api_key = self.fernet.decrypt(r["api_key_enc"].encode("ascii")).decode("utf-8")
                    except (InvalidToken, ValueError):
                        failed = True
                if failed:
                    logger.error(
                        "stored key for %s cannot be decrypted (MCP_SECRETS_KEY missing or changed); "
                        "ignoring it and using .env", r["provider"],
                    )
            out.append(StoredProvider(r["provider"], api_key, r["key_hint"], r["base_url"], r["updated_at"], failed))
        return out

    def get(self, provider: str) -> StoredProvider | None:
        return next((s for s in self.load_all() if s.provider == provider), None)

    def set_key(self, provider: str, api_key: str) -> None:
        if self.fernet is None:
            raise SecretsKeyError("MCP_SECRETS_KEY is not set")
        token = self.fernet.encrypt(api_key.encode("utf-8")).decode("ascii")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO provider_secrets (provider, api_key_enc, key_hint, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET api_key_enc = excluded.api_key_enc, "
                "key_hint = excluded.key_hint, updated_at = excluded.updated_at",
                (provider, token, key_hint(api_key), _now()),
            )

    def set_base_url(self, provider: str, base_url: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO provider_secrets (provider, base_url, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET base_url = excluded.base_url, updated_at = excluded.updated_at",
                (provider, base_url, _now()),
            )

    def clear(self, provider: str, what: str) -> None:
        """what: key | base_url | all"""
        with self.db.transaction() as conn:
            if what == "all":
                conn.execute("DELETE FROM provider_secrets WHERE provider = ?", (provider,))
                return
            if what == "key":
                conn.execute(
                    "UPDATE provider_secrets SET api_key_enc = NULL, key_hint = NULL, updated_at = ? WHERE provider = ?",
                    (_now(), provider),
                )
            elif what == "base_url":
                conn.execute(
                    "UPDATE provider_secrets SET base_url = NULL, updated_at = ? WHERE provider = ?",
                    (_now(), provider),
                )
            else:
                raise ValueError(what)
            conn.execute(
                "DELETE FROM provider_secrets WHERE provider = ? AND api_key_enc IS NULL AND base_url IS NULL",
                (provider,),
            )

    # ---- audit -----------------------------------------------------------------
    def audit(self, action: str, provider: str | None, peer: str | None, detail: str | None = None) -> None:
        with self.db.connection() as conn:
            conn.execute(
                "INSERT INTO admin_audit (created_at, action, provider, peer, detail) VALUES (?, ?, ?, ?, ?)",
                (_now(), action, provider, peer, detail),
            )

    def recent_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT * FROM admin_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
