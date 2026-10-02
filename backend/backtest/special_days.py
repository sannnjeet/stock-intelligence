"""Days the exchanges did not trade a regular session: left out of backtests
by default (Backtest -> Settings can include them).

Dhan's history has prices for these days because trading really happened,
but not as on a normal day, so a backtest of the usual entry and exit times
on them is not a fair test:

* **Weekend sessions** - any Saturday or Sunday: Union Budget days, the
  disaster-recovery drills (F&O 09:15-10:00 and 11:30-12:30 only), and
  20 Jan 2024, a drill turned into a full day (22 January was a holiday).
* **Diwali Muhurat sessions** - an hour in the evening.
* **Halts** - 24 Feb 2021: NSE stopped trading at 11:40 (telecom links) and
  reopened 15:45-17:00; BSE traded.

The dated ones below are from the exchanges' circulars and the news of the
day (NSE circulars MSD59999, MSD60677, MSD61893; SEBI's statement on the
24 Feb 2021 halt). Besides these, an index options day whose stored prices
have a hole of :data:`GAP_MINUTES` or more inside 09:15-15:30 is left out too
(a halt not listed here, or a gap in the data) - see the backtest engine.
"""

from __future__ import annotations

from datetime import date

#: Minutes without prices inside the session that make a day irregular.
GAP_MINUTES = 45

#: date -> (exchanges affected, why). "NSE" covers NIFTY options and NSE stocks / ETFs,
#: "BSE" SENSEX options, "MCX" crude oil.
SPECIAL_DAYS: dict[str, tuple[frozenset[str], str]] = {
    "2021-02-24": (frozenset({"NSE"}), "NSE trading halted 11:40-15:45 (telecom links), reopened 15:45-17:00"),
    "2021-11-04": (frozenset({"NSE", "BSE", "MCX"}), "Diwali Muhurat session (an hour in the evening)"),
    "2022-10-24": (frozenset({"NSE", "BSE", "MCX"}), "Diwali Muhurat session (an hour in the evening)"),
    "2023-11-12": (frozenset({"NSE", "BSE", "MCX"}), "Diwali Muhurat session (Sunday evening)"),
    "2024-01-20": (frozenset({"NSE", "BSE"}), "Saturday session: a disaster-recovery drill made a full day (22 Jan was a holiday)"),
    "2024-03-02": (frozenset({"NSE", "BSE"}), "Saturday disaster-recovery drill: F&O 09:15-10:00 and 11:30-12:30 only"),
    "2024-05-18": (frozenset({"NSE", "BSE"}), "Saturday disaster-recovery drill: F&O 09:15-10:00 and 11:30-12:30 only"),
    "2024-11-01": (frozenset({"NSE", "BSE", "MCX"}), "Diwali Muhurat session (an hour in the evening)"),
    "2025-02-01": (frozenset({"NSE", "BSE", "MCX"}), "Saturday session for the Union Budget"),
    "2025-10-21": (frozenset({"NSE", "BSE", "MCX"}), "Diwali Muhurat session (13:45-14:45)"),
    "2026-02-01": (frozenset({"NSE", "BSE", "MCX"}), "Sunday session for the Union Budget"),
}

#: The categories a left-out day is counted under in a backtest's notes.
SPECIAL = "special sessions (weekends, Budget days, disaster-recovery drills, Muhurat)"
HALT = "days trading was halted"
GAP = f"days with prices missing for {GAP_MINUTES}+ minutes of the session (a halt, or a gap in the data)"


def exchange_of(underlying: str, instrument: str) -> str:
    if instrument == "equity":
        return "NSE"
    return {"SENSEX": "BSE", "CRUDEOIL": "MCX"}.get(underlying, "NSE")


def not_a_regular_day(day: date) -> bool:
    """A weekend or Muhurat session: not a trading day for expiry dates or days
    to expiry (an expiry falling on it moves to the trading day before, as the
    exchanges move them). A halted day still counts - it was a normal day."""
    if day.weekday() >= 5:
        return True
    listed = SPECIAL_DAYS.get(day.isoformat())
    return bool(listed and "halted" not in listed[1])


def why_special(day: date, exchange: str) -> tuple[str, str] | None:
    """(category, reason) when ``day`` was not a regular session on ``exchange``, else None."""
    listed = SPECIAL_DAYS.get(day.isoformat())
    if listed and exchange in listed[0]:
        return (HALT if "halted" in listed[1] else SPECIAL), listed[1]
    if day.weekday() >= 5:
        return SPECIAL, f"{day:%A} session"
    return None


__all__ = ["GAP", "GAP_MINUTES", "HALT", "SPECIAL", "SPECIAL_DAYS", "exchange_of", "not_a_regular_day", "why_special"]
