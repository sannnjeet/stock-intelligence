"""NSE corporate-action adapters.

A corporate action is not a news item: it is a dated schedule. The ex-date,
record date, book-closure window and payment date are all **in the future**,
which is why they are parsed with ``allow_future=True`` while the announcement
time is not.

The action itself is stored in ``corporate_actions``; the filing that announced
it is stored as an article and an announcement like any other, so the event
pipeline still sees it.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from bs4 import BeautifulSoup

from backend.models.enums import BackfillCapability, EventType, SourceTier
from backend.normalization.text import clean_headline
from backend.normalization.timestamps import parse_timestamp
from backend.normalization.values import parse_money, parse_percent
from backend.sources.base import RawItem, SourceUnavailable
from backend.sources.official import AnnouncementPayload, OfficialSource
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import TimeWindow

logger = get_logger(__name__)

#: Purpose text -> event type. Matched longest-first, so "SPECIAL DIVIDEND"
#: wins over "DIVIDEND".
PURPOSE_EVENT_TYPES: list[tuple[str, EventType]] = [
    ("SPECIAL DIVIDEND", EventType.SPECIAL_DIVIDEND),
    ("INTERIM DIVIDEND", EventType.DIVIDEND),
    ("FINAL DIVIDEND", EventType.DIVIDEND),
    ("DIVIDEND", EventType.DIVIDEND),
    ("BONUS", EventType.BONUS_ISSUE),
    ("STOCK SPLIT", EventType.STOCK_SPLIT),
    ("SPLIT", EventType.STOCK_SPLIT),
    ("SUB-DIVISION", EventType.STOCK_SPLIT),
    ("SUBDIVISION", EventType.STOCK_SPLIT),
    ("BUY BACK", EventType.BUYBACK),
    ("BUYBACK", EventType.BUYBACK),
    ("RIGHTS", EventType.RIGHTS_ISSUE),
    ("SCHEME OF ARRANGEMENT", EventType.MERGER),
    ("AMALGAMATION", EventType.MERGER),
    ("DEMERGER", EventType.DEMERGER),
    ("MERGER", EventType.MERGER),
    ("ANNUAL GENERAL MEETING", EventType.BOARD_MEETING),
    ("AGM", EventType.BOARD_MEETING),
    ("EGM", EventType.BOARD_MEETING),
]


def classify_purpose(purpose: str | None) -> EventType | None:
    """Map an exchange purpose string to an event type, or ``None``.

    Deterministic and deliberately conservative: an unrecognised purpose stays
    unclassified rather than being forced into the nearest bucket.
    """
    if not purpose:
        return None
    text = purpose.upper()
    for needle, event_type in PURPOSE_EVENT_TYPES:
        if needle in text:
            return event_type
    return None


def _scheduled_date(raw: Any) -> date | None:
    """Parse a forward-looking schedule date (ex-date, record date, ...)."""
    if not raw or str(raw).strip().lower() in {"-", "na", "n/a", "none", ""}:
        return None
    parsed = parse_timestamp(raw, allow_future=True)
    if not parsed.known:
        return None
    from backend.utils.timeutils import to_ist

    return to_ist(parsed.value).date()


class NseCorporateActionsApi(OfficialSource):
    """NSE corporate actions, JSON API."""

    source_group = "exchange"
    tier = SourceTier.OFFICIAL_EXCHANGE
    backfill_capability = BackfillCapability.DATE_RANGE
    exchange = "NSE"

    default_url = "https://www.nseindia.com/api/corporates-corporateActions"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.url = self.url or self.default_url
        self.index = str(self.config.get("index") or "equities")

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        params: dict[str, Any] = {"index": self.index}
        if window is not None:
            from backend.sources.nse.announcements import NSE_DATE_FORMAT
            from backend.utils.timeutils import to_ist

            params["from_date"] = to_ist(window.start).strftime(NSE_DATE_FORMAT)
            params["to_date"] = to_ist(window.end).strftime(NSE_DATE_FORMAT)
        return await self._get(
            self.require_url(),
            params=params,
            headers={"Accept": "application/json"},
            raw_suffix="json",
        )

    def parse(self, response: Any) -> list[Any]:
        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise ValueError("empty response body")
        if text.lstrip().startswith("<"):
            raise SourceUnavailable(
                self.name,
                "endpoint returned HTML instead of JSON - NSE is declining "
                "automated access to this API right now",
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

        purpose = clean_headline(item.get("subject") or "")
        company = clean_headline(item.get("comp") or "")
        symbol = (item.get("symbol") or "").strip().upper() or None
        if not purpose and not company:
            return None

        # NSE frequently returns caBroadcastDate as null on this endpoint, in
        # which case the announcement has **no known time** and stays undated
        # rather than borrowing the ex-date, which is in the future. The
        # schedule itself is still complete, and the RSS variant of this feed
        # does carry a broadcast time for the same actions.
        broadcast = parse_timestamp(item.get("caBroadcastDate"))
        action = _corporate_action_payload(
            purpose=purpose,
            ex_date=_scheduled_date(item.get("exDate")),
            record_date=_scheduled_date(item.get("recDate")),
            book_closure_start=_scheduled_date(item.get("bcStartDate")),
            book_closure_end=_scheduled_date(item.get("bcEndDate")),
            no_delivery_start=_scheduled_date(item.get("ndStartDate")),
            no_delivery_end=_scheduled_date(item.get("ndEndDate")),
            face_value=item.get("faceVal"),
            series=item.get("series"),
        )

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=purpose or "Corporate action",
            external_id=_action_external_id(symbol, purpose, item.get("exDate")),
            category="Corporate action",
            sub_category=(classify_purpose(purpose).value if classify_purpose(purpose) else None),
            announcement_at=broadcast.value,
            exchange_disseminated_at=broadcast.value,
            symbol=symbol,
            isin=(item.get("isin") or "").strip().upper() or None,
            company_name=company or None,
            industry=(item.get("ind") or "").strip() or None,
            raw=action,
        )

        headline = clean_headline(
            f"{company or symbol}: {purpose}" if purpose else f"{company or symbol}: corporate action"
        )
        item_out = self.build_item(headline=headline, announcement=announcement, summary=purpose)
        # The corporate-action schedule travels separately so the pipeline can
        # write it to `corporate_actions` as well as `announcements`.
        item_out.raw_metadata["corporate_action"] = action
        if broadcast.value is None:
            item_out.raw_metadata["published_problem"] = (
                "NSE returned no caBroadcastDate for this corporate action, so "
                "its announcement time is unknown; the schedule is complete and "
                "is surfaced by ex-date instead"
            )
        return item_out


class NseCorporateActionsRss(OfficialSource):
    """NSE corporate actions, published RSS file.

    The description packs the schedule into pipe-separated fields:
    ``SERIES:EQ |PURPOSE:DIVIDEND - RE 0.50 PER SHARE |FACE VALUE:1
    |RECORD DATE:25-Sep-2026 |BOOK CLOSURE: ...``
    """

    source_group = "exchange"
    tier = SourceTier.OFFICIAL_EXCHANGE
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY
    exchange = "NSE"

    default_url = "https://nsearchives.nseindia.com/content/RSS/Corporate_action.xml"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.url = self.url or self.default_url

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        return await self._get(self.require_url(), raw_suffix="xml")

    def parse(self, response: Any) -> list[Any]:
        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise ValueError("empty feed body")
        soup = BeautifulSoup(text, "xml")
        items = soup.find_all("item")
        if not items:
            raise ValueError("no <item> entries in the corporate-action feed")
        return items

    def normalize(self, item: Any) -> RawItem | None:
        title = clean_headline(_tag_text(item, "title"))
        if not title:
            return None

        fields = self.parse_pipe_fields(_tag_text(item, "description"))
        purpose = fields.get("PURPOSE") or ""
        broadcast = parse_timestamp(_tag_text(item, "pubDate"))

        # "Sri Lotus Developers and Realty Limited - Ex-Date: 25-Sep-2026"
        company = title
        ex_date_text = None
        if " - Ex-Date:" in title:
            company, _, ex_date_text = title.partition(" - Ex-Date:")
            company = company.strip()
            ex_date_text = ex_date_text.strip()

        action = _corporate_action_payload(
            purpose=purpose,
            ex_date=_scheduled_date(ex_date_text),
            record_date=_scheduled_date(fields.get("RECORD_DATE")),
            book_closure_start=_scheduled_date(fields.get("BOOK_CLOSURE_START")),
            book_closure_end=_scheduled_date(fields.get("BOOK_CLOSURE_END")),
            face_value=fields.get("FACE_VALUE"),
            series=fields.get("SERIES"),
        )

        announcement = AnnouncementPayload(
            exchange=self.exchange,
            subject=purpose or "Corporate action",
            external_id=_action_external_id(None, purpose, ex_date_text, company),
            category="Corporate action",
            sub_category=(classify_purpose(purpose).value if classify_purpose(purpose) else None),
            announcement_at=broadcast.value,
            exchange_disseminated_at=broadcast.value,
            company_name=company or None,
            raw=action,
        )

        headline = clean_headline(f"{company}: {purpose}" if purpose else title)
        out = self.build_item(
            headline=headline,
            announcement=announcement,
            url=(_tag_text(item, "link") or "").strip() or None,
            summary=purpose or None,
        )
        out.raw_metadata["corporate_action"] = action
        return out


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _tag_text(item: Any, name: str) -> str:
    node = item.find(name)
    return node.get_text(strip=True) if node else ""


def _corporate_action_payload(
    *,
    purpose: str,
    ex_date: date | None = None,
    record_date: date | None = None,
    book_closure_start: date | None = None,
    book_closure_end: date | None = None,
    no_delivery_start: date | None = None,
    no_delivery_end: date | None = None,
    face_value: Any = None,
    series: Any = None,
) -> dict[str, Any]:
    """The schedule, plus whatever amount or ratio the purpose text states.

    ``RE 0.50 PER SHARE`` gives an amount per share; ``1:1`` gives a ratio.
    Anything the text does not state stays absent.
    """
    event_type = classify_purpose(purpose)
    payload: dict[str, Any] = {
        "action_type": event_type.value if event_type else None,
        "purpose": purpose or None,
        "ex_date": ex_date.isoformat() if ex_date else None,
        "record_date": record_date.isoformat() if record_date else None,
        "book_closure_start": book_closure_start.isoformat() if book_closure_start else None,
        "book_closure_end": book_closure_end.isoformat() if book_closure_end else None,
        "no_delivery_start": no_delivery_start.isoformat() if no_delivery_start else None,
        "no_delivery_end": no_delivery_end.isoformat() if no_delivery_end else None,
        "series": (str(series).strip() or None) if series else None,
    }

    if face_value not in (None, "", "-"):
        try:
            payload["face_value"] = float(str(face_value).replace(",", ""))
        except ValueError:
            pass

    amount = _amount_per_share(purpose)
    if amount is not None:
        payload["amount_per_share"] = amount
    ratio = _ratio(purpose)
    if ratio:
        payload["ratio"] = ratio

    return {key: value for key, value in payload.items() if value is not None}


def _amount_per_share(purpose: str) -> float | None:
    """``"DIVIDEND - RE 0.50 PER SHARE"`` -> 0.50."""
    if not purpose:
        return None
    import re

    match = re.search(
        r"\b(?:RS?|RE|RUPEE[S]?|INR|₹)\s*\.?\s*([\d,]+(?:\.\d+)?)",
        purpose,
        re.IGNORECASE,
    )
    if match:
        try:
            return float(match.group(1).replace(",", ""))
        except ValueError:
            return None
    money = parse_money(purpose, min_unscaled=0.0)
    return money.amount if money and money.currency == "INR" else None


def _ratio(purpose: str) -> str | None:
    """``"BONUS 1:1"`` -> ``"1:1"``."""
    if not purpose:
        return None
    import re

    match = re.search(r"\b(\d+)\s*:\s*(\d+)\b", purpose)
    return f"{match.group(1)}:{match.group(2)}" if match else None


def _action_external_id(
    symbol: str | None, purpose: str, ex_date: Any, company: str | None = None
) -> str | None:
    """Stable id so re-collecting a schedule updates rather than duplicates."""
    key = symbol or company
    if not key:
        return None
    parts = ["nse-ca", key.strip().upper(), (purpose or "").strip().upper()[:60]]
    if ex_date:
        parts.append(str(ex_date).strip())
    return "|".join(parts)


__all__ = [
    "NseCorporateActionsApi",
    "NseCorporateActionsRss",
    "PURPOSE_EVENT_TYPES",
    "classify_purpose",
]
