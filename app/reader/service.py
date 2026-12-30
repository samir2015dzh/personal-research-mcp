"""Web Reader service: read_url's pipeline (plan-original 4.5, adapted §6).

1. Validate the URL and check its addresses (SSRF, 10.3) -- before anything,
   so no internal URL is ever sent to a provider either.
2. Local probe: one GET through the SSRF-safe fetcher. It gives the HTTP
   status, final URL and content type that providers do not report, and
   identifies PDFs / images / video without downloading them (4.6). Pages that
   do not exist (404 / 410) stop here; other probe failures do not, because a
   provider may still reach a site that blocks us.
3. Extraction chain in configured order (Tavily Extract -> DeepSeek Fetch ->
   AnySearch Extract -> local). The first tier with enough clean content
   answers. A weak result (too short, login / verification wall, JavaScript
   shell) does not count: the next tier is tried, and if none succeeds the
   call fails with READ_FAILED, an explicit reason (LOGIN_REQUIRED,
   JS_REQUIRED, HTTP_ERROR, FETCH_FAILED, EXTRACTION_FAILED), every attempt,
   and a short preview of the best weak text for diagnosis. Such a failure is
   remembered for a few minutes when every provider tier was actually called
   (`failure_cache_ttl_seconds`), so a retry does not walk the chain again.
   Identical reads in flight at the same time (same URL and depth) are
   merged, as identical searches are in the provider gateway: the first one
   reads, the others wait and are answered from its page, booked as cache
   hits. If it fails, a waiter that finds no remembered failure reads itself.
   An ordinary call never waits on a research job's read.
4. HTTP success, page load, extraction and completeness are reported
   separately (4.5). Providers do not report completeness: `complete` is null
   for provider tiers unless the provider marks truncation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import anyio
import httpx2

from app.providers.base import ErrorCode, ExtractResult, ProviderError
from app.reader import extract as ex
from app.reader.config import ReaderConfig
from app.reader.fetch import Fetcher, FetchError, FetchResult
from app.reader.url_security import Resolver, SafeTarget, UrlBlocked, check_url, system_resolver
from app.research.budget import active_budget
from app.search.gateway import ProviderGateway
from app.search.normalize import source_domain
from app.services.cache import SearchCache, request_hash

logger = logging.getLogger("app.reader")

NOT_FOUND_STATUSES = (404, 410)
LOCAL_EXTRACTIONS = 4  # local page extractions running at the same time
BINARY_TYPES = (ex.PDF, ex.IMAGE, ex.VIDEO, ex.AUDIO, ex.BINARY)
METHOD_NAMES = {
    "tavily": "tavily_extract",
    "deepseek": "deepseek_fetch",
    "anysearch": "anysearch_extract",
    "local": "local",
    "exa": "exa_contents",
}


class ReadFailed(Exception):
    def __init__(self, payload: dict[str, Any], providers: list[str]):
        self.payload = payload
        self.providers = providers
        super().__init__(payload.get("reason", "READ_FAILED"))


@dataclass
class TierAttempt:
    tier: str
    ok: bool
    chars: int = 0
    latency_ms: int | None = None
    billed: str | None = None
    error: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    called: bool = True  # False when refused before any upstream contact

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tier": self.tier, "status": "ok" if self.ok else "error"}
        if self.ok or self.chars:
            out["chars"] = self.chars
        if self.latency_ms is not None:
            out["latency_ms"] = self.latency_ms
        if self.billed:
            out["billed"] = self.billed
        if self.error:
            out["error"] = self.error
        if self.warnings:
            out["warnings"] = self.warnings
        return out


@dataclass
class Candidate:
    tier: str
    title: str | None
    content: str
    content_format: str
    published_at: str | None
    complete: bool | None
    warnings: list[str]
    metadata: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


@dataclass
class _ReadFlight:
    """One read in progress that identical reads wait for."""

    done: anyio.Event
    background: bool  # started by a research job
    value: dict[str, Any] | None = None  # the page as stored in the cache, once it was read


@dataclass
class ReadOutcome:
    payload: dict[str, Any]
    providers: list[str]
    cache_hit: bool
    costs: dict[str, float]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def page_key_url(target: SafeTarget) -> str:
    """URL identity for the page cache: exactly the page that was asked for.
    Only what cannot change the response is folded -- letter case of scheme
    and host, a default port, the fragment. `normalize_url` (search-result
    de-duplication) is deliberately not used here: it also merges http/https,
    www / bare domain and trailing slashes, which can be different pages."""
    parts = urlsplit(target.url)
    return urlunsplit((target.scheme, target.host_header(), parts.path or "/", parts.query, ""))


class WebReader:
    def __init__(
        self,
        config: ReaderConfig,
        gateway: ProviderGateway,
        cache: SearchCache,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
    ):
        self.config = config
        self.gateway = gateway
        self.cache = cache
        self.resolver = resolver
        self._flights: dict[str, _ReadFlight] = {}
        # Parsing a page is CPU work on third-party input, with no deadline (a
        # thread cannot be stopped). A few at a time: pages built to be slow to
        # parse then tie up these slots, not the whole worker pool that
        # authentication and every database call also run on.
        self._extracting = anyio.CapacityLimiter(LOCAL_EXTRACTIONS)
        self.fetcher = Fetcher(
            user_agent=config.user_agent,
            timeout=config.fetch_timeout_seconds,
            connect_timeout=config.fetch_connect_timeout_seconds,
            total_timeout=config.fetch_total_timeout_seconds,
            max_bytes=config.max_download_bytes,
            max_redirects=config.max_redirects,
            transport=transport,
            resolver=resolver,
        )

    async def read(
        self,
        url: str,
        *,
        max_content_length: int | None = None,
        extraction_depth: str = "basic",
        include_metadata: bool = False,
        preferred_extractor: str | None = None,
        usage_id: int | None = None,
        client_id: str = "unknown",
    ) -> ReadOutcome:
        """`preferred_extractor` (a reader tier) is tried first, then the rest of
        the configured chain -- the way search tools' preferred_provider works.
        A cached copy of the page (any tier) is still returned as is."""
        limit = min(max_content_length or self.config.default_max_content_length, self.config.max_content_length_cap)
        try:
            target = await check_url(url, self.resolver)
        except UrlBlocked as exc:
            raise ReadFailed({**exc.to_dict(), "url": url}, []) from None

        key_url = page_key_url(target)
        key = request_hash("reader", "read_url", {"url": key_url, "depth": extraction_depth})
        # A recent failure of the same read (same URL, depth and extractor
        # preference) after provider tiers were called: answer from memory
        # instead of walking -- and waiting for -- every tier again.
        failure_ttl = self.config.failure_cache_ttl_seconds
        failure_key = request_hash("reader", "read_url_failed", {
            "url": key_url, "depth": extraction_depth, "preferred": preferred_extractor or "",
        })
        background = active_budget() is not None
        waited = False
        while True:
            cached = await anyio.to_thread.run_sync(self.cache.get, key)
            if cached is not None:
                return await self._from_copy(cached, key, url, limit, include_metadata, usage_id, client_id)
            if failure_ttl > 0:
                await self._raise_remembered(failure_key, failure_ttl, url, usage_id, client_id)
            # No await between this look-up and registering our own flight below:
            # two identical reads can never both conclude that nobody is reading.
            flight = self._flights.get(key)
            if flight is None or (flight.background and not background) or waited:
                break
            # The same page is being read right now (another device, or a retry
            # while the first call still runs): wait for it instead of walking --
            # and paying for -- the chain a second time.
            await flight.done.wait()
            if flight.value is not None:
                return await self._from_copy(flight.value, key, url, limit, include_metadata, usage_id, client_id)
            # It failed or produced nothing to keep: look again (its failure may be
            # remembered now), else read ourselves, as each call did before the merge.
            # A call waits only once, so a page that keeps failing costs it at most
            # one extra read's time, however many identical calls are queued.
            waited = True

        flight = _ReadFlight(anyio.Event(), background)
        # An ordinary call passing a research job's flight takes its place, as in the
        # provider gateway: later ordinary calls wait on this one, never on the job.
        self._flights[key] = flight
        try:
            return await self._read_page(
                url, target, key, failure_key, failure_ttl, limit, extraction_depth, include_metadata,
                preferred_extractor, usage_id, client_id, flight,
            )
        finally:
            if self._flights.get(key) is flight:
                del self._flights[key]
            flight.done.set()

    async def _from_copy(
        self, stored: dict[str, Any], key: str, url: str, limit: int, include_metadata: bool,
        usage_id: int | None, client_id: str,
    ) -> ReadOutcome:
        """Answer from a stored copy of the page: the cache, or an identical read
        that just finished. Booked as a cache hit; nothing is called or billed."""
        await anyio.to_thread.run_sync(
            lambda: self.gateway.usage.record_cache_hit(
                usage_id=usage_id, client_id=client_id, provider="reader", operation="read_url",
                request_hash=key, result_count=1,
            )
        )
        payload = _finish(dict(stored), limit, include_metadata)
        payload["url"] = url  # as asked now (the stored copy may differ in case or fragment)
        payload["cache_hit"] = True
        return ReadOutcome(payload, [], True, {})

    async def _raise_remembered(
        self, failure_key: str, failure_ttl: int, url: str, usage_id: int | None, client_id: str
    ) -> None:
        remembered = await anyio.to_thread.run_sync(self.cache.get, failure_key)
        if not (isinstance(remembered, dict) and isinstance(remembered.get("failure"), dict)):
            return
        await anyio.to_thread.run_sync(
            lambda: self.gateway.usage.record_cache_hit(
                usage_id=usage_id, client_id=client_id, provider="reader", operation="read_url",
                request_hash=failure_key, result_count=0,
            )
        )
        again = dict(remembered["failure"])
        again.update(url=url, cache_hit=True, estimated_cost={})
        again["notes"] = [
            *again.get("notes", []),
            f"this failure is remembered from {again.get('fetched_at')}: no tier was called again; "
            f"the read is retried for real once it is {failure_ttl}s old (a different "
            "preferred_extractor is tried at once)",
        ]
        raise ReadFailed(again, [])

    async def _read_page(
        self, url: str, target: SafeTarget, key: str, failure_key: str, failure_ttl: int, limit: int,
        extraction_depth: str, include_metadata: bool, preferred_extractor: str | None,
        usage_id: int | None, client_id: str, flight: _ReadFlight,
    ) -> ReadOutcome:
        """Probe the page and walk the extraction chain (no stored copy, nobody else reading it)."""
        fetched_at = _now_iso()
        probe, probe_error = await self._probe(url, target)
        final_url = probe.final_url if probe else target.url
        base: dict[str, Any] = {
            "url": url,
            "final_url": final_url,
            "domain": source_domain(final_url),
            "http_status": probe.http_status if probe else None,
            "content_type": probe.content_type if probe else None,
            "content_length": probe.content_length if probe else None,
            "redirects": probe.redirects if probe else [],
            "fetched_at": fetched_at,
        }
        notes: list[str] = []
        if probe_error is not None:
            notes.append(f"local probe failed ({probe_error.code}): {probe_error.message}")
        gh = ex.github_kind(final_url)
        if gh:
            base["github"] = {
                "host": gh,
                "hint": "GitHub content is better read with the github_* tools (github_get_repo, "
                "github_list_tree, github_read_file, github_get_pr, github_get_issues, ...): exact files at a "
                "pinned commit, with completeness flags. Read here as an ordinary web page.",
            }

        resource = ex.classify(probe.content_type, final_url) if probe else ex.guess_from_url(final_url)
        base["resource_type"] = resource

        # Page does not exist: no provider can do better, do not pay for it.
        if probe is not None and probe.http_status in NOT_FOUND_STATUSES:
            raise ReadFailed(
                {**base, "error": "READ_FAILED", "reason": "PAGE_NOT_FOUND",
                 "message": f"the page returned HTTP {probe.http_status}",
                 "status": _status(probe, extracted=False, complete=None), "attempts": [], "notes": notes},
                [],
            )
        # Plan 4.6: PDFs (and other binaries) are identified, never parsed.
        if resource in BINARY_TYPES:
            payload = {
                **base,
                "title": None,
                "content": None,
                "content_format": None,
                "published_at": None,
                "extraction": {"method": "none", "reason": f"{resource} resources are identified only"},
                "status": _status(probe, extracted=False, complete=None),
                "truncated": False,
                "attempts": [],
                "notes": notes + [
                    f"{resource} is not downloaded or parsed by read_url; the client should fetch it itself"
                ],
                "estimated_cost": {},
                "cache_hit": False,
            }
            return ReadOutcome(_finish(payload, limit, include_metadata), [], False, {})

        attempts: list[TierAttempt] = []
        candidates: list[Candidate] = []
        costs: dict[str, float] = {}
        winner: Candidate | None = None
        local_meta: dict[str, Any] = {}
        local_cache: list[ex.LocalExtraction | None] = []
        chain = list(self.config.chain)
        if preferred_extractor:
            chain = [preferred_extractor] + [t for t in chain if t != preferred_extractor]
        # Provider tiers rarely return a title or metadata, and the probe already
        # has the page: take them from it (metadata pass only, no main-content
        # extraction) in a worker thread while the tiers run, so it adds no
        # latency. Not when the local tier goes first: that one extracts all of it.
        # And not when every extraction slot is taken: an answer a provider tier
        # already gave must not wait behind other pages' parsing for a bonus.
        page_meta: list[ex.PageMetadata | None] = []
        want_meta = (probe is not None and probe.ok and bool(probe.body) and resource == ex.HTML
                     and chain[:1] != ["local"])

        async def read_page_meta() -> None:
            assert probe is not None
            body, charset = probe.body or b"", probe.charset
            if not self._extracting.available_tokens:
                return
            try:
                got = await anyio.to_thread.run_sync(
                    lambda: ex.extract_html_metadata(body, charset, final_url), limiter=self._extracting
                )
            except Exception:  # metadata is a bonus: never fail a paid read over it
                logger.exception("read_url: page metadata extraction failed for %s", source_domain(final_url))
                got = None
            page_meta.append(got)

        chain_error: Exception | None = None
        async with anyio.create_task_group() as tg:
            if want_meta:
                tg.start_soon(read_page_meta)
            try:
                for tier in chain:
                    if tier == "local":
                        cand = await self._local(probe, final_url, attempts, local_cache)
                    else:
                        cand = await self._provider(
                            tier, final_url, extraction_depth, attempts, costs, usage_id, client_id
                        )
                    if cand is None:
                        continue
                    if cand.warnings:
                        candidates.append(cand)
                        continue
                    winner = cand
                    break
            except Exception as exc:  # re-raised below as is, not wrapped in an ExceptionGroup
                chain_error = exc
                tg.cancel_scope.cancel()
        if chain_error is not None:
            raise chain_error
        local_title: str | None = None
        local_info: ex.LocalExtraction | ex.PageMetadata | None = local_cache[0] if local_cache else None
        if local_info is None and winner is not None and page_meta:
            local_info = page_meta[0]
        if local_info is not None:
            local_meta, local_title = local_info.metadata, local_info.title

        providers = [a.tier for a in attempts if a.called and a.tier != "local"]
        if winner is None:
            reason = _failure_reason(probe, attempts)
            failure: dict[str, Any] = {
                **base, "error": "READ_FAILED", "reason": reason, "message": _REASON_TEXT[reason],
                "status": _status(probe, extracted=False, complete=None),
                "attempts": [a.to_dict() for a in attempts], "notes": notes,
                "estimated_cost": costs,
            }
            if candidates:
                best = max(candidates, key=lambda c: len(c.content))
                failure["preview"] = {"tier": best.tier, "text": best.content[:500]}
            refused_locally = any(not a.called for a in attempts if a.tier != "local")
            if failure_ttl > 0 and providers and not refused_locally:
                # Remembered only when every provider tier of the chain was really
                # called and failed. A tier refused locally (no key, provider or
                # research-job budget, QPS) was not tried: the next caller may
                # get further, so that failure is not this URL's verdict.
                remember = {"failure": {**failure, "cache_hit": False}}
                await anyio.to_thread.run_sync(
                    lambda: self.cache.put(failure_key, "reader", final_url, remember, ttl_seconds=failure_ttl)
                )
            raise ReadFailed(failure, providers)

        metadata = {**local_meta, **winner.metadata}
        if probe is not None:
            metadata.setdefault("response_headers", probe.headers)
        payload = {
            **base,
            "title": winner.title or local_title,
            "content": winner.content,
            "content_format": winner.content_format,
            "published_at": winner.published_at or (local_info.published_at if local_info else None),
            "extraction": {"method": METHOD_NAMES[winner.tier], "tier": winner.tier},
            "status": _status(probe, extracted=True, complete=winner.complete),
            "attempts": [a.to_dict() for a in attempts],
            "notes": notes + winner.notes,
            "estimated_cost": costs,
            "metadata": metadata,
            "cache_hit": False,
        }
        # A research job whose budget refused a provider tier got a lesser copy
        # for a reason of its own (job stopped, max_credits, the research share of
        # a provider budget). That copy is the job's: sharing it gave every other
        # client the local-tier text for the cache lifetime, attempts included.
        private = active_budget() is not None and any(
            not a.called and (a.error or {}).get("code") == ErrorCode.BUDGET_EXHAUSTED
            for a in attempts if a.tier != "local"
        )
        if not private:
            stored = dict(payload)
            stored["content"] = winner.content[: self.config.max_content_length_cap]
            flight.value = stored  # identical reads waiting on this one are answered from it
            try:
                await anyio.to_thread.run_sync(lambda: self.cache.put(key, "reader", final_url, stored))
            except Exception:  # the read is done (and maybe paid for): a failing cache must not lose it
                logger.exception("read_url: could not cache the copy of %s", source_domain(final_url))
        return ReadOutcome(_finish(payload, limit, include_metadata), providers, False, costs)

    # ---- steps ------------------------------------------------------------------
    async def _probe(self, url: str, target: SafeTarget) -> tuple[FetchResult | None, FetchError | None]:
        try:
            return await self.fetcher.fetch(url, first=target), None
        except UrlBlocked as exc:
            raise ReadFailed({**exc.to_dict(), "url": url}, []) from None
        except FetchError as exc:
            logger.info("read_url probe failed: code=%s host=%s", exc.code, target.host)
            return None, exc

    async def _local(
        self,
        probe: FetchResult | None,
        final_url: str,
        attempts: list[TierAttempt],
        local_cache: list[ex.LocalExtraction | None],
    ) -> Candidate | None:
        if probe is None:
            attempts.append(TierAttempt("local", False, error={"code": "FETCH_FAILED"}, called=False))
            return None
        if not probe.ok:
            attempts.append(TierAttempt("local", False, error={"code": "HTTP_ERROR", "http_status": probe.http_status}))
            return None
        if not probe.body:
            attempts.append(TierAttempt("local", False, error={"code": "EMPTY_BODY"}))
            return None
        # CPU-bound (lxml + trafilatura; seconds for a multi-megabyte page): run it
        # in a worker thread, never on the event loop that serves every other request.
        body, charset, content_type = probe.body, probe.charset, probe.content_type
        try:
            if content_type in ("text/html", "application/xhtml+xml"):
                got = await anyio.to_thread.run_sync(
                    lambda: ex.extract_html(body, charset, final_url), limiter=self._extracting
                )
            else:
                got = await anyio.to_thread.run_sync(
                    lambda: ex.extract_text(body, charset, content_type, final_url), limiter=self._extracting
                )
        except Exception:
            # The page decides what the parsers are fed. A page they choke on is a
            # failed tier, like any other: it used to end the whole call as
            # INTERNAL_ERROR after the provider tiers had been paid for, and --
            # never remembered -- again on every retry.
            logger.exception("read_url: local extraction failed for %s", source_domain(final_url))
            attempts.append(TierAttempt("local", False, error={"code": "EXTRACTION_ERROR"}))
            return None
        local_cache.append(got)
        warnings: list[str] = []  # blocking: this tier did not really read the page
        if got.js_required:
            warnings.append("JS_REQUIRED: the page appears to need JavaScript; little server-side text")
        if got.login_suspected:
            warnings.append("LOGIN_REQUIRED: the page looks like a login or verification wall")
        if len(got.content) < self.config.min_content_chars:
            warnings.append(f"CONTENT_TOO_SHORT: under {self.config.min_content_chars} characters extracted")
        notes: list[str] = []
        if probe.body_truncated:
            notes.append(f"local download stopped at {self.config.max_download_bytes} bytes; content is partial")
        attempts.append(TierAttempt("local", not warnings, chars=len(got.content), warnings=warnings))
        if not got.content:
            return None
        meta = dict(got.metadata)
        meta["extractor"] = got.method
        complete = not warnings and not probe.body_truncated
        return Candidate(
            "local", got.title, got.content, got.content_format, got.published_at, complete, warnings, meta, notes
        )

    async def _provider(
        self,
        tier: str,
        url: str,
        depth: str,
        attempts: list[TierAttempt],
        costs: dict[str, float],
        usage_id: int | None,
        client_id: str,
    ) -> Candidate | None:
        try:
            out = await self.gateway.extract(
                tier, url, depth=depth, timeout=self.config.provider_timeout_seconds,
                usage_id=usage_id, client_id=client_id,
            )
        except ProviderError as exc:
            called = exc.code not in (ErrorCode.NOT_CONFIGURED, ErrorCode.BUDGET_EXHAUSTED) and not (
                exc.code == ErrorCode.RATE_LIMITED and exc.http_status is None
            )
            attempts.append(TierAttempt(tier, False, error=exc.to_dict(), called=called))
            return None
        res: ExtractResult = out.result
        cfg = self.gateway.configs[tier]
        if out.estimated_cost is not None and out.currency:
            costs[out.currency] = round(costs.get(out.currency, 0.0) + out.estimated_cost, 6)
        content = res.content.strip()
        warnings: list[str] = []
        if ex.login_suspected(url, content):
            warnings.append("LOGIN_REQUIRED: the extracted text looks like a login or verification wall")
        if len(content) < self.config.min_content_chars:
            warnings.append(f"CONTENT_TOO_SHORT: under {self.config.min_content_chars} characters extracted")
        attempts.append(
            TierAttempt(
                tier, not warnings, chars=len(content), latency_ms=out.latency_ms,
                billed=f"{out.billed_units:g} {cfg.billing.unit}", warnings=warnings,
            )
        )
        complete = False if res.truncated else None
        return Candidate(tier, res.title, content, res.content_format, res.published_at, complete, warnings,
                         {}, list(res.notes))


_REASON_TEXT = {
    "LOGIN_REQUIRED": "the page is behind a login or verification wall",
    "HTTP_ERROR": "the page returned an HTTP error and no extractor produced content",
    "FETCH_FAILED": "the page could not be fetched and no extractor produced content",
    "EXTRACTION_FAILED": "the page loaded but no extractor produced usable content",
    "JS_REQUIRED": "the page needs JavaScript to render and no extractor produced content",
}


def _failure_reason(probe: FetchResult | None, attempts: list[TierAttempt]) -> str:
    warnings = [w for a in attempts for w in a.warnings]
    if (probe is not None and probe.http_status == 401) or any(w.startswith("LOGIN_REQUIRED") for w in warnings):
        return "LOGIN_REQUIRED"
    if any(w.startswith("JS_REQUIRED") for w in warnings):
        return "JS_REQUIRED"
    if probe is None:
        return "FETCH_FAILED"
    if not probe.ok:
        return "HTTP_ERROR"
    return "EXTRACTION_FAILED"


def _status(probe: FetchResult | None, *, extracted: bool, complete: bool | None) -> dict[str, Any]:
    """Plan 4.5: request success, page load, extraction and completeness are distinct."""
    return {
        "http_ok": None if probe is None else probe.ok,
        "page_loaded": None if probe is None else (probe.ok and (probe.body is not None or probe.content_type is not None)),
        "extracted": extracted,
        "complete": complete,
    }


def _finish(payload: dict[str, Any], limit: int, include_metadata: bool) -> dict[str, Any]:
    out = dict(payload)
    content = out.get("content")
    if isinstance(content, str):
        out["original_length"] = len(content)
        if len(content) > limit:
            out["content"] = content[:limit]
            out["truncated"] = True
        else:
            out["truncated"] = False
        out["content_length_returned"] = len(out["content"])
    if not include_metadata:
        out.pop("metadata", None)
    return out
