"""Pre-market window tests (spec section 29 - "Time windows").

The window must be **previous trading day 15:00 IST -> trading day 08:30
IST**, derived from the trading calendar. Monday is the case that matters
most: it must reach back to Friday, not to "yesterday".
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from backend.market_calendar.trading_calendar import (
    CalendarError,
    TradingCalendar,
    UnknownCalendarYearError,
)
from backend.market_calendar.windows import get_premarket_window
from backend.utils.timeutils import IST, to_ist

PREMARKET_KWARGS = dict(
    collection_start=time(15, 0),
    cutoff=time(8, 30),
    special_session_start_at_close=True,
)


def window_for(day: date, calendar: TradingCalendar):
    return get_premarket_window(day, calendar=calendar, **PREMARKET_KWARGS)


# --------------------------------------------------------------------------- #
# ordinary weekdays
# --------------------------------------------------------------------------- #

def test_tuesday_morning_window_starts_monday_1500(calendar):
    window = window_for(date(2025, 8, 12), calendar)  # Tuesday

    assert window.previous_trading_date == date(2025, 8, 11)  # Monday
    assert to_ist(window.start) == datetime(2025, 8, 11, 15, 0, tzinfo=IST)
    assert to_ist(window.end) == datetime(2025, 8, 12, 8, 30, tzinfo=IST)
    assert window.duration.total_seconds() / 3600 == pytest.approx(17.5)
    assert not window.spans_weekend
    assert not window.spans_holiday


def test_wednesday_morning_window_starts_tuesday_1500(calendar):
    window = window_for(date(2025, 8, 13), calendar)

    assert window.previous_trading_date == date(2025, 8, 12)
    assert to_ist(window.start).hour == 15
    assert to_ist(window.end).hour == 8
    assert to_ist(window.end).minute == 30


def test_friday_morning_window_starts_thursday_1500(calendar):
    window = window_for(date(2025, 8, 8), calendar)  # Friday

    assert window.previous_trading_date == date(2025, 8, 7)  # Thursday
    assert window.duration.total_seconds() / 3600 == pytest.approx(17.5)


# --------------------------------------------------------------------------- #
# the Monday case
# --------------------------------------------------------------------------- #

def test_monday_window_reaches_back_to_friday(calendar):
    """Monday must be Friday 15:00 -> Monday 08:30, never "yesterday"."""
    window = window_for(date(2025, 8, 11), calendar)  # Monday

    assert window.previous_trading_date == date(2025, 8, 8)  # Friday
    assert to_ist(window.start) == datetime(2025, 8, 8, 15, 0, tzinfo=IST)
    assert to_ist(window.end) == datetime(2025, 8, 11, 8, 30, tzinfo=IST)
    assert window.duration.total_seconds() / 3600 == pytest.approx(65.5)
    assert window.spans_weekend


def test_monday_window_covers_friday_evening_saturday_and_sunday(calendar):
    """Everything the spec lists for a Monday must fall inside the window."""
    window = window_for(date(2025, 8, 11), calendar)

    inside = [
        ("Friday after-market", datetime(2025, 8, 8, 15, 45, tzinfo=IST)),
        ("Friday evening", datetime(2025, 8, 8, 21, 10, tzinfo=IST)),
        ("Saturday", datetime(2025, 8, 9, 11, 30, tzinfo=IST)),
        ("Sunday", datetime(2025, 8, 10, 19, 0, tzinfo=IST)),
        ("Overnight Monday", datetime(2025, 8, 11, 2, 15, tzinfo=IST)),
        ("Monday morning", datetime(2025, 8, 11, 8, 3, tzinfo=IST)),
    ]
    for label, moment in inside:
        assert window.contains(moment), f"{label} should be inside the Monday window"

    outside = [
        ("before the window", datetime(2025, 8, 8, 14, 59, tzinfo=IST)),
        ("at the cutoff", datetime(2025, 8, 11, 8, 30, tzinfo=IST)),
        ("after the cutoff", datetime(2025, 8, 11, 9, 20, tzinfo=IST)),
    ]
    for label, moment in outside:
        assert not window.contains(moment), f"{label} should be outside the window"


def test_monday_is_not_implemented_as_yesterday(calendar):
    """A plain "yesterday" would give Sunday 15:00. It must not."""
    window = window_for(date(2025, 8, 11), calendar)
    assert to_ist(window.start).date() != date(2025, 8, 10)
    assert to_ist(window.start).date() == date(2025, 8, 8)


# --------------------------------------------------------------------------- #
# holidays and long weekends
# --------------------------------------------------------------------------- #

def test_window_after_a_midweek_holiday_skips_it(calendar):
    """Fri 3 Oct 2025 follows Thu 2 Oct (Gandhi Jayanti)."""
    window = window_for(date(2025, 10, 3), calendar)

    assert window.previous_trading_date == date(2025, 10, 1)  # Wednesday
    assert window.spans_holiday
    assert [s.day for s in window.non_trading_days] == [date(2025, 10, 2)]
    assert window.duration.total_seconds() / 3600 == pytest.approx(41.5)


def test_long_weekend_window_spans_holiday_and_weekend(calendar):
    """Mon 18 Aug 2025 follows Fri 15 Aug (Independence Day) + the weekend."""
    window = window_for(date(2025, 8, 18), calendar)

    assert window.previous_trading_date == date(2025, 8, 14)  # Thursday
    assert window.is_long_weekend
    assert window.spans_holiday and window.spans_weekend
    assert [s.day for s in window.non_trading_days] == [
        date(2025, 8, 15),
        date(2025, 8, 16),
        date(2025, 8, 17),
    ]
    assert window.duration.total_seconds() / 3600 == pytest.approx(89.5)


def test_report_asked_for_on_a_holiday_targets_the_next_session(calendar):
    """A report requested on a non-trading day prepares the next session."""
    window = window_for(date(2025, 8, 16), calendar)  # Saturday

    assert window.trading_date == date(2025, 8, 18)  # Monday
    assert window.previous_trading_date == date(2025, 8, 14)


# --------------------------------------------------------------------------- #
# special sessions
# --------------------------------------------------------------------------- #

def test_muhurat_day_counts_as_the_previous_trading_day(calendar):
    """Thu 23 Oct 2025 follows the Muhurat session (Tue 21) and a holiday."""
    window = window_for(date(2025, 10, 23), calendar)

    assert window.previous_trading_date == date(2025, 10, 21)
    # The Muhurat session closed at 14:45, before the configured 15:00 start,
    # so the window starts at the close rather than skipping 15 minutes.
    assert to_ist(window.start) == datetime(2025, 10, 21, 14, 45, tzinfo=IST)
    assert window.adjusted_reason is not None
    assert "14:45" in window.adjusted_reason


def test_muhurat_adjustment_can_be_switched_off(calendar):
    window = get_premarket_window(
        date(2025, 10, 23),
        calendar=calendar,
        collection_start=time(15, 0),
        cutoff=time(8, 30),
        special_session_start_at_close=False,
    )
    assert to_ist(window.start) == datetime(2025, 10, 21, 15, 0, tzinfo=IST)
    assert window.adjusted_reason is None


# --------------------------------------------------------------------------- #
# previous-trading-day calculation
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "day,expected",
    [
        (date(2025, 8, 12), date(2025, 8, 11)),  # Tue -> Mon
        (date(2025, 8, 11), date(2025, 8, 8)),   # Mon -> Fri
        (date(2025, 8, 18), date(2025, 8, 14)),  # Mon after Fri holiday -> Thu
        (date(2025, 10, 3), date(2025, 10, 1)),  # Fri after Thu holiday -> Wed
        (date(2025, 10, 23), date(2025, 10, 21)),  # Thu -> Muhurat Tue
        (date(2025, 12, 26), date(2025, 12, 24)),  # Fri after Christmas -> Wed
    ],
)
def test_previous_trading_day(calendar, day, expected):
    assert calendar.previous_trading_day(day) == expected


@pytest.mark.parametrize(
    "day,is_trading",
    [
        (date(2025, 8, 11), True),   # Monday
        (date(2025, 8, 9), False),   # Saturday
        (date(2025, 8, 10), False),  # Sunday
        (date(2025, 8, 15), False),  # Independence Day
        (date(2025, 10, 21), True),  # Muhurat session
        (date(2025, 10, 22), False), # Balipratipada
    ],
)
def test_is_trading_day(calendar, day, is_trading):
    assert calendar.is_trading_day(day) is is_trading


def test_unknown_year_is_refused_rather_than_guessed(calendar):
    """Treating an unlisted year as holiday-free would silently corrupt every
    window around a festival, so it raises instead."""
    with pytest.raises(UnknownCalendarYearError):
        calendar.is_trading_day(date(2031, 3, 4))


def test_window_is_stored_and_reproducible(calendar):
    window = window_for(date(2025, 8, 11), calendar)
    payload = window.to_dict()

    assert payload["trading_date"] == "2025-08-11"
    assert payload["previous_trading_date"] == "2025-08-08"
    assert payload["duration_hours"] == pytest.approx(65.5)
    assert payload["spans_weekend"] is True
    assert "Friday 15:00 IST -> Monday 08:30 IST" == payload["description"]


def test_window_block_is_human_readable(calendar):
    block = window_for(date(2025, 8, 11), calendar).describe()
    assert "PRE-MARKET WINDOW" in block
    assert "Start: Friday 15:00 IST" in block
    assert "End: Monday 08:30 IST" in block


def test_window_is_never_empty_for_any_clock_setting(calendar):
    """The window always has positive duration.

    Because the start is on the *previous* trading day, the span is at least
    24h minus the clock difference, so it cannot invert. The
    :class:`CalendarError` guard in ``get_premarket_window`` is defensive
    against a future calendar change, not a reachable configuration.
    """
    for start_clock, cutoff_clock in [
        (time(15, 0), time(8, 30)),
        (time(23, 59), time(0, 1)),
        (time(8, 30), time(8, 30)),
        (time(0, 0), time(23, 59)),
    ]:
        window = get_premarket_window(
            date(2025, 8, 12),
            calendar=calendar,
            collection_start=start_clock,
            cutoff=cutoff_clock,
            special_session_start_at_close=False,
        )
        assert window.duration.total_seconds() > 0


def test_config_rejects_a_malformed_clock_time():
    """A typo in the window clock must fail validation, not be guessed at."""
    from backend.config.settings import PreMarketConfig

    with pytest.raises(ValueError):
        PreMarketConfig(collection_start="3pm", cutoff="08:30")
    with pytest.raises(ValueError):
        PreMarketConfig(collection_start="15:00", cutoff="25:00")
