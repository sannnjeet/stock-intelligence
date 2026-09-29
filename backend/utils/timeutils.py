"""Timezone-aware time helpers.

Storage contract
----------------
* All market logic and all user-facing timestamps use Asia/Kolkata (IST).
* All timestamps persisted to the database are stored as ISO-8601 strings
  **in UTC** with an explicit ``+00:00`` offset, so ordering is lexicographic
  and no local-time ambiguity is ever written to disk.
* Nothing in this module invents a timestamp. Unknown stays ``None``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc

#: Precision of a parsed timestamp. Recorded so the system never presents an
#: approximate date as an exact time (spec section 2).
PRECISION_EXACT = "exact"
PRECISION_MINUTE = "minute"
PRECISION_HOUR = "hour"
PRECISION_DAY = "day"
PRECISION_UNKNOWN = "unknown"


def now_utc() -> datetime:
    """Current instant, timezone-aware, in UTC."""
    return datetime.now(tz=UTC)


def now_ist() -> datetime:
    """Current instant, timezone-aware, in IST."""
    return datetime.now(tz=IST)


def today_ist() -> date:
    """Current calendar date in IST (never the machine's local date)."""
    return now_ist().date()


def ensure_aware(value: datetime, assume: ZoneInfo | timezone = IST) -> datetime:
    """Attach ``assume`` to a naive datetime; leave aware datetimes alone.

    Naive datetimes only ever arrive from parsing badly-behaved sources, and
    for an Indian market system IST is the correct assumption. Callers that
    know better should pass ``assume`` explicitly.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=assume)
    return value


def to_utc(value: datetime, assume: ZoneInfo | timezone = IST) -> datetime:
    """Convert any datetime to UTC, attaching ``assume`` if naive."""
    return ensure_aware(value, assume).astimezone(UTC)


def to_ist(value: datetime, assume: ZoneInfo | timezone = UTC) -> datetime:
    """Convert any datetime to IST, attaching ``assume`` if naive.

    The default assumption is UTC because the common caller is "value came
    back out of the database".
    """
    return ensure_aware(value, assume).astimezone(IST)


def to_db(value: datetime | None, assume: ZoneInfo | timezone = IST) -> str | None:
    """Serialise a datetime for storage: UTC ISO-8601 with offset."""
    if value is None:
        return None
    return to_utc(value, assume).isoformat(timespec="microseconds")


def from_db(value: str | None) -> datetime | None:
    """Parse a stored timestamp back to an aware UTC datetime."""
    if value is None or value == "":
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        # Legacy / hand-edited row. Stored values are UTC by contract.
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def from_db_ist(value: str | None) -> datetime | None:
    """Parse a stored timestamp and return it in IST for display."""
    parsed = from_db(value)
    return None if parsed is None else parsed.astimezone(IST)


def ist_at(day: date, clock: time) -> datetime:
    """Combine a date and a wall-clock time into an aware IST datetime."""
    return datetime.combine(day, clock, tzinfo=IST)


def parse_hhmm(text: str) -> time:
    """Parse ``"15:00"`` / ``"08:30:00"`` from config into a ``time``.

    Raises ``ValueError`` on anything else rather than guessing.
    """
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", str(text).strip())
    if not match:
        raise ValueError(f"expected HH:MM or HH:MM:SS clock time, got {text!r}")
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3) or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"clock time out of range: {text!r}")
    return time(hour, minute, second)


# --- User-facing formatting -------------------------------------------------

def format_ist(value: datetime | None, *, with_weekday: bool = True) -> str:
    """Format a timestamp the way the reports show it.

    ``Tuesday 6:42 PM``. Returns ``"time unknown"`` for ``None`` - never a
    fabricated time.
    """
    if value is None:
        return "time unknown"
    local = to_ist(value)
    stamp = local.strftime("%I:%M %p")
    if stamp.startswith("0"):
        stamp = stamp[1:]
    if with_weekday:
        return f"{local.strftime('%A')} {stamp}"
    return stamp


def format_ist_full(value: datetime | None) -> str:
    """``Tue 12 Aug 2025 6:42 PM IST`` - used in audit/detail views."""
    if value is None:
        return "time unknown"
    local = to_ist(value)
    clock = local.strftime("%I:%M %p")
    if clock.startswith("0"):
        clock = clock[1:]
    return f"{local.strftime('%a %d %b %Y')} {clock} IST"


def format_precision(value: datetime | None, precision: str) -> str:
    """Format according to how precisely the timestamp is actually known."""
    if value is None:
        return "time unknown"
    local = to_ist(value)
    if precision == PRECISION_DAY:
        return f"{local.strftime('%A %d %b')} (time not published)"
    if precision == PRECISION_HOUR:
        hour = local.strftime("%I %p")
        if hour.startswith("0"):
            hour = hour[1:]
        return f"{local.strftime('%A')} {hour} (approx)"
    return format_ist(value)


def humanise_delta(delta: timedelta) -> str:
    """``97 minutes`` / ``2 hours 5 minutes`` / ``38 seconds``."""
    total = int(abs(delta.total_seconds()))
    if total < 60:
        return f"{total} second{'s' if total != 1 else ''}"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, minutes = divmod(minutes, 60)
    if minutes == 0:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return (
        f"{hours} hour{'s' if hours != 1 else ''} "
        f"{minutes} minute{'s' if minutes != 1 else ''}"
    )


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """A closed-open instant range ``[start, end)``, always timezone-aware."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("TimeWindow requires timezone-aware datetimes")
        if self.end < self.start:
            raise ValueError(f"window end {self.end} precedes start {self.start}")

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    def contains(self, moment: datetime) -> bool:
        return self.start <= ensure_aware(moment) < self.end

    def overlaps(self, other: "TimeWindow") -> bool:
        return self.start < other.end and other.start < self.end

    def clamp(self, moment: datetime) -> datetime:
        moment = ensure_aware(moment)
        return min(max(moment, self.start), self.end)

    def as_ist(self) -> "TimeWindow":
        return TimeWindow(to_ist(self.start), to_ist(self.end))

    def describe(self) -> str:
        """``Friday 15:00 IST -> Monday 08:30 IST``."""
        a = to_ist(self.start)
        b = to_ist(self.end)
        return (
            f"{a.strftime('%A')} {a.strftime('%H:%M')} IST "
            f"-> {b.strftime('%A')} {b.strftime('%H:%M')} IST"
        )

    def to_dict(self) -> dict[str, str | None]:
        return {"start": to_db(self.start), "end": to_db(self.end)}


__all__ = [
    "IST",
    "UTC",
    "PRECISION_EXACT",
    "PRECISION_MINUTE",
    "PRECISION_HOUR",
    "PRECISION_DAY",
    "PRECISION_UNKNOWN",
    "TimeWindow",
    "now_utc",
    "now_ist",
    "today_ist",
    "ensure_aware",
    "to_utc",
    "to_ist",
    "to_db",
    "from_db",
    "from_db_ist",
    "ist_at",
    "parse_hhmm",
    "format_ist",
    "format_ist_full",
    "format_precision",
    "humanise_delta",
]
