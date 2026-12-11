"""Admin password hashing (scrypt, stdlib only).

Stored form (one line, safe in .env and docker compose env_file -- no `$`):
    scrypt:<n>:<r>:<p>:<salt b64url>:<hash b64url>
Generate with `python -m app.cli admin hash-password`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

N, R, P = 2**15, 8, 1
DKLEN = 32
MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LENGTH = 12


class PasswordHashError(ValueError):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, n: int = N, r: int = R, p: int = P) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordHashError(f"admin password must be at least {MIN_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=DKLEN, maxmem=MAXMEM)
    return f"scrypt:{n}:{r}:{p}:{_b64(salt)}:{_b64(digest)}"


def parse_hash(stored: str) -> tuple[int, int, int, bytes, bytes]:
    parts = stored.strip().split(":")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise PasswordHashError("ADMIN_PASSWORD_HASH is not in scrypt:<n>:<r>:<p>:<salt>:<hash> form")
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, digest = _unb64(parts[4]), _unb64(parts[5])
    except (ValueError, TypeError) as exc:
        raise PasswordHashError("ADMIN_PASSWORD_HASH is malformed") from exc
    if n < 2**14 or n & (n - 1) or r < 1 or p < 1 or len(salt) < 16 or len(digest) < 16:
        raise PasswordHashError("ADMIN_PASSWORD_HASH parameters are too weak or invalid")
    return n, r, p, salt, digest


def verify_password(password: str, stored: str) -> bool:
    n, r, p, salt, digest = parse_hash(stored)
    candidate = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(digest), maxmem=MAXMEM
    )
    return hmac.compare_digest(candidate, digest)
