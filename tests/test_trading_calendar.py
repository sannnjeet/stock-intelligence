"""Trading calendar tests: holidays, sessions, validation, loading."""

from __future__ import annotations

from datetime import date, datetime, time

import pytest
import yaml

from backend.market_calendar.trading_calendar import (
    CalendarError,
    TradingCalendar,
    UnknownCalendarYearError,
)
from backend.models.enums import SessionType
from backend.utils.timeutils import IST


def test_weekends_are_not_trading_days(calendar):
    assert not calendar.is_trading_day(date(2025, 8, 9))   # Saturday
    assert not calendar.is_trading_day(date(2025, 8, 10))  # Sunday
    assert calendar.session(date(2025, 8, 9)).session_type is SessionType.WEEKEND


def test_holiday_session_reports_its_name(calendar):
    session = calendar.session(date(2025, 8, 15))
    assert session.session_type is SessionType.HOLIDAY
    assert session.name == "Independence Day"
    assert not session.is_trading
    assert session.open_time is None
    assert "no trading" in session.describe()


def test_normal_session_has_configured_times(calendar):
    session = calendar.session(date(2025, 8, 12))
    assert session.session_type is SessionType.NORMAL
    assert session.open_time == time(9, 15)
    assert session.close_time == time(15, 30)
    assert session.is_trading


def test_special_session_overrides_a_holiday(calendar):
    """A Muhurat session makes an otherwise-closed day a trading day."""
    session = calendar.session(date(2025, 10, 21))
    assert session.session_type is SessionType.MUHURAT
    assert session.is_trading
    assert session.open_time == time(13, 45)
    assert session.close_time == time(14, 45)
    assert calendar.is_trading_day(date(2025, 10, 21))
    # It is still listed as a holiday for the normal session.
    assert calendar.is_holiday(date(2025, 10, 21))


def test_next_trading_day_skips_holidays_and_weekends(calendar):
    assert calendar.next_trading_day(date(2025, 8, 14)) == date(2025, 8, 18)
    assert calendar.next_trading_day(date(2025, 8, 8)) == date(2025, 8, 11)


def test_trading_days_between(calendar):
    days = calendar.trading_days_between(date(2025, 8, 11), date(2025, 8, 18))
    assert days == [
        date(2025, 8, 11),
        date(2025, 8, 12),
        date(2025, 8, 13),
        date(2025, 8, 14),
        date(2025, 8, 18),
    ]


def test_non_trading_days_explain_themselves(calendar):
    gaps = calendar.non_trading_days_between(date(2025, 8, 15), date(2025, 8, 17))
    assert [g.name for g in gaps] == ["Independence Day", "weekend", "weekend"]


def test_trading_day_on_or_before_and_after(calendar):
    assert calendar.trading_day_on_or_before(date(2025, 8, 16)) == date(2025, 8, 14)
    assert calendar.trading_day_on_or_after(date(2025, 8, 16)) == date(2025, 8, 18)
    assert calendar.trading_day_on_or_before(date(2025, 8, 12)) == date(2025, 8, 12)


def test_long_weekend_detection(calendar):
    assert calendar.is_long_weekend(date(2025, 8, 18))
    assert not calendar.is_long_weekend(date(2025, 8, 12))


@pytest.mark.parametrize(
    "moment,expected",
    [
        (datetime(2025, 8, 12, 9, 14, tzinfo=IST), False),  # before open
        (datetime(2025, 8, 12, 9, 15, tzinfo=IST), True),   # at open
        (datetime(2025, 8, 12, 12, 0, tzinfo=IST), True),
        (datetime(2025, 8, 12, 15, 30, tzinfo=IST), True),  # at close
        (datetime(2025, 8, 12, 15, 31, tzinfo=IST), False),
        (datetime(2025, 8, 9, 12, 0, tzinfo=IST), False),   # Saturday
        (datetime(2025, 8, 15, 12, 0, tzinfo=IST), False),  # holiday
        (datetime(2025, 10, 21, 12, 0, tzinfo=IST), False), # before Muhurat open
        (datetime(2025, 10, 21, 14, 0, tzinfo=IST), True),  # inside Muhurat
    ],
)
def test_is_market_open_at(calendar, moment, expected):
    assert calendar.is_market_open_at(moment) is expected


def test_no_trading_day_within_lookback_is_an_error():
    """An all-holiday calendar must fail loudly instead of looping."""
    from backend.market_calendar.trading_calendar import Holiday

    every_day = {
        date(2025, 1, 1) + __import__("datetime").timedelta(days=n): Holiday(
            date(2025, 1, 1) + __import__("datetime").timedelta(days=n), "test"
        )
        for n in range(90)
    }
    cal = TradingCalendar(holidays=every_day, years_loaded={2025})
    with pytest.raises(CalendarError):
        cal.previous_trading_day(date(2025, 3, 1))


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #

def test_validation_passes_for_a_complete_verified_year(calendar):
    result = calendar.validate(for_years=[2025])
    assert result.ok
    assert result.warnings == []
    assert 2025 in result.years_loaded


def test_validation_flags_a_missing_year(calendar):
    result = calendar.validate(for_years=[2030])
    assert any("2030" in w for w in result.warnings) or any("2030" in e for e in result.errors)


def test_validation_flags_an_incomplete_unverified_year():
    """The shipped 2026 block is deliberately incomplete; it must warn."""
    from backend.market_calendar.trading_calendar import Holiday

    cal = TradingCalendar(
        holidays={date(2026, 1, 26): Holiday(date(2026, 1, 26), "Republic Day")},
        years_loaded={2026},
        year_meta={2026: {"verified": False, "complete": False}},
        min_holidays_per_year=8,
    )
    result = cal.validate(for_years=[2026])
    assert 2026 in result.incomplete_years
    assert 2026 in result.unverified_years
    assert any("only 1 trading holidays" in w for w in result.warnings)


def test_validation_errors_when_no_holidays_loaded():
    cal = TradingCalendar(years_loaded={2025})
    result = cal.validate(for_years=[2025])
    assert not result.ok
    assert any("no holidays loaded" in e for e in result.errors)


# --------------------------------------------------------------------------- #
# loading from file
# --------------------------------------------------------------------------- #

def test_loads_the_shipped_holiday_file():
    """The file that ships with the project must parse and cover 2025-2027."""
    from backend.config import paths

    cal = TradingCalendar.from_file(paths.HOLIDAYS_FILE)
    assert {2025, 2026, 2027} <= cal.years_loaded
    assert cal.is_holiday(date(2025, 8, 15))
    assert cal.is_holiday(date(2026, 1, 26))
    assert cal.weekend_days == (5, 6)

    # 2026 comes from NSE circular NSE/FAOP/71777: complete and verified.
    result = cal.validate(for_years=[2026])
    assert 2026 not in result.incomplete_years
    assert 2026 not in result.unverified_years
    for day in (date(2026, 3, 3), date(2026, 10, 20), date(2026, 11, 10), date(2026, 11, 24)):
        assert cal.is_holiday(day), day  # Holi, Dussehra, Balipratipada, Guru Nanak Jayanti
    assert cal.is_trading_day(date(2026, 11, 9))

    # 2027's circular is not published yet: shipped incomplete, and says so.
    result = cal.validate(for_years=[2027])
    assert 2027 in result.incomplete_years
    assert 2027 in result.unverified_years
    assert cal.is_holiday(date(2027, 1, 26))


def test_missing_file_does_not_crash(tmp_path):
    cal = TradingCalendar.from_file(tmp_path / "nope.yaml")
    assert cal.years_loaded == set()
    assert not cal.validate().ok


def test_loads_special_sessions_from_file(tmp_path):
    payload = {
        "validation": {"weekend_days": [5, 6], "min_holidays_per_year": 1},
        "years": {
            2025: {
                "verified": True,
                "complete": True,
                "holidays": [{"date": "2025-10-21", "name": "Diwali"}],
            }
        },
        "special_sessions": [
            {
                "date": "2025-10-21",
                "name": "Muhurat",
                "type": "muhurat",
                "open": "13:45",
                "close": "14:45",
                "verified": True,
            }
        ],
    }
    path = tmp_path / "holidays.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    cal = TradingCalendar.from_file(path)
    session = cal.session(date(2025, 10, 21))
    assert session.session_type is SessionType.MUHURAT
    assert session.open_time == time(13, 45)
    assert cal.is_trading_day(date(2025, 10, 21))


def test_bad_special_session_time_is_skipped_not_guessed(tmp_path):
    payload = {
        "years": {2025: {"holidays": [{"date": "2025-10-21", "name": "Diwali"}]}},
        "special_sessions": [
            {"date": "2025-10-21", "name": "Muhurat", "open": "quarter to two", "close": "14:45"}
        ],
    }
    path = tmp_path / "holidays.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    cal = TradingCalendar.from_file(path)
    # The unusable session is dropped, so the day stays a holiday rather than
    # becoming a trading day with invented times.
    assert cal.special_session(date(2025, 10, 21)) is None
    assert not cal.is_trading_day(date(2025, 10, 21))


def test_strict_unknown_years_can_be_disabled(tmp_path):
    payload = {
        "validation": {"strict_unknown_years": False},
        "years": {2025: {"holidays": [{"date": "2025-08-15", "name": "Independence Day"}]}},
    }
    path = tmp_path / "holidays.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    cal = TradingCalendar.from_file(path)
    # With strictness off, an unlisted year falls back to weekday logic.
    assert cal.is_trading_day(date(2030, 6, 12))  # a Wednesday
    assert not cal.is_trading_day(date(2030, 6, 15))  # a Saturday
