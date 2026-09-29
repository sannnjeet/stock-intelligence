"""How each stock moved after its news (spec section 11, Phase 9).

For every event linked to a security, this works out:

1. **When the market could first react.** An event at 07:40 IST on a trading
   day is met by that morning's open; one at 16:10 is met by the next
   session's. The NSE calendar decides, so a Friday-evening filing reacts on
   Monday (or Tuesday, after a holiday) - never "tomorrow".
2. **What the stock did from the last close before it** - the reaction
   session's gap, close, range and volume, then 1, 3, 5 and 10 sessions on.
3. **What the market did over the same sessions**, so a stock that rose 2% on
   a day everything rose 2% is not read as a reaction to its news.
4. **Whether the stock had already moved in the session before the news** -
   the daily-data half of "how often did movement begin before news?".

Everything comes from NSE's own end-of-day files already stored in
``daily_quotes``. Three rules keep it honest:

* **Returns are chained through NSE's ``prev_close``**, session by session.
  NSE adjusts that figure on an ex-date, so a 1:1 bonus inside the window
  shows as the flat day it was, not a 50% crash.
* **Nothing is estimated.** A horizon whose session has not happened, or a day
  the stock has no row, is NULL - and ``status``/``status_reason`` say which.
* **Nothing claims causation.** These are movements *after* an event. The
  column is "return after", never "impact of".

Pure computation over preloaded data: the whole set is rebuilt each run in a
few seconds, which is simpler and safer than tracking which rows went stale
when an event was relinked, a price file backfilled or a status changed.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from backend.database.base import Database
from backend.database.repositories.market import MIN_BASELINE_DAYS, VOLUME_BASELINE_DAYS
from backend.market_calendar.trading_calendar import CalendarError, TradingCalendar
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import from_db, now_utc, to_db, to_ist

logger = get_logger(__name__)

#: Sessions after the reaction session at which the return is recorded.
#: Fixed, because each is a column: a statistic keyed on "d5" has to mean the
#: same thing in every row.
HORIZONS: tuple[int, ...] = (1, 3, 5, 10)
MAX_HORIZON = max(HORIZONS)

#: The market proxy is built from NSE's main-board equity series only. SME,
#: trade-to-trade (BE/BZ) and other series trade under different rules and
#: would drag a "what did the market do" figure around for no market reason.
MARKET_SERIES = ("EQ",)

#: Statuses, from best to worst. Every row carries exactly one.
STATUS_COMPLETE = "complete"
STATUS_PARTIAL = "partial"
STATUS_AWAITING = "awaiting_price_data"
STATUS_NO_PRICE = "no_price_data"
STATUS_BEFORE_HISTORY = "before_price_history"
STATUS_NO_TIME = "no_event_time"
STATUS_NO_CALENDAR = "no_calendar"
STATUS_UNLINKED = "unlinked"

#: Statuses whose day-0 reaction is measured, so statistics may use them.
MEASURED_STATUSES = (STATUS_COMPLETE, STATUS_PARTIAL)

STATUS_TEXT = {
    STATUS_COMPLETE: "every horizon that can be measured has been",
    STATUS_PARTIAL: "reaction measured; later horizons have not happened yet",
    STATUS_AWAITING: "the reaction session's NSE file is not stored yet",
    STATUS_NO_PRICE: "no NSE price for the stock on the reaction session",
    STATUS_BEFORE_HISTORY: "the event predates the stored price history",
    STATUS_NO_TIME: "the event has no usable timestamp",
    STATUS_NO_CALENDAR: "the NSE holiday calendar does not cover the event's year",
    STATUS_UNLINKED: "the event is no longer linked to a security",
}

#: Share of stocks whose PREV_CLOSE must equal the previous stored close for
#: two stored sessions to count as consecutive. A handful of corporate-action
#: adjustments on a day are normal; a missing session breaks nearly all.
CONTINUITY_THRESHOLD = 0.9

#: Precisions at which the event can be placed against the session clock.
TIMED_PRECISIONS = ("exact", "minute", "hour")


@dataclass(slots=True)
class _Quote:
    prev_close: float | None
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: int | None


@dataclass(slots=True)
class ReactionRunReport:
    """What one rebuild did - reported, so a thin dataset is visible as thin."""

    events: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    sessions_stored: int = 0
    first_session: str | None = None
    last_session: str | None = None
    seconds: float = 0.0

    @property
    def measured(self) -> int:
        return sum(self.by_status.get(status, 0) for status in MEASURED_STATUSES)

    def summary(self) -> str:
        parts = ", ".join(f"{k}={v}" for k, v in sorted(self.by_status.items()))
        return (
            f"{self.events} events, {self.measured} with a measured reaction "
            f"({parts}); prices {self.first_session} to {self.last_session}, "
            f"{self.sessions_stored} sessions; {self.seconds:.1f}s"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "events": self.events,
            "measured": self.measured,
            "by_status": dict(sorted(self.by_status.items())),
            "sessions_stored": self.sessions_stored,
            "first_session": self.first_session,
            "last_session": self.last_session,
            "seconds": round(self.seconds, 2),
        }


def _pct(ratio: float) -> float:
    return (ratio - 1.0) * 100.0


def _usable(value: float | None) -> bool:
    return value is not None and value > 0


class ReactionCalculator:
    """Rebuilds ``event_reactions`` from stored events and daily prices."""

    def __init__(
        self, db: Database, calendar: TradingCalendar, *, scorer=None
    ) -> None:
        self.db = db
        self.calendar = calendar
        #: The Phase 5 importance scorer. When given, each event is scored as
        #: it would have been ranked when it happened - see :meth:`_score`.
        self.scorer = scorer
        self._dates: list[date] = []
        self._index: dict[date, int] = {}
        self._quotes: dict[int, dict[date, _Quote]] = {}
        self._market: dict[date, float] = {}
        self._market_n: dict[date, int] = {}
        #: stored session -> share of stocks whose PREV_CLOSE is the previous
        #: stored session's close. Low means a session is missing between.
        self._continuity: dict[date, float] = {}
        self._watch: dict[int, list[tuple[datetime, datetime | None]]] = {}
        self._symbols: dict[int, str] = {}
        self._first_seen: dict[int, date] = {}
        self._procedural: dict[int, bool] = {}
        self._has_bars = False

    # ------------------------------------------------------------------ load

    def _load(self, security_ids: set[int]) -> None:
        self._dates = [
            date.fromisoformat(row["trading_date"])
            for row in self.db.query(
                "SELECT DISTINCT trading_date FROM daily_quotes ORDER BY trading_date"
            )
        ]
        self._index = {day: i for i, day in enumerate(self._dates)}

        # Only the securities that have events: this is the table that grows
        # by ~3,000 rows a session, so loading all of it would not scale.
        self._quotes = {}
        ids = sorted(security_ids)
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            placeholders = ",".join("?" for _ in chunk)
            for row in self.db.query(
                f"""
                SELECT security_id, trading_date, prev_close, open, high, low,
                       close, volume
                FROM daily_quotes WHERE security_id IN ({placeholders})
                """,
                chunk,
            ):
                self._quotes.setdefault(int(row["security_id"]), {})[
                    date.fromisoformat(row["trading_date"])
                ] = _Quote(
                    row["prev_close"], row["open"], row["high"], row["low"],
                    row["close"], row["volume"],
                )

        # The market proxy: each session's median main-board return. A median
        # rather than a mean, so one stock hitting its upper circuit on news
        # cannot move "the market" figure it is then compared with.
        placeholders = ",".join("?" for _ in MARKET_SERIES)
        by_day: dict[date, list[float]] = {}
        closes: dict[date, dict[int, tuple[float, float]]] = {}
        for row in self.db.query(
            f"""
            SELECT d.security_id, d.trading_date, d.close, d.prev_close
            FROM daily_quotes d JOIN securities s ON s.id = d.security_id
            WHERE s.series IN ({placeholders})
              AND d.close > 0 AND d.prev_close > 0
            """,
            list(MARKET_SERIES),
        ):
            day = date.fromisoformat(row["trading_date"])
            by_day.setdefault(day, []).append(row["close"] / row["prev_close"] - 1.0)
            closes.setdefault(day, {})[int(row["security_id"])] = (row["close"], row["prev_close"])
        self._market = {day: statistics.median(v) for day, v in by_day.items() if v}
        self._market_n = {day: len(v) for day, v in by_day.items()}

        # Are consecutive stored sessions really consecutive? NSE's own
        # PREV_CLOSE says: it is the close of the session before.
        self._continuity = {}
        for previous, day in zip(self._dates, self._dates[1:]):
            before, now = closes.get(previous, {}), closes.get(day, {})
            common = [sid for sid in now if sid in before]
            if not common:
                continue
            same = sum(
                1 for sid in common
                if abs(now[sid][1] - before[sid][0]) <= 0.0005 * before[sid][0]
            )
            self._continuity[day] = same / len(common)

        self._watch = {}
        for row in self.db.query("SELECT security_id, added_at, removed_at FROM watchlist"):
            added = from_db(row["added_at"])
            if added is None:
                continue
            self._watch.setdefault(int(row["security_id"]), []).append(
                (added, from_db(row["removed_at"]))
            )

        self._symbols = {
            int(row["id"]): row["nse_symbol"] or row["company_name"] or f"security {row['id']}"
            for row in self.db.query("SELECT id, nse_symbol, company_name FROM securities")
        }
        self._has_bars = bool(self.db.scalar("SELECT 1 FROM market_bars LIMIT 1"))

        # First stored session per security: a reaction on it is measured
        # from NSE's base price (an issue price on listing day), not a close.
        self._first_seen = {
            security: min(days) for security, days in self._quotes.items() if days
        }

    def _load_procedural(self, event_ids: list[int]) -> None:
        """Which events are backed only by compliance paperwork.

        The same rule the pre-market report uses, so "not news" means one
        thing across the system: every filing behind the event is procedural,
        and an event with no filing at all (a news report) never is.
        """
        from backend.sources.official import procedural_events

        self._procedural = procedural_events(self.db, event_ids)

    # ---------------------------------------------------------------- timing

    def classify(
        self, at: datetime, precision: str | None
    ) -> tuple[str, date, bool]:
        """Where the event fell against the session, and the reaction date.

        Returns ``(timing, reaction_date, ambiguous)``. Raises
        :class:`CalendarError` when the calendar does not cover the year.
        """
        moment = to_ist(at)
        day = moment.date()

        if precision not in TIMED_PRECISIONS:
            # Known to the day only: before or after the close is unknowable,
            # so the first session on or after that day is used and the row
            # is marked ambiguous rather than guessed either way.
            return "time_unknown", self.calendar.trading_day_on_or_after(day), True

        session = self.calendar.session(day)
        if not session.is_trading:
            return "non_trading_day", self.calendar.next_trading_day(day), False

        ambiguous = False
        if precision == "hour":
            end = moment + timedelta(hours=1)
            ambiguous = any(
                boundary is not None and moment < boundary < end
                for boundary in (session.open_at, session.close_at)
            )

        if moment < session.open_at:
            return "pre_open", day, ambiguous
        if moment < session.close_at:
            return "during_session", day, ambiguous
        return "after_close", self.calendar.next_trading_day(day), ambiguous

    # ------------------------------------------------------------ one event

    def _consecutive(self, day: date) -> bool:
        """Does NSE's data show no session between ``day`` and the stored one before?"""
        return self._continuity.get(day, 1.0) >= CONTINUITY_THRESHOLD

    def _baseline_volume(self, quotes: dict[date, _Quote], before: int) -> float | None:
        window = self._dates[max(0, before - VOLUME_BASELINE_DAYS) : before]
        volumes = [
            quotes[day].volume
            for day in window
            if day in quotes and quotes[day].volume
        ]
        if len(volumes) < MIN_BASELINE_DAYS:
            return None
        return sum(volumes) / len(volumes)

    def _was_watched(self, security_id: int, at: datetime) -> bool:
        for added, removed in self._watch.get(security_id, []):
            if added <= at and (removed is None or at < removed):
                return True
        return False

    def _price_at_event(self, security_id: int, at: datetime) -> float | None:
        """The last intraday bar at or before the event, same day, if any."""
        if not self._has_bars:
            return None
        row = self.db.query_one(
            """
            SELECT close FROM market_bars
            WHERE security_id = ? AND ts <= ? AND ts >= ?
            ORDER BY ts DESC LIMIT 1
            """,
            [security_id, to_db(at), to_db(at - timedelta(minutes=30))],
        )
        return row["close"] if row else None

    def _score(self, event: dict[str, Any]) -> float | None:
        """The event's importance score, as ranked when it happened.

        Two departures from the live ranking, both deliberate:

        * the **abnormal-reaction factor is excluded**. The History tab asks
          whether higher-ranked events were followed by larger moves; a score
          that already contains the move would answer its own question.
        * **recency is taken at the event's own time**, so an old event is not
          marked down for being old - it was fresh when it was news.

        The confirmation status is today's, not the one it had at the time;
        status history is kept separately in ``status_history``.
        """
        if self.scorer is None:
            return event.get("importance_score")
        indices = event.get("index_membership_json")
        try:
            import json

            indices = json.loads(indices) if isinstance(indices, str) else indices
        except ValueError:
            indices = None
        at = from_db(event.get("event_at")) or from_db(event.get("first_seen_at"))
        return self.scorer.score(
            event,
            sector_importance=event.get("sector_importance"),
            indices=indices if isinstance(indices, list) else [],
            now=at,
            has_market_data=False,
        ).value

    def compute(self, event: dict[str, Any]) -> dict[str, Any]:
        """The ``event_reactions`` row for one event."""
        security_id = event.get("primary_security_id")
        at = from_db(event.get("event_at"))
        precision = event.get("event_at_precision")

        row: dict[str, Any] = {
            "event_id": event["id"],
            "security_id": security_id,
            "event_at": event.get("event_at"),
            "event_at_precision": precision,
            "event_type": event.get("event_type"),
            "category": event.get("category"),
            "sentiment": event.get("sentiment"),
            "confirmation_status": event.get("confirmation_status"),
            "importance_score": self._score(event),
            "sector_id": event.get("sector_id"),
            "was_watched": 0,
            "timing_ambiguous": 0,
            "sessions_available": 0,
            "listing_session": 0,
            # A typed event is news whatever its filing category looked like;
            # the same exception the pre-market report makes.
            "procedural": int(
                not event.get("event_type") and self._procedural.get(event["id"], False)
            ),
            "cluster_size": 1,
            "cluster_lead": 1,
            "computed_at": to_db(now_utc()),
        }

        def done(status: str, reason: str | None = None) -> dict[str, Any]:
            row["status"] = status
            row["status_reason"] = reason or STATUS_TEXT[status]
            return row

        if not security_id:
            return done(STATUS_UNLINKED)
        security_id = int(security_id)
        symbol = self._symbols.get(security_id, f"security {security_id}")

        if at is None or precision in (None, "unknown"):
            return done(STATUS_NO_TIME)
        row["was_watched"] = int(self._was_watched(security_id, at))

        try:
            timing, reaction_date, ambiguous = self.classify(at, precision)
        except CalendarError as exc:
            return done(STATUS_NO_CALENDAR, f"{STATUS_TEXT[STATUS_NO_CALENDAR]}: {exc}")
        row["event_timing"] = timing
        row["timing_ambiguous"] = int(ambiguous)
        row["reaction_date"] = reaction_date.isoformat()
        try:
            row["ref_date"] = self.calendar.previous_trading_day(reaction_date).isoformat()
        except CalendarError:
            row["ref_date"] = None

        if not self._dates:
            return done(STATUS_AWAITING, "no NSE end-of-day files are stored yet")
        if reaction_date > self._dates[-1]:
            return done(
                STATUS_AWAITING,
                f"NSE's file for {reaction_date} is not stored yet "
                f"(latest stored: {self._dates[-1]})",
            )
        if reaction_date < self._dates[0]:
            return done(
                STATUS_BEFORE_HISTORY,
                f"reaction session {reaction_date} is before stored prices begin "
                f"({self._dates[0]})",
            )
        index = self._index.get(reaction_date)
        calendar_note = None
        if index is None:
            # The calendar says a session was held; no file is stored. NSE's
            # data decides which is wrong.
            later = next(i for i, day in enumerate(self._dates) if day > reaction_date)
            if later > 0 and self._consecutive(self._dates[later]):
                calendar_note = (
                    f"the holiday calendar lists {reaction_date} as a trading day, but "
                    f"NSE's files show no session between {self._dates[later - 1]} and "
                    f"{self._dates[later]}"
                )
                if at is not None and to_ist(at).date() == reaction_date:
                    row["event_timing"] = "non_trading_day"
                reaction_date = self._dates[later]
                index = later
                row["reaction_date"] = reaction_date.isoformat()
                row["ref_date"] = self._dates[later - 1].isoformat()
            else:
                return done(
                    STATUS_NO_PRICE,
                    f"NSE's end-of-day file for {reaction_date} is not stored, and "
                    "NSE's later prices show a session was held that day",
                )

        quotes = self._quotes.get(security_id, {})
        day0 = quotes.get(reaction_date)
        if day0 is None:
            return done(
                STATUS_NO_PRICE,
                f"{symbol} has no row in NSE's file for {reaction_date} - not traded, "
                "suspended, or not an NSE-listed equity",
            )
        ref = day0.prev_close
        if not (_usable(ref) and _usable(day0.close) and _usable(day0.open)):
            return done(STATUS_NO_PRICE, f"NSE's row for {symbol} on {reaction_date} has no usable price")

        row["price_at_event"] = self._price_at_event(security_id, at)
        row["ref_close"] = ref
        # Only knowable when stored history starts before this session: on
        # the first stored day every stock is "first seen".
        first = self._first_seen.get(security_id)
        row["listing_session"] = int(
            index > 0 and first == reaction_date
        )
        row.update(
            open_d0=day0.open, high_d0=day0.high, low_d0=day0.low, close_d0=day0.close,
            gap_pct=_pct(day0.open / ref),
            ret_d0=_pct(day0.close / ref),
            intraday_d0=_pct(day0.close / day0.open),
            max_up_d0=_pct(day0.high / ref) if _usable(day0.high) else None,
            max_down_d0=_pct(day0.low / ref) if _usable(day0.low) else None,
            volume_d0=day0.volume,
        )

        # Volume against the stock's own trailing baseline, from before the
        # reaction session so the reaction does not inflate its own yardstick.
        baseline = self._baseline_volume(quotes, index)
        row["avg_volume_ref"] = baseline
        row["volume_ratio_d0"] = (
            day0.volume / baseline if baseline and day0.volume is not None else None
        )

        # The session before the news - only if it really was the one before.
        if index > 0 and self._consecutive(reaction_date):
            before = quotes.get(self._dates[index - 1])
            if before is not None and _usable(before.prev_close) and _usable(before.close):
                row["pre_ret"] = _pct(before.close / before.prev_close)
                pre_base = self._baseline_volume(quotes, index - 1)
                if pre_base and before.volume is not None:
                    row["pre_volume_ratio"] = before.volume / pre_base

        # Chain forward, session by session, through NSE's adjusted prev_close.
        path = [day0.close / ref]
        market = [1.0 + self._market[reaction_date]] if reaction_date in self._market else None
        stopped: str | None = None
        for step in range(1, MAX_HORIZON + 1):
            position = index + step
            if position >= len(self._dates):
                stopped = "pending"
                break
            day = self._dates[position]
            if not self._consecutive(day):
                stopped = (
                    f"a session between {self._dates[position - 1]} and {day} missing "
                    "from the stored files"
                )
                break
            quote = quotes.get(day)
            if quote is None or not (_usable(quote.prev_close) and _usable(quote.close)):
                stopped = f"no row for {symbol} on {day}"
                break
            path.append(path[-1] * quote.close / quote.prev_close)
            if market is not None:
                if day in self._market:
                    market.append(market[-1] * (1.0 + self._market[day]))
                else:
                    market = None
        row["sessions_available"] = len(path) - 1

        for horizon in (0, *HORIZONS):
            if horizon >= len(path):
                continue
            ret = _pct(path[horizon])
            if horizon:
                row[f"ret_d{horizon}"] = ret
                row[f"open_ret_d{horizon}"] = _pct(path[horizon] * ref / day0.open)
            if market is not None and horizon < len(market):
                row[f"market_ret_d{horizon}"] = _pct(market[horizon])
                row[f"excess_ret_d{horizon}"] = ret - _pct(market[horizon])

        peak = max(range(len(path)), key=lambda k: abs(path[k] - 1.0))
        row["peak_ret_d10"] = _pct(path[peak])
        row["peak_session_d10"] = peak

        prefix = f"{calendar_note}; " if calendar_note else ""
        if stopped == "pending":
            return done(
                STATUS_PARTIAL,
                f"{prefix}{row['sessions_available']} of {MAX_HORIZON} later sessions "
                "stored so far",
            )
        if stopped:
            return done(STATUS_COMPLETE, f"{prefix}horizons stop at {stopped}")
        return done(STATUS_COMPLETE, calendar_note)

    # ------------------------------------------------------------------ run

    def rebuild(self) -> ReactionRunReport:
        """Recompute every event that is, or was, linked to a security."""
        started = now_utc()
        events = [
            dict(row)
            for row in self.db.query(
                """
                SELECT e.*,
                       COALESCE(e.sector_id, s.sector_id) AS sector_id,
                       s.index_membership_json,
                       sec.importance AS sector_importance
                FROM events e
                LEFT JOIN securities s ON s.id = e.primary_security_id
                LEFT JOIN sectors sec ON sec.id = COALESCE(e.sector_id, s.sector_id)
                WHERE e.primary_security_id IS NOT NULL
                   OR e.id IN (SELECT event_id FROM event_reactions)
                """
            )
        ]
        self._load({int(e["primary_security_id"]) for e in events if e["primary_security_id"]})
        self._load_procedural([int(e["id"]) for e in events])

        rows = [self.compute(event) for event in events]
        self._mark_clusters(rows)
        report = ReactionRunReport(
            events=len(rows),
            sessions_stored=len(self._dates),
            first_session=self._dates[0].isoformat() if self._dates else None,
            last_session=self._dates[-1].isoformat() if self._dates else None,
        )
        for row in rows:
            report.by_status[row["status"]] = report.by_status.get(row["status"], 0) + 1

        self._store(rows)
        report.seconds = (now_utc() - started).total_seconds()
        logger.info("event reactions: %s", report.summary())
        return report

    @staticmethod
    def _mark_clusters(rows: list[dict[str, Any]]) -> None:
        """Group measured events by stock and reaction session.

        Several events for one stock on one session share a single price
        reaction. Counted separately they would inflate every statistic and
        credit each of them - a routine filing included - with the whole
        move. The representative is the substantive event with a type, then
        the highest importance, then the earliest; the others keep their
        numbers but are marked as sharing the session.
        """
        groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for row in rows:
            if row["status"] in MEASURED_STATUSES:
                groups.setdefault((row["security_id"], row["reaction_date"]), []).append(row)

        for members in groups.values():
            members.sort(
                key=lambda r: (
                    r["procedural"],
                    r["event_type"] is None,
                    -(r["importance_score"] or 0.0),
                    r["event_at"] or "",
                    r["event_id"],
                )
            )
            for position, member in enumerate(members):
                member["cluster_size"] = len(members)
                member["cluster_lead"] = int(position == 0)

    def _store(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        columns = [
            row["name"]
            for row in self.db.query("PRAGMA table_info(event_reactions)")
            if row["name"] != "id"
        ]
        placeholders = ",".join("?" for _ in columns)
        updates = ", ".join(f"{c} = excluded.{c}" for c in columns if c != "event_id")
        sql = (
            f"INSERT INTO event_reactions ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT(event_id) DO UPDATE SET {updates}"
        )
        # Every column is written on every run, so a value that is no longer
        # measurable (a relinked event, a corrected price) cannot linger.
        with self.db.transaction():
            self.db.executemany(sql, [[row.get(c) for c in columns] for row in rows])


__all__ = [
    "HORIZONS",
    "MAX_HORIZON",
    "MARKET_SERIES",
    "MEASURED_STATUSES",
    "STATUS_TEXT",
    "ReactionCalculator",
    "ReactionRunReport",
]
