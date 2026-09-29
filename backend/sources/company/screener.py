"""Screener.in company-page adapter.

**What this is, and what it is not.** Screener publishes a public page per
company whose "Announcements" block lists that company's recent exchange
filings, each with a link to the official BSE filing PDF and - the part that is
genuinely useful - a one-line plain-English summary of what the filing says.
Where BSE's own feed says *"Announcement under Regulation 30 (LODR)-Analyst /
Investor Meet - Intimation"*, Screener says *"The Company executives will be
participating in the Institutional Investor meeting..."*.

Its limits, stated plainly, because they decide how it is used:

* **It is per-company.** Screener has no public global announcements or news
  page - ``/announcements/`` requires an account and ``/news/`` does not exist -
  so this adapter needs an explicit list of symbols.
* **Only about five items** are shown per company without pagination.
* **Dates are day-precision with no year** ("23 Sep"). The year is inferred
  from today's date, and the precision stays ``day``, so no filing from here is
  ever given a clock time it does not have.
* **It is not the primary record.** The official filing is the linked BSE
  document, which the BSE adapter already collects with second-precision
  timestamps. So items from here are tier ``credible_news`` - REPORTED - and
  the status engine promotes an event to CONFIRMED only when the official
  filing itself is present.

In short: for *speed and precision* the exchange feeds win; Screener is for the
readable summary and for keeping a close eye on specific stocks. From Phase 4
the symbol list can come from the Hot Stocks watchlist instead of config.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from bs4 import BeautifulSoup

from backend.models.enums import BackfillCapability, SourceTier
from backend.normalization.text import clean_headline, clean_summary
from backend.sources.base import RawItem, SourceUnavailable
from backend.sources.official import AnnouncementPayload, OfficialSource, looks_like_clarification
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import PRECISION_DAY, IST, TimeWindow, ist_at, today_ist

logger = get_logger(__name__)

BASE_URL = "https://www.screener.in/company/{symbol}/"

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}

_MONTH_ALTERNATION = "|".join(sorted(_MONTHS, key=len, reverse=True))

#: A Screener row reads "<filing title> 23 Sep - <plain-English summary>".
#: The month name is required, so a year or a figure inside the title cannot be
#: mistaken for the date.
_ROW = re.compile(
    r"^(?P<title>.*?)\s+(?P<day>\d{1,2})\s+(?P<month>" + _MONTH_ALTERNATION + r")\b"
    r"\s*[-–:]\s*(?P<summary>.*)$",
    re.IGNORECASE | re.DOTALL,
)

#: The same row without a trailing summary: "<filing title> 23 Sep".
_ROW_NO_SUMMARY = re.compile(
    r"^(?P<title>.*?)\s+(?P<day>\d{1,2})\s+(?P<month>" + _MONTH_ALTERNATION + r")\b\s*$",
    re.IGNORECASE | re.DOTALL,
)

#: "23 Sep - <summary>" on its own, for a row whose title is separate.
_DATE_PREFIX = re.compile(
    r"^\s*(?P<day>\d{1,2})\s+(?P<month>" + _MONTH_ALTERNATION + r")\b"
    r"\s*[-–]?\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)


def infer_year(day: int, month: int, *, today: date | None = None) -> date | None:
    """Resolve a year-less "23 Sep" against today's date.

    A filing is in the past, so if this day and month have not happened yet
    this year it belongs to last year. Returns ``None`` for an impossible date
    rather than nudging it to a valid one.
    """
    reference = today or today_ist()
    for year in (reference.year, reference.year - 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        # A day or two ahead is clock skew, not next year.
        if (candidate - reference).days <= 1:
            return candidate
    return None


def split_row(text: str, *, today: date | None = None) -> tuple[str, date | None, str]:
    """Split a Screener row into ``(title, date, summary)``.

    The date is day-precision - Screener shows no clock time - and is ``None``
    when the row carries no recognisable month name, in which case the whole
    string is returned as the title rather than being guessed at.
    """
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return "", None, ""

    for pattern, has_summary in ((_ROW, True), (_ROW_NO_SUMMARY, False)):
        match = pattern.match(cleaned)
        if not match:
            continue
        month = _MONTHS.get(match.group("month").lower())
        if month is None:
            continue
        try:
            day = int(match.group("day"))
        except ValueError:
            continue
        when = infer_year(day, month, today=today)
        summary = match.group("summary").strip() if has_summary else ""
        return match.group("title").strip(), when, summary

    return cleaned, None, ""


def parse_announcement_line(text: str, *, today: date | None = None) -> tuple[date | None, str]:
    """Split ``"23 Sep - Reliance executives attended ..."``.

    Returns ``(date or None, summary)``. An unparseable prefix leaves the date
    unknown and the whole string as the summary - nothing is guessed.
    """
    match = _DATE_PREFIX.match(text or "")
    if not match:
        return None, (text or "").strip()

    month = _MONTHS.get(match.group("month").lower()[:4]) or _MONTHS.get(
        match.group("month").lower()[:3]
    )
    if month is None:
        return None, (text or "").strip()

    try:
        day = int(match.group("day"))
    except ValueError:
        return None, (text or "").strip()

    return infer_year(day, month, today=today), match.group("rest").strip()


class ScreenerCompanySource(OfficialSource):
    """Recent exchange filings for a configured list of companies."""

    source_group = "company"
    # Deliberately not an official tier: this is a third-party rendering of the
    # filing, and the official record is the BSE document it links to.
    tier = SourceTier.CREDIBLE_NEWS
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY
    exchange = "COMPANY"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        raw_symbols = self.config.get("symbols") or []
        self.symbols: list[str] = [
            str(symbol).strip().upper() for symbol in raw_symbols if str(symbol).strip()
        ]
        #: Phase 4 sets this so the watchlist drives the symbol list.
        self.extra_symbols: list[str] = []
        self._last_symbol: str | None = None

    # --- fetching ---------------------------------------------------------

    def target_symbols(self) -> list[str]:
        """Symbols to fetch, config plus anything injected by the caller."""
        seen: dict[str, None] = {}
        for symbol in [*self.symbols, *self.extra_symbols]:
            seen.setdefault(symbol.strip().upper(), None)
        return [symbol for symbol in seen if symbol]

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        symbols = self.target_symbols()
        if not symbols:
            raise SourceUnavailable(
                self.name,
                "no symbols configured - Screener has no public global "
                "announcements page, so this adapter needs a symbol list "
                "(sources.yaml: company -> symbols)",
            )

        pages: list[tuple[str, str]] = []
        errors: list[str] = []
        for symbol in symbols:
            url = BASE_URL.format(symbol=symbol)
            try:
                response = await self._get(url, raw_suffix="html")
            except SourceUnavailable as exc:
                errors.append(f"{symbol}: {exc.reason}")
                continue
            except Exception as exc:
                errors.append(f"{symbol}: {exc}")
                continue
            if response.status_code == 200:
                pages.append((symbol, response.text))
            else:
                errors.append(f"{symbol}: HTTP {response.status_code}")

        if not pages:
            raise SourceUnavailable(
                self.name,
                "no company page could be read: " + "; ".join(errors[:4]),
            )
        if errors:
            logger.warning("%s: %d symbol(s) failed: %s", self.name, len(errors), errors[:3])

        return {"status_code": 200, "pages": pages}

    # --- parsing ----------------------------------------------------------

    def parse(self, response: Any) -> list[Any]:
        pages = response.get("pages") if isinstance(response, dict) else None
        if not pages:
            raise ValueError("no company pages in the response")

        records: list[dict[str, Any]] = []
        for symbol, html in pages:
            soup = BeautifulSoup(html, "lxml")

            if _needs_login(soup):
                raise SourceUnavailable(
                    self.name,
                    f"{symbol}: page asks for an account - not bypassing a login",
                )

            company = _company_name(soup) or symbol
            block = _announcements_block(soup)
            if block is None:
                logger.debug("%s: no announcements block for %s", self.name, symbol)
                continue

            for li in block.find_all("li"):
                link = li.find("a", href=True)
                if not link:
                    continue
                # The whole row, title and date and summary together. Parsed
                # from the text rather than from a class name, which a
                # third-party site is free to restyle at any time.
                row = li.get_text(" ", strip=True) or link.get_text(" ", strip=True)
                title, when, summary = split_row(row)
                records.append(
                    {
                        "symbol": symbol,
                        "company": company,
                        "title": clean_headline(title),
                        "date": when.isoformat() if when else None,
                        "summary": summary,
                        "href": link["href"].strip(),
                    }
                )

        if not records:
            raise ValueError("no announcement rows found on any company page")
        return records

    def normalize(self, item: Any) -> RawItem | None:
        if not isinstance(item, dict):
            return None

        title = clean_headline(item.get("title") or "")
        summary = clean_summary(item.get("summary") or "")
        when = None
        if item.get("date"):
            try:
                when = date.fromisoformat(item["date"])
            except ValueError:
                when = None
        if not title and not summary:
            return None

        # Day precision only: Screener shows no clock time, so none is claimed.
        moment = ist_at(when, datetime.min.time()) if when else None

        announcement = AnnouncementPayload(
            exchange="BSE" if "bseindia.com" in item.get("href", "") else self.exchange,
            subject=title or summary,
            external_id=_screener_id(item.get("href", ""), item.get("symbol")),
            body=summary or None,
            category="Company filing (via Screener)",
            attachment_url=item.get("href") or None,
            announcement_at=moment,
            symbol=item.get("symbol"),
            company_name=item.get("company"),
            is_clarification=looks_like_clarification(title, summary),
        )

        out = self.build_item(
            headline=clean_headline(f"{item.get('company')}: {title or summary}"),
            announcement=announcement,
            url=item.get("href") or None,
            summary=summary or None,
        )
        # The date is known only to the day, so say so rather than letting the
        # default mark it exact.
        if moment is not None:
            out.published_at = moment
            out.published_precision = PRECISION_DAY
        out.raw_metadata["via"] = "screener.in"
        out.raw_metadata["mirrors_official_filing"] = bool(
            announcement.attachment_url
            and ("bseindia.com" in announcement.attachment_url
                 or "nseindia.com" in announcement.attachment_url)
        )
        return out

    def detect_truncation(self, records: list[Any]) -> bool:
        """Screener shows about five filings per company without pagination."""
        return bool(records)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _needs_login(soup: BeautifulSoup) -> bool:
    title = soup.title.get_text(strip=True) if soup.title else ""
    return title.lower().startswith("register")


def _company_name(soup: BeautifulSoup) -> str | None:
    heading = soup.find("h1")
    return clean_headline(heading.get_text(" ", strip=True)) if heading else None


def _announcements_block(soup: BeautifulSoup):
    """The ``ul.list-links`` under the "Announcements" heading.

    Located by its heading rather than by position, because the same markup is
    reused for annual reports, credit ratings and concalls.
    """
    documents = soup.select_one("#documents") or soup
    for heading in documents.find_all(["h2", "h3", "h4"]):
        if heading.get_text(strip=True).lower().startswith("announcement"):
            container = heading.find_parent(["div", "section"]) or documents
            block = container.select_one("ul.list-links")
            if block is not None:
                return block
            sibling = heading.find_next("ul", class_=re.compile(r"list-links"))
            if sibling is not None:
                return sibling
    return None


def _screener_id(href: str, symbol: str | None) -> str | None:
    """Identify the filing by the exchange document id inside the URL."""
    if not href:
        return None
    match = re.search(r"Pname=([0-9a-fA-F-]{8,})", href)
    if match:
        return f"screener:{match.group(1)}"
    tail = href.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    return f"screener:{symbol}:{tail}" if tail else None


def build(config: dict[str, Any]) -> ScreenerCompanySource:
    return ScreenerCompanySource(config)


__all__ = [
    "ScreenerCompanySource",
    "BASE_URL",
    "infer_year",
    "split_row",
    "parse_announcement_line",
    "build",
]
