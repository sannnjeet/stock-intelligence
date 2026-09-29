"""News-sitemap adapter.

A Google News sitemap (``<urlset>`` with the ``news:`` namespace) lists a
publisher's recent articles with their publication dates. That gives a real,
if limited, backfill window - conventionally the last 48 hours - which is more
than an RSS feed offers.

Only sitemaps the publisher advertises are read, and robots.txt still applies:
:class:`~backend.sources.http.HttpFetcher` refuses a disallowed path.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from backend.models.enums import BackfillCapability, SourceTier
from backend.normalization.text import clean_headline
from backend.normalization.timestamps import best_timestamp
from backend.sources.base import NewsSource, RawItem, SourceUnavailable
from backend.sources.http import HttpFetcher, HttpResponse
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import PRECISION_UNKNOWN, TimeWindow, now_utc

logger = get_logger(__name__)

#: How far back a news sitemap conventionally reaches.
SITEMAP_LOOKBACK = timedelta(hours=48)


class SitemapSource(NewsSource):
    """A news sitemap listing recent articles."""

    source_group = "news"
    tier = SourceTier.CREDIBLE_NEWS
    backfill_capability = BackfillCapability.SITEMAP

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        tier = SourceTier.parse(self.config.get("tier"), SourceTier.CREDIBLE_NEWS)
        if tier is not None:
            self.tier = tier
        self.fetcher: HttpFetcher | None = self.config.get("fetcher")
        #: Set during parse so truncation can be reported accurately.
        self._oldest_seen = None
        self._entry_count = 0

    async def fetch(self, window: TimeWindow | None = None) -> HttpResponse:
        if not self.url:
            raise SourceUnavailable(self.name, "no sitemap URL configured")

        fetcher = self.fetcher
        owns_fetcher = fetcher is None
        if fetcher is None:
            fetcher = HttpFetcher()
        try:
            return await fetcher.get(
                self.url,
                source_name=self.name,
                rate_limit_seconds=self.rate_limit_seconds,
                raw_suffix="xml",
            )
        finally:
            if owns_fetcher:
                await fetcher.close()

    def parse(self, response: Any) -> list[Any]:
        """Parse ``<url>`` entries out of the sitemap."""
        from bs4 import BeautifulSoup

        text = getattr(response, "text", None)
        if text is None and isinstance(response, dict):
            text = response.get("text")
        if not text:
            raise ValueError("empty sitemap body")

        try:
            soup = BeautifulSoup(text, "xml")
        except Exception:
            soup = BeautifulSoup(text, "html.parser")

        entries = soup.find_all("url")
        if not entries:
            # A sitemap index points at other sitemaps; that needs an explicit
            # second fetch, which this adapter does not do silently.
            if soup.find("sitemapindex") or soup.find_all("sitemap"):
                raise ValueError(
                    "URL is a sitemap index, not a news sitemap - configure the "
                    "individual news sitemap URL instead"
                )
            raise ValueError("no <url> entries found in sitemap")

        self._entry_count = len(entries)
        return entries

    def normalize(self, item: Any) -> RawItem | None:
        loc = item.find("loc")
        url = loc.get_text(strip=True) if loc else None
        if not url:
            return None

        news = item.find("news")
        title_tag = (news.find("title") if news else None) or item.find("title")
        headline = clean_headline(title_tag.get_text() if title_tag else None)

        date_tag = (news.find("publication_date") if news else None) or item.find("lastmod")
        published = best_timestamp(
            date_tag.get_text(strip=True) if date_tag else None, now=now_utc()
        )

        if not headline:
            # A sitemap entry with no title is still a real article URL, but
            # without a headline there is nothing to classify or display, so
            # it is dropped rather than stored as a blank row.
            return None

        metadata: dict[str, Any] = {"via": "sitemap"}
        keywords_tag = news.find("keywords") if news else None
        if keywords_tag:
            metadata["keywords"] = [
                k.strip() for k in keywords_tag.get_text().split(",") if k.strip()
            ][:10]
        if published.reason:
            metadata["published_problem"] = published.reason

        return RawItem(
            source_name=self.name,
            original_headline=headline,
            url=url,
            summary=None,
            published_at=published.value,
            published_precision=published.precision if published.known else PRECISION_UNKNOWN,
            raw_metadata=metadata,
        )

    def supports_window(self, window: TimeWindow) -> bool:
        """A news sitemap can only serve roughly the last 48 hours."""
        return window.duration <= SITEMAP_LOOKBACK

    def detect_truncation(self, records: list[Any]) -> bool:
        """A sitemap is capped at 1000 entries by the standard."""
        return len(records) >= 1000


def build(config: dict[str, Any]) -> SitemapSource:
    return SitemapSource(config)


__all__ = ["SitemapSource", "SITEMAP_LOOKBACK", "build"]
