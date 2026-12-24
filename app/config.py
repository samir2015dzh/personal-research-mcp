"""Runtime configuration, read from environment variables (see .env.example).

Server settings are parsed here. Search provider keys, base URLs and the
search config path are read by app.search.config (M2); GITHUB_TOKEN and the
GitHub Reader settings by app.github.config (M4).

Admin WebUI (round 3, key entry): a separate listener (ADMIN_PORT) that is
only started when both ADMIN_PASSWORD_HASH and MCP_SECRETS_KEY are set.
ADMIN_EDGE_SSO_SECRET (round 10) optionally lets the trusted edge proxy
(behind the SSO proxy) open admin sessions without the admin password.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

MIN_TOKEN_SECRET_LENGTH = 32
DEFAULT_ALLOWED_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
DEFAULT_ADMIN_PORT = 8001
# Public MCP entry written into the WebUI's one-time install JSON (round 4).
# A neutral local default: a real deployment sets MCP_PUBLIC_URL.
DEFAULT_MCP_PUBLIC_URL = "http://127.0.0.1:8000/mcp"


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _int_env(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8000
    mcp_path: str = "/mcp"
    data_dir: Path = Path("data")
    database_path: Path = Path("data/search.db")
    log_dir: Path | None = None
    log_level: str = "INFO"
    token_secret: str = field(default="", repr=False)
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    allowed_origins: tuple[str, ...] = ()
    last_seen_interval_seconds: int = 60
    # Day/month boundaries for per-token quotas and usage reports (0 = UTC).
    quota_utc_offset_hours: float = 0.0
    # --- admin WebUI (provider key entry) ---
    admin_port: int = DEFAULT_ADMIN_PORT
    admin_password_hash: str = field(default="", repr=False)
    secrets_key: str = field(default="", repr=False)  # Fernet key encrypting stored provider keys
    admin_allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    admin_cookie_secure: bool = True
    admin_session_ttl_seconds: int = 8 * 3600
    # Trusted-edge SSO (round 10): a request carrying `X-Edge-SSO: <this>` and a
    # non-empty `Remote-User` gets a session without the admin password. Empty = off.
    admin_edge_sso_secret: str = field(default="", repr=False)
    # URL clients connect to (behind the edge reverse proxy); only used in the install JSON shown
    # once when a device is created in the admin WebUI.
    mcp_public_url: str = DEFAULT_MCP_PUBLIC_URL
    # --- operations (round 6, M6) ---
    outbound_proxy: str | None = None  # parsed again by the search / GitHub config loaders
    log_max_mb: int = 10  # logs/server.log rotation
    log_backup_count: int = 5
    usage_retention_days: int = 400  # usage / usage_upstream / admin_audit rows older than this are deleted
    maintenance_interval_seconds: int = 3600  # cache / retention pruning while the server runs (0 = off)
    # --- per-client rate limit (round 7; owner-approved 60/min, burst 20; 0 = off) ---
    client_rate_per_minute: int = 60
    client_rate_burst: int = 20

    @property
    def admin_enabled(self) -> bool:
        return bool(self.admin_password_hash and self.secrets_key)

    def validate_for_serving(self) -> None:
        """Checks that only matter when the HTTP server (or token hashing) runs."""
        if len(self.token_secret) < MIN_TOKEN_SECRET_LENGTH:
            raise ConfigError(
                "MCP_CLIENT_TOKEN_SECRET must be set to a random string of at least "
                f"{MIN_TOKEN_SECRET_LENGTH} characters (e.g. `openssl rand -hex 32`)"
            )
        if not self.mcp_path.startswith("/"):
            raise ConfigError("MCP_PATH must start with '/'")
        if bool(self.admin_password_hash) != bool(self.secrets_key):
            raise ConfigError(
                "the admin WebUI needs both ADMIN_PASSWORD_HASH and MCP_SECRETS_KEY (set both, or neither)"
            )
        if self.admin_enabled and self.admin_port == self.port:
            raise ConfigError("ADMIN_PORT must differ from MCP_PORT (the admin UI is a separate listener)")


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    data_dir = Path(env.get("DATA_DIR") or "data")
    database_path = Path(env.get("DATABASE_PATH") or data_dir / "search.db")
    log_dir_raw = env.get("LOG_DIR")
    allowed_hosts = tuple(_split_csv(env.get("MCP_ALLOWED_HOSTS"))) or DEFAULT_ALLOWED_HOSTS
    return Settings(
        host=env.get("MCP_HOST") or "127.0.0.1",
        port=_int_env(env, "MCP_PORT", 8000),
        mcp_path=env.get("MCP_PATH") or "/mcp",
        data_dir=data_dir,
        database_path=database_path,
        log_dir=Path(log_dir_raw) if log_dir_raw else None,
        log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        token_secret=env.get("MCP_CLIENT_TOKEN_SECRET") or "",
        allowed_hosts=allowed_hosts,
        allowed_origins=tuple(_split_csv(env.get("MCP_ALLOWED_ORIGINS"))),
        last_seen_interval_seconds=_int_env(env, "CLIENT_LAST_SEEN_INTERVAL", 60),
        quota_utc_offset_hours=_offset_env(env, "QUOTA_UTC_OFFSET_HOURS"),
        admin_port=_int_env(env, "ADMIN_PORT", DEFAULT_ADMIN_PORT),
        admin_password_hash=(env.get("ADMIN_PASSWORD_HASH") or "").strip(),
        secrets_key=(env.get("MCP_SECRETS_KEY") or "").strip(),
        admin_allowed_hosts=tuple(_split_csv(env.get("ADMIN_ALLOWED_HOSTS"))) or DEFAULT_ALLOWED_HOSTS,
        admin_cookie_secure=(env.get("ADMIN_COOKIE_SECURE") or "true").strip().lower() not in ("0", "false", "no"),
        admin_session_ttl_seconds=_int_env(env, "ADMIN_SESSION_TTL", 8 * 3600),
        admin_edge_sso_secret=(env.get("ADMIN_EDGE_SSO_SECRET") or "").strip(),
        mcp_public_url=_public_url_env(env, "MCP_PUBLIC_URL"),
        outbound_proxy=outbound_proxy_env(env),
        log_max_mb=_bounded_int(env, "LOG_MAX_MB", 10, 1, 1024),
        log_backup_count=_bounded_int(env, "LOG_BACKUP_COUNT", 5, 0, 100),
        usage_retention_days=_bounded_int(env, "USAGE_RETENTION_DAYS", 400, 35, 3650),
        maintenance_interval_seconds=_bounded_int(env, "MAINTENANCE_INTERVAL", 3600, 0, 7 * 86400),
        client_rate_per_minute=_bounded_int(env, "CLIENT_RATE_LIMIT_PER_MINUTE", 60, 0, 6000),
        client_rate_burst=_bounded_int(env, "CLIENT_RATE_LIMIT_BURST", 20, 1, 1000),
    )


def _bounded_int(env: dict[str, str], name: str, default: int, lo: int, hi: int) -> int:
    value = _int_env(env, name, default)
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def outbound_proxy_env(env: dict[str, str]) -> str | None:
    """OUTBOUND_PROXY (round 6, M6 egress decision): the proxy every upstream
    API call (search providers, Extract / Fetch, GitHub REST, wiki clones) goes
    through, e.g. http://192.0.2.55:7890. Empty = direct. The ambient
    HTTP(S)_PROXY variables are deliberately not used for these calls, and the
    Web Reader's own page fetch never uses a proxy (SSRF: the connection is
    pinned to the validated address)."""
    raw = (env.get("OUTBOUND_PROXY") or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https", "socks5", "socks5h") or not parts.hostname or parts.path not in ("", "/") \
            or parts.query or parts.fragment:
        raise ConfigError("OUTBOUND_PROXY must look like http://host:port (or empty for direct egress)")
    try:
        _ = parts.port  # reading it validates it
    except ValueError as exc:
        raise ConfigError("OUTBOUND_PROXY has an invalid port") from exc
    return raw.rstrip("/")


def _public_url_env(env: dict[str, str], name: str) -> str:
    raw = (env.get(name) or "").strip()
    if not raw:
        return DEFAULT_MCP_PUBLIC_URL
    parts = urlsplit(raw)
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ConfigError(f"{name} must be a plain http(s) URL such as {DEFAULT_MCP_PUBLIC_URL}")
    return raw


def _offset_env(env: dict[str, str], name: str) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number of hours, got {raw!r}") from exc
    if not -12 <= value <= 14:
        raise ConfigError(f"{name} must be between -12 and 14")
    return value
