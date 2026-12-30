"""Local HTTP fetch with SSRF protection (plan-original 4.5 steps 2-4, 10.3).

- Every hop (the first request and each redirect) is validated and resolved
  by `check_url`; the request then connects to that validated IP (URL host
  rewritten to the IP, `Host` header and TLS SNI / certificate check keep the
  real hostname), so DNS rebinding cannot swap the address after the check.
- A host with several addresses: when the connection to one cannot be set up
  (refused, unreachable, connect timeout -- typically an AAAA record on a
  network without IPv6), the next validated address is tried, at most
  MAX_ADDRESS_ATTEMPTS per hop. Only addresses `check_url` already approved
  are ever used, and nothing is retried once a connection exists.
- Redirects are followed by hand, at most `max_redirects`.
- Environment proxies are ignored (trust_env=False): a proxy would make the
  connect target unverifiable.
- The body is streamed and capped at `max_bytes` (decoded bytes, so a
  compression bomb is cut off too). Bodies of PDF / image / audio / video
  responses are not downloaded at all: read_url only identifies them.
- Time: `timeout` bounds each socket operation, `connect_timeout` the
  connection set-up, and `total_timeout` the whole fetch (all hops and the
  body). The per-operation timeout alone is not a deadline: a response that
  drips a few bytes at a time never trips it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from urllib.parse import urljoin

import anyio
import httpx2

from app.reader.url_security import Resolver, SafeTarget, UrlBlocked, check_url, system_resolver

logger = logging.getLogger("app.reader.fetch")

REDIRECT_STATUSES = (301, 302, 303, 307, 308)
TEXT_TYPES = (
    "text/",
    "application/xhtml+xml",
    "application/xml",
    "application/json",
    "application/ld+json",
    "application/rss+xml",
    "application/atom+xml",
    "application/javascript",
)
NO_BODY_TYPES = ("application/pdf", "image/", "audio/", "video/")
SNIFF_BYTES = 1024
MAX_ADDRESS_ATTEMPTS = 3  # validated addresses of one host tried when connecting fails


class FetchError(Exception):
    def __init__(self, code: str, message: str, *, url: str | None = None):
        self.code = code
        self.message = message
        self.url = url
        super().__init__(f"{code}: {message}")


@dataclass
class FetchResult:
    requested_url: str
    final_url: str
    http_status: int
    content_type: str | None  # media type only, lower-case
    charset: str | None
    content_length: int | None  # from the header, if any
    body: bytes | None  # None when not downloaded (binary resources)
    body_truncated: bool = False
    redirects: list[str] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.http_status < 300


def _media_type(header: str | None) -> tuple[str | None, str | None]:
    if not header:
        return None, None
    parts = [p.strip() for p in header.split(";")]
    media = parts[0].lower() or None
    charset = None
    for p in parts[1:]:
        if p.lower().startswith("charset="):
            charset = p.split("=", 1)[1].strip().strip('"\'') or None
    return media, charset


def wants_body(media: str | None) -> bool | None:
    """True: download (text-like). False: never (binary resource). None: sniff."""
    if media is None or media in ("application/octet-stream", "binary/octet-stream"):
        return None
    if media.startswith(NO_BODY_TYPES):
        return False
    if media.startswith(TEXT_TYPES) or media.endswith(("+xml", "+json")):
        return True
    return False


KEPT_HEADERS = ("content-type", "content-length", "last-modified", "etag", "content-language", "x-robots-tag")


class Fetcher:
    def __init__(
        self,
        *,
        user_agent: str,
        timeout: float = 15.0,
        connect_timeout: float | None = None,
        total_timeout: float | None = None,
        max_bytes: int = 5_000_000,
        max_redirects: int = 5,
        transport: httpx2.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
    ):
        self.user_agent = user_agent
        self.timeout = timeout
        self.connect_timeout = min(connect_timeout, timeout) if connect_timeout else timeout
        self.total_timeout = total_timeout or None  # None / 0 = no wall-clock limit
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.transport = transport
        self.resolver = resolver

    async def fetch(self, url: str, first: SafeTarget | None = None) -> FetchResult:
        target = first or await check_url(url, self.resolver)
        if self.total_timeout is None:
            return await self._fetch(target)
        try:
            with anyio.fail_after(self.total_timeout):
                return await self._fetch(target)
        except TimeoutError:
            raise FetchError(
                "FETCH_TIMEOUT", f"page not received within {self.total_timeout:g}s in total", url=target.url
            ) from None

    async def _fetch(self, target: SafeTarget) -> FetchResult:
        requested = target.url
        redirects: list[str] = []
        async with httpx2.AsyncClient(
            transport=self.transport,
            timeout=httpx2.Timeout(self.timeout, connect=self.connect_timeout),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            while True:
                response = await self._send(client, target)
                try:
                    if response.status_code in REDIRECT_STATUSES and response.headers.get("location"):
                        if len(redirects) >= self.max_redirects:
                            raise FetchError(
                                "TOO_MANY_REDIRECTS", f"more than {self.max_redirects} redirects", url=target.url
                            )
                        nxt = urljoin(target.url, response.headers["location"])
                        try:
                            target = await check_url(nxt, self.resolver)
                        except UrlBlocked as exc:
                            # Redirects into private space are a classic SSRF route.
                            raise UrlBlocked(exc.reason, f"redirect target refused: {exc.message}") from None
                        redirects.append(target.url)
                        continue
                    return await self._read(response, requested, target, redirects)
                finally:
                    await response.aclose()

    async def _send(self, client: httpx2.AsyncClient, target: SafeTarget) -> httpx2.Response:
        headers = {
            "Host": target.host_header(),
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        extensions = {"sni_hostname": target.host} if target.scheme == "https" else {}
        addresses = target.addresses[:MAX_ADDRESS_ATTEMPTS]
        for attempt, ip in enumerate(addresses, start=1):
            last = attempt == len(addresses)
            try:
                request = client.build_request("GET", target.pinned_url(ip), headers=headers, extensions=extensions)
            except httpx2.InvalidURL as exc:  # backstop: parse_url should have refused it
                raise UrlBlocked("INVALID_URL", "url is not valid") from exc
            try:
                return await client.send(request, stream=True)
            except httpx2.ConnectTimeout:
                if not last:
                    continue
                raise FetchError(
                    "FETCH_TIMEOUT", f"could not connect within {self.connect_timeout:g}s", url=target.url
                ) from None
            except httpx2.TimeoutException:
                raise FetchError("FETCH_TIMEOUT", f"no response within {self.timeout:g}s", url=target.url) from None
            except httpx2.HTTPError as exc:
                text = str(exc).lower()
                tls = "ssl" in text or "certificate" in text
                # Another address only helps when no connection came about. A TLS
                # failure is the host's answer (same certificate behind every address).
                if isinstance(exc, httpx2.ConnectError) and not tls and not last:
                    continue
                raise FetchError("TLS_ERROR" if tls else "NETWORK_ERROR", f"{type(exc).__name__}", url=target.url) from None
        raise AssertionError("unreachable: a SafeTarget always has an address")  # pragma: no cover

    async def _read(
        self, response: httpx2.Response, requested: str, target: SafeTarget, redirects: list[str]
    ) -> FetchResult:
        media, charset = _media_type(response.headers.get("content-type"))
        length_raw = response.headers.get("content-length")
        try:
            content_length = int(length_raw) if length_raw else None
        except ValueError:
            content_length = None
        decision = wants_body(media)
        body: bytes | None = None
        truncated = False
        if decision is not False:
            stream = response.aiter_bytes()
            try:
                head = await _read_upto(stream, SNIFF_BYTES if decision is None else self.max_bytes + 1)
                if decision is None:
                    # Unknown type: keep only text, never download binaries.
                    if head.startswith(b"%PDF-"):
                        media, head = "application/pdf", None
                    elif _looks_textual(head):
                        # No (usable) Content-Type: a page that starts like HTML is
                        # extracted as HTML, not handed out as raw markup.
                        start = head[:SNIFF_BYTES].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
                        media = "text/html" if start.startswith((b"<!doctype html", b"<html")) else "text/plain"
                        if len(head) >= SNIFF_BYTES:
                            head += await _read_upto(stream, self.max_bytes + 1 - len(head))
                    else:
                        head = None
            except httpx2.TimeoutException:
                raise FetchError("FETCH_TIMEOUT", "body not received in time", url=target.url) from None
            except httpx2.HTTPError as exc:
                raise FetchError("NETWORK_ERROR", f"body read failed: {type(exc).__name__}", url=target.url) from None
            if head is not None:
                truncated = len(head) > self.max_bytes
                body = head[: self.max_bytes]
        return FetchResult(
            requested_url=requested,
            final_url=target.url,
            http_status=response.status_code,
            content_type=media,
            charset=charset,
            content_length=content_length,
            body=body,
            body_truncated=truncated,
            redirects=redirects,
            headers={k: v for k, v in response.headers.items() if k.lower() in KEPT_HEADERS},
        )

async def _read_upto(stream, limit: int) -> bytes:
    """Read from an async byte iterator until at least `limit` bytes (or EOF)."""
    chunks: list[bytes] = []
    size = 0
    while size < limit:
        try:
            chunk = await stream.__anext__()
        except StopAsyncIteration:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _looks_textual(sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample[:SNIFF_BYTES]:
        return False
    head = sample[:SNIFF_BYTES].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html", b"<?xml", b"{", b"[")):
        return True
    try:
        sample[:SNIFF_BYTES].decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False
