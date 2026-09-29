"""Time-handling tests.

Two rules drive these: everything is timezone-aware, and no timestamp is ever
invented. A missing time renders as "time unknown", never as a plausible one.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest

from backend.utils.timeutils import (
    IST,
    PRECISION_DAY,
    PRECISION_EXACT,
    PRECISION_HOUR,
    UTC,
    TimeWindow,
    ensure_aware,
    format_ist,
    format_ist_full,
    format_precision,
    from_db,
    from_db_ist,
    humanise_delta,
    ist_at,
    now_ist,
    now_utc,
    parse_hhmm,
    to_db,
    to_ist,
    to_utc,
    today_ist,
)


# --------------------------------------------------------------------------- #
# awareness and conversion
# --------------------------------------------------------------------------- #

def test_now_helpers_are_timezone_aware():
    assert now_utc().tzinfo is not None
    assert now_ist().tzinfo is not None
    assert now_ist().utcoffset() == timedelta(hours=5, minutes=30)


def test_today_ist_uses_ist_not_the_machine_timezone():
    assert today_ist() == now_ist().date()


def test_naive_datetime_is_assumed_ist():
    naive = datetime(2025, 8, 12, 10, 0)
    assert ensure_aware(naive).tzinfo is IST
    assert to_utc(naive) == datetime(2025, 8, 12, 4, 30, tzinfo=UTC)


def test_aware_datetime_is_left_alone():
    aware = datetime(2025, 8, 12, 10, 0, tzinfo=UTC)
    assert ensure_aware(aware) is aware


def test_ist_utc_roundtrip():
    original = datetime(2025, 8, 12, 18, 42, tzinfo=IST)
    assert to_ist(to_utc(original)) == original


def test_db_roundtrip_preserves_the_instant():
    original = datetime(2025, 8, 12, 18, 42, 13, 123456, tzinfo=IST)
    stored = to_db(original)
    assert stored.endswith("+00:00")
    assert from_db(stored) == to_utc(original)
    assert from_db_ist(stored) == original


def test_db_serialisation_of_none_is_none():
    assert to_db(None) is None
    assert from_db(None) is None
    assert from_db("") is None


def test_stored_timestamps_sort_lexicographically():
    """Storing UTC ISO strings means ORDER BY on the text column is correct."""
    earlier = to_db(datetime(2025, 8, 12, 9, 0, tzinfo=IST))
    later = to_db(datetime(2025, 8, 12, 15, 0, tzinfo=IST))
    assert earlier < later


def test_zulu_suffix_is_accepted():
    assert from_db("2025-08-12T04:30:00Z") == datetime(2025, 8, 12, 4, 30, tzinfo=UTC)


def test_naive_stored_value_is_read_as_utc():
    """Hand-edited rows are read by the storage contract, not guessed."""
    assert from_db("2025-08-12T04:30:00") == datetime(2025, 8, 12, 4, 30, tzinfo=UTC)


def test_ist_at_combines_date_and_clock():
    assert ist_at(date(2025, 8, 12), time(15, 0)) == datetime(2025, 8, 12, 15, 0, tzinfo=IST)


def test_other_timezone_converts_correctly():
    us_eastern = datetime(2025, 8, 12, 9, 30, tzinfo=timezone(timedelta(hours=-4)))
    assert to_ist(us_eastern) == datetime(2025, 8, 12, 19, 0, tzinfo=IST)


# --------------------------------------------------------------------------- #
# clock parsing
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "text,expected",
    [("15:00", time(15, 0)), ("08:30", time(8, 30)), ("9:15", time(9, 15)),
     ("15:30:45", time(15, 30, 45)), (" 15:00 ", time(15, 0))],
)
def test_parse_hhmm_accepts_valid_clocks(text, expected):
    assert parse_hhmm(text) == expected


@pytest.mark.parametrize("text", ["3pm", "25:00", "15:60", "", "noon", "15", "15:0:0:0"])
def test_parse_hhmm_rejects_anything_else(text):
    """A malformed clock in config must fail loudly, not be guessed at."""
    with pytest.raises(ValueError):
        parse_hhmm(text)


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #

def test_format_ist_matches_the_report_style():
    moment = datetime(2025, 8, 12, 18, 42, tzinfo=IST)
    assert format_ist(moment) == "Tuesday 6:42 PM"
    assert format_ist(moment, with_weekday=False) == "6:42 PM"


def test_format_ist_converts_from_utc():
    assert format_ist(datetime(2025, 8, 12, 13, 12, tzinfo=UTC)) == "Tuesday 6:42 PM"


def test_missing_time_never_renders_as_a_real_time():
    assert format_ist(None) == "time unknown"
    assert format_ist_full(None) == "time unknown"
    assert format_precision(None, PRECISION_EXACT) == "time unknown"


def test_day_precision_does_not_pretend_to_know_the_clock():
    moment = datetime(2025, 8, 12, 0, 0, tzinfo=IST)
    rendered = format_precision(moment, PRECISION_DAY)
    assert "time not published" in rendered
    assert ":" not in rendered


def test_hour_precision_is_marked_approximate():
    moment = datetime(2025, 8, 12, 18, 0, tzinfo=IST)
    assert "approx" in format_precision(moment, PRECISION_HOUR)


def test_format_ist_full_includes_the_date():
    moment = datetime(2025, 8, 12, 18, 42, tzinfo=IST)
    assert format_ist_full(moment) == "Tue 12 Aug 2025 6:42 PM IST"


@pytest.mark.parametrize(
    "delta,expected",
    [
        (timedelta(seconds=38), "38 seconds"),
        (timedelta(seconds=1), "1 second"),
        (timedelta(minutes=97), "1 hour 37 minutes"),
        (timedelta(minutes=45), "45 minutes"),
        (timedelta(minutes=1), "1 minute"),
        (timedelta(hours=2), "2 hours"),
        (timedelta(hours=1), "1 hour"),
        (timedelta(minutes=-97), "1 hour 37 minutes"),
    ],
)
def test_humanise_delta(delta, expected):
    assert humanise_delta(delta) == expected


# --------------------------------------------------------------------------- #
# TimeWindow
# --------------------------------------------------------------------------- #

def test_window_requires_aware_datetimes():
    with pytest.raises(ValueError):
        TimeWindow(datetime(2025, 8, 12, 9, 0), datetime(2025, 8, 12, 15, 0))


def test_window_rejects_an_inverted_range():
    with pytest.raises(ValueError):
        TimeWindow(
            datetime(2025, 8, 12, 15, 0, tzinfo=IST),
            datetime(2025, 8, 12, 9, 0, tzinfo=IST),
        )


def test_window_is_closed_open():
    window = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST),
        datetime(2025, 8, 11, 8, 30, tzinfo=IST),
    )
    assert window.contains(datetime(2025, 8, 8, 15, 0, tzinfo=IST))      # start in
    assert not window.contains(datetime(2025, 8, 11, 8, 30, tzinfo=IST))  # end out
    assert not window.contains(datetime(2025, 8, 8, 14, 59, tzinfo=IST))


def test_window_contains_works_across_timezones():
    window = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST),
        datetime(2025, 8, 11, 8, 30, tzinfo=IST),
    )
    assert window.contains(datetime(2025, 8, 9, 6, 30, tzinfo=UTC))


def test_window_duration_and_overlap():
    a = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST), datetime(2025, 8, 11, 8, 30, tzinfo=IST)
    )
    b = TimeWindow(
        datetime(2025, 8, 10, 0, 0, tzinfo=IST), datetime(2025, 8, 12, 0, 0, tzinfo=IST)
    )
    c = TimeWindow(
        datetime(2025, 8, 12, 0, 0, tzinfo=IST), datetime(2025, 8, 13, 0, 0, tzinfo=IST)
    )
    assert a.duration == timedelta(hours=65, minutes=30)
    assert a.overlaps(b) and b.overlaps(a)
    assert not a.overlaps(c)


def test_window_clamp():
    window = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST), datetime(2025, 8, 11, 8, 30, tzinfo=IST)
    )
    assert window.clamp(datetime(2025, 8, 1, 0, 0, tzinfo=IST)) == window.start
    assert window.clamp(datetime(2025, 8, 20, 0, 0, tzinfo=IST)) == window.end
    inside = datetime(2025, 8, 9, 12, 0, tzinfo=IST)
    assert window.clamp(inside) == inside


def test_window_describe_and_dict():
    window = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST), datetime(2025, 8, 11, 8, 30, tzinfo=IST)
    )
    assert window.describe() == "Friday 15:00 IST -> Monday 08:30 IST"
    payload = window.to_dict()
    assert from_db(payload["start"]) == to_utc(window.start)


def test_zero_length_window_is_allowed_but_contains_nothing():
    moment = datetime(2025, 8, 12, 9, 0, tzinfo=IST)
    window = TimeWindow(moment, moment)
    assert window.duration == timedelta(0)
    assert not window.contains(moment)
