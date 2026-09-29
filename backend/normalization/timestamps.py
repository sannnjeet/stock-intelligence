"""Timestamp parsing and normalization.

The single rule: **never invent a timestamp**. Every parse returns how
precisely the time is actually known, so a story published on "12 Aug" is
never rendered as though it appeared at 12:00 AM, and an unparseable date
becomes ``None`` rather than "now".

Parsing order is fastest-and-most-reliable first:

1. already a ``datetime``
2. ``time.struct_time`` from feedparser (already UTC)
3. ISO-8601 / RFC 2822, which is what well-behaved feeds emit
4. explicit numeric and named-month formats
5. relative expressions ("2 hours ago", "yesterday")
6. ``dateparser``, if installed, as the last resort

Implausible results (far future, absurd past) are rejected as unknown, because
a feed with a broken year would otherwise poison every window calculation.
"""

from __future__ import annotations

import calendar as _calendar
import re
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import (
    IST,
    PRECISION_DAY,
    PRECISION_EXACT,
    PRECISION_HOUR,
    PRECISION_MINUTE,
    PRECISION_UNKNOWN,
    UTC,
    ensure_aware,
    now_utc,
    to_utc,
)

logger = get_logger(__name__)

#: Clock skew tolerance for a *publication* time. Slightly ahead is normal
#: (server clocks drift); hours ahead is a broken feed.
MAX_FUTURE = timedelta(hours=2)

#: Bound for dates that are legitimately in the future - a corporate action's
#: ex-date, record date, book-closure or payment date. Still bounded, so a feed
#: with a broken year ("2099") is rejected either way.
MAX_FUTURE_SCHEDULED = timedelta(days=730)

#: Nothing relevant to Indian equity markets predates this.
MIN_PLAUSIBLE = datetime(1990, 1, 1, tzinfo=UTC)

#: Labels news sites put in front of a date.
_LABEL_RE = re.compile(
    r"^\s*(?:last\s+)?(?:updated|published|posted|modified|date|on|at|ist)\s*[:\-]?\s*",
    re.IGNORECASE,
)

#: Trailing noise: "(IST)", "| Updated", stray timezone names we handle below.
_TRAILING_RE = re.compile(r"\s*\|\s*.*$")

#: Timezone abbreviations that appear in Indian financial media. ``dateutil``
#: and ``fromisoformat`` cannot resolve these, so they are mapped explicitly.
_TZ_ABBREVIATIONS: dict[str, timezone | ZoneInfo] = {
    "IST": IST,
    "UTC": UTC,
    "GMT": UTC,
    "Z": UTC,
    "EST": timezone(timedelta(hours=-5)),
    "EDT": timezone(timedelta(hours=-4)),
    "PST": timezone(timedelta(hours=-8)),
    "PDT": timezone(timedelta(hours=-7)),
    "CET": timezone(timedelta(hours=1)),
    "CEST": timezone(timedelta(hours=2)),
    "SGT": timezone(timedelta(hours=8)),
    "HKT": timezone(timedelta(hours=8)),
    "JST": timezone(timedelta(hours=9)),
}
_TZ_SUFFIX_RE = re.compile(
    r"\s*\(?\b(" + "|".join(sorted(_TZ_ABBREVIATIONS, key=len, reverse=True)) + r")\b\)?\s*$",
    re.IGNORECASE,
)

#: "2 hours ago", "35 mins ago", "a day ago", "just now"
_RELATIVE_RE = re.compile(
    r"^(?:(?P<count>\d+|a|an|one)\s*)?"
    r"(?P<unit>sec(?:ond)?s?|min(?:ute)?s?|hour?s?|hrs?|hr|days?|weeks?|months?|years?)"
    r"\s*(?:ago|back|before)$",
    re.IGNORECASE,
)
_JUST_NOW_RE = re.compile(r"^(?:just\s*now|moments?\s+ago|a\s+few\s+seconds\s+ago)$", re.IGNORECASE)

#: Strict RFC 2822 shape, e.g. "Tue, 12 Aug 2025 18:42:00 +0530".
#: `email.utils.parsedate_to_datetime` is lenient to the point of being unsafe:
#: given "12 Aug 2025, 06:42 PM IST" it returns 06:42 and silently discards the
#: "PM", putting the item 12 hours earlier than it was published. So it is only
#: used on strings that really are RFC 2822.
_RFC2822_RE = re.compile(
    r"^[A-Za-z]{3},\s*\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4}"
    r"\s+\d{1,2}:\d{2}(?::\d{2})?"
    r"(?:\s*(?:[+-]\d{4}|[A-Za-z]{2,4}))?$"
)

_UNIT_SECONDS = {
    "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "hour": 3600, "hours": 3600, "hr": 3600, "hrs": 3600,
    "day": 86400, "days": 86400,
    "week": 604800, "weeks": 604800,
    "month": 2_592_000, "months": 2_592_000,
    "year": 31_536_000, "years": 31_536_000,
}

#: Precision implied by a relative expression's unit.
_UNIT_PRECISION = {
    1: PRECISION_MINUTE,
    60: PRECISION_MINUTE,
    3600: PRECISION_HOUR,
    86400: PRECISION_DAY,
    604800: PRECISION_DAY,
    2_592_000: PRECISION_DAY,
    31_536_000: PRECISION_DAY,
}

#: Explicit formats, tried in order. ``has_time``/``has_seconds`` drive the
#: reported precision so a date-only format never claims a clock time.
_FORMATS: list[tuple[str, str]] = [
    # ISO-like with time
    ("%Y-%m-%d %H:%M:%S", PRECISION_EXACT),
    ("%Y-%m-%dT%H:%M:%S", PRECISION_EXACT),
    ("%Y-%m-%d %H:%M", PRECISION_MINUTE),
    ("%Y/%m/%d %H:%M:%S", PRECISION_EXACT),
    ("%Y/%m/%d %H:%M", PRECISION_MINUTE),
    # Day-first, the Indian convention
    ("%d-%m-%Y %H:%M:%S", PRECISION_EXACT),
    ("%d-%m-%Y %H:%M", PRECISION_MINUTE),
    ("%d/%m/%Y %H:%M:%S", PRECISION_EXACT),
    ("%d/%m/%Y %H:%M", PRECISION_MINUTE),
    # Hyphenated named month with time: what NSE and BSE emit in every feed
    # and API response ("24-Sep-2026 15:21:41"). Listed early and explicitly so
    # thousands of exchange filings never fall through to dateparser.
    ("%d-%b-%Y %H:%M:%S", PRECISION_EXACT),
    ("%d-%b-%Y %H:%M", PRECISION_MINUTE),
    ("%d-%B-%Y %H:%M:%S", PRECISION_EXACT),
    # Named months with time
    ("%d %b %Y %H:%M:%S", PRECISION_EXACT),
    ("%d %b %Y %H:%M", PRECISION_MINUTE),
    ("%d %B %Y %H:%M", PRECISION_MINUTE),
    ("%b %d, %Y %H:%M:%S", PRECISION_EXACT),
    ("%b %d, %Y %H:%M", PRECISION_MINUTE),
    ("%B %d, %Y %H:%M", PRECISION_MINUTE),
    ("%d %b %Y, %H:%M", PRECISION_MINUTE),
    ("%d %B %Y, %H:%M", PRECISION_MINUTE),
    ("%b %d, %Y, %H:%M", PRECISION_MINUTE),
    ("%B %d, %Y, %H:%M", PRECISION_MINUTE),
    # 12-hour clocks, common on Indian news pages
    ("%d %b %Y %I:%M %p", PRECISION_MINUTE),
    ("%d %B %Y %I:%M %p", PRECISION_MINUTE),
    ("%d %b %Y, %I:%M %p", PRECISION_MINUTE),
    ("%d %B %Y, %I:%M %p", PRECISION_MINUTE),
    ("%b %d, %Y %I:%M %p", PRECISION_MINUTE),
    ("%B %d, %Y %I:%M %p", PRECISION_MINUTE),
    ("%b %d, %Y, %I:%M %p", PRECISION_MINUTE),
    ("%B %d, %Y, %I:%M %p", PRECISION_MINUTE),
    ("%d-%m-%Y %I:%M %p", PRECISION_MINUTE),
    # Hour only
    ("%d %b %Y %I %p", PRECISION_HOUR),
    ("%b %d, %Y %I %p", PRECISION_HOUR),
    # Date only - precision DAY, so no clock time is ever implied
    ("%Y-%m-%d", PRECISION_DAY),
    ("%Y/%m/%d", PRECISION_DAY),
    ("%d-%m-%Y", PRECISION_DAY),
    ("%d/%m/%Y", PRECISION_DAY),
    ("%d %b %Y", PRECISION_DAY),
    ("%d %B %Y", PRECISION_DAY),
    ("%b %d, %Y", PRECISION_DAY),
    ("%B %d, %Y", PRECISION_DAY),
    ("%d-%b-%Y", PRECISION_DAY),
    ("%d-%B-%Y", PRECISION_DAY),
    ("%d.%m.%Y", PRECISION_DAY),
]

_dateparser_available: bool | None = None


@dataclass(frozen=True, slots=True)
class ParsedTimestamp:
    """The result of parsing one timestamp.

    ``value`` is always aware UTC (or ``None``). ``precision`` says how much of
    it is real, and ``method``/``reason`` record how it was obtained so a bad
    feed can be diagnosed later.
    """

    value: datetime | None
    precision: str = PRECISION_UNKNOWN
    method: str = "none"
    source_text: str | None = None
    reason: str | None = None

    @property
    def known(self) -> bool:
        return self.value is not None

    @property
    def is_exact(self) -> bool:
        return self.precision in (PRECISION_EXACT, PRECISION_MINUTE)

    @property
    def date_only(self) -> bool:
        return self.precision == PRECISION_DAY

    def describe(self) -> str:
        from backend.utils.timeutils import format_precision

        return format_precision(self.value, self.precision)

    def to_dict(self) -> dict[str, Any]:
        from backend.utils.timeutils import to_db

        return {
            "value": to_db(self.value),
            "precision": self.precision,
            "method": self.method,
            "source_text": self.source_text,
            "reason": self.reason,
        }


#: Reusable "nothing known" result.
UNKNOWN = ParsedTimestamp(None)


def _unknown(text: str | None, reason: str) -> ParsedTimestamp:
    return ParsedTimestamp(None, PRECISION_UNKNOWN, "none", text, reason)


def _plausible(
    value: datetime,
    *,
    now: datetime | None = None,
    max_future: timedelta = MAX_FUTURE,
) -> str | None:
    """``None`` when the instant is believable, else why it is not."""
    reference = now or now_utc()
    if value > reference + max_future:
        return f"timestamp is {value.isoformat()}, too far in the future to trust"
    if value < MIN_PLAUSIBLE:
        return f"timestamp is {value.isoformat()}, implausibly old"
    return None


def _finish(
    value: datetime,
    precision: str,
    method: str,
    text: str | None,
    *,
    now: datetime | None = None,
    assume_tz: ZoneInfo | timezone = IST,
    max_future: timedelta = MAX_FUTURE,
) -> ParsedTimestamp:
    """Attach a timezone, validate plausibility, and return the result."""
    aware = ensure_aware(value, assume_tz)
    utc_value = to_utc(aware, assume_tz)
    problem = _plausible(utc_value, now=now, max_future=max_future)
    if problem:
        logger.debug("rejecting timestamp %r: %s", text, problem)
        return _unknown(text, problem)
    return ParsedTimestamp(utc_value, precision, method, text)


def _strip_timezone_suffix(text: str) -> tuple[str, ZoneInfo | timezone | None]:
    """Pull a trailing ``IST``/``GMT``/``EST`` off the string.

    ``strptime`` cannot handle these, and guessing the wrong zone would shift a
    timestamp by hours, so they are resolved explicitly.
    """
    match = _TZ_SUFFIX_RE.search(text)
    if not match:
        return text, None
    zone = _TZ_ABBREVIATIONS.get(match.group(1).upper())
    return text[: match.start()].strip(), zone


def parse_timestamp(
    raw: Any,
    *,
    assume_tz: ZoneInfo | timezone = IST,
    now: datetime | None = None,
    allow_dateparser: bool = True,
    allow_future: bool = False,
) -> ParsedTimestamp:
    """Parse anything a source might hand us into a :class:`ParsedTimestamp`.

    ``assume_tz`` is used only when the value carries no timezone. IST is the
    right default for Indian sources; pass ``UTC`` for a source that is known
    to publish UTC without saying so.

    ``allow_future=True`` is for fields that are legitimately ahead of now - a
    corporate action's ex-date, record date, book closure or payment date. It
    widens the bound to :data:`MAX_FUTURE_SCHEDULED` rather than removing it.
    """
    max_future = MAX_FUTURE_SCHEDULED if allow_future else MAX_FUTURE
    if raw is None:
        return UNKNOWN

    # 1. already a datetime
    if isinstance(raw, datetime):
        return _finish(raw, PRECISION_EXACT if raw.second else PRECISION_MINUTE,
                       "datetime", None, now=now, assume_tz=assume_tz,
                       max_future=max_future)

    # a bare date carries no clock time, so precision is DAY
    if isinstance(raw, date):
        return _finish(
            datetime(raw.year, raw.month, raw.day),
            PRECISION_DAY, "date", raw.isoformat(), now=now, assume_tz=assume_tz,
            max_future=max_future,
        )

    # 2. feedparser's struct_time, which is always UTC
    if isinstance(raw, _time.struct_time):
        try:
            stamp = _calendar.timegm(raw)
        except (TypeError, ValueError, OverflowError):
            return _unknown(str(raw), "malformed struct_time")
        value = datetime.fromtimestamp(stamp, tz=UTC)
        precision = PRECISION_EXACT if raw.tm_sec else PRECISION_MINUTE
        return _finish(value, precision, "struct_time", None, now=now, assume_tz=UTC,
                       max_future=max_future)

    # epoch seconds
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            value = datetime.fromtimestamp(float(raw), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return _unknown(str(raw), "epoch value out of range")
        return _finish(value, PRECISION_EXACT, "epoch", str(raw), now=now, assume_tz=UTC,
                       max_future=max_future)

    if not isinstance(raw, str):
        return _unknown(repr(raw), f"unsupported timestamp type {type(raw).__name__}")

    text = raw.strip()
    if not text:
        return UNKNOWN

    cleaned = _LABEL_RE.sub("", text).strip()
    cleaned = _TRAILING_RE.sub("", cleaned).strip().rstrip(",;")
    if not cleaned:
        return _unknown(text, "nothing left after stripping labels")

    # 3a. ISO-8601
    iso_candidate = cleaned.replace("Z", "+00:00") if cleaned.endswith("Z") else cleaned
    try:
        value = datetime.fromisoformat(iso_candidate)
    except ValueError:
        pass
    else:
        if value.tzinfo is None and "T" not in cleaned and " " not in cleaned:
            precision = PRECISION_DAY  # "2025-08-12"
        elif value.second:
            precision = PRECISION_EXACT
        else:
            precision = PRECISION_MINUTE
        return _finish(value, precision, "iso8601", text, now=now, assume_tz=assume_tz,
                           max_future=max_future)

    # 3b. RFC 2822, the RSS default ("Tue, 12 Aug 2025 18:42:00 +0530").
    # Only for strings that genuinely match the shape - see _RFC2822_RE.
    if _RFC2822_RE.match(cleaned):
        try:
            value = parsedate_to_datetime(cleaned)
        except (TypeError, ValueError, IndexError):
            pass
        else:
            if value is not None:
                precision = PRECISION_EXACT if value.second else PRECISION_MINUTE
                return _finish(value, precision, "rfc2822", text, now=now,
                               assume_tz=assume_tz, max_future=max_future)

    # 4. relative expressions
    relative = _parse_relative(cleaned, now=now)
    if relative is not None:
        return relative

    # 5. explicit formats, after resolving any trailing timezone name
    body, zone = _strip_timezone_suffix(cleaned)
    body = re.sub(r"\s+", " ", body).strip().rstrip(",")
    for fmt, precision in _FORMATS:
        try:
            value = datetime.strptime(body, fmt)
        except ValueError:
            continue
        return _finish(
            value, precision, f"format:{fmt}", text, now=now,
            assume_tz=zone or assume_tz, max_future=max_future,
        )

    # 6. dateparser, if available
    if allow_dateparser:
        parsed = _try_dateparser(
            body or cleaned, zone or assume_tz, now=now, original=text,
            max_future=max_future,
        )
        if parsed is not None:
            return parsed

    return _unknown(text, "no known format matched")


def _parse_relative(text: str, *, now: datetime | None = None) -> ParsedTimestamp | None:
    """Handle "2 hours ago", "yesterday", "just now"."""
    reference = now or now_utc()
    lowered = text.lower().strip()

    if _JUST_NOW_RE.match(lowered):
        return ParsedTimestamp(reference, PRECISION_MINUTE, "relative:now", text)

    if lowered in {"today", "earlier today"}:
        local = reference.astimezone(IST)
        return _finish(
            datetime(local.year, local.month, local.day),
            PRECISION_DAY, "relative:today", text, now=now, assume_tz=IST,
        )
    if lowered == "yesterday":
        local = (reference.astimezone(IST) - timedelta(days=1))
        return _finish(
            datetime(local.year, local.month, local.day),
            PRECISION_DAY, "relative:yesterday", text, now=now, assume_tz=IST,
        )

    match = _RELATIVE_RE.match(lowered)
    if not match:
        return None

    count_text = match.group("count") or "1"
    count = 1 if count_text in {"a", "an", "one"} else int(count_text)
    unit = match.group("unit").lower()
    seconds = _UNIT_SECONDS.get(unit)
    if seconds is None:
        # Tolerate "hour"/"hours" spelling variants the regex allows.
        seconds = _UNIT_SECONDS.get(unit.rstrip("s")) or _UNIT_SECONDS.get(unit + "s")
    if seconds is None:
        return None

    value = reference - timedelta(seconds=count * seconds)
    precision = _UNIT_PRECISION.get(seconds, PRECISION_HOUR)
    return ParsedTimestamp(value, precision, f"relative:{unit}", text)


def _try_dateparser(
    text: str,
    assume_tz: ZoneInfo | timezone,
    *,
    now: datetime | None,
    original: str,
    max_future: timedelta = MAX_FUTURE,
) -> ParsedTimestamp | None:
    """Last-resort parse with ``dateparser``, if it is installed.

    Optional on purpose: without it the explicit formats above still cover
    every feed the project ships with.
    """
    global _dateparser_available
    if _dateparser_available is False:
        return None

    try:
        import dateparser
    except ImportError:  # pragma: no cover - dateparser is a listed dep
        _dateparser_available = False
        logger.debug("dateparser not installed; relying on explicit formats only")
        return None
    _dateparser_available = True

    try:
        value = dateparser.parse(
            text,
            settings={
                # Indian convention, and never silently "now".
                "DATE_ORDER": "DMY",
                "RETURN_AS_TIMEZONE_AWARE": False,
                "PREFER_DATES_FROM": "past",
                "STRICT_PARSING": False,
            },
        )
    except Exception as exc:  # dateparser can raise on odd input
        logger.debug("dateparser failed on %r: %s", text, exc)
        return None

    if value is None:
        return None

    # dateparser happily returns today's date for a bare time or a stray
    # number, so anything without a visible year/month is not trusted.
    if not re.search(r"\d{4}|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", text, re.I):
        return None

    has_time = bool(re.search(r"\d{1,2}\s*[:.]\s*\d{2}", text))
    precision = (PRECISION_MINUTE if has_time else PRECISION_DAY)
    return _finish(value, precision, "dateparser", original, now=now,
                   assume_tz=assume_tz, max_future=max_future)


def best_timestamp(*candidates: Any, assume_tz: ZoneInfo | timezone = IST,
                   now: datetime | None = None,
                   allow_future: bool = False) -> ParsedTimestamp:
    """First candidate that parses, in the order given.

    Callers pass their fields in descending authority, e.g. an exchange
    dissemination time before a page's "last updated" string.
    """
    best: ParsedTimestamp = UNKNOWN
    for candidate in candidates:
        parsed = parse_timestamp(
            candidate, assume_tz=assume_tz, now=now, allow_future=allow_future
        )
        if parsed.known:
            # A more precise reading of a later candidate is not preferred over
            # an earlier, more authoritative one.
            return parsed
        if parsed.reason and best.reason is None:
            best = parsed
    return best


def parse_entry_timestamps(entry: Any, *, now: datetime | None = None) -> dict[str, ParsedTimestamp]:
    """Pull published/updated times out of a feedparser entry.

    ``*_parsed`` struct_time fields are preferred because feedparser has
    already normalised them to UTC; the raw strings are the fallback.
    """
    def field(obj: Any, name: str) -> Any:
        if isinstance(obj, dict):
            return obj.get(name)
        return getattr(obj, name, None)

    published = best_timestamp(
        field(entry, "published_parsed"),
        field(entry, "published"),
        field(entry, "pubDate"),
        field(entry, "created_parsed"),
        field(entry, "created"),
        field(entry, "date"),
        now=now,
    )
    updated = best_timestamp(
        field(entry, "updated_parsed"),
        field(entry, "updated"),
        field(entry, "modified_parsed"),
        field(entry, "modified"),
        now=now,
    )
    # A feed that only carries <updated> still has a real publication time.
    if not published.known and updated.known:
        published = updated
    return {"published": published, "updated": updated}


__all__ = [
    "MAX_FUTURE",
    "MAX_FUTURE_SCHEDULED",
    "MIN_PLAUSIBLE",
    "ParsedTimestamp",
    "UNKNOWN",
    "parse_timestamp",
    "best_timestamp",
    "parse_entry_timestamps",
]
