"""The pre-market window (spec sections 1B and 6).

    previous trading day 15:00 IST  ->  current trading day 08:30 IST

For a Monday that resolves to **Friday 15:00 -> Monday 08:30**, which covers
Friday after-market news, Friday evening, Saturday, Sunday, overnight and
Monday morning. It is derived from the trading calendar, never from calendar
day arithmetic, so holidays and long weekends widen the window automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from backend.market_calendar.trading_calendar import (
    CalendarError,
    Session,
    TradingCalendar,
    get_calendar,
)
from backend.models.enums import SessionType
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import TimeWindow, ist_at, to_db, to_ist

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PreMarketWindow:
    """The exact overnight window a report covers, plus how it was derived."""

    trading_date: date
    previous_trading_date: date
    start: datetime
    end: datetime
    previous_session: Session
    current_session: Session
    #: Non-trading days inside the window, with the reason for each.
    non_trading_days: tuple[Session, ...] = ()
    #: True when the window was shortened/extended away from the configured
    #: clock time, e.g. a Muhurat session that closed before 15:00.
    adjusted_reason: str | None = None

    @property
    def window(self) -> TimeWindow:
        return TimeWindow(self.start, self.end)

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    @property
    def spans_weekend(self) -> bool:
        return any(s.session_type == SessionType.WEEKEND for s in self.non_trading_days)

    @property
    def spans_holiday(self) -> bool:
        return any(s.session_type == SessionType.HOLIDAY for s in self.non_trading_days)

    @property
    def is_long_weekend(self) -> bool:
        return len(self.non_trading_days) > 2

    def contains(self, moment: datetime) -> bool:
        return self.window.contains(moment)

    def describe(self) -> str:
        """The PRE-MARKET WINDOW block shown on every report."""
        start, end = to_ist(self.start), to_ist(self.end)
        lines = [
            "PRE-MARKET WINDOW",
            f"Start: {start.strftime('%A')} {start.strftime('%H:%M')} IST"
            f" ({start.strftime('%d %b %Y')})",
            f"End: {end.strftime('%A')} {end.strftime('%H:%M')} IST"
            f" ({end.strftime('%d %b %Y')})",
        ]
        if self.non_trading_days:
            reasons = ", ".join(
                f"{s.day.strftime('%a %d %b')} ({s.name or s.session_type.value})"
                for s in self.non_trading_days
            )
            lines.append(f"Non-trading days covered: {reasons}")
        if self.adjusted_reason:
            lines.append(f"Note: {self.adjusted_reason}")
        return "\n".join(lines)

    def short(self) -> str:
        """``Friday 15:00 IST -> Monday 08:30 IST``."""
        return self.window.describe()

    def to_dict(self) -> dict[str, Any]:
        return {
            "trading_date": self.trading_date.isoformat(),
            "previous_trading_date": self.previous_trading_date.isoformat(),
            "start": to_db(self.start),
            "end": to_db(self.end),
            "start_ist": to_ist(self.start).isoformat(),
            "end_ist": to_ist(self.end).isoformat(),
            "duration_hours": round(self.duration.total_seconds() / 3600, 2),
            "spans_weekend": self.spans_weekend,
            "spans_holiday": self.spans_holiday,
            "is_long_weekend": self.is_long_weekend,
            "non_trading_days": [
                {
                    "date": s.day.isoformat(),
                    "type": s.session_type.value,
                    "name": s.name,
                }
                for s in self.non_trading_days
            ],
            "previous_session": self.previous_session.describe(),
            "current_session": self.current_session.describe(),
            "adjusted_reason": self.adjusted_reason,
            "description": self.short(),
        }


def get_premarket_window(
    trading_date: date | datetime | str | None = None,
    *,
    calendar: TradingCalendar | None = None,
    collection_start: time | None = None,
    cutoff: time | None = None,
    special_session_start_at_close: bool | None = None,
) -> PreMarketWindow:
    """Build the pre-market window for ``trading_date``.

    ``trading_date`` defaults to today in IST. If it is not itself a trading
    day (a report generated on a Sunday, say), the next trading day is used,
    because that is the session the report is preparing for.

    Raises :class:`~backend.market_calendar.trading_calendar.CalendarError`
    rather than returning a plausible-looking wrong window when the calendar
    cannot answer.
    """
    cal = calendar or get_calendar()

    if collection_start is None or cutoff is None or special_session_start_at_close is None:
        from backend.config.settings import get_settings

        premarket_cfg = get_settings().market.premarket
        collection_start = collection_start or premarket_cfg.collection_start_time
        cutoff = cutoff or premarket_cfg.cutoff_time
        if special_session_start_at_close is None:
            special_session_start_at_close = premarket_cfg.special_session_start_at_close

    target = _coerce_date(trading_date)

    # A report is always for a session. Asked on a non-trading day, prepare the
    # next one rather than inventing a session that does not exist.
    if not cal.is_trading_day(target):
        adjusted = cal.next_trading_day(target)
        logger.info(
            "%s is not a trading day (%s); building the window for %s",
            target,
            cal.session(target).name or "non-trading",
            adjusted,
        )
        target = adjusted

    previous = cal.previous_trading_day(target)
    previous_session = cal.session(previous)
    current_session = cal.session(target)

    start = ist_at(previous, collection_start)
    end = ist_at(target, cutoff)
    adjusted_reason: str | None = None

    # A Muhurat session can close before the configured 15:00 start. Starting
    # the window at its close keeps the post-session news inside the window.
    if (
        special_session_start_at_close
        and previous_session.session_type in (SessionType.MUHURAT, SessionType.SPECIAL)
        and previous_session.close_time is not None
        and previous_session.close_time < collection_start
    ):
        start = ist_at(previous, previous_session.close_time)
        adjusted_reason = (
            f"previous session was {previous_session.name or previous_session.session_type.value} "
            f"closing {previous_session.close_time:%H:%M}; window starts at that close "
            f"instead of {collection_start:%H:%M}"
        )

    if end <= start:
        raise CalendarError(
            f"pre-market window is empty: {start} -> {end}. Check "
            "market.premarket.collection_start / cutoff in config.yaml."
        )

    non_trading = tuple(
        cal.non_trading_days_between(previous + timedelta(days=1), target - timedelta(days=1))
    )

    window = PreMarketWindow(
        trading_date=target,
        previous_trading_date=previous,
        start=start,
        end=end,
        previous_session=previous_session,
        current_session=current_session,
        non_trading_days=non_trading,
        adjusted_reason=adjusted_reason,
    )
    logger.debug("pre-market window for %s: %s", target, window.short())
    return window


def get_after_market_window(
    trading_date: date | datetime | str | None = None,
    *,
    calendar: TradingCalendar | None = None,
    collection_start: time | None = None,
) -> TimeWindow:
    """From ``collection_start`` on ``trading_date`` to now.

    Used by the after-market collection job so items are gathered while the
    machine is still on, rather than hoped for at 07:00 the next morning.
    """
    from backend.utils.timeutils import now_ist

    cal = calendar or get_calendar()
    if collection_start is None:
        from backend.config.settings import get_settings

        collection_start = get_settings().market.premarket.collection_start_time

    target = _coerce_date(trading_date)
    if not cal.is_trading_day(target):
        target = cal.trading_day_on_or_before(target)

    start = ist_at(target, collection_start)
    now = now_ist()
    return TimeWindow(start, max(now, start))


def _coerce_date(value: date | datetime | str | None) -> date:
    if value is None:
        from backend.utils.timeutils import today_ist

        return today_ist()
    if isinstance(value, datetime):
        return to_ist(value).date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


__all__ = ["PreMarketWindow", "get_premarket_window", "get_after_market_window"]
