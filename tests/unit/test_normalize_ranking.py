from datetime import UTC, datetime

import pytest

from app.providers.base import SearchRequest, SearchResult
from app.search.config import FallbackConfig, Route
from app.search.normalize import (
    domain_matches,
    normalize_url,
    source_domain,
    to_utc_iso,
)
from app.search.ranking import (
    INSUFFICIENT,
    LOW_RELEVANCE,
    NO_AUTHORITATIVE_SOURCE,
    STALE,
    TOO_MANY_DUPLICATES,
    assess,
    dedupe,
    merge,
    query_terms,
)


def r(url, title="python asyncio", snippet="", provider="tavily", published=None):
    return SearchResult(title, url, snippet, None, published, source_domain(url), provider, None, {})


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("https://www.Example.com/a/?utm_source=x&b=2&a=1#frag", "http://example.com:80/a?a=1&b=2"),
        ("https://example.com/", "https://example.com"),
        ("https://example.com//x//", "https://example.com/x"),
    ],
)
def test_normalize_url_equivalences(a, b):
    assert normalize_url(a) == normalize_url(b)


def test_normalize_url_keeps_meaningful_differences():
    assert normalize_url("https://example.com/a?id=1") != normalize_url("https://example.com/a?id=2")
    assert normalize_url("https://example.com:8443/a") != normalize_url("https://example.com/a")


def test_dates():
    assert to_utc_iso("2025-02-23T08:18:30+08:00") == "2025-02-23T00:18:30Z"
    assert to_utc_iso("Tue, 11 Mar 2025 17:00:00 GMT") == "2025-03-11T17:00:00Z"
    assert to_utc_iso("2026-10-01T00:00:00Z") == "2026-10-01T00:00:00Z"
    for bad in (None, "", "yesterday", 12345):
        assert to_utc_iso(bad) is None


def test_domain_matching():
    assert domain_matches("docs.python.org", ["python.org"])
    assert domain_matches("chinatax.gov.cn", ["gov.cn"])
    assert not domain_matches("notpython.org", ["python.org"])
    assert source_domain("https://WWW.Example.COM/x") == "example.com"


def test_query_terms_handle_english_cjk_and_operators():
    assert query_terms("How does the Python asyncio TaskGroup work site:python.org") == {"python", "asyncio", "taskgroup", "work"}
    assert query_terms("个人所得税") == {"个人", "人所", "所得", "得税"}


CFG = FallbackConfig(min_results=3, relevance_token_ratio=0.3, min_relevant_ratio=0.4, max_duplicate_ratio=0.4,
                     max_stale_ratio=0.5, authoritative_domains=("python.org", "gov.cn", "arxiv.org"))
ROUTE = Route("general", "tavily", "anysearch")
STRICT = Route("academic", "anysearch", "tavily", require_authoritative_source=True)
REQ = SearchRequest("python asyncio", max_results=10)


def test_assess_healthy_results_trigger_nothing():
    results = [r(f"https://site{i}.com/p") for i in range(5)]
    assert assess(results, REQ, ROUTE, CFG).reasons == []


def test_assess_each_trigger():
    assert INSUFFICIENT in assess([r("https://a.com")], REQ, ROUTE, CFG).reasons
    off_topic = [r(f"https://s{i}.com", title="cooking recipes") for i in range(5)]
    assert LOW_RELEVANCE in assess(off_topic, REQ, ROUTE, CFG).reasons
    dups = [r("https://a.com/x"), r("https://www.a.com/x/"), r("http://a.com/x"), r("https://a.com/x#top"), r("https://b.com"), r("https://c.com")]
    a = assess(dups, REQ, ROUTE, CFG)
    assert TOO_MANY_DUPLICATES in a.reasons and a.unique_count == 3
    plain = [r(f"https://blog{i}.com") for i in range(5)]
    assert NO_AUTHORITATIVE_SOURCE in assess(plain, REQ, STRICT, CFG).reasons
    assert NO_AUTHORITATIVE_SOURCE not in assess([*plain, r("https://arxiv.org/abs/1")], REQ, STRICT, CFG).reasons
    now = datetime(2026, 11, 14, tzinfo=UTC)
    old = [r(f"https://s{i}.com", published="2020-01-01T00:00:00Z") for i in range(4)]
    timed = SearchRequest("python asyncio", time_range="month")
    assert STALE in assess(old, timed, ROUTE, CFG, now=now).reasons
    assert STALE not in assess(old, REQ, ROUTE, CFG, now=now).reasons  # no time_range asked


def test_small_max_results_does_not_count_as_insufficient():
    req = SearchRequest("python asyncio", max_results=1)
    assert INSUFFICIENT not in assess([r("https://a.com")], req, ROUTE, CFG).reasons


def test_dedupe_records_other_providers():
    out, dropped = dedupe([r("https://a.com/x"), r("https://a.com/x/", provider="anysearch"), r("https://b.com")])
    assert dropped == 1 and len(out) == 2
    assert out[0].metadata["also_returned_by"] == ["anysearch"]


def test_merge_orders_by_local_score_and_truncates():
    primary = [r("https://blog.com/1", title="unrelated"), r("https://a.com/x")]
    secondary = [r("https://docs.python.org/x", provider="anysearch"), r("https://a.com/x", provider="anysearch")]
    merged = merge(primary, secondary, SearchRequest("python asyncio", max_results=2), CFG)
    assert [m.url for m in merged] == ["https://docs.python.org/x", "https://a.com/x"]
    assert merged[0].metadata["local_score"] == 1.25 and merged[0].score is None


# ---- 0.12.0 ------------------------------------------------------------------------

def test_dates_outside_what_utc_can_hold_are_no_date():
    """A backend's "no date" (year 1 in a zone east of UTC) raised OverflowError,
    which failed the whole provider call after it had been paid for."""
    assert to_utc_iso("0001-01-01T00:00:00+08:00") is None
    assert to_utc_iso("9999-12-31T23:59:59-05:00") is None
    assert to_utc_iso("0001-01-01T00:00:00Z") == "0001-01-01T00:00:00Z"


def test_query_strings_that_are_not_utf8_stay_distinct():
    """GBK-encoded query values all decoded to the same replacement characters,
    so different pages were dropped as duplicates of one another."""
    a = "https://bbs.example.cn/search?kw=%D6%D0%CE%C4"
    b = "https://bbs.example.cn/search?kw=%B2%E2%CA%D4"
    assert normalize_url(a) != normalize_url(b)
    assert normalize_url(a) == normalize_url(a + "&utm_source=x")
    assert normalize_url("https://example.com/?q=%E4%B8%AD%E6%96%87") == normalize_url("https://example.com/?q=中文")
