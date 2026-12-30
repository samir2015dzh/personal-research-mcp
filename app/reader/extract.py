"""Local page classification and main-content extraction (plan-original 4.3-4.6).

Deterministic only (no LLM): trafilatura finds the main content and converts
it to Markdown; lxml is the fallback when trafilatura keeps nothing. The
heuristics here flag pages that are not what the caller asked for: a login /
verification wall, or a JavaScript-rendered shell with no server-side text.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import trafilatura
from charset_normalizer import from_bytes
from lxml import html as lxml_html

PDF = "pdf"
HTML = "html"
TEXT = "text"
IMAGE = "image"
VIDEO = "video"
AUDIO = "audio"
BINARY = "binary"
UNKNOWN = "unknown"

GITHUB_HOSTS = ("github.com", "www.github.com", "gist.github.com", "raw.githubusercontent.com")

_LOGIN_PATH = re.compile(r"/(log-?in|sign-?in|signin|auth|sso|passport|account/login|session/new)(/|$|\?)", re.I)
_LOGIN_WORDS = re.compile(
    r"(sign in|log in|login|登录|登入|请先登录|verify you are human|are you a robot|captcha|"
    r"人机验证|安全验证|access denied|enable cookies|checking your browser|just a moment)",
    re.I,
)
_JS_WORDS = re.compile(
    r"(enable javascript|javascript is (disabled|required)|requires javascript|"
    r"turn on javascript|请启用\s*javascript|需要启用\s*javascript|浏览器不支持\s*javascript)",
    re.I,
)
# [^<>], not [^>]: with [^>] every "<div" of a page that has no ">" after it is
# scanned to the end of the document -- quadratic, 48 s for a 200 KB page, and a
# regular expression holds the GIL, so the whole server stood still meanwhile.
_SPA_ROOT = re.compile(r"<div[^<>]+id=[\"'](root|app|__next|__nuxt|svelte)[\"'][^<>]*>\s*</div>", re.I)


def classify(content_type: str | None, url: str) -> str:
    ct = (content_type or "").lower()
    if ct == "application/pdf":
        return PDF
    if ct.startswith("image/"):
        return IMAGE
    if ct.startswith("video/"):
        return VIDEO
    if ct.startswith("audio/"):
        return AUDIO
    if ct in ("text/html", "application/xhtml+xml"):
        return HTML
    if ct.startswith("text/") or ct.endswith(("json", "xml")) or ct == "application/javascript":
        return TEXT
    if not ct:
        return guess_from_url(url)
    return BINARY


def guess_from_url(url: str) -> str:
    path = urlsplit(url).path.lower()
    if path.endswith(".pdf"):
        return PDF
    if path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico", ".avif")):
        return IMAGE
    if path.endswith((".mp4", ".webm", ".mov", ".mkv", ".avi", ".m3u8")):
        return VIDEO
    if path.endswith((".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac")):
        return AUDIO
    if path.endswith((".zip", ".gz", ".tar", ".7z", ".rar", ".exe", ".dmg", ".iso", ".apk", ".bin")):
        return BINARY
    return UNKNOWN


def github_kind(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    return host if host in GITHUB_HOSTS else None


_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.I)
_CHARSET_ALIASES = {"gb2312": "gb18030", "gbk": "gb18030", "x-gbk": "gb18030"}


def decode(body: bytes, charset: str | None) -> str:
    """Header charset, then <meta charset>, then UTF-8, then detection."""
    meta = _META_CHARSET.search(body[:4096])
    for cs in (charset, meta.group(1).decode("ascii", "ignore") if meta else None):
        if not cs:
            continue
        cs = _CHARSET_ALIASES.get(cs.lower(), cs)
        try:
            return body.decode(cs)
        except (LookupError, ValueError):  # unknown name, or a codec that is not a text encoding at all
            continue
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        best = from_bytes(body).best()
        return str(best) if best is not None else body.decode("utf-8", errors="replace")


@dataclass
class LocalExtraction:
    title: str | None
    content: str
    content_format: str  # markdown | text
    published_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    js_required: bool = False
    login_suspected: bool = False
    method: str = "trafilatura"


def login_suspected(url: str, text: str, has_password_field: bool = False) -> bool:
    """Short page that looks like a login / verification wall."""
    short = len(text) < 1500
    if has_password_field and short:
        return True
    if _LOGIN_PATH.search(urlsplit(url).path or "") and short:
        return True
    return len(text) < 600 and bool(_LOGIN_WORDS.search(text))


def extract_html(body: bytes, charset: str | None, url: str) -> LocalExtraction:
    text_html = decode(body, charset)
    doc = None
    try:
        doc = lxml_html.fromstring(text_html)
    except (ValueError, lxml_html.etree.ParserError):  # type: ignore[attr-defined]
        doc = None
    source = text_html
    if doc is not None:
        # Resolve links ourselves (trafilatura resolves "#frag" against the host root).
        try:
            linked = lxml_html.fromstring(text_html)
            linked.make_links_absolute(url, resolve_base_href=True, handle_failures="ignore")
            source = lxml_html.tostring(linked, encoding="unicode")
        except (ValueError, lxml_html.etree.ParserError):  # type: ignore[attr-defined]
            source = text_html
    markdown = trafilatura.extract(
        source,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_images=False,
        include_comments=False,
        favor_recall=True,
    )
    page = _page_metadata(text_html, doc, url)
    title, published, metadata = page.title, page.published_at, page.metadata
    method = "trafilatura"
    content = (markdown or "").strip()
    fmt = "markdown"
    if not content and doc is not None:
        content = _lxml_text(doc)
        method, fmt = "lxml_text", "text"
    scripts = len(doc.xpath("//script")) if doc is not None else 0
    has_password = bool(doc.xpath("//input[@type='password']")) if doc is not None else False
    noscript = " ".join(doc.xpath("//noscript//text()")) if doc is not None else ""
    js = len(content) < 200 and (
        bool(_JS_WORDS.search(noscript + " " + content))
        or bool(_SPA_ROOT.search(text_html))
        or scripts >= 5
    )
    return LocalExtraction(
        title=title,
        content=content,
        content_format=fmt,
        published_at=published,
        metadata=metadata,
        js_required=js,
        login_suspected=login_suspected(url, content, has_password),
        method=method,
    )


@dataclass
class PageMetadata:
    """Title, date and page metadata without the main-content extraction."""

    title: str | None
    published_at: str | None
    metadata: dict[str, Any] = field(default_factory=dict)


def extract_html_metadata(body: bytes, charset: str | None, url: str) -> PageMetadata:
    """Only what `extract_html` reports besides the content: title, date and
    metadata, from one parse of the page plus trafilatura's metadata pass.
    read_url uses it when a provider tier already returned the content, so the
    page is not run through trafilatura's main-content extraction (and parsed
    three more times) just to be thrown away. Same values as `extract_html`."""
    text_html = decode(body, charset)
    try:
        doc = lxml_html.fromstring(text_html)
    except (ValueError, lxml_html.etree.ParserError):  # type: ignore[attr-defined]
        doc = None
    return _page_metadata(text_html, doc, url)


def _page_metadata(text_html: str, doc: Any, url: str) -> PageMetadata:
    meta_obj = trafilatura.extract_metadata(text_html, default_url=url)
    metadata: dict[str, Any] = {}
    title = None
    published = None
    if meta_obj is not None:
        m = meta_obj.as_dict()
        title = m.get("title") or None
        published = m.get("date") or None
        for key in ("author", "description", "sitename", "categories", "tags", "language", "image", "pagetype", "license"):
            value = m.get(key)
            if value not in (None, "", []):
                metadata[key] = value
    if doc is not None:
        lang = doc.get("lang") or doc.xpath("string(/html/@lang)")
        if lang:
            metadata.setdefault("language", lang)
        canonical = doc.xpath("string(//link[@rel='canonical']/@href)")
        if canonical:
            metadata["canonical_url"] = canonical
        if not title:
            title = (doc.findtext(".//title") or "").strip() or None
    return PageMetadata(title, published, metadata)


def _lxml_text(doc: Any) -> str:
    for bad in doc.xpath("//script|//style|//noscript|//nav|//header|//footer|//aside|//form|//template"):
        bad.drop_tree()
    body = doc.find(".//body")
    node = body if body is not None else doc
    lines = [" ".join(t.split()) for t in node.itertext()]
    return "\n".join(line for line in lines if line).strip()


def extract_text(body: bytes, charset: str | None, content_type: str | None, url: str) -> LocalExtraction:
    text = decode(body, charset).strip()
    if content_type and "json" in content_type:
        try:
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except (ValueError, RecursionError):  # not JSON, or nested too deep to load: keep the text as it is
            pass
    fmt = "markdown" if (content_type or "").endswith("markdown") or url.lower().endswith(".md") else "text"
    return LocalExtraction(title=None, content=text, content_format=fmt, method="raw_text")
