"""BSE adapters.

BSE publishes two static XML files that serve this purpose well:

* ``data/xml/announcements.xml`` - "BSE - Latest Corporate Announcements".
  A large file (thousands of filings) where each item's title carries the
  company name **and its scrip code**, and the link points at the filing PDF.
* ``data/xml/notices.xml`` - "BSE Notices", the exchange's own circulars
  (margin changes, trading-window closures, surveillance measures).

What is *not* available: BSE's announcement JSON API and its corporate-action
pages are served behind a single-page application that returns the app shell to
a plain request. Reaching them would mean imitating a browser session, so they
are left configured-but-disabled with that reason recorded, rather than worked
around. The announcements XML covers corporate-action *filings* anyway, since a
company must file them.
"""

from __future__ import annotations

from typing import Any

from bs4 import BeautifulSoup

from backend.models.enums import BackfillCapability, SourceTier
from backend.normalization.text import clean_headline, clean_summary
from backend.normalization.timestamps import parse_timestamp
from backend.sources.base import RawItem, SourceUnavailable
from backend.sources.official import (
    AnnouncementPayload,
    OfficialSource,
    looks_like_clarification,
)
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import TimeWindow

logger = get_logger(__name__)


class BseXmlSource(OfficialSource):
    """Shared parsing for BSE's published RSS-shaped XML files."""

    source_group = "exchange"
    tier = SourceTier.OFFICIAL_EXCHANGE
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY
    exchange = "BSE"

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        return await self._get(self.require_url(), raw_suffix="xml")

    def parse(self, response: Any) -> list[Any]:
        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise ValueError("empty feed body")

        stripped = text.lstrip("﻿ \t\r\n")
        if stripped.lower().startswith(("<!doctype html", "<html")):
            # BSE serves its single-page-app shell for anything it will not
            # give a plain client. That is a refusal, and it is reported.
            raise SourceUnavailable(
                self.name,
                "BSE returned its web application shell instead of the XML "
                "file - this endpoint is not available to a plain request",
            )

        soup = BeautifulSoup(stripped, "xml")
        items = soup.find_all("item")
        if not items:
            raise ValueError("no <item> entries in the BSE feed")
        return items


class BseAnnouncements(BseXmlSource):
    """BSE latest corporate announcements."""

    default_url = "https://www.bseindia.com/data/xml/announcements.xml"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.url = self.url or self.default_url

    def normalize(self, item: Any) -> RawItem | None:
        title = _tag_text(item, "title")
        subject = clean_summary(_tag_text(item, "description"))
        link = (_tag_text(item, "link") or "").strip() or None

        company, scrip = self.split_scrip_title(title)
        if not company and not subject:
            return None

        moment = parse_timestamp(_tag_text(item, "pubDate"))

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=subject or "BSE filing",
            external_id=_filing_id(link, scrip),
            category=_tag_text(item, "category") or None,
            attachment_url=link,
            # The feed carries one timestamp, which is when BSE published the
            # filing. Recorded as dissemination because that is what it is;
            # the receipt time is not published, so it stays unset.
            exchange_disseminated_at=moment.value,
            announcement_at=moment.value,
            bse_code=scrip,
            company_name=clean_headline(company) or None,
            is_clarification=looks_like_clarification(subject, title),
        )

        headline = clean_headline(
            f"{company}: {subject}" if company and subject else (company or subject)
        )
        return self.build_item(
            headline=headline,
            announcement=announcement,
            url=link,
            summary=subject or None,
        )


class BseNotices(BseXmlSource):
    """BSE exchange notices and circulars.

    These are the exchange speaking, not a company: margin changes, trading
    window closures, surveillance measures. Market/regulatory news rather than
    a company event, so there is no scrip code to extract.
    """

    default_url = "https://www.bseindia.com/data/xml/notices.xml"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.url = self.url or self.default_url

    def normalize(self, item: Any) -> RawItem | None:
        title = clean_headline(_tag_text(item, "title"))
        if not title:
            return None

        link = (_tag_text(item, "link") or "").strip() or None
        moment = parse_timestamp(_tag_text(item, "pubDate"))
        description = clean_summary(_tag_text(item, "description"))

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=title,
            external_id=_filing_id(link, None),
            category="Exchange notice",
            attachment_url=link,
            exchange_disseminated_at=moment.value,
            announcement_at=moment.value,
        )

        return self.build_item(
            headline=clean_headline(f"BSE notice: {title}"),
            announcement=announcement,
            url=link,
            summary=description or None,
        )


def _tag_text(item: Any, name: str) -> str:
    node = item.find(name)
    return node.get_text(strip=True) if node else ""


def _filing_id(link: str | None, scrip: str | None) -> str | None:
    """A stable id from the filing's own attachment identifier.

    BSE attachment URLs end in a GUID, which is the filing's identity, so a
    re-fetch updates the row rather than inserting a duplicate.
    """
    if not link:
        return None
    tail = link.rstrip("/").rsplit("/", 1)[-1]
    tail = tail.split("?")[0]
    if not tail:
        return None
    return f"bse:{scrip}:{tail}" if scrip else f"bse:{tail}"


__all__ = ["BseXmlSource", "BseAnnouncements", "BseNotices"]
