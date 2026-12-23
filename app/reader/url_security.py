"""URL validation and SSRF protection (plan-original 10.3).

Blocks localhost, loopback, private / CGNAT / link-local IPv4 and IPv6,
multicast, reserved and unspecified addresses, and cloud metadata endpoints.
Every hostname is resolved by us and *every* address it resolves to must be
public; the local fetcher then connects to exactly that validated address
(the URL is rewritten to the IP, TLS still verifies the hostname via SNI), so
a DNS-rebinding answer between check and connect cannot redirect the request.
Each redirect hop is validated again from scratch.

The same validation runs before a URL is handed to a provider's extract API,
so internal addresses are never disclosed to third parties either.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import anyio

MAX_URL_LENGTH = 8192  # DeepSeek Fetch's limit; ample for real pages
ALLOWED_SCHEMES = ("http", "https")
BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")
# Ranges Python's ipaddress does not already flag as private/reserved.
EXTRA_BLOCKED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "100.64.0.0/10",  # CGNAT (also Tailscale)
        "192.0.0.0/24",  # IETF protocol assignments
        "198.18.0.0/15",  # benchmarking
        "64:ff9b::/96",  # NAT64: may embed a private IPv4
        "64:ff9b:1::/48",
        "2002::/16",  # 6to4: may embed a private IPv4
        "fec0::/10",  # deprecated site-local
    )
)

_HOST_CHARS = re.compile(r"[a-z0-9._-]+|\[?[0-9a-f:.]+\]?")

Resolver = Callable[[str, int], Awaitable[list[str]]]


class UrlBlocked(Exception):
    """The URL may not be fetched. `reason` is machine-readable."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        self.message = message
        super().__init__(f"{reason}: {message}")

    def to_dict(self) -> dict[str, str]:
        return {"error": "URL_BLOCKED", "reason": self.reason, "message": self.message}


@dataclass(frozen=True)
class SafeTarget:
    url: str  # normalised URL (fragment and credentials removed)
    scheme: str
    host: str  # hostname, lower-case, IDNA-encoded
    port: int
    addresses: tuple[str, ...]  # every resolved address, all public

    @property
    def pinned_ip(self) -> str:
        return self.addresses[0]

    def pinned_url(self, ip: str | None = None) -> str:
        """The URL with its host replaced by a validated IP (connect target):
        the first address, or `ip`, which must be one of `addresses`."""
        parts = urlsplit(self.url)
        if ip is None:
            ip = self.pinned_ip
        elif ip not in self.addresses:
            raise ValueError("not one of this target's validated addresses")
        host = f"[{ip}]" if ":" in ip else ip
        default = 443 if self.scheme == "https" else 80
        netloc = host if self.port == default else f"{host}:{self.port}"
        return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))

    def host_header(self) -> str:
        default = 443 if self.scheme == "https" else 80
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == default else f"{host}:{self.port}"


def is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None and not is_public_ip(str(mapped)):
            return False
        if ip.teredo is not None:
            return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return False
    return not any(ip in net for net in EXTRA_BLOCKED_NETS if net.version == ip.version)


def parse_url(raw: str) -> tuple[str, str, str, int]:
    """Syntax checks only. Returns (normalised url, scheme, idna host, port)."""
    url = (raw or "").strip()
    if not url:
        raise UrlBlocked("INVALID_URL", "url is empty")
    if len(url) > MAX_URL_LENGTH:
        raise UrlBlocked("INVALID_URL", f"url longer than {MAX_URL_LENGTH} characters")
    if any(c in url for c in "\r\n\t\x00") or any(ord(c) < 0x20 for c in url):
        raise UrlBlocked("INVALID_URL", "url contains control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UrlBlocked("INVALID_URL", f"url is malformed: {exc}") from None
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlBlocked("SCHEME_NOT_ALLOWED", "only http and https URLs can be read")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UrlBlocked("CREDENTIALS_IN_URL", "URLs with a username or password are not accepted")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UrlBlocked("INVALID_URL", "url has no host")
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise UrlBlocked("INVALID_URL", "host name is not valid") from None
    if not _HOST_CHARS.fullmatch(host):
        raise UrlBlocked("INVALID_URL", "host name contains invalid characters")
    port = port or (443 if scheme == "https" else 80)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    clean = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
    return clean, scheme, host, port


def _literal_ip(host: str) -> str | None:
    h = host.strip("[]")
    try:
        return str(ipaddress.ip_address(h))
    except ValueError:
        pass
    # Legacy numeric forms (http://2130706433/, http://0x7f.1/) resolve to IPs
    # in many stacks; refuse them outright rather than guess.
    if h.replace(".", "").replace("x", "").isalnum() and all(
        part.isdigit() or part.lower().startswith("0x") for part in h.split(".") if part
    ):
        raise UrlBlocked("NUMERIC_HOST", "numeric host forms other than dotted IPv4 are not accepted")
    return None


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        addr = str(sockaddr[0])
        if addr not in out:
            out.append(addr)
    return out


async def check_url(raw: str, resolver: Resolver = system_resolver) -> SafeTarget:
    url, scheme, host, port = parse_url(raw)
    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES):
        raise UrlBlocked("PRIVATE_HOST", f"{host} is a local or internal host name")
    literal = _literal_ip(host)
    if literal is not None:
        if not is_public_ip(literal):
            raise UrlBlocked("PRIVATE_ADDRESS", f"{literal} is not a public address")
        return SafeTarget(url, scheme, host.strip("[]"), port, (literal,))
    if "." not in host:
        raise UrlBlocked("PRIVATE_HOST", f"{host} is not a fully-qualified public host name")
    try:
        addresses = await resolver(host, port)
    except (OSError, UnicodeError) as exc:
        raise UrlBlocked("DNS_FAILED", f"{host} could not be resolved ({type(exc).__name__})") from None
    if not addresses:
        raise UrlBlocked("DNS_FAILED", f"{host} did not resolve to any address")
    bad = [a for a in addresses if not is_public_ip(a)]
    if bad:
        # Any private answer blocks the host: mixing public and private
        # answers is the classic rebinding set-up.
        raise UrlBlocked("PRIVATE_ADDRESS", f"{host} resolves to a non-public address")
    return SafeTarget(url, scheme, host, port, tuple(addresses))
