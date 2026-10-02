"""The historical option-chain simulator.

Reads only ``market_history.db`` (downloaded from Dhan while a plan was
active), so it keeps working after the plan ends.

* :func:`chain_at` rebuilds the option chain of one past minute: for the
  nearest weekly or monthly expiry, every strike from ATM-10 to ATM+10, call
  and put - price, IV, OI, volume - and the index level at that minute.
* :func:`replay` follows a strategy entered at that minute through the rest of
  the day, minute by minute, from the same stored prices: what it would have
  shown, not what a model says.

Dhan's history is stored by distance from ATM, so a fixed strike is found
again at each minute by its strike price; if the market runs so far that the
strike leaves the ATM±10 window, its last price is carried and the row says so.

**Expiry dates are estimated** from the exchanges' published weekdays (NIFTY:
Thursday until Aug 2025, Tuesday since; SENSEX: Friday until 2024, Tuesday in
Jan-Aug 2025, Thursday since; a holiday moves it to the trading day before),
because Dhan's history does not carry them; MCX crude oil options from their
rule (two trading days before the futures' 19th). Days to expiry - and so the
probability figures - follow from that estimate. Crude trades until 23:30.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from backend.market_data.history_store import IST, HistoryStore
from backend.options.strategy import Leg, payoff_at_expiry

SERIES = {"WEEK": "Nearest weekly expiry", "MONTH": "Nearest monthly expiry"}
CLOSE = time(15, 30)
#: Where the close differs from NSE's: MCX crude oil (23:30, 23:55 in the US winter).
CLOSES = {"CRUDEOIL": time(23, 30)}


def _weekly_weekday(underlying: str, day: date) -> int:
    if underlying == "SENSEX":
        if day < date(2025, 1, 1):
            return 4  # Friday
        if day < date(2025, 9, 1):
            return 1  # Tuesday
        return 3  # Thursday
    return 3 if day < date(2025, 9, 1) else 1  # NSE: Thursday, then Tuesday


def _is_trading_day(day: date, calendar=None) -> bool:
    if calendar is not None:
        try:
            return bool(calendar.is_trading_day(day))
        except Exception:  # noqa: BLE001 - a year the calendar does not cover
            pass
    return day.weekday() < 5


def _roll_back_to_trading_day(day: date, calendar=None) -> date:
    while not _is_trading_day(day, calendar):
        day -= timedelta(days=1)
    return day


def crude_expiry(day: date, calendar=None) -> date:
    """MCX crude oil options' expiry: two trading days before the futures',
    which expire on the 19th of the month (or the trading day before it)."""
    for months_ahead in range(3):
        year = day.year + (day.month - 1 + months_ahead) // 12
        month = (day.month - 1 + months_ahead) % 12 + 1
        expiry = _roll_back_to_trading_day(date(year, month, 19), calendar)
        for _ in range(2):
            expiry = _roll_back_to_trading_day(expiry - timedelta(days=1), calendar)
        if expiry >= day:
            return expiry
    raise ValueError("no expiry found")  # pragma: no cover


def expiry_for(underlying: str, series: str, day: date, calendar=None) -> date:
    """The (estimated) expiry of the nearest weekly or monthly contract on ``day``."""
    if underlying == "CRUDEOIL":
        return crude_expiry(day, calendar)
    weekday = _weekly_weekday(underlying, day)
    if series == "WEEK":
        candidate = day + timedelta(days=(weekday - day.weekday()) % 7)
        expiry = _roll_back_to_trading_day(candidate, calendar)
        if expiry < day:  # the holiday-moved expiry fell before today
            candidate += timedelta(days=7)
            expiry = _roll_back_to_trading_day(candidate, calendar)
        return expiry
    # Monthly: the last such weekday of the month, or next month's if passed.
    for months_ahead in range(0, 3):
        year = day.year + (day.month - 1 + months_ahead) // 12
        month = (day.month - 1 + months_ahead) % 12 + 1
        last = date(year + (month // 12), month % 12 + 1, 1) - timedelta(days=1)
        last -= timedelta(days=(last.weekday() - weekday) % 7)
        expiry = _roll_back_to_trading_day(last, calendar)
        if expiry >= day:
            return expiry
    raise ValueError("no expiry found")  # pragma: no cover


def _epoch(day: date, at: time) -> int:
    return int(datetime.combine(day, at, tzinfo=IST).timestamp())


def _index_at(stamps: list[int], target: int) -> int | None:
    best = None
    for i, ts in enumerate(stamps):
        if ts is None:
            continue
        if ts <= target:
            best = i
        else:
            break
    return best


def chain_at(
    store: HistoryStore, *, underlying: str, series: str, day: date, at: time, calendar=None
) -> dict[str, Any]:
    stored = store.option_day(underlying=underlying, expiry_flag=series, expiry_code=1, day=day.isoformat())
    if not stored:
        raise LookupError(f"no stored option prices for {underlying} on {day}")
    target = _epoch(day, at)
    rows: dict[float, dict[str, Any]] = {}
    spot = None
    shown_at = None
    for (offset, option_type), data in stored.items():
        i = _index_at(data.get("timestamp") or [], target)
        if i is None:
            continue
        strike = (data.get("strike") or [None])[i]
        if strike is None:
            continue
        row = rows.setdefault(float(strike), {"strike": float(strike), "offset": None, "ce": None, "pe": None})
        row["ce" if option_type == "CE" else "pe"] = {
            "ltp": (data.get("close") or [None])[i],
            "iv": (data.get("iv") or [None])[i],
            "oi": (data.get("oi") or [None])[i],
            "volume": (data.get("volume") or [None])[i],
        }
        if option_type == "CE":
            row["offset"] = offset
        if offset == 0 and (data.get("spot") or [None])[i] is not None:
            spot = data["spot"][i]
            shown_at = data["timestamp"][i]
    if not rows:
        raise LookupError(f"no prices before {at:%H:%M} on {day}")
    expiry = expiry_for(underlying, series, day, calendar)
    moment = datetime.fromtimestamp(shown_at or target, tz=IST)
    days_left = (datetime.combine(expiry, CLOSES.get(underlying, CLOSE), tzinfo=IST) - moment).total_seconds() / 86400
    ordered = sorted(rows.values(), key=lambda row: row["strike"])
    atm = min(ordered, key=lambda row: abs(row["strike"] - spot))["strike"] if spot else None
    atm_row = next((row for row in ordered if row["strike"] == atm), None)
    ivs = [side["iv"] for side in ((atm_row or {}).get("ce"), (atm_row or {}).get("pe")) if side and side.get("iv")]
    return {
        "underlying": underlying,
        "series": series,
        "day": day.isoformat(),
        "time": moment.strftime("%H:%M"),
        "spot": spot,
        "expiry": expiry.isoformat(),
        "expiry_estimated": True,
        "days_to_expiry": round(max(days_left, 0.0), 3),
        "atm_strike": atm,
        "atm_iv": round(sum(ivs) / len(ivs), 2) if ivs else None,
        "rows": ordered,
    }


def available(store: HistoryStore, underlying: str, series: str) -> dict[str, Any]:
    days = store.option_days_available(underlying, series)
    return {"underlying": underlying, "series": series, "days": days,
            "first": days[0] if days else None, "last": days[-1] if days else None}


def replay(
    store: HistoryStore,
    *,
    underlying: str,
    series: str,
    day: date,
    at: time,
    legs: list[Leg],
    lot_size: int,
) -> dict[str, Any]:
    """The strategy's P&L minute by minute from ``at`` to the close, from stored prices."""
    stored = store.option_day(underlying=underlying, expiry_flag=series, expiry_code=1, day=day.isoformat())
    if not stored:
        raise LookupError(f"no stored option prices for {underlying} on {day}")
    base = stored.get((0, "CE")) or next(iter(stored.values()))
    stamps = base.get("timestamp") or []
    start = _epoch(day, at)

    # Price of a fixed strike at minute i: whichever offset held that strike then.
    def price(option_type: str, strike: float, i: int) -> float | None:
        for (offset, kind), data in stored.items():
            if kind != option_type:
                continue
            strikes = data.get("strike") or []
            if i < len(strikes) and strikes[i] == strike:
                closes = data.get("close") or []
                return closes[i] if i < len(closes) else None
        return None

    path = []
    last_known: dict[int, float] = {}
    carried = False
    for i, ts in enumerate(stamps):
        if ts is None or ts < start:
            continue
        total = 0.0
        for k, leg in enumerate(legs):
            value = price(leg.option_type, leg.strike, i)
            if value is None:
                value = last_known.get(k, leg.premium)
                carried = True
            last_known[k] = value
            total += leg.sign * (value - leg.premium) * leg.lots
        spot = (base.get("spot") or [None])[i] if i < len(base.get("spot") or []) else None
        path.append({
            "time": datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M"),
            "spot": spot,
            "pnl": round(total * lot_size, 2),
        })
    if not path:
        raise LookupError(f"no prices after {at:%H:%M} on {day}")
    pnls = [p["pnl"] for p in path]
    final_spot = next((p["spot"] for p in reversed(path) if p["spot"] is not None), None)
    expiry = expiry_for(underlying, series, day)
    return {
        "path": path,
        "close_pnl": path[-1]["pnl"],
        "best": max(pnls),
        "worst": min(pnls),
        "expiry_day": expiry == day,
        "settled_at_expiry": round(payoff_at_expiry(legs, final_spot, lot_size), 2) if expiry == day and final_spot else None,
        "carried": carried,
        "note": (
            "From stored minute prices. A strike that left the ATM±10 window kept its last price."
            if carried else "From stored minute prices."
        ),
    }


__all__ = ["SERIES", "available", "chain_at", "crude_expiry", "expiry_for", "replay"]
