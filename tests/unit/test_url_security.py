"""SSRF protection (plan-original 10.3, 15.4): URL syntax, private / reserved
addresses, DNS answers that mix public and private addresses, numeric host
tricks, and the pinned connect target."""

from __future__ import annotations

import pytest

from app.reader.url_security import UrlBlocked, check_url, is_public_ip, parse_url

pytestmark = pytest.mark.anyio


def resolver(table):
    async def resolve(host, port):
        if host not in table:
            raise OSError("NXDOMAIN")
        return table[host]
    return resolve


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.20.30.40", "172.16.5.4", "192.168.1.1", "100.64.0.1", "169.254.169.254", "0.0.0.0",
     "224.0.0.1", "240.0.0.1", "255.255.255.255", "198.18.0.1", "192.0.0.8", "::1", "::", "fe80::1",
     "fc00::1", "fd12:3456::1", "::ffff:127.0.0.1", "::ffff:10.20.30.1", "64:ff9b::a00:1", "2002:a00:1::1",
     "2001:db8::1", "fec0::1", "ff02::1"],
)
def test_non_public_addresses(ip):
    assert not is_public_ip(ip)


@pytest.mark.parametrize("ip", ["93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses(ip):
    assert is_public_ip(ip)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://example.com/x", "SCHEME_NOT_ALLOWED"),
        ("file:///etc/passwd", "SCHEME_NOT_ALLOWED"),
        ("gopher://example.com", "SCHEME_NOT_ALLOWED"),
        ("javascript:alert(1)", "SCHEME_NOT_ALLOWED"),
        ("https://user:pw@example.com/", "CREDENTIALS_IN_URL"),
        ("https://user@example.com/", "CREDENTIALS_IN_URL"),
        ("https://", "INVALID_URL"),
        ("", "INVALID_URL"),
        ("https://exa mple.com/", "INVALID_URL"),
        ("https://exa\nmple.com/", "INVALID_URL"),
        ("https://exa%2fmple.com/", "INVALID_URL"),
        ("https://example.com:99999/", "INVALID_URL"),
        ("https://" + "a" * 9000 + ".com", "INVALID_URL"),
    ],
)
def test_parse_url_rejects(url, reason):
    with pytest.raises(UrlBlocked) as e:
        parse_url(url)
    assert e.value.reason == reason


def test_parse_url_strips_fragment_and_lowercases_host():
    url, scheme, host, port = parse_url("HTTPS://Example.COM/Path?q=1#frag")
    assert (url, scheme, host, port) == ("https://Example.COM/Path?q=1", "https", "example.com", 443)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://localhost/", "PRIVATE_HOST"),
        ("http://LOCALHOST:8000/mcp", "PRIVATE_HOST"),
        ("http://api.localhost/", "PRIVATE_HOST"),
        ("http://printer.local/", "PRIVATE_HOST"),
        ("http://metadata.google.internal/computeMetadata/v1/", "PRIVATE_HOST"),
        ("http://intranet/", "PRIVATE_HOST"),
        ("http://127.0.0.1:8000/healthz", "PRIVATE_ADDRESS"),
        ("http://10.20.30.40:8000/", "PRIVATE_ADDRESS"),
        ("http://169.254.169.254/latest/meta-data/", "PRIVATE_ADDRESS"),
        ("http://[::1]/", "PRIVATE_ADDRESS"),
        ("http://[::ffff:7f00:1]/", "PRIVATE_ADDRESS"),
        ("http://2130706433/", "NUMERIC_HOST"),
        ("http://0x7f.0.0.1/", "NUMERIC_HOST"),
        ("http://127.1/", "NUMERIC_HOST"),
        ("http://internal.example.com/", "PRIVATE_ADDRESS"),
        ("http://rebind.example.com/", "PRIVATE_ADDRESS"),
        ("http://nxdomain.example.com/", "DNS_FAILED"),
    ],
)
async def test_check_url_blocks(url, reason):
    table = {
        "internal.example.com": ["10.1.2.3"],
        "rebind.example.com": ["93.184.216.34", "127.0.0.1"],  # one private answer is enough
    }
    with pytest.raises(UrlBlocked) as e:
        await check_url(url, resolver(table))
    assert e.value.reason == reason
    assert e.value.to_dict()["error"] == "URL_BLOCKED"


async def test_check_url_pins_validated_address():
    t = await check_url("https://docs.example.org/a?b=1", resolver({"docs.example.org": ["93.184.216.34"]}))
    assert t.addresses == ("93.184.216.34",)
    assert t.pinned_url() == "https://93.184.216.34/a?b=1"
    assert t.host_header() == "docs.example.org"
    t6 = await check_url("http://v6.example.org:8080/", resolver({"v6.example.org": ["2606:4700:4700::1111"]}))
    assert t6.pinned_url() == "http://[2606:4700:4700::1111]:8080/"
    assert t6.host_header() == "v6.example.org:8080"


async def test_public_ip_literal_allowed():
    t = await check_url("http://93.184.216.34/", resolver({}))
    assert t.pinned_ip == "93.184.216.34"


@pytest.mark.parametrize("scheme,port,suffix", [
    ("http", 80, ""), ("https", 443, ""), ("http", 8080, ":8080"), ("https", 8443, ":8443"),
])
async def test_ipv6_literal_host_header_and_page_identity(scheme, port, suffix):
    import httpx2

    from app.reader.fetch import Fetcher
    from app.reader.service import page_key_url

    host = "2606:4700:4700::1111"
    url = f"{scheme}://[{host}]:{port}/a?q=1#ignored"
    target = await check_url(url, resolver({}))
    expected_host = f"[{host}]{suffix}"
    assert target.host_header() == expected_host
    assert page_key_url(target) == f"{scheme}://{expected_host}/a?q=1"

    def handler(request):
        assert request.headers["host"] == expected_host
        return httpx2.Response(200, text="synthetic IPv6 page", headers={"content-type": "text/plain"})

    fetcher = Fetcher(user_agent="review-fixture", transport=httpx2.MockTransport(handler), resolver=resolver({}))
    assert (await fetcher.fetch(url, first=target)).body == b"synthetic IPv6 page"


# ---- 0.12.0 --------------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["https://docs.example.org/a\x7fb", "https://docs.example.org/a\x1fb",
                                 "https://docs.example.org/a\tb", "https://docs.example.org/a\x00b"])
def test_control_characters_are_refused_del_included(url):
    """DEL (0x7f) passed this check and crashed the HTTP client: INTERNAL_ERROR."""
    with pytest.raises(UrlBlocked) as e:
        parse_url(url)
    assert e.value.reason == "INVALID_URL"
