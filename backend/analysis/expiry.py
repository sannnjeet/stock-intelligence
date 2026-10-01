"""How weekly expiry days behave, from the stored option prices.

For each weekly expiry day with stored prices:

* the index's move (close against the previous close) and range (high -
  low, against the previous close) that day, from the daily candles - next to
  the same figures for every other day in the same period;
* the ATM straddle: the call and the put of the strike nearest the index at
  09:20, followed (by strike, not by "ATM") to 15:25 - so what selling it at
  09:20 and buying it back at 15:25 would have made, in index points, and how
  its value fell through the day.

Expiry dates are estimated from the exchanges' weekdays
(:func:`backend.options.simulator.expiry_for`), and Dhan's history is "the
nearest expiry" without saying which. So a day is used only if its prices
look like the expiring contract: near the close an expiring ATM straddle is
worth little more than its intrinsic value, so one worth more than 0.5% of
the index is a later expiry - that day is left out and counted, never mixed
in.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from datetime import date, datetime, time
from statistics import mean, median
from typing import Any

from backend.analysis.indices import WEEKDAYS, load_daily
from backend.market_data.history_store import IST, HistoryStore
from backend.options.simulator import expiry_for

UNDERLYINGS = ("NIFTY", "SENSEX")
ENTRY = time(9, 20)
EXIT = time(15, 25)
CHECKPOINTS = (
    time(9, 20), time(10, 0), time(11, 0), time(12, 0), time(13, 0),
    time(14, 0), time(14, 30), time(15, 0), time(15, 25),
)
#: A minute's price is used for a moment at most this much later.
MAX_STALE_SECONDS = 600
#: An expiring ATM straddle near the close is worth less than this, in % of the index.
EXPIRING_MAX_PCT = 0.5
RECENT = 15


def _epoch(day: str, at: time) -> int:
    return int(datetime.combine(date.fromisoformat(day), at, tzinfo=IST).timestamp())


def _at(data: dict[str, list[Any]] | None, target: int) -> int | None:
    """The minute at or just before ``target`` (not older than 10 minutes)."""
    stamps = (data or {}).get("timestamp") or []
    try:
        i = bisect_right(stamps, target) - 1
    except TypeError:  # a missing stamp: search the slow way
        i = max((k for k, ts in enumerate(stamps) if ts is not None and ts <= target), default=-1)
    if i < 0 or stamps[i] is None or target - stamps[i] > MAX_STALE_SECONDS:
        return None
    return i


def _value(data: dict[str, list[Any]] | None, field: str, i: int | None) -> Any:
    values = (data or {}).get(field) or []
    return values[i] if i is not None and i < len(values) else None


def price_of(stored: dict[tuple[int, str], dict[str, list[Any]]], option_type: str, strike: float, target: int) -> float | None:
    """A fixed strike's price at a moment: whichever ATM offset held it then."""
    for (_offset, kind), data in stored.items():
        if kind != option_type:
            continue
        i = _at(data, target)
        if i is not None and _value(data, "strike", i) == strike:
            return _value(data, "close", i)
    return None


def straddle_day(stored: dict[tuple[int, str], dict[str, list[Any]]], day: str) -> dict[str, Any]:
    """The 09:20 ATM straddle followed to 15:25, or why the day cannot be used."""
    atm = stored.get((0, "CE"))
    if not atm:
        return {"status": "no data"}
    entry_ts, exit_ts = _epoch(day, ENTRY), _epoch(day, EXIT)
    i, j = _at(atm, entry_ts), _at(atm, exit_ts)
    if i is None or j is None:
        return {"status": "incomplete"}
    strike = _value(atm, "strike", i)
    spot_entry, spot_exit = _value(atm, "spot", i), _value(atm, "spot", j)
    call = _value(atm, "close", i)
    put = price_of(stored, "PE", strike, entry_ts) if strike is not None else None
    if None in (strike, call, put) or not spot_entry or not spot_exit:
        return {"status": "incomplete"}

    closing_strike = _value(atm, "strike", j)
    closing_call = _value(atm, "close", j)
    closing_put = price_of(stored, "PE", closing_strike, exit_ts) if closing_strike is not None else None
    if closing_call is None or closing_put is None:
        return {"status": "incomplete"}
    closing_pct = (closing_call + closing_put) / spot_exit * 100
    if closing_pct > EXPIRING_MAX_PCT:
        return {"status": "not the expiring contract", "closing_straddle_pct": round(closing_pct, 2)}

    entry = call + put
    curve: list[float | None] = []
    for moment in CHECKPOINTS:
        ts = _epoch(day, moment)
        c, p = price_of(stored, "CE", strike, ts), price_of(stored, "PE", strike, ts)
        curve.append(None if c is None or p is None else c + p)
    exit_value, intrinsic = curve[-1], False
    if exit_value is None:  # the strike left the stored ATM±10 window: worth its intrinsic value
        exit_value, intrinsic = abs(spot_exit - strike), True
    return {
        "status": "ok",
        "day": day,
        "strike": strike,
        "spot_entry": spot_entry,
        "spot_exit": spot_exit,
        "entry": entry,
        "exit": exit_value,
        "seller_points": entry - exit_value,
        "curve": curve,
        "intrinsic_exit": intrinsic,
    }


def _r(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


def _share(values: list[bool]) -> float | None:
    return _r(sum(values) / len(values) * 100, 0) if values else None


def analyse(store: HistoryStore, underlying: str, calendar=None, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    days = store.option_days_available(underlying, "WEEK")
    if not days:
        return {
            "available": False, "underlying": underlying,
            "note": f"No stored {underlying} weekly option prices - download them with run.py --dhan-history.",
        }
    # Each stored day's nearest expiry; the expiry day is the last stored day
    # up to it - the estimate itself, or the trading day before it when the
    # estimate fell on a holiday the calendar does not know (it covers recent
    # years only). A wrong pick fails the expiring-contract check below. The
    # current week's expiry, still ahead, is not one yet.
    weeks: dict[str, list[str]] = {}
    for d in days:
        weeks.setdefault(expiry_for(underlying, "WEEK", date.fromisoformat(d), calendar).isoformat(), []).append(d)
    expiries = sorted(max(group) for estimate, group in weeks.items() if estimate <= today.isoformat())

    daily = load_daily(store, underlying)
    position = {d: i for i, d in enumerate(daily.dates)}

    def move_of(day: str) -> tuple[float, float | None] | None:
        i = position.get(day)
        if not i:
            return None
        previous = daily.close[i - 1]
        high, low = daily.high[i], daily.low[i]
        span = (high - low) / previous * 100 if high is not None and low is not None else None
        return (daily.close[i] / previous - 1) * 100, span

    expiry_set = set(expiries)
    others = [m for m in (move_of(d) for d in daily.dates if days[0] <= d <= days[-1] and d not in expiry_set) if m]

    results: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for day in expiries:
        found = straddle_day(store.option_day(underlying=underlying, expiry_flag="WEEK", expiry_code=1, day=day), day)
        if found["status"] != "ok":
            skipped[found["status"]] += 1
            continue
        move = move_of(day)
        found["move_pct"], found["range_pct"] = move if move else (None, None)
        found["weekday"] = WEEKDAYS[date.fromisoformat(day).weekday()] if date.fromisoformat(day).weekday() < 5 else "weekend"
        results.append(found)

    base = {
        "available": True,
        "underlying": underlying,
        "series": "nearest weekly expiry",
        "stored_from": days[0],
        "stored_to": days[-1],
        "estimated_expiries": len(expiries),
        "skipped": dict(skipped),
        "entry_time": ENTRY.strftime("%H:%M"),
        "exit_time": EXIT.strftime("%H:%M"),
        "note": (
            f"Expiry days are estimated from the exchange's weekday rules (a holiday moves it a day earlier). "
            f"Straddle: the call + put of the strike nearest the index at {ENTRY:%H:%M}, priced again at "
            f"{EXIT:%H:%M}; points are index points (x lot size for rupees), before costs and slippage."
        ),
    }
    if not results:
        return {**base, "expiries": 0}

    moves = [r for r in results if r["move_pct"] is not None]
    pnl = [r["seller_points"] for r in results]
    worst = min(results, key=lambda r: r["seller_points"])
    best = max(results, key=lambda r: r["seller_points"])
    curve = []
    for k, moment in enumerate(CHECKPOINTS):
        ratios = [r["curve"][k] / r["entry"] * 100 for r in results if r["curve"][k] is not None and r["entry"]]
        curve.append({"time": moment.strftime("%H:%M"), "pct_of_entry": _r(mean(ratios), 1) if ratios else None,
                      "days": len(ratios)})
    by_year: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        by_year.setdefault(r["day"][:4], []).append(r)

    def row(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "day": r["day"], "weekday": r["weekday"], "strike": r["strike"],
            "spot_entry": _r(r["spot_entry"]), "spot_exit": _r(r["spot_exit"]),
            "move_pct": _r(r["move_pct"]), "range_pct": _r(r["range_pct"]),
            "entry": _r(r["entry"]), "exit": _r(r["exit"]), "seller_points": _r(r["seller_points"]),
            "intrinsic_exit": r["intrinsic_exit"],
        }

    return {
        **base,
        "expiries": len(results),
        "first": results[0]["day"],
        "last": results[-1]["day"],
        "move": {
            "expiry_avg_abs_pct": _r(mean(abs(r["move_pct"]) for r in moves)) if moves else None,
            "other_avg_abs_pct": _r(mean(abs(m[0]) for m in others)) if others else None,
            "expiry_avg_range_pct": _r(mean(r["range_pct"] for r in moves if r["range_pct"] is not None)) if moves else None,
            "other_avg_range_pct": _r(mean(m[1] for m in others if m[1] is not None)) if others else None,
            "expiry_within_half_pct": _share([abs(r["move_pct"]) <= 0.5 for r in moves]),
            "other_within_half_pct": _share([abs(m[0]) <= 0.5 for m in others]),
            "other_days": len(others),
        },
        "straddle": {
            "avg_entry_points": _r(mean(r["entry"] for r in results)),
            "avg_entry_pct": _r(mean(r["entry"] / r["spot_entry"] * 100 for r in results), 3),
            "avg_exit_points": _r(mean(r["exit"] for r in results)),
            "avg_decay_pct": _r(mean((r["entry"] - r["exit"]) / r["entry"] * 100 for r in results if r["entry"]), 1),
            "seller_win_pct": _share([p > 0 for p in pnl]),
            "avg_seller_points": _r(mean(pnl)),
            "median_seller_points": _r(median(pnl)),
            "worst": {"day": worst["day"], "points": _r(worst["seller_points"]), "move_pct": _r(worst["move_pct"])},
            "best": {"day": best["day"], "points": _r(best["seller_points"])},
            "intrinsic_exits": sum(1 for r in results if r["intrinsic_exit"]),
        },
        "decay_curve": curve,
        "by_year": [
            {
                "year": year,
                "expiries": len(rows),
                "seller_win_pct": _share([r["seller_points"] > 0 for r in rows]),
                "avg_seller_points": _r(mean(r["seller_points"] for r in rows)),
                "avg_entry_points": _r(mean(r["entry"] for r in rows)),
            }
            for year, rows in sorted(by_year.items())
        ],
        "recent": [row(r) for r in reversed(results[-RECENT:])],
    }


__all__ = ["UNDERLYINGS", "analyse", "straddle_day", "price_of", "CHECKPOINTS", "ENTRY", "EXIT"]
