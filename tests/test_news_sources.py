"""RSS and sitemap adapter tests.

Fed from fixture payloads rather than the network, so the suite is offline and
deterministic. The live check is a separate command:
``python run.py --check-sources``.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.sources.http import HttpResponse
from backend.sources.news.rss import RssSource, _looks_like_html
from backend.sources.news.sitemap import SITEMAP_LOOKBACK, SitemapSource
from backend.utils.timeutils import (
    IST,
    PRECISION_DAY,
    PRECISION_UNKNOWN,
    TimeWindow,
    now_utc,
    to_ist,
)

RSS_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Example Markets</title>
<item>
  <title>Reliance bags Rs 1,250 crore order from NTPC</title>
  <link>https://example.test/news/reliance-order</link>
  <guid isPermaLink="false">example-12345</guid>
  <description>&lt;p&gt;The order will be executed over 24 months.&lt;/p&gt;</description>
  <pubDate>Tue, 12 Aug 2025 18:42:00 +0530</pubDate>
  <category>Markets</category>
</item>
<item>
  <title>TCS wins multi-year deal</title>
  <link>https://example.test/news/tcs-deal</link>
  <pubDate>Tue, 12 Aug 2025 17:10:00 +0530</pubDate>
</item>
<item>
  <title>Item with no date at all</title>
  <link>https://example.test/news/undated</link>
</item>
<item>
  <link>https://example.test/news/no-title</link>
  <pubDate>Tue, 12 Aug 2025 16:00:00 +0530</pubDate>
</item>
</channel></rss>
"""

ATOM_FEED = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Example Atom</title>
<entry>
  <title>Infosys announces buyback</title>
  <link rel="alternate" href="https://example.test/atom/infosys"/>
  <link rel="edit" href="https://example.test/atom/infosys/edit"/>
  <id>urn:uuid:1234</id>
  <updated>2025-08-12T09:15:00+05:30</updated>
  <summary>Board approved the proposal.</summary>
</entry>
</feed>
"""

MALFORMED_BUT_RECOVERABLE = """<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>Broken & Feed</title>
<item>
  <title>Still readable headline</title>
  <link>https://example.test/ok</link>
  <pubDate>Tue, 12 Aug 2025 18:42:00 +0530</pubDate>
</item>
</channel></rss>
"""

HTML_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/><title>Markets</title></head>
<body><h1>Markets</h1><p>This is a category page, not a feed.</p></body></html>
"""

SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
        xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
<url>
  <loc>https://example.test/news/kalpataru-orders</loc>
  <news:news>
    <news:publication><news:name>Example</news:name></news:publication>
    <news:publication_date>2025-08-12T18:42:00+05:30</news:publication_date>
    <news:title>Kalpataru Projects wins Rs 2,025 crore new orders</news:title>
    <news:keywords>orders,infrastructure</news:keywords>
  </news:news>
</url>
<url>
  <loc>https://example.test/news/no-title</loc>
  <lastmod>2025-08-12</lastmod>
</url>
</urlset>
"""

SITEMAP_INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://example.test/news-sitemap-1.xml</loc></sitemap>
</sitemapindex>
"""


def response(text: str, *, content_type: str = "application/xml") -> HttpResponse:
    return HttpResponse(
        url="https://example.test/feed",
        status_code=200,
        text=text,
        content=text.encode("utf-8"),
        headers={"content-type": content_type},
    )


def rss(**config) -> RssSource:
    return RssSource({"name": "test_feed", "url": "https://example.test/feed", **config})


# --------------------------------------------------------------------------- #
# RSS
# --------------------------------------------------------------------------- #

def test_declares_recent_items_only():
    """This is what makes the coverage gap honest."""
    source = rss()
    assert source.backfill_capability is BackfillCapability.RECENT_ITEMS_ONLY
    assert not source.supports_window(
        TimeWindow(now_utc().replace(microsecond=0), now_utc())
    )


def test_tier_gives_reported_status():
    assert rss().tier is SourceTier.CREDIBLE_NEWS
    assert rss().default_status is ConfirmationStatus.REPORTED


def test_tier_can_be_overridden_from_config():
    source = rss(tier="other_news")
    assert source.tier is SourceTier.OTHER_NEWS
    assert source.default_status is ConfirmationStatus.UNCONFIRMED


def test_parses_items_and_preserves_timestamps():
    source = rss()
    entries = source.parse(response(RSS_FEED))
    assert len(entries) == 4

    items = [source.normalize(entry) for entry in entries]
    items = [item for item in items if item is not None]
    # The entry with no title is dropped: nothing to classify or display.
    assert len(items) == 3

    first = items[0]
    assert first.original_headline == "Reliance bags Rs 1,250 crore order from NTPC"
    assert first.url == "https://example.test/news/reliance-order"
    assert first.external_id == "example-12345"
    assert to_ist(first.published_at) == datetime(2025, 8, 12, 18, 42, tzinfo=IST)
    # Description HTML is stripped for the summary.
    assert first.summary == "The order will be executed over 24 months."
    assert first.raw_metadata["feed"] == "Example Markets"
    assert first.category_hint == "Markets"


def test_an_item_with_no_date_keeps_an_unknown_timestamp():
    """It is kept and flagged, never given the fetch time."""
    source = rss()
    items = [source.normalize(e) for e in source.parse(response(RSS_FEED))]
    undated = next(i for i in items if i and i.original_headline.startswith("Item with no date"))
    assert undated.published_at is None
    assert not undated.has_known_time
    assert undated.published_precision == PRECISION_UNKNOWN
    # detected_at exists but must not stand in for publication.
    assert undated.detected_at is not None
    assert undated.best_time is None


def test_atom_link_rel_alternate_is_used():
    source = rss()
    entries = source.parse(response(ATOM_FEED))
    item = source.normalize(entries[0])
    assert item.url == "https://example.test/atom/infosys"
    assert to_ist(item.published_at) == datetime(2025, 8, 12, 9, 15, tzinfo=IST)


def test_guid_equal_to_the_link_is_not_stored_twice():
    """A guid that just repeats the URL adds nothing over ``url_hash``."""
    source = rss()
    entries = source.parse(response(RSS_FEED))
    tcs = source.normalize(entries[1])
    assert tcs.external_id is None


def test_html_instead_of_a_feed_gives_a_useful_error():
    """The commonest configuration mistake, and "malformed XML at line 6" is
    a useless way to report it."""
    source = rss()
    with pytest.raises(ValueError, match="HTML page, not an RSS/Atom feed"):
        source.parse(response(HTML_PAGE, content_type="text/html; charset=UTF-8"))


@pytest.mark.parametrize(
    "text,content_type,is_html",
    [
        (HTML_PAGE, "text/html", True),
        ("<html><body>x</body></html>", "text/html", True),
        (RSS_FEED, "application/xml", False),
        (ATOM_FEED, "application/xml", False),
        ("<rss version='2.0'></rss>", "text/html", False),
    ],
)
def test_html_detection(text, content_type, is_html):
    assert _looks_like_html(text, response(text, content_type=content_type)) is is_html


def test_empty_body_is_a_parse_error():
    source = rss()
    with pytest.raises(ValueError, match="empty feed body"):
        source.parse(response(""))


def test_malformed_feed_with_recoverable_entries_is_accepted():
    source = rss()
    entries = source.parse(response(MALFORMED_BUT_RECOVERABLE))
    assert len(entries) == 1
    assert source.normalize(entries[0]).original_headline == "Still readable headline"


def test_truncation_is_reported_for_a_non_empty_feed():
    """RSS has no pagination, so older items exist that this fetch cannot see."""
    source = rss()
    entries = source.parse(response(RSS_FEED))
    assert source.detect_truncation(entries) is True
    assert source.detect_truncation([]) is False


def test_display_headline_does_not_replace_the_original():
    source = rss()
    entries = source.parse(
        response(RSS_FEED.replace(
            "Reliance bags Rs 1,250 crore order from NTPC",
            "Exclusive: Reliance bags Rs 1,250 crore order - The Economic Times",
        ))
    )
    item = source.normalize(entries[0])
    # The original keeps the label and the publisher suffix exactly as published.
    assert item.original_headline == (
        "Exclusive: Reliance bags Rs 1,250 crore order - The Economic Times"
    )
    assert source.display_for(item) == "Reliance bags Rs 1,250 crore order"


def test_an_unknown_publisher_suffix_is_left_alone():
    """Only known outlet names are stripped.

    A generic "strip anything after a dash" rule would mangle real headlines
    like "Reliance bags order - NTPC Ltd".
    """
    source = rss()
    entries = source.parse(
        response(RSS_FEED.replace(
            "Reliance bags Rs 1,250 crore order from NTPC",
            "Reliance bags Rs 1,250 crore order - NTPC Ltd",
        ))
    )
    item = source.normalize(entries[0])
    assert source.display_for(item).endswith("NTPC Ltd")


@pytest.mark.asyncio
async def test_collect_wraps_everything_and_never_raises():
    class Stub(RssSource):
        async def fetch(self, window=None):
            return response(RSS_FEED)

    source = Stub({"name": "stub", "url": "https://example.test/feed"})
    result = await source.collect(None)
    assert result.ok
    assert result.item_count == 3
    assert len(result.undated_items) == 1
    assert len(result.timed_items) == 2
    assert result.truncated


@pytest.mark.asyncio
async def test_collect_reports_a_failed_fetch_without_raising():
    class Failing(RssSource):
        async def fetch(self, window=None):
            raise ConnectionError("dns failure")

    result = await Failing({"name": "bad", "url": "https://x.test/f"}).collect(None)
    assert not result.ok
    assert any("dns failure" in error for error in result.errors)


@pytest.mark.asyncio
async def test_a_source_with_no_url_is_unavailable_not_a_crash():
    result = await RssSource({"name": "nourl"}).collect(None)
    assert not result.ok
    assert any("no feed URL" in error for error in result.errors)


# --------------------------------------------------------------------------- #
# sitemap
# --------------------------------------------------------------------------- #

def sitemap_source(**config) -> SitemapSource:
    return SitemapSource(
        {"name": "test_sitemap", "url": "https://example.test/news-sitemap.xml", **config}
    )


def test_sitemap_declares_a_limited_lookback():
    source = sitemap_source()
    assert source.backfill_capability is BackfillCapability.SITEMAP
    short = TimeWindow(now_utc() - SITEMAP_LOOKBACK / 2, now_utc())
    long = TimeWindow(now_utc() - SITEMAP_LOOKBACK * 2, now_utc())
    assert source.supports_window(short)
    assert not source.supports_window(long)


def test_sitemap_parses_news_entries():
    source = sitemap_source()
    entries = source.parse(response(SITEMAP, content_type="application/xml"))
    assert len(entries) == 2

    items = [source.normalize(entry) for entry in entries]
    kept = [item for item in items if item is not None]
    # The entry with no news:title is dropped rather than stored blank.
    assert len(kept) == 1

    item = kept[0]
    assert item.original_headline == "Kalpataru Projects wins Rs 2,025 crore new orders"
    assert item.url == "https://example.test/news/kalpataru-orders"
    assert to_ist(item.published_at) == datetime(2025, 8, 12, 18, 42, tzinfo=IST)
    assert item.raw_metadata["keywords"] == ["orders", "infrastructure"]


def test_sitemap_index_is_reported_clearly():
    """Pointing at the index instead of the news sitemap is a config mistake."""
    source = sitemap_source()
    with pytest.raises(ValueError, match="sitemap index, not a news sitemap"):
        source.parse(response(SITEMAP_INDEX))


def test_sitemap_with_no_url_entries_is_a_parse_error():
    source = sitemap_source()
    with pytest.raises(ValueError, match="no <url> entries"):
        source.parse(response("<?xml version='1.0'?><urlset></urlset>"))


def test_sitemap_truncation_at_the_standard_limit():
    source = sitemap_source()
    assert source.detect_truncation([object()] * 1000) is True
    assert source.detect_truncation([object()] * 200) is False


def test_adapters_are_registered_under_their_config_names(registry):
    for adapter in ("rss", "atom", "sitemap"):
        assert registry.has_adapter(adapter), adapter
