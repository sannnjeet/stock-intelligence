"""RSS / Atom news adapter.

One adapter covers every feed in ``config/sources.yaml`` under ``news:``,
because the shape is the same: fetch the feed, parse it with ``feedparser``,
turn each entry into a :class:`~backend.sources.base.RawItem`.

Two behaviours matter for honesty downstream:

* **Backfill is ``recent_items_only``.** A feed holds only its latest items,
  so a fetch cannot vouch for the older part of a pre-market window. The
  adapter reports truncation and the coverage layer turns that into a stated
  gap rather than silence.
* **Timestamps are preserved, not invented.** ``published_parsed`` is used
  when feedparser supplies it; otherwise the raw string is parsed with
  recorded precision. An entry with no usable time keeps ``published_at =
  None`` and is flagged for review.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.models.enums import BackfillCapability, SourceTier
from backend.normalization.text import clean_headline, clean_summary, display_headline
from backend.normalization.timestamps import parse_entry_timestamps
from backend.sources.base import NewsSource, RawItem, SourceUnavailable
from backend.sources.http import HttpFetcher, HttpResponse
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import PRECISION_UNKNOWN, TimeWindow, now_utc

logger = get_logger(__name__)

#: feedparser exposes the symbol/ticker under various extension names.
_SYMBOL_KEYS = ("nse_symbol", "symbol", "ticker", "stock", "scrip")


class RssSource(NewsSource):
    """A single RSS or Atom feed."""

    source_group = "news"
    tier = SourceTier.CREDIBLE_NEWS
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        tier = SourceTier.parse(self.config.get("tier"), SourceTier.CREDIBLE_NEWS)
        if tier is not None:
            self.tier = tier
        capability = BackfillCapability.parse(
            self.config.get("backfill_capability"), BackfillCapability.RECENT_ITEMS_ONLY
        )
        if capability is not None:
            self.backfill_capability = capability
        #: Shared fetcher, injected by the pipeline so one client serves all
        #: sources and the per-host rate limiter actually applies.
        self.fetcher: HttpFetcher | None = self.config.get("fetcher")
        #: Set by :meth:`parse` so :meth:`detect_truncation` can be honest.
        self._entry_count = 0
        self._feed_title: str | None = None

    # --- fetch ------------------------------------------------------------

    async def fetch(self, window: TimeWindow | None = None) -> HttpResponse:
        """Fetch the feed.

        ``window`` is ignored: an RSS feed serves only its current contents,
        which is exactly what ``backfill_capability`` declares.
        """
        if not self.url:
            raise SourceUnavailable(self.name, "no feed URL configured")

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

    # --- parse ------------------------------------------------------------

    def parse(self, response: Any) -> list[Any]:
        """Parse the feed body into entries."""
        import feedparser

        text = getattr(response, "text", None)
        if text is None and isinstance(response, dict):
            text = response.get("text")
        if not text:
            raise ValueError("empty feed body")

        # A URL that serves the category page instead of a feed is the single
        # most common configuration mistake, and "malformed XML at line 6" is
        # a useless way to report it.
        if _looks_like_html(text, response):
            raise ValueError(
                "URL returned an HTML page, not an RSS/Atom feed - check the "
                "feed URL in config/sources.yaml (many sites advertise their "
                "feed via a <link rel=\"alternate\"> tag or a sitemap in "
                "robots.txt)"
            )

        parsed = feedparser.parse(text)

        # bozo means the XML was malformed. feedparser still recovers entries
        # most of the time, so this is a warning, not a failure - but if it
        # recovered nothing, that is a real parse error.
        if getattr(parsed, "bozo", 0):
            exception = getattr(parsed, "bozo_exception", None)
            if not parsed.entries:
                raise ValueError(f"malformed feed with no usable entries: {exception}")
            logger.debug("%s: feed is malformed but %d entries recovered (%s)",
                         self.name, len(parsed.entries), exception)

        feed_info = getattr(parsed, "feed", None)
        self._feed_title = (
            (feed_info.get("title") if isinstance(feed_info, dict) else None)
            or getattr(feed_info, "title", None)
        )
        self._entry_count = len(parsed.entries)
        return list(parsed.entries)

    # --- normalize --------------------------------------------------------

    def normalize(self, item: Any) -> RawItem | None:
        """Convert one feed entry into a :class:`RawItem`."""
        headline = clean_headline(_field(item, "title"))
        if not headline:
            # An entry with no title is navigation furniture, not an article.
            return None

        link = _first_link(item)
        timestamps = parse_entry_timestamps(item, now=now_utc())
        published = timestamps["published"]
        updated = timestamps["updated"]

        summary = clean_summary(
            _field(item, "summary") or _field(item, "description") or _content_text(item)
        )

        metadata: dict[str, Any] = {"feed": self._feed_title or self.name}
        if published.method != "none":
            metadata["published_parse"] = published.method
        if published.reason:
            metadata["published_problem"] = published.reason
        tags = _tags(item)
        if tags:
            metadata["tags"] = tags
        author = _field(item, "author")
        if author:
            metadata["author"] = str(author)[:200]

        return RawItem(
            source_name=self.name,
            original_headline=headline,
            url=link,
            external_id=_external_id(item, link, headline),
            summary=summary or None,
            published_at=published.value,
            published_precision=published.precision if published.known else PRECISION_UNKNOWN,
            source_updated_at=updated.value,
            symbol_hint=_symbol_hint(item),
            category_hint=tags[0] if tags else None,
            raw_metadata=metadata,
        )

    # --- truncation -------------------------------------------------------

    def detect_truncation(self, records: list[Any]) -> bool:
        """Is the feed showing everything it has, or a capped page?

        Always true for a non-empty feed: RSS has no pagination and publishers
        cap the item count, so older items exist that this fetch cannot see.
        Saying so is what makes the coverage gap honest.
        """
        return bool(records)

    def display_for(self, item: RawItem) -> str:
        """Shortened headline for presentation. The original is untouched."""
        return display_headline(item.original_headline)


# --------------------------------------------------------------------------- #
# feedparser helpers
# --------------------------------------------------------------------------- #

def _looks_like_html(text: str, response: Any) -> bool:
    """Is this an HTML page rather than a feed?

    Checked on the declared content type and the opening markup, not on the
    presence of HTML anywhere - feed descriptions legitimately contain HTML.
    """
    headers = getattr(response, "headers", None) or {}
    content_type = str(headers.get("content-type", "")).lower()
    head = text.lstrip()[:400].lower()

    if head.startswith(("<?xml", "<rss", "<feed", "<rdf:rdf")):
        return False
    if head.startswith(("<!doctype html", "<html")):
        return True
    # A declared HTML type with no feed root element in the opening markup.
    return "html" in content_type and "<rss" not in head and "<feed" not in head


def _field(entry: Any, name: str) -> Any:
    if isinstance(entry, dict):
        return entry.get(name)
    return getattr(entry, name, None)


def _first_link(entry: Any) -> str | None:
    """The entry's article URL.

    Atom entries carry several ``<link>`` elements; the ``alternate`` one is
    the article. Some Indian feeds put the real URL in ``id`` instead.
    """
    links = _field(entry, "links")
    if links:
        for link in links:
            rel = link.get("rel") if isinstance(link, dict) else getattr(link, "rel", None)
            href = link.get("href") if isinstance(link, dict) else getattr(link, "href", None)
            if href and (rel in (None, "alternate")):
                return str(href).strip()
        first = links[0]
        href = first.get("href") if isinstance(first, dict) else getattr(first, "href", None)
        if href:
            return str(href).strip()

    link = _field(entry, "link")
    if link:
        return str(link).strip()

    guid = _field(entry, "id") or _field(entry, "guid")
    if guid and str(guid).startswith(("http://", "https://")):
        return str(guid).strip()
    return None


def _external_id(entry: Any, link: str | None, headline: str) -> str | None:
    """The feed's own identifier for the entry.

    Used for the ``(source_id, external_id)`` uniqueness constraint, so a
    re-fetch updates rather than duplicates. A guid that is just the link adds
    nothing, so the link is left to do that job via ``url_hash``.
    """
    guid = _field(entry, "id") or _field(entry, "guid")
    if guid:
        guid = str(guid).strip()
        if guid and guid != link:
            return guid[:300]
    return None


def _content_text(entry: Any) -> str | None:
    content = _field(entry, "content")
    if not content:
        return None
    if isinstance(content, list) and content:
        first = content[0]
        value = first.get("value") if isinstance(first, dict) else getattr(first, "value", None)
        return str(value) if value else None
    if isinstance(content, dict):
        return content.get("value")
    return str(content)


def _tags(entry: Any) -> list[str]:
    tags = _field(entry, "tags")
    if not tags:
        category = _field(entry, "category")
        return [str(category).strip()] if category else []
    out: list[str] = []
    for tag in tags:
        term = tag.get("term") if isinstance(tag, dict) else getattr(tag, "term", None)
        if term:
            cleaned = str(term).strip()
            if cleaned and cleaned not in out:
                out.append(cleaned[:80])
    return out[:10]


def _symbol_hint(entry: Any) -> str | None:
    """A ticker the feed supplied, if any.

    Only a hint: resolution to an ISIN-keyed security happens in Phase 4, and
    a wrong hint must never become a stored symbol.
    """
    for key in _SYMBOL_KEYS:
        value = _field(entry, key)
        if value:
            text = str(value).strip().upper()
            if 1 < len(text) <= 20 and text.replace("&", "").replace("-", "").isalnum():
                return text
    return None


def build(config: dict[str, Any]) -> RssSource:
    """Factory registered with the source registry."""
    return RssSource(config)


__all__ = ["RssSource", "build"]
