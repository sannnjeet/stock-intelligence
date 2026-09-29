"""Regulator adapters: SEBI and RBI.

Both publish RSS feeds for exactly this purpose - SEBI at ``sebirss.xml``, RBI
at the feeds advertised on its own RSS page. Their items are official records,
so they carry the ``official_regulator`` tier and are CONFIRMED by default.

A regulator item is usually market-wide rather than about one company (a
circular, a monetary-policy release), so it feeds the market-context block
rather than a per-stock line. Where it does name a company - an enforcement
order, a penalty - the entity layer picks that up in Phase 4.
"""

from __future__ import annotations

from typing import Any

from bs4 import BeautifulSoup

from backend.models.enums import BackfillCapability, SourceTier
from backend.normalization.text import clean_headline, clean_summary
from backend.normalization.timestamps import parse_timestamp
from backend.sources.base import RawItem, SourceUnavailable
from backend.sources.official import AnnouncementPayload, OfficialSource
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import TimeWindow


class RegulatorRss(OfficialSource):
    """A regulator's published RSS feed."""

    source_group = "regulator"
    tier = SourceTier.OFFICIAL_REGULATOR
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        #: SEBI | RBI, used as the ``exchange`` column on the announcement.
        self.exchange = str(self.config.get("authority") or self.exchange or "SEBI").upper()
        #: Shown as the announcement category, e.g. "Press release".
        self.document_kind = str(self.config.get("document_kind") or "Press release")

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        return await self._get(self.require_url(), raw_suffix="xml")

    def parse(self, response: Any) -> list[Any]:
        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise ValueError("empty feed body")
        if text.lstrip().lower().startswith(("<!doctype html", "<html")):
            raise SourceUnavailable(
                self.name,
                "endpoint returned an HTML page instead of the RSS feed",
            )
        soup = BeautifulSoup(text, "xml")
        items = soup.find_all("item")
        if not items:
            raise ValueError("no <item> entries in the regulator feed")
        return items

    def normalize(self, item: Any) -> RawItem | None:
        title = clean_headline(_tag_text(item, "title"))
        if not title:
            return None

        link = (_tag_text(item, "link") or "").strip() or None
        # RBI's descriptions are full HTML tables; clean_summary strips them.
        description = clean_summary(_tag_text(item, "description"), max_length=600)
        moment = parse_timestamp(_tag_text(item, "pubDate"))

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=title,
            external_id=_document_id(link),
            category=self.document_kind,
            attachment_url=link,
            exchange_disseminated_at=moment.value,
            announcement_at=moment.value,
        )

        return self.build_item(
            headline=clean_headline(f"{self.exchange}: {title}"),
            announcement=announcement,
            url=link,
            summary=description or None,
        )


def _tag_text(item: Any, name: str) -> str:
    node = item.find(name)
    return node.get_text(strip=True) if node else ""


def _document_id(link: str | None) -> str | None:
    """Use the document's own identifier where the URL carries one.

    RBI press releases are ``...BS_PressReleaseDisplay.aspx?prid=63655``, so
    the prid is the stable identity.
    """
    if not link:
        return None
    import re

    match = re.search(r"[?&](?:prid|id|Id)=(\d+)", link)
    if match:
        return f"reg:{match.group(1)}"
    tail = link.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    return f"reg:{tail}" if tail else None


def register(registry) -> None:
    """Register the regulator adapters."""
    registry.register_adapter("regulator_rss", RegulatorRss)
    registry.register_adapter("sebi_rss", RegulatorRss)
    registry.register_adapter("rbi_rss", RegulatorRss)


__all__ = ["RegulatorRss", "register"]
