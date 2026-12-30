"""Deterministic result normalisation: URLs, source domains, publish dates."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAMS = re.compile(
    r"^(utm_[a-z]+|gclid|fbclid|msclkid|yclid|mc_cid|mc_eid|spm|_hsenc|_hsmi|ref_src)$",
    re.IGNORECASE,
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
CHINA_TZ = timezone(timedelta(hours=8))


def source_domain(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def normalize_url(url: str) -> str:
    """Key used for de-duplication only; results keep their original URL.

    Lower-cases scheme and host, drops `www.`, default ports, fragments,
    tracking parameters and trailing slashes, and sorts the query string.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port in (None, _DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    # surrogateescape: query strings are bytes, not necessarily UTF-8 (GBK on older
    # Chinese sites). Decoding with "replace" turned every such value into the same
    # U+FFFD run, so different pages shared one key and were dropped as duplicates.
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True, errors="surrogateescape")
            if not _TRACKING_PARAMS.match(k)
        ),
        errors="surrogateescape",
    )
    # http and https copies of one page are the same page for de-duplication.
    if scheme == "http":
        scheme = "https"
    return urlunsplit((scheme, netloc, path, query, ""))


def to_utc_iso(value: str | None, *, naive_tz: timezone = UTC) -> str | None:
    """Parse a provider date (ISO 8601 / RFC 3339 / RFC 2822) into ISO 8601 UTC.

    Returns None for anything unparseable rather than guessing.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            parsed = None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=naive_tz)
    try:
        return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, ValueError):
        # 0001-01-01T00:00:00+08:00 (a backend's "no date") is before year 1 in UTC.
        return None


def time_range_start(time_range: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    days = {"day": 1, "week": 7, "month": 31, "year": 366}[time_range]
    return now - timedelta(days=days)


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def domain_matches(domain: str | None, patterns: tuple[str, ...] | list[str]) -> bool:
    """True if `domain` equals or is a sub-domain of any pattern."""
    if not domain:
        return False
    domain = domain.lower()
    for pattern in patterns:
        p = pattern.lower().strip().lstrip("*").lstrip(".")
        if p.startswith("www."):
            p = p[4:]
        if p and (domain == p or domain.endswith("." + p)):
            return True
    return False
