"""Timestamp parsing tests (spec section 29 - "Timestamp parsing", "Missing
timestamp").

The rule under test throughout: **never invent a timestamp**. A time that
cannot be parsed stays ``None``, and a time that is only known to the day is
recorded as day-precision so it is never rendered with a clock time.
"""

from __future__ import annotations

import time as _time
from datetime import date, datetime, timedelta, timezone

import pytest

from backend.normalization.timestamps import (
    MAX_FUTURE,
    ParsedTimestamp,
    best_timestamp,
    parse_entry_timestamps,
    parse_timestamp,
)
from backend.utils.timeutils import (
    IST,
    PRECISION_DAY,
    PRECISION_EXACT,
    PRECISION_HOUR,
    PRECISION_MINUTE,
    PRECISION_UNKNOWN,
    UTC,
    to_ist,
)

#: A fixed "now" so relative expressions are deterministic.
NOW = datetime(2025, 8, 13, 6, 0, tzinfo=UTC)  # Wed 13 Aug 2025 11:30 IST


def ist_of(parsed: ParsedTimestamp) -> datetime | None:
    return to_ist(parsed.value) if parsed.value else None


# --------------------------------------------------------------------------- #
# the formats real feeds emit
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,expected_ist,precision",
    [
        # RFC 2822 - the RSS default
        ("Tue, 12 Aug 2025 18:42:00 +0530", datetime(2025, 8, 12, 18, 42, tzinfo=IST), PRECISION_MINUTE),
        ("Tue, 12 Aug 2025 13:12:00 GMT", datetime(2025, 8, 12, 18, 42, tzinfo=IST), PRECISION_MINUTE),
        ("Mon, 11 August 2025 09:15:00 +0530", datetime(2025, 8, 11, 9, 15, tzinfo=IST), PRECISION_MINUTE),
        # ISO 8601
        ("2025-08-12T18:42:13+05:30", datetime(2025, 8, 12, 18, 42, 13, tzinfo=IST), PRECISION_EXACT),
        ("2025-08-12T13:12:13Z", datetime(2025, 8, 12, 18, 42, 13, tzinfo=IST), PRECISION_EXACT),
        ("2025-08-12 18:42", datetime(2025, 8, 12, 18, 42, tzinfo=IST), PRECISION_MINUTE),
        # Indian news-page formats
        ("12 Aug 2025, 06:42 PM IST", datetime(2025, 8, 12, 18, 42, tzinfo=IST), PRECISION_MINUTE),
        ("Aug 12, 2025, 06:42 PM IST", datetime(2025, 8, 12, 18, 42, tzinfo=IST), PRECISION_MINUTE),
        ("12-08-2025 18:42", datetime(2025, 8, 12, 18, 42, tzinfo=IST), PRECISION_MINUTE),
        # Date only
        ("2025-08-12", datetime(2025, 8, 12, 0, 0, tzinfo=IST), PRECISION_DAY),
        ("12 August 2025", datetime(2025, 8, 12, 0, 0, tzinfo=IST), PRECISION_DAY),
        ("Aug 12, 2025", datetime(2025, 8, 12, 0, 0, tzinfo=IST), PRECISION_DAY),
    ],
)
def test_parses_the_formats_real_feeds_use(raw, expected_ist, precision):
    parsed = parse_timestamp(raw, now=NOW)
    assert parsed.known, f"{raw!r} should have parsed"
    assert ist_of(parsed) == expected_ist
    assert parsed.precision == precision


def test_pm_is_never_silently_dropped():
    """A 12-hour clock must not land 12 hours early.

    ``email.utils.parsedate_to_datetime`` accepts "12 Aug 2025, 06:42 PM IST"
    and returns 06:42, discarding the "PM". That would place an evening story
    in the morning, so the RFC 2822 path is gated on a strict shape.
    """
    for raw in ("12 Aug 2025, 06:42 PM IST", "Aug 12, 2025, 06:42 PM IST"):
        parsed = parse_timestamp(raw, now=NOW)
        assert ist_of(parsed).hour == 18, f"{raw!r} parsed as {ist_of(parsed)}"

    morning = parse_timestamp("12 Aug 2025, 06:42 AM IST", now=NOW)
    assert ist_of(morning).hour == 6


def test_labels_are_stripped():
    for raw in (
        "Updated: Aug 12, 2025, 06:42 PM IST",
        "Last Updated : 12-08-2025 18:42",
        "Published: 2025-08-12T18:42:13+05:30",
    ):
        parsed = parse_timestamp(raw, now=NOW)
        assert parsed.known, raw
        assert ist_of(parsed).date() == date(2025, 8, 12)


def test_timezone_abbreviations_are_resolved():
    """A wrong zone would shift an item by hours into the wrong window."""
    ist = parse_timestamp("12 Aug 2025, 06:42 PM IST", now=NOW)
    utc = parse_timestamp("12 Aug 2025, 06:42 PM UTC", now=NOW)
    assert ist.value != utc.value
    assert to_ist(utc.value) == datetime(2025, 8, 13, 0, 12, tzinfo=IST)


# --------------------------------------------------------------------------- #
# feedparser's own types
# --------------------------------------------------------------------------- #

def test_struct_time_is_read_as_utc():
    """feedparser normalises ``published_parsed`` to UTC."""
    struct = _time.struct_time((2025, 8, 12, 13, 12, 13, 1, 224, 0))
    parsed = parse_timestamp(struct, now=NOW)
    assert ist_of(parsed) == datetime(2025, 8, 12, 18, 42, 13, tzinfo=IST)
    assert parsed.method == "struct_time"


def test_entry_prefers_struct_time_over_the_raw_string():
    entry = {
        "published_parsed": _time.struct_time((2025, 8, 12, 13, 12, 13, 1, 224, 0)),
        "published": "some unparseable nonsense",
    }
    stamps = parse_entry_timestamps(entry, now=NOW)
    assert stamps["published"].method == "struct_time"


def test_entry_falls_back_to_updated_when_published_is_missing():
    """A feed carrying only <updated> still has a real publication time."""
    entry = {"updated": "Tue, 12 Aug 2025 18:42:00 +0530"}
    stamps = parse_entry_timestamps(entry, now=NOW)
    assert stamps["published"].known
    assert ist_of(stamps["published"]) == datetime(2025, 8, 12, 18, 42, tzinfo=IST)


def test_entry_with_no_times_stays_unknown():
    stamps = parse_entry_timestamps({"title": "no dates here"}, now=NOW)
    assert not stamps["published"].known
    assert not stamps["updated"].known


# --------------------------------------------------------------------------- #
# relative expressions
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,minutes_ago,precision",
    [
        ("35 minutes ago", 35, PRECISION_MINUTE),
        ("2 hours ago", 120, PRECISION_HOUR),
        ("an hour ago", 60, PRECISION_HOUR),
        ("just now", 0, PRECISION_MINUTE),
        ("45 mins ago", 45, PRECISION_MINUTE),
    ],
)
def test_relative_expressions(raw, minutes_ago, precision):
    parsed = parse_timestamp(raw, now=NOW)
    assert parsed.known
    assert parsed.value == NOW - timedelta(minutes=minutes_ago)
    assert parsed.precision == precision


def test_yesterday_is_day_precision():
    """"Yesterday" gives a date, not a time, so it must not claim one."""
    parsed = parse_timestamp("yesterday", now=NOW)
    assert parsed.precision == PRECISION_DAY
    assert ist_of(parsed).date() == date(2025, 8, 12)


# --------------------------------------------------------------------------- #
# missing and implausible timestamps
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw", [None, "", "   ", "garbage string", "not a date at all"])
def test_unparseable_stays_unknown(raw):
    """Nothing is guessed: the caller keeps the item with no timestamp."""
    parsed = parse_timestamp(raw, now=NOW)
    assert not parsed.known
    assert parsed.value is None
    assert parsed.precision == PRECISION_UNKNOWN


def test_unparseable_records_why():
    parsed = parse_timestamp("not a date at all", now=NOW)
    assert parsed.reason
    assert "no known format" in parsed.reason


def test_far_future_timestamp_is_rejected():
    """A broken year would poison every window calculation."""
    parsed = parse_timestamp("Tue, 12 Aug 2099 18:42:00 +0530", now=NOW)
    assert not parsed.known
    assert "future" in parsed.reason


def test_small_clock_skew_is_tolerated():
    """Server clocks drift; an hour ahead is normal, not a broken feed."""
    slightly_ahead = NOW + timedelta(minutes=30)
    parsed = parse_timestamp(slightly_ahead.isoformat(), now=NOW)
    assert parsed.known
    assert MAX_FUTURE > timedelta(minutes=30)


def test_absurdly_old_timestamp_is_rejected():
    parsed = parse_timestamp("1970-01-01T00:00:00Z", now=NOW)
    assert not parsed.known
    assert "implausibly old" in parsed.reason


def test_epoch_zero_is_not_treated_as_a_real_time():
    """A feed emitting 0 for "unknown" must not date the item to 1970."""
    parsed = parse_timestamp(0, now=NOW)
    assert not parsed.known


# --------------------------------------------------------------------------- #
# best_timestamp
# --------------------------------------------------------------------------- #

def test_best_timestamp_takes_the_first_that_parses():
    parsed = best_timestamp(
        None, "", "garbage", "2025-08-12T18:42:13+05:30", "2025-01-01", now=NOW
    )
    assert ist_of(parsed) == datetime(2025, 8, 12, 18, 42, 13, tzinfo=IST)


def test_best_timestamp_respects_authority_order():
    """An earlier candidate wins even if a later one is more precise.

    Callers pass fields in descending authority, so an exchange dissemination
    time must not be overridden by a page's more precise "last updated".
    """
    parsed = best_timestamp("2025-08-12", "2025-08-12T18:42:13+05:30", now=NOW)
    assert parsed.precision == PRECISION_DAY


def test_best_timestamp_of_nothing_is_unknown():
    assert not best_timestamp(None, "", now=NOW).known


def test_naive_string_is_assumed_ist_by_default():
    parsed = parse_timestamp("2025-08-12 18:42", now=NOW)
    assert ist_of(parsed) == datetime(2025, 8, 12, 18, 42, tzinfo=IST)


def test_assume_tz_can_be_overridden():
    """A source known to publish UTC without saying so."""
    parsed = parse_timestamp("2025-08-12 13:12", assume_tz=UTC, now=NOW)
    assert ist_of(parsed) == datetime(2025, 8, 12, 18, 42, tzinfo=IST)


def test_result_is_always_utc_internally():
    parsed = parse_timestamp("12 Aug 2025, 06:42 PM IST", now=NOW)
    assert parsed.value.tzinfo is not None
    assert parsed.value.utcoffset() == timedelta(0)


def test_describe_never_fabricates_a_clock_time():
    day_only = parse_timestamp("12 Aug 2025", now=NOW)
    assert "time not published" in day_only.describe()
    assert parse_timestamp("nonsense", now=NOW).describe() == "time unknown"


def test_dateparser_fallback_needs_a_visible_date():
    """``dateparser`` returns today for a bare number, which would be a lie."""
    for raw in ("42", "Q2", "10:30"):
        assert not parse_timestamp(raw, now=NOW).known


def test_other_timezone_offsets_are_honoured():
    parsed = parse_timestamp("2025-08-12T09:12:13-04:00", now=NOW)
    assert ist_of(parsed) == datetime(2025, 8, 12, 18, 42, 13, tzinfo=IST)
