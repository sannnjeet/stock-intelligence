"""NSE corporate-announcement adapters.

Two adapters, because NSE publishes the same filings two ways and each has a
different strength:

* :class:`NseAnnouncementsApi` - the JSON endpoint behind NSE's own corporate
  announcements page. It accepts ``from_date``/``to_date``, so it is a genuine
  ``date_range`` source and can cover an entire pre-market window. It also
  carries the fields that matter most: the NSE symbol, the ISIN, the industry,
  and **both** the announcement time and the exchange dissemination time.
* :class:`NseAnnouncementsRss` - the published RSS file. No symbol or ISIN and
  only one timestamp, but it holds ~1,000 recent filings in a single static
  file, which makes it a cheap, reliable fallback when the API is unavailable.

Both are read from endpoints NSE publishes for this purpose. Neither sends a
forged session, solves a challenge or works around a block: a refusal is
reported as ``SourceUnavailable`` and the source is marked unavailable.
"""

from __future__ import annotations

import json
from datetime import datetime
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
from backend.utils.timeutils import TimeWindow, now_ist

logger = get_logger(__name__)

#: NSE's date parameters use this format.
NSE_DATE_FORMAT = "%d-%m-%Y"

#: The API rejects very wide ranges; a pre-market window never needs more.
MAX_API_DAYS = 14


class NseAnnouncementsApi(OfficialSource):
    """NSE corporate announcements, JSON API, windowed."""

    source_group = "exchange"
    tier = SourceTier.OFFICIAL_EXCHANGE
    backfill_capability = BackfillCapability.DATE_RANGE
    exchange = "NSE"

    default_url = "https://www.nseindia.com/api/corporate-announcements"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.url = self.url or self.default_url
        self.index = str(self.config.get("index") or "equities")

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        params: dict[str, Any] = {"index": self.index}

        if window is not None:
            from backend.utils.timeutils import to_ist

            start = to_ist(window.start).date()
            end = to_ist(window.end).date()
            if (end - start).days > MAX_API_DAYS:
                # Ask for what the endpoint will serve and let the coverage
                # layer report the shortfall, rather than getting an error.
                from datetime import timedelta

                start = end - timedelta(days=MAX_API_DAYS)
                logger.info(
                    "%s: window wider than %d days; requesting %s -> %s",
                    self.name, MAX_API_DAYS, start, end,
                )
            params["from_date"] = start.strftime(NSE_DATE_FORMAT)
            params["to_date"] = end.strftime(NSE_DATE_FORMAT)

        response = await self._get(
            self.require_url(),
            params=params,
            # NSE's API returns its own page HTML when it declines to serve
            # JSON; asking for JSON explicitly makes that distinction clean.
            headers={"Accept": "application/json"},
            raw_suffix="json",
        )
        return response

    def parse(self, response: Any) -> list[Any]:
        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise ValueError("empty response body")

        stripped = text.lstrip()
        if stripped.startswith("<"):
            # NSE served its web page instead of the API payload, which is how
            # it declines automated access. Reported, not worked around.
            raise SourceUnavailable(
                self.name,
                "endpoint returned HTML instead of JSON - NSE is declining "
                "automated access to this API right now; the RSS adapter is "
                "the fallback",
            )

        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"response was not valid JSON: {exc}") from exc

        if isinstance(data, dict):
            data = data.get("data") or data.get("rows") or []
        if not isinstance(data, list):
            raise ValueError(f"unexpected JSON shape: {type(data).__name__}")
        return data

    def normalize(self, item: Any) -> RawItem | None:
        if not isinstance(item, dict):
            return None

        subject = clean_headline(item.get("attchmntText") or item.get("desc") or "")
        company = clean_headline(item.get("sm_name") or "")
        symbol = (item.get("symbol") or "").strip().upper() or None

        if not subject and not company:
            return None

        # The announcement time is when NSE received the filing; exchdisstime is
        # when it published it. Both are kept (spec section 2).
        received = parse_timestamp(item.get("an_dt") or item.get("sort_date"))
        disseminated = parse_timestamp(item.get("exchdisstime"))

        industry = (item.get("smIndustry") or "").strip()
        if industry.lower() in {"none", "null", "-"}:
            industry = ""

        isin = (item.get("sm_isin") or "").strip().upper() or None
        category = clean_headline(item.get("desc") or "") or None

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=subject or category or "NSE filing",
            external_id=_external_id(item),
            category=category,
            attachment_url=(item.get("attchmntFile") or "").strip() or None,
            attachment_size=_file_size(item),
            exchange_received_at=received.value,
            exchange_disseminated_at=disseminated.value,
            announcement_at=received.value or disseminated.value,
            symbol=symbol,
            isin=isin,
            company_name=company or None,
            industry=industry or None,
            is_clarification=looks_like_clarification(subject, category),
            raw={"hasXbrl": item.get("hasXbrl"), "seq_id": item.get("seq_id")},
        )

        headline = _headline_for(company, symbol, subject)
        return self.build_item(
            headline=headline,
            announcement=announcement,
            summary=subject if subject != headline else None,
        )

    def supports_window(self, window: TimeWindow) -> bool:
        """The API serves an explicit range, up to :data:`MAX_API_DAYS`."""
        return window.duration.days <= MAX_API_DAYS


class NseAnnouncementsRss(OfficialSource):
    """NSE corporate announcements, published RSS file.

    A static file holding roughly a thousand recent filings. It has no symbol,
    no ISIN and a single timestamp, so it is the fallback rather than the
    primary - but it is one cheap request and it does not decline access.
    """

    source_group = "exchange"
    tier = SourceTier.OFFICIAL_EXCHANGE
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY
    exchange = "NSE"

    default_url = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.url = self.url or self.default_url

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        return await self._get(self.require_url(), raw_suffix="xml")

    def parse(self, response: Any) -> list[Any]:
        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise ValueError("empty feed body")
        if text.lstrip().lower().startswith(("<!doctype html", "<html")):
            raise SourceUnavailable(
                self.name, "endpoint returned an HTML page instead of the RSS file"
            )
        soup = BeautifulSoup(text, "xml")
        items = soup.find_all("item")
        if not items:
            raise ValueError("no <item> entries in the announcements feed")
        return items

    def normalize(self, item: Any) -> RawItem | None:
        company = clean_headline(_tag_text(item, "title"))
        description = _tag_text(item, "description")
        link = (_tag_text(item, "link") or "").strip() or None

        body, subject = self.split_subject_suffix(description)
        if not company and not body:
            return None

        moment = parse_timestamp(_tag_text(item, "pubDate"))

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=clean_summary(body) or subject or "NSE filing",
            external_id=(_tag_text(item, "guid") or "").strip() or None,
            category=subject,
            attachment_url=link,
            # The RSS carries one timestamp. It is the dissemination time -
            # the file is generated when NSE publishes - but the feed does not
            # say so, so it is recorded as the announcement time only and
            # `exchange_disseminated_at` is left unset rather than guessed.
            announcement_at=moment.value,
            company_name=company or None,
            is_clarification=looks_like_clarification(body, subject),
        )

        headline = _headline_for(company, None, clean_summary(body))
        return self.build_item(
            headline=headline,
            announcement=announcement,
            url=link,
            summary=clean_summary(body) or None,
        )


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _tag_text(item: Any, name: str) -> str:
    node = item.find(name)
    return node.get_text(strip=True) if node else ""


def _headline_for(company: str, symbol: str | None, subject: str) -> str:
    """``"Reliance Industries Limited: Board Meeting Intimation"``.

    The company comes first because that is what a reader scans for, and the
    subject is the filing's own words - neither is invented.
    """
    company = (company or "").strip()
    subject = (subject or "").strip()
    if company and subject:
        return clean_headline(f"{company}: {subject}")
    if company:
        return clean_headline(f"{company}: filing")
    if symbol and subject:
        return clean_headline(f"{symbol}: {subject}")
    return clean_headline(subject or symbol or "NSE filing")


def _external_id(item: dict[str, Any]) -> str | None:
    """A stable identifier for the filing, so a re-fetch updates in place."""
    for key in ("seq_id", "csvName"):
        value = item.get(key)
        if value:
            return f"nse:{value}"
    attachment = (item.get("attchmntFile") or "").strip()
    if attachment:
        return f"nse:{attachment.rsplit('/', 1)[-1]}"
    return None


def _file_size(item: dict[str, Any]) -> int | None:
    """``"881.92 KB"`` -> bytes, when NSE reports it."""
    raw = str(item.get("attFileSize") or item.get("fileSize") or "").strip()
    if not raw:
        return None
    import re

    match = re.match(r"([\d.]+)\s*(KB|MB|B)?", raw, re.IGNORECASE)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    unit = (match.group(2) or "B").upper()
    return int(value * {"B": 1, "KB": 1024, "MB": 1024 * 1024}[unit])


__all__ = ["NseAnnouncementsApi", "NseAnnouncementsRss", "NSE_DATE_FORMAT", "MAX_API_DAYS"]
