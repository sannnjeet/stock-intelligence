"""The pre-market report (spec sections 1B, 3 and 15.1).

Builds one structure for the exact overnight window - previous trading day
15:00 IST to this trading day 08:30 IST, so a Monday report spans Friday
afternoon, the weekend and Monday morning - and every renderer works from it.

The shape the spec asks for is **SECTOR -> STOCK -> NEWS -> TIMESTAMP ->
SOURCE/STATUS**, with a pinned Hot Stocks block above the sectors.

Rules built into this module rather than left to the renderers:

* **No empty entries.** A sector or stock with nothing in the window is
  omitted. The single exception the spec names is a watched stock, where
  "nothing happened" is itself useful, so those are listed together on one
  line.
* **Confirmed and unconfirmed never share a list.** Rumours are collected into
  their own section, not mixed into the sector bodies.
* **The window's coverage travels with the report.** A report built from
  incomplete collection says so at the top, because a thin report from a
  broken feed looks exactly like a quiet night otherwise.
* **Nothing is invented.** A stock with no identified security is not guessed
  into a sector; it goes to an explicitly labelled group.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any

from backend.collection.coverage import WindowCoverage, compute_window_coverage
from backend.config.settings import Settings
from backend.database.base import Database, Row
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.market_calendar.windows import PreMarketWindow, get_premarket_window
from backend.models.enums import Category, ConfirmationStatus, EventType, Sentiment
from backend.ranking.importance import ImportanceScorer, event_type_display
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import format_precision, from_db, now_utc, to_db, to_ist

logger = get_logger(__name__)

#: Where an event goes when the entity layer could not identify its subject.
#: Named rather than hidden, because "we do not know which stock" is a
#: different statement from "this stock has no sector".
UNIDENTIFIED_GROUP = "Not attributed to a listed company"
#: A security exists but NSE publishes no industry for it.
UNSECTORED_GROUP = "Sector not published by NSE"

#: Statuses that belong in the unofficial section rather than the sectors.
UNOFFICIAL_STATUSES = frozenset(
    {ConfirmationStatus.UNCONFIRMED.value, ConfirmationStatus.RUMOUR.value}
)

#: SQLite's default parameter limit is 999, so batch lookups are chunked.
_SQL_CHUNK = 900


def _chunks(values: list[int], size: int):
    for start in range(0, len(values), size):
        yield values[start : start + size]


@dataclass(slots=True)
class NewsItem:
    """One event as it appears in the report."""

    event_id: int
    headline: str
    summary: str | None
    #: The security this is about, where the entity layer identified one. Kept
    #: on the item and not only on the enclosing StockBlock, because the
    #: unofficial and market-context lists have no StockBlock around them and
    #: still need to say which company a rumour concerns.
    security_id: int | None
    company_name: str | None
    nse_symbol: str | None
    at: str | None
    at_display: str
    status: str
    sentiment: str | None
    event_type: str | None
    event_type_display: str
    category: str | None
    sources: list[str]
    source_count: int
    official_source_count: int
    financial_value: float | None
    financial_value_text: str | None
    importance: float
    importance_detail: dict[str, Any]
    denied: bool
    watched: bool
    #: What the optional local model added: a summary, a shortened display
    #: headline, notes on what it chose. None when it added nothing - which
    #: is always the case with local AI switched off.
    ai: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "headline": self.headline,
            "summary": self.summary,
            "security_id": self.security_id,
            "company_name": self.company_name,
            "nse_symbol": self.nse_symbol,
            "at": self.at,
            "at_display": self.at_display,
            "status": self.status,
            "sentiment": self.sentiment,
            "event_type": self.event_type,
            "event_type_display": self.event_type_display,
            "category": self.category,
            "sources": self.sources,
            "source_count": self.source_count,
            "official_source_count": self.official_source_count,
            "financial_value": self.financial_value,
            "financial_value_text": self.financial_value_text,
            "importance": round(self.importance, 1),
            "importance_detail": self.importance_detail,
            "denied": self.denied,
            "watched": self.watched,
            "ai": self.ai,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NewsItem:
        """An item back from :meth:`to_dict` (a stored report); other keys are ignored."""
        return cls(**{f.name: data.get(f.name) for f in fields(cls)})


@dataclass(slots=True)
class StockBlock:
    """One stock and everything that happened to it in the window."""

    security_id: int | None
    company_name: str
    nse_symbol: str | None
    bse_code: str | None
    isin: str | None
    watched: bool
    items: list[NewsItem] = field(default_factory=list)

    @property
    def top_importance(self) -> float:
        return max((item.importance for item in self.items), default=0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "security_id": self.security_id,
            "company_name": self.company_name,
            "nse_symbol": self.nse_symbol,
            "bse_code": self.bse_code,
            "isin": self.isin,
            "watched": self.watched,
            "top_importance": round(self.top_importance, 1),
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StockBlock:
        """A stock back from :meth:`to_dict` (a stored report)."""
        return cls(
            security_id=data.get("security_id"),
            company_name=data.get("company_name") or "",
            nse_symbol=data.get("nse_symbol"),
            bse_code=data.get("bse_code"),
            isin=data.get("isin"),
            watched=bool(data.get("watched")),
            items=[NewsItem.from_dict(item) for item in data.get("items") or []],
        )


@dataclass(slots=True)
class SectorBlock:
    """One sector and the stocks in it that had news."""

    sector: str
    display_name: str
    importance: float
    stocks: list[StockBlock] = field(default_factory=list)

    @property
    def item_count(self) -> int:
        return sum(len(stock.items) for stock in self.stocks)

    @property
    def top_importance(self) -> float:
        return max((stock.top_importance for stock in self.stocks), default=0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "display_name": self.display_name,
            "importance": self.importance,
            "stock_count": len(self.stocks),
            "item_count": self.item_count,
            "top_importance": round(self.top_importance, 1),
            "stocks": [stock.to_dict() for stock in self.stocks],
        }


#: Event types that are a global factor rather than domestic market context.
#: Split out because section 15.1 lists the two separately, and because a
#: reader scanning for "what moved overnight outside India" should not have to
#: read past Nifty commentary to find it.
GLOBAL_FACTOR_TYPES = frozenset({
    EventType.GLOBAL_MARKETS.value,
    EventType.CURRENCY.value,
    EventType.COMMODITIES.value,
    EventType.GEOPOLITICAL.value,
    EventType.INTEREST_RATES.value,
})


@dataclass(slots=True)
class PreMarketReport:
    """Everything the window produced, ready to render."""

    window: PreMarketWindow
    generated_at: datetime
    sectors: list[SectorBlock] = field(default_factory=list)
    hot_stocks: list[StockBlock] = field(default_factory=list)
    #: Watched stocks with nothing in the window. The spec's one exception to
    #: the no-empty-entries rule: for a watched stock, nothing is news.
    hot_stocks_quiet: list[str] = field(default_factory=list)
    unofficial: list[NewsItem] = field(default_factory=list)
    market_context: list[NewsItem] = field(default_factory=list)
    #: Overnight moves outside India - global indices, currency, commodities,
    #: geopolitics, rate decisions. Kept apart from domestic market context.
    global_factors: list[NewsItem] = field(default_factory=list)
    key_risks: list[NewsItem] = field(default_factory=list)
    coverage: WindowCoverage | None = None
    #: Counts by confirmation status across the window.
    status_counts: dict[str, int] = field(default_factory=dict)
    #: Compliance filings set aside: a trading-window closure or an AGM
    #: scrutinizer's report is a real filing but not market news. They stay
    #: in Official Announcements and are counted here, never dropped silently.
    procedural_filings: int = 0
    #: Events in the window that scored below `ranking.display_threshold`.
    #: They are stored and queryable - they are simply not surfaced as
    #: headline items - so the number is reported rather than dropped.
    below_threshold: int = 0
    display_threshold: float = 0.0
    notes: list[str] = field(default_factory=list)

    @property
    def event_count(self) -> int:
        return (
            sum(sector.item_count for sector in self.sectors)
            + len(self.unofficial)
            + len(self.market_context)
            + len(self.global_factors)
        )

    @property
    def stock_count(self) -> int:
        return sum(len(sector.stocks) for sector in self.sectors)

    @property
    def complete(self) -> bool:
        """True only when every source covered the whole window."""
        return bool(self.coverage.complete) if self.coverage else False

    def to_dict(self) -> dict[str, Any]:
        return {
            "trading_date": self.window.trading_date.isoformat(),
            "window": {
                **self.window.window.to_dict(),
                "start_display": to_ist(self.window.start).strftime("%A %d %b, %I:%M %p"),
                "end_display": to_ist(self.window.end).strftime("%A %d %b, %I:%M %p"),
                "previous_trading_date": self.window.previous_trading_date.isoformat(),
                "spans_weekend": self.window.spans_weekend,
                "spans_holiday": self.window.spans_holiday,
                "non_trading_days": [
                    {"date": s.day.isoformat(), "reason": s.describe()}
                    for s in self.window.non_trading_days
                ],
                "adjusted_reason": self.window.adjusted_reason,
            },
            "generated_at": to_db(self.generated_at),
            "complete": self.complete,
            "event_count": self.event_count,
            "stock_count": self.stock_count,
            "sector_count": len(self.sectors),
            "status_counts": self.status_counts,
            "below_threshold": self.below_threshold,
            "procedural_filings": self.procedural_filings,
            "display_threshold": self.display_threshold,
            "hot_stocks": [stock.to_dict() for stock in self.hot_stocks],
            "hot_stocks_quiet": self.hot_stocks_quiet,
            "sectors": [sector.to_dict() for sector in self.sectors],
            "unofficial": [item.to_dict() for item in self.unofficial],
            "market_context": [item.to_dict() for item in self.market_context],
            "global_factors": [item.to_dict() for item in self.global_factors],
            "key_risks": [item.to_dict() for item in self.key_risks],
            "coverage": self.coverage.to_dict() if self.coverage else None,
            "notes": self.notes,
        }


class PreMarketReportBuilder:
    """Assembles a :class:`PreMarketReport` from stored events."""

    def __init__(self, db: Database, settings: Settings, *, registry=None) -> None:
        self.db = db
        self.settings = settings
        self.registry = registry
        self.watchlist = WatchlistRepository(db)
        self._sources_by_event: dict[int, list[str]] = {}
        self._procedural_by_event: dict[int, bool] = {}
        self._ai_by_event: dict[int, dict[str, Any]] = {}

    def build(
        self,
        trading_date: Any = None,
        *,
        calendar=None,
        now: datetime | None = None,
    ) -> PreMarketReport:
        window = get_premarket_window(trading_date, calendar=calendar)
        generated_at = now or now_utc()

        hours = max(window.duration.total_seconds() / 3600.0, 1.0)
        scorer = ImportanceScorer.from_settings(self.settings, window_hours=hours)

        watched_ids = self.watchlist.watched_security_ids()
        rows = self._events_in_window(window)

        # Two batch lookups rather than two queries per event. Built per event
        # this cost 22 seconds on a 1,878-event window, which is far too slow
        # for a dashboard tab that is the default view.
        event_ids = [int(row["id"]) for row in rows]
        self._sources_by_event = self._load_sources(event_ids)
        self._procedural_by_event = self._load_procedural(event_ids)
        from backend.local_ai.service import ai_annotations

        self._ai_by_event = ai_annotations(self.db, event_ids)

        threshold = float(self.settings.ranking.display_threshold or 0.0)
        report = PreMarketReport(
            window=window, generated_at=generated_at, display_threshold=threshold
        )
        report.notes.extend(self._window_notes(window))

        # Group as the spec asks: sector -> stock -> news.
        sectors: dict[str, SectorBlock] = {}
        stocks: dict[tuple[str, Any], StockBlock] = {}
        status_counts: dict[str, int] = {}

        for row in rows:
            status = row["confirmation_status"]
            status_counts[status] = status_counts.get(status, 0) + 1

            # Compliance paperwork is set aside before anything else. An
            # event carrying a real event type is never treated this way,
            # however routine its filing category looked.
            if not row["event_type"] and self._is_procedural(int(row["id"])):
                report.procedural_filings += 1
                continue

            item = self._news_item(row, scorer, watched_ids, generated_at)

            # Unofficial items are kept strictly apart from the sectors.
            if status in UNOFFICIAL_STATUSES:
                report.unofficial.append(item)
                continue

            # Below the configured threshold: stored and still queryable, but
            # not surfaced here. A watched stock is never held back - the
            # spec requires every item for a watched stock to reach the user.
            if item.importance < threshold and not item.watched:
                report.below_threshold += 1
                continue

            # Market-wide commentary is context, not a stock event.
            if row["category"] == Category.GENERAL_MARKET.value or not row["primary_security_id"]:
                if row["category"] == Category.GENERAL_MARKET.value:
                    # Global factors are listed separately by section 15.1.
                    if row["event_type"] in GLOBAL_FACTOR_TYPES:
                        report.global_factors.append(item)
                    else:
                        report.market_context.append(item)
                    continue

            sector_key, sector_block = self._sector_for(row, sectors)
            stock_key = (sector_key, row["primary_security_id"] or row["canonical_headline"])
            stock = stocks.get(stock_key)
            if stock is None:
                stock = StockBlock(
                    security_id=row["primary_security_id"],
                    company_name=(
                        row["company_name"]
                        or self._company_from_headline(row["canonical_headline"])
                    ),
                    nse_symbol=row["nse_symbol"],
                    bse_code=row["bse_code"],
                    isin=row["isin"],
                    watched=bool(row["primary_security_id"] in watched_ids),
                )
                stocks[stock_key] = stock
                sector_block.stocks.append(stock)
            stock.items.append(item)

        report.status_counts = status_counts
        report.sectors = self._ordered_sectors(sectors)
        report.hot_stocks, report.hot_stocks_quiet = self._hot_stocks(
            stocks, watched_ids
        )
        report.key_risks = self._key_risks(report)
        report.unofficial.sort(key=lambda i: -i.importance)
        report.market_context.sort(key=lambda i: -i.importance)
        report.global_factors.sort(key=lambda i: -i.importance)

        report.coverage = self._coverage(window)
        if report.procedural_filings:
            report.notes.append(
                f"{report.procedural_filings} compliance filing(s) - trading-window "
                "closures, AGM proceedings, newspaper copies - are not shown as news. "
                "They are stored and listed under Official Announcements."
            )
        if report.below_threshold:
            report.notes.append(
                f"{report.below_threshold} item(s) scored below the display "
                f"threshold of {threshold:g} and are not shown here. They are "
                "stored and available through /api/events."
            )
        if report.coverage and not report.coverage.complete:
            report.notes.insert(
                0,
                f"{len(report.coverage.gaps)} source(s) did not cover the whole "
                "window, so this report may be missing items that were published. "
                "See the coverage table.",
            )
        return report

    # --- data ---------------------------------------------------------------

    def _events_in_window(self, window: PreMarketWindow) -> list[Row]:
        """Events whose own time falls inside the window.

        Ordered on the event's time, not on when it was collected: an item
        found late still belongs where it happened.
        """
        bounds = window.window.to_dict()
        return self.db.query(
            """
            SELECT e.*, s.nse_symbol, s.bse_code, s.isin, s.company_name,
                   s.index_membership_json,
                   sec.sector AS sector_name, sec.display_name AS sector_display,
                   sec.importance AS sector_importance
            FROM events e
            LEFT JOIN securities s ON s.id = e.primary_security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            WHERE COALESCE(e.event_at, e.first_seen_at) >= ?
              AND COALESCE(e.event_at, e.first_seen_at) < ?
            ORDER BY COALESCE(e.event_at, e.first_seen_at) DESC
            """,
            [bounds["start"], bounds["end"]],
        )

    def _news_item(
        self,
        row: Row,
        scorer: ImportanceScorer,
        watched_ids: set[int],
        now: datetime,
    ) -> NewsItem:
        indices = BaseRepository.load_json(row["index_membership_json"], []) or []
        score = scorer.score(
            row,
            sector_importance=row["sector_importance"],
            indices=indices if isinstance(indices, list) else [],
            now=now,
        )
        moment = from_db(row["event_at"]) or from_db(row["first_seen_at"])
        return NewsItem(
            event_id=int(row["id"]),
            headline=row["canonical_headline"],
            summary=row["canonical_summary"],
            security_id=row["primary_security_id"],
            company_name=row["company_name"],
            nse_symbol=row["nse_symbol"],
            at=row["event_at"] or row["first_seen_at"],
            # Rendered only as precisely as the source stated it.
            at_display=format_precision(moment, row["event_at_precision"] or "unknown"),
            status=row["confirmation_status"],
            sentiment=row["sentiment"],
            event_type=row["event_type"],
            event_type_display=event_type_display(row["event_type"]),
            category=row["category"],
            sources=self._sources_for(int(row["id"])),
            source_count=int(row["source_count"] or 0),
            official_source_count=int(row["official_source_count"] or 0),
            financial_value=row["financial_value"],
            financial_value_text=row["financial_value_text"],
            importance=score.value,
            importance_detail=score.to_dict(),
            denied=bool(row["denied"]),
            watched=bool(row["primary_security_id"] in watched_ids),
            ai=self._ai_by_event.get(int(row["id"])),
        )

    def _load_sources(self, event_ids: list[int]) -> dict[int, list[str]]:
        """Every source behind each event, in one query."""
        if not event_ids:
            return {}
        out: dict[int, set[str]] = {}
        for chunk in _chunks(event_ids, _SQL_CHUNK):
            holes = ", ".join("?" for _ in chunk)
            rows = self.db.query(
                f"""
                SELECT ae.event_id, s.name
                FROM article_events ae
                JOIN articles a ON a.id = ae.article_id
                JOIN sources s ON s.id = a.source_id
                WHERE ae.event_id IN ({holes})
                """,
                list(chunk),
            )
            for row in rows:
                out.setdefault(int(row["event_id"]), set()).add(row["name"])
        return {event_id: sorted(names) for event_id, names in out.items()}

    def _load_procedural(self, event_ids: list[int]) -> dict[int, bool]:
        """Which events are backed only by compliance paperwork.

        "Only", not "partly": an event that also carries a substantive filing
        is news, and one routine filing alongside it must not suppress it. An
        event with no filing at all (a news report) is never procedural.
        """
        from backend.sources.official import procedural_events

        return procedural_events(self.db, event_ids)

    def _is_procedural(self, event_id: int) -> bool:
        return bool(self._procedural_by_event.get(event_id, False))

    def _sources_for(self, event_id: int) -> list[str]:
        return self._sources_by_event.get(event_id, [])

    # --- grouping -----------------------------------------------------------

    def _sector_for(
        self, row: Row, sectors: dict[str, SectorBlock]
    ) -> tuple[str, SectorBlock]:
        if row["sector_name"]:
            key = row["sector_name"]
            display = row["sector_display"] or key
            importance = float(row["sector_importance"] or 1.0)
        elif row["primary_security_id"]:
            key = display = UNSECTORED_GROUP
            importance = 0.0
        else:
            key = display = UNIDENTIFIED_GROUP
            importance = -1.0

        block = sectors.get(key)
        if block is None:
            block = SectorBlock(sector=key, display_name=display, importance=importance)
            sectors[key] = block
        return key, block

    def _ordered_sectors(self, sectors: dict[str, SectorBlock]) -> list[SectorBlock]:
        """Most consequential sector first; the two catch-alls always last."""
        for block in sectors.values():
            block.stocks.sort(key=lambda s: (-s.top_importance, s.company_name))
            for stock in block.stocks:
                stock.items.sort(key=lambda i: -i.importance)

        def rank(block: SectorBlock) -> tuple:
            catch_all = block.sector in {UNSECTORED_GROUP, UNIDENTIFIED_GROUP}
            return (catch_all, -block.top_importance, -block.item_count, block.sector)

        # No empty entries: a sector with no stocks never reaches here, but a
        # stock with no items would be an empty row, so it is dropped.
        for block in sectors.values():
            block.stocks = [stock for stock in block.stocks if stock.items]
        return [block for block in sorted(sectors.values(), key=rank) if block.stocks]

    def _hot_stocks(
        self, stocks: dict[tuple[str, Any], StockBlock], watched_ids: set[int]
    ) -> tuple[list[StockBlock], list[str]]:
        """The pinned block: watched stocks with news, then those without."""
        with_news: dict[int, StockBlock] = {}
        for stock in stocks.values():
            if stock.security_id in watched_ids:
                held = with_news.get(int(stock.security_id))
                if held is None:
                    # A watched stock may appear in more than one sector group;
                    # the pinned block shows it once with everything merged.
                    merged = StockBlock(
                        security_id=stock.security_id,
                        company_name=stock.company_name,
                        nse_symbol=stock.nse_symbol,
                        bse_code=stock.bse_code,
                        isin=stock.isin,
                        watched=True,
                        items=list(stock.items),
                    )
                    with_news[int(stock.security_id)] = merged
                else:
                    held.items.extend(stock.items)

        for stock in with_news.values():
            stock.items.sort(key=lambda i: -i.importance)

        # Every account's watched stocks: two people watching one stock list
        # it once. Each person is shown only their own when the report is
        # read (backend.premarket.personal).
        quiet: set[str] = set()
        for row in self.watchlist.active():
            security_id = int(row["security_id"])
            if security_id not in with_news:
                quiet.add(row["nse_symbol"] or row["company_name"])

        ordered = sorted(
            with_news.values(), key=lambda s: (-s.top_importance, s.company_name)
        )
        return ordered, sorted(quiet)

    def _key_risks(self, report: PreMarketReport) -> list[NewsItem]:
        """Negative, material and confirmed-or-reported items.

        Deliberately drawn from what is in the report already rather than a
        separate query: a "risk" here is a real event that happened in the
        window, not a forecast.
        """
        risks: list[NewsItem] = []
        for sector in report.sectors:
            for stock in sector.stocks:
                for item in stock.items:
                    if item.denied:
                        continue
                    if item.sentiment != Sentiment.NEGATIVE.value:
                        continue
                    risks.append(item)
        risks.sort(key=lambda i: -i.importance)
        return risks[:15]

    # --- window and coverage ------------------------------------------------

    def _window_notes(self, window: PreMarketWindow) -> list[str]:
        notes: list[str] = []
        if window.spans_weekend or window.spans_holiday:
            days = ", ".join(s.describe() for s in window.non_trading_days)
            notes.append(f"Window spans non-trading days: {days}.")
        if window.adjusted_reason:
            notes.append(window.adjusted_reason)
        return notes

    def _coverage(self, window: PreMarketWindow) -> WindowCoverage | None:
        try:
            return compute_window_coverage(
                self.db,
                window.window,
                trading_date=window.trading_date,
                registry=self.registry,
            )
        except Exception as exc:
            logger.warning("could not compute window coverage: %s", exc)
            return None

    @staticmethod
    def _company_from_headline(headline: str) -> str:
        """Fallback label for an event with no identified security.

        The exchange-style headline "Company Ltd: subject" carries the name
        before the colon. This is a label for display only - it is never
        treated as a resolved security.
        """
        text = (headline or "").strip()
        if ":" in text:
            candidate = text.split(":", 1)[0].strip()
            if 2 < len(candidate) <= 80:
                return candidate
        return text[:80] or "Unidentified"


__all__ = [
    "PreMarketReportBuilder",
    "PreMarketReport",
    "SectorBlock",
    "StockBlock",
    "NewsItem",
    "UNIDENTIFIED_GROUP",
    "UNSECTORED_GROUP",
    "UNOFFICIAL_STATUSES",
]
