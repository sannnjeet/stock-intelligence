"""Exchange trading calendar.

Why this is not a one-line weekday check: the pre-market window is defined
relative to the *previous trading day*, so weekends, exchange holidays, long
weekends and special sessions all change which overnight window gets
processed. Getting this wrong silently produces a report for the wrong period.

The holiday list lives in ``config/holidays.yaml`` because exchange circulars
change and library holiday lists lag them. Nothing here guesses a holiday: an
unlisted year is reported as unknown rather than assumed to be holiday-free.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import yaml

from backend.config import paths
from backend.models.enums import SessionType
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import ist_at, parse_hhmm

logger = get_logger(__name__)

#: Hard stop on backwards searches, so a misconfigured calendar cannot spin.
MAX_LOOKBACK_DAYS = 30


class CalendarError(RuntimeError):
    """Base class for calendar problems."""


class UnknownCalendarYearError(CalendarError):
    """The requested date is in a year the holiday file does not cover.

    Raised only when ``validation.strict_unknown_years`` is true, which is the
    default: treating an unlisted year as holiday-free would quietly produce
    wrong windows around every festival.
    """


@dataclass(frozen=True, slots=True)
class Holiday:
    day: date
    name: str


@dataclass(frozen=True, slots=True)
class SpecialSession:
    """A Muhurat or other special live session."""

    day: date
    name: str
    session_type: SessionType
    open_time: time
    close_time: time
    verified: bool = False
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class Session:
    """What (if anything) trades on a given date."""

    day: date
    session_type: SessionType
    open_time: time | None
    close_time: time | None
    name: str | None = None

    @property
    def is_trading(self) -> bool:
        return self.session_type in (
            SessionType.NORMAL,
            SessionType.MUHURAT,
            SessionType.SPECIAL,
        )

    @property
    def open_at(self) -> datetime | None:
        return ist_at(self.day, self.open_time) if self.open_time else None

    @property
    def close_at(self) -> datetime | None:
        return ist_at(self.day, self.close_time) if self.close_time else None

    def describe(self) -> str:
        if not self.is_trading:
            label = self.name or self.session_type.value
            return f"{self.day:%a %d %b %Y}: no trading ({label})"
        window = f"{self.open_time:%H:%M}-{self.close_time:%H:%M}"
        suffix = f" [{self.name}]" if self.name else ""
        return f"{self.day:%a %d %b %Y}: {self.session_type.value} {window}{suffix}"


@dataclass
class CalendarValidation:
    """Result of checking the holiday file for usable coverage."""

    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    years_loaded: list[int] = field(default_factory=list)
    unverified_years: list[int] = field(default_factory=list)
    incomplete_years: list[int] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "warnings": self.warnings,
            "errors": self.errors,
            "years_loaded": self.years_loaded,
            "unverified_years": self.unverified_years,
            "incomplete_years": self.incomplete_years,
        }


class TradingCalendar:
    """Weekends, exchange holidays, previous/next trading day, session times."""

    def __init__(
        self,
        *,
        holidays: dict[date, Holiday] | None = None,
        special_sessions: dict[date, SpecialSession] | None = None,
        years_loaded: set[int] | None = None,
        weekend_days: tuple[int, ...] = (5, 6),
        min_holidays_per_year: int = 8,
        strict_unknown_years: bool = True,
        session_open: time | None = None,
        session_close: time | None = None,
        year_meta: dict[int, dict[str, Any]] | None = None,
        source_path: Path | None = None,
    ) -> None:
        self._holidays = holidays or {}
        self._special = special_sessions or {}
        self._years = years_loaded or set()
        self.weekend_days = tuple(weekend_days)
        self.min_holidays_per_year = min_holidays_per_year
        self.strict_unknown_years = strict_unknown_years
        self.session_open = session_open or time(9, 15)
        self.session_close = session_close or time(15, 30)
        self._year_meta = year_meta or {}
        self.source_path = source_path

    # --- loading ----------------------------------------------------------

    @classmethod
    def from_file(
        cls,
        path: str | Path | None = None,
        *,
        session_open: time | None = None,
        session_close: time | None = None,
    ) -> "TradingCalendar":
        """Load the calendar from ``config/holidays.yaml``."""
        resolved = paths.resolve(path or paths.HOLIDAYS_FILE)
        if not resolved.exists():
            logger.error(
                "holiday file missing: %s - every weekday will be treated as a "
                "trading day, which will produce wrong pre-market windows",
                resolved,
            )
            return cls(
                session_open=session_open,
                session_close=session_close,
                source_path=resolved,
            )

        with resolved.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}

        validation_cfg = raw.get("validation") or {}
        weekend_days = tuple(validation_cfg.get("weekend_days", [5, 6]))
        min_per_year = int(validation_cfg.get("min_holidays_per_year", 8))
        strict = bool(validation_cfg.get("strict_unknown_years", True))

        holidays: dict[date, Holiday] = {}
        years: set[int] = set()
        year_meta: dict[int, dict[str, Any]] = {}

        for year_key, block in (raw.get("years") or {}).items():
            year = int(year_key)
            years.add(year)
            block = block or {}
            year_meta[year] = {
                "verified": bool(block.get("verified", False)),
                "complete": bool(block.get("complete", False)),
            }
            for entry in block.get("holidays") or []:
                day = _as_date(entry.get("date"))
                if day is None:
                    logger.warning("holiday entry without a usable date: %r", entry)
                    continue
                if day.year != year:
                    logger.warning(
                        "holiday %s is listed under year %s - check holidays.yaml",
                        day,
                        year,
                    )
                holidays[day] = Holiday(day=day, name=str(entry.get("name") or "holiday"))

        special: dict[date, SpecialSession] = {}
        for entry in raw.get("special_sessions") or []:
            day = _as_date(entry.get("date"))
            if day is None:
                logger.warning("special session without a usable date: %r", entry)
                continue
            try:
                open_time = parse_hhmm(entry.get("open", "09:15"))
                close_time = parse_hhmm(entry.get("close", "15:30"))
            except ValueError as exc:
                logger.error("special session %s has bad times: %s", day, exc)
                continue
            session_type = SessionType.parse(entry.get("type"), SessionType.SPECIAL)
            special[day] = SpecialSession(
                day=day,
                name=str(entry.get("name") or "special session"),
                session_type=session_type or SessionType.SPECIAL,
                open_time=open_time,
                close_time=close_time,
                verified=bool(entry.get("verified", False)),
                notes=entry.get("notes"),
            )
            years.add(day.year)

        return cls(
            holidays=holidays,
            special_sessions=special,
            years_loaded=years,
            weekend_days=weekend_days,
            min_holidays_per_year=min_per_year,
            strict_unknown_years=strict,
            session_open=session_open,
            session_close=session_close,
            year_meta=year_meta,
            source_path=resolved,
        )

    # --- validation -------------------------------------------------------

    def validate(self, *, for_years: list[int] | None = None) -> CalendarValidation:
        """Check the calendar is usable for the years that matter.

        Called at startup so a stale holiday file is a visible warning rather
        than a silently wrong report.
        """
        result = CalendarValidation(years_loaded=sorted(self._years))

        if not self._holidays:
            result.errors.append(
                f"no holidays loaded from {self.source_path or 'config/holidays.yaml'} - "
                "pre-market windows will treat exchange holidays as trading days"
            )

        today = date.today()
        targets = for_years or [today.year, today.year + 1]
        for year in targets:
            if year not in self._years:
                message = (
                    f"holiday calendar has no entries for {year}; add them from the "
                    "exchange circular (config/holidays.yaml)"
                )
                if self.strict_unknown_years and year == today.year:
                    result.errors.append(message)
                else:
                    result.warnings.append(message)
                continue

            meta = self._year_meta.get(year, {})
            count = sum(1 for day in self._holidays if day.year == year)
            if count < self.min_holidays_per_year:
                result.warnings.append(
                    f"{year} lists only {count} trading holidays (expected at least "
                    f"{self.min_holidays_per_year}) - the list looks incomplete"
                )
            if not meta.get("complete", False):
                result.incomplete_years.append(year)
                result.warnings.append(
                    f"{year} is marked incomplete in holidays.yaml - festival holidays "
                    "are probably missing"
                )
            if not meta.get("verified", False):
                result.unverified_years.append(year)
                result.warnings.append(
                    f"{year} is marked unverified in holidays.yaml - check it against "
                    "the exchange circular and set verified: true"
                )

        for session in self._special.values():
            if not session.verified:
                result.warnings.append(
                    f"special session {session.day} ({session.name}) is unverified - "
                    "confirm its timing against the exchange circular"
                )
        return result

    def log_validation(self, *, for_years: list[int] | None = None) -> CalendarValidation:
        result = self.validate(for_years=for_years)
        for error in result.errors:
            logger.error("trading calendar: %s", error)
        for warning in result.warnings:
            logger.warning("trading calendar: %s", warning)
        if result.ok and not result.warnings:
            logger.info(
                "trading calendar verified for %s",
                ", ".join(str(y) for y in result.years_loaded) or "no years",
            )
        return result

    # --- queries ----------------------------------------------------------

    @property
    def years_loaded(self) -> set[int]:
        return set(self._years)

    def _check_year(self, day: date) -> None:
        if not self.strict_unknown_years:
            return
        if day.year not in self._years:
            raise UnknownCalendarYearError(
                f"holiday calendar has no entries for {day.year}; add them to "
                f"{self.source_path or 'config/holidays.yaml'} before asking for "
                f"trading dates in that year"
            )

    def is_weekend(self, day: date) -> bool:
        return day.weekday() in self.weekend_days

    def holiday(self, day: date) -> Holiday | None:
        return self._holidays.get(day)

    def special_session(self, day: date) -> SpecialSession | None:
        return self._special.get(day)

    def is_holiday(self, day: date) -> bool:
        """A listed exchange holiday, ignoring weekends and special sessions."""
        return day in self._holidays

    def is_trading_day(self, day: date) -> bool:
        """True when any live session runs on ``day``.

        A special/Muhurat session makes the day a trading day even if it is
        also listed as a holiday or falls on a weekend.
        """
        if day in self._special:
            return True
        self._check_year(day)
        if self.is_weekend(day):
            return False
        return day not in self._holidays

    def session(self, day: date) -> Session:
        """The session for ``day``, including its actual open/close times."""
        special = self._special.get(day)
        if special is not None:
            return Session(
                day=day,
                session_type=special.session_type,
                open_time=special.open_time,
                close_time=special.close_time,
                name=special.name,
            )
        self._check_year(day)
        if self.is_weekend(day):
            return Session(day, SessionType.WEEKEND, None, None, name="weekend")
        holiday = self._holidays.get(day)
        if holiday is not None:
            return Session(day, SessionType.HOLIDAY, None, None, name=holiday.name)
        return Session(day, SessionType.NORMAL, self.session_open, self.session_close)

    def previous_trading_day(self, day: date) -> date:
        """The most recent trading day strictly before ``day``.

        This is the whole point of the module: for a Monday it returns Friday
        (or Thursday when Friday was a holiday), never "yesterday".
        """
        self._check_year(day)
        cursor = day - timedelta(days=1)
        for _ in range(MAX_LOOKBACK_DAYS):
            if self.is_trading_day(cursor):
                return cursor
            cursor -= timedelta(days=1)
        raise CalendarError(
            f"no trading day found in the {MAX_LOOKBACK_DAYS} days before {day} - "
            "the holiday calendar is probably wrong"
        )

    def next_trading_day(self, day: date) -> date:
        """The first trading day strictly after ``day``."""
        self._check_year(day)
        cursor = day + timedelta(days=1)
        for _ in range(MAX_LOOKBACK_DAYS):
            if self.is_trading_day(cursor):
                return cursor
            cursor += timedelta(days=1)
        raise CalendarError(
            f"no trading day found in the {MAX_LOOKBACK_DAYS} days after {day}"
        )

    def trading_day_on_or_before(self, day: date) -> date:
        if self.is_trading_day(day):
            return day
        return self.previous_trading_day(day)

    def trading_day_on_or_after(self, day: date) -> date:
        if self.is_trading_day(day):
            return day
        return self.next_trading_day(day)

    def trading_days_between(self, start: date, end: date) -> list[date]:
        """Trading days in ``[start, end]`` inclusive."""
        if end < start:
            return []
        out: list[date] = []
        cursor = start
        while cursor <= end:
            if self.is_trading_day(cursor):
                out.append(cursor)
            cursor += timedelta(days=1)
        return out

    def non_trading_days_between(self, start: date, end: date) -> list[Session]:
        """Non-trading days in ``[start, end]``, with the reason for each.

        Used by the pre-market report to explain a long weekend: "window spans
        Sat, Sun and Mon (Guru Nanak Jayanti)".
        """
        out: list[Session] = []
        cursor = start
        while cursor <= end:
            session = self.session(cursor)
            if not session.is_trading:
                out.append(session)
            cursor += timedelta(days=1)
        return out

    def is_long_weekend(self, day: date) -> bool:
        """True when more than two consecutive non-trading days precede ``day``."""
        previous = self.previous_trading_day(day)
        return (day - previous).days > 3 or len(
            self.non_trading_days_between(previous + timedelta(days=1), day - timedelta(days=1))
        ) > 2

    def is_market_open_at(self, moment: datetime) -> bool:
        """Is a live session running at this instant (IST-aware)?

        Returns ``False`` when the calendar cannot answer, so a stale holiday
        file errs towards "closed" rather than letting market-hours work run
        on a day it knows nothing about. Callers that need to distinguish
        "closed" from "unknown" use :meth:`market_state`.
        """
        state, _ = self.market_state(moment)
        return state == "open"

    def market_state(self, moment: datetime) -> tuple[str, str | None]:
        """``("open" | "closed" | "unknown", reason)``.

        Separated from :meth:`is_market_open_at` so the dashboard can say
        "calendar unavailable" instead of showing a confident "closed".
        """
        from backend.utils.timeutils import to_ist

        local = to_ist(moment)
        try:
            session = self.session(local.date())
        except CalendarError as exc:
            logger.warning("cannot determine market state: %s", exc)
            return "unknown", str(exc)

        if not session.is_trading or session.open_time is None or session.close_time is None:
            return "closed", session.name or session.session_type.value
        if session.open_time <= local.time() <= session.close_time:
            return "open", session.name
        return "closed", "outside session hours"

    def describe(self, day: date) -> str:
        return self.session(day).describe()


def _as_date(value: Any) -> date | None:
    """Accept a YAML date, a datetime, or a ``YYYY-MM-DD`` string."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        return None


_calendar: TradingCalendar | None = None


def get_calendar(*, reload: bool = False) -> TradingCalendar:
    """Process-wide calendar, loaded from config on first use."""
    global _calendar
    if _calendar is None or reload:
        from backend.config.settings import get_settings

        settings = get_settings()
        _calendar = TradingCalendar.from_file(
            settings.market.holidays_path,
            session_open=settings.market.session_open_time,
            session_close=settings.market.session_close_time,
        )
    return _calendar


def set_calendar(calendar: TradingCalendar | None) -> None:
    """Replace the process-wide calendar (used by tests)."""
    global _calendar
    _calendar = calendar


__all__ = [
    "MAX_LOOKBACK_DAYS",
    "CalendarError",
    "UnknownCalendarYearError",
    "Holiday",
    "SpecialSession",
    "Session",
    "CalendarValidation",
    "TradingCalendar",
    "get_calendar",
    "set_calendar",
]
