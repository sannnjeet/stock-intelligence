"""Long-term views of an NSE ETF or stock, from its daily candles.

* **SIP backtest** (:func:`sip`) - a fixed amount invested every month (or
  year) on a chosen date: bought at that day's close - or, when it is not a
  trading day, the next one's - in whole units, as an exchange-traded ETF or
  stock is bought; what a unit costs more than the amount waits as cash for
  the next instalment. An optional yearly step-up raises the amount. Shown:
  invested, value, profit, XIRR, the deepest the investment fell below the
  money put in, the same money put in at once at the start, and a
  year-by-year table.
* **Monthly and yearly returns** (:func:`period_returns`) - the % change of
  each calendar month and year (close of the period's last trading day over
  the previous one's), Jan..Dec × years, with each month's average and how
  often it was up.

Prices are Dhan's daily candles (``NSE:<SYMBOL>`` 1d, from 2010), or days
built from the stored minutes when no daily ones are stored. Before
brokerage, taxes and charges. What would have happened - not a forecast.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from statistics import median
from typing import Any

from backend.market_data.equity_history import equity_key
from backend.market_data.history_store import HistoryStore, ist_day

MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
FREQUENCIES = ("month", "year")
MAX_AMOUNT = 1_000_000
MAX_SIP_YEARS = 25


class InvestingError(ValueError):
    """A request that cannot be answered as given."""


@dataclass(frozen=True, slots=True)
class Day:
    day: date
    open: float
    high: float
    low: float
    close: float


def daily_candles(store: HistoryStore, symbol: str) -> tuple[list[Day], str]:
    """The symbol's days, oldest first, and where they came from."""
    key = equity_key(symbol)
    by_day: dict[str, Day] = {}
    for row in store.candles(key, "1d", 0, 2**31):
        if row["close"] is not None:
            close = float(row["close"])
            values = [float(row[k]) if row[k] is not None else close for k in ("open", "high", "low")]
            text = ist_day(row["ts"])
            by_day[text] = Day(date.fromisoformat(text), values[0], max(values[1], close), min(values[2], close), close)
    if by_day:
        return [by_day[k] for k in sorted(by_day)], "daily candles"
    # No daily candles (a stock a backtest fetched minutes for): days from its minutes.
    built: dict[str, list[float]] = {}
    for row in store.candles(key, "1m", 0, 2**31):
        if row["close"] is None:
            continue
        close = float(row["close"])
        opened, high, low = (float(row[k]) if row[k] is not None else close for k in ("open", "high", "low"))
        text = ist_day(row["ts"])
        day = built.get(text)
        if day is None:
            built[text] = [opened, max(high, close), min(low, close), close]
        else:
            day[1], day[2], day[3] = max(day[1], high), min(day[2], low), close
    return [Day(date.fromisoformat(k), *built[k]) for k in sorted(built)], "days built from the stored minutes"


def _round(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


def xirr(flows: list[tuple[date, float]]) -> float | None:
    """The yearly rate that makes the flows (money in negative, value out
    positive) worth nothing at the first date - by bisection. None when the
    flows do not change sign."""
    if not flows or min(f for _, f in flows) >= 0 or max(f for _, f in flows) <= 0:
        return None
    first = flows[0][0]

    def worth(rate: float) -> float:
        return sum(amount / (1 + rate) ** ((day - first).days / 365.0) for day, amount in flows)

    low, high = -0.9999, 1.0
    while worth(high) > 0 and high < 1e6:
        high *= 2
    if worth(low) * worth(high) > 0:
        return None
    for _ in range(200):
        middle = (low + high) / 2
        if worth(middle) > 0:
            low = middle
        else:
            high = middle
        if high - low < 1e-9:
            break
    return (low + high) / 2


def _scheduled(frequency: str, start: date, end: date, day_of_month: int) -> list[date]:
    """The planned instalment dates: each month's (or each year's, in the start's month) chosen date."""
    out = []
    year, month = start.year, start.month
    while True:
        planned = date(year, month, day_of_month)
        if planned > end:
            break
        if planned >= start:
            out.append(planned)
        if frequency == "month":
            month += 1
            if month == 13:
                year, month = year + 1, 1
        else:
            year += 1
    return out


def sip(days: list[Day], *, amount: float, frequency: str = "month", day_of_month: int = 1,
        start: date, end: date, step_up_pct: float = 0.0) -> dict[str, Any]:
    """A SIP over ``days`` (see the module notes)."""
    if frequency not in FREQUENCIES:
        raise InvestingError("a SIP is monthly or yearly")
    if not 100 <= amount <= MAX_AMOUNT:
        raise InvestingError(f"the amount must be ₹100 to ₹{MAX_AMOUNT:,}")
    if not 1 <= day_of_month <= 28:
        raise InvestingError("the date of the month must be 1 to 28")
    if not 0 <= step_up_pct <= 50:
        raise InvestingError("the yearly step-up must be 0 to 50%")
    if end < start:
        raise InvestingError("the end date is before the start date")
    if (end - start).days > 366 * MAX_SIP_YEARS:
        raise InvestingError(f"at most {MAX_SIP_YEARS} years")
    inside = [d for d in days if start <= d.day <= end]
    if not inside:
        raise InvestingError("no prices stored in that range")
    trading = [d.day for d in inside]
    by_day = {d.day: d for d in inside}

    # Each planned date is bought on it, or on the next trading day (within the range).
    buys: list[tuple[date, Day, float]] = []
    per_year = 12 if frequency == "month" else 1
    for n, planned in enumerate(_scheduled(frequency, start, end, day_of_month)):
        k = bisect_left(trading, planned)
        if k == len(trading):
            break
        at = trading[k]
        if buys and buys[-1][0] >= at:
            continue  # two planned dates on one trading day (a long closure): the later one waits
        step = (1 + step_up_pct / 100) ** (n // per_year)
        buys.append((at, by_day[at], round(amount * step, 2)))
    if not buys:
        raise InvestingError("no instalment falls in that range")

    units = 0
    cash = invested = 0.0
    flows: list[tuple[date, float]] = []
    instalments = []
    buy_at = {at: (candle, money) for at, candle, money in buys}
    curve: list[dict[str, Any]] = []
    worst = {"gap": 0.0, "pct": 0.0, "date": None}
    year_rows: dict[int, dict[str, float]] = {}
    for d in inside:
        if d.day < buys[0][0]:
            continue
        if d.day in buy_at:
            candle, money = buy_at[d.day]
            cash += money
            invested += money
            bought = int(cash // candle.close)
            units += bought
            cash -= bought * candle.close
            flows.append((d.day, -money))
            instalments.append({"date": d.day.isoformat(), "price": round(candle.close, 2), "amount": money,
                                "units": bought, "total_units": units, "invested": round(invested, 2),
                                "value": round(units * candle.close + cash, 2)})
            year_rows.setdefault(d.day.year, {"invested": 0.0})["invested"] += money
        value = units * d.close + cash
        gap = value - invested
        if gap < worst["gap"]:
            worst = {"gap": gap, "pct": gap / invested * 100 if invested else 0.0, "date": d.day.isoformat()}
        row = year_rows.setdefault(d.day.year, {"invested": 0.0})
        row["value"], row["invested_total"] = value, invested
        if not curve or curve[-1]["date"][:7] != d.day.isoformat()[:7]:
            curve.append({"date": d.day.isoformat(), "invested": round(invested, 2), "value": round(value, 2)})
        else:
            curve[-1] = {"date": d.day.isoformat(), "invested": round(invested, 2), "value": round(value, 2)}

    last = inside[-1]
    value = units * last.close + cash
    flows.append((last.day, value))
    rate = xirr(flows)
    profit = value - invested
    years_span = max((last.day - buys[0][0]).days, 1) / 365.25
    first_price = buys[0][1].close
    lump_units = int(invested // first_price)
    lump_value = lump_units * last.close + (invested - lump_units * first_price)
    by_year = []
    previous_value = 0.0
    for year in sorted(year_rows):
        row = year_rows[year]
        start_value, put_in, end_value = previous_value, row.get("invested", 0.0), row.get("value", previous_value)
        gain = end_value - start_value - put_in
        base = start_value + put_in
        by_year.append({"year": year, "invested": round(put_in, 2), "invested_total": round(row.get("invested_total", 0.0), 2),
                        "value": round(end_value, 2), "gain": round(gain, 2),
                        "return_pct": _round(gain / base * 100) if base else None})
        previous_value = end_value
    return {
        "frequency": frequency, "amount": amount, "day_of_month": day_of_month, "step_up_pct": step_up_pct,
        "first_date": buys[0][0].isoformat(), "last_date": last.day.isoformat(),
        "instalments": len(buys), "invested": round(invested, 2), "units": units, "cash": round(cash, 2),
        "last_price": round(last.close, 2), "value": round(value, 2), "profit": round(profit, 2),
        "return_pct": _round(profit / invested * 100) if invested else None,
        "xirr_pct": _round(rate * 100) if rate is not None else None,
        "years": round(years_span, 2),
        "worst": {"gap": round(worst["gap"], 2), "pct": _round(worst["pct"]), "date": worst["date"]},
        "lump_sum": {"date": buys[0][0].isoformat(), "price": round(first_price, 2), "units": lump_units,
                     "value": round(lump_value, 2), "profit": round(lump_value - invested, 2),
                     "cagr_pct": _round(((lump_value / invested) ** (1 / years_span) - 1) * 100)
                     if invested and lump_value > 0 else None},
        "curve": curve, "by_year": by_year, "purchases": instalments,
    }


def period_returns(days: list[Day]) -> dict[str, Any]:
    """Each calendar month's and year's % change (see the module notes)."""
    if len(days) < 2:
        raise InvestingError("not enough prices stored")
    month_close: dict[tuple[int, int], float] = {}
    year_close: dict[int, float] = {}
    for d in days:
        month_close[(d.day.year, d.day.month)] = d.close
        year_close[d.day.year] = d.close
    first = days[0]
    rows: dict[int, dict[str, Any]] = {}
    months = sorted(month_close)
    previous = None
    for key in months:
        base, partial = (month_close[previous], False) if previous else (first.open or first.close, True)
        pct = (month_close[key] / base - 1) * 100 if base else None
        row = rows.setdefault(key[0], {"year": key[0], "months": [None] * 12, "partial": [False] * 12})
        row["months"][key[1] - 1] = _round(pct)
        row["partial"][key[1] - 1] = partial
        previous = key
    previous_year = None
    for year in sorted(year_close):
        base = year_close[previous_year] if previous_year else (first.open or first.close)
        rows[year]["year_pct"] = _round((year_close[year] / base - 1) * 100) if base else None
        rows[year]["year_partial"] = previous_year is None or year == days[-1].day.year
        previous_year = year
    # The latest month and year are still running (until their last trading day is past).
    rows[days[-1].day.year]["partial"][days[-1].day.month - 1] = True
    per_month = []
    whole = [(key, rows[key[0]]["months"][key[1] - 1]) for key in months
             if not rows[key[0]]["partial"][key[1] - 1]]
    for index, name in enumerate(MONTH_NAMES):
        values = [pct for (year, month), pct in whole if month == index + 1 and pct is not None]
        per_month.append({"month": name, "count": len(values), "up": sum(1 for v in values if v > 0),
                          "average": _round(sum(values) / len(values)) if values else None,
                          "median": _round(median(values)) if values else None,
                          "best": _round(max(values)) if values else None, "worst": _round(min(values)) if values else None})
    all_months = [pct for _, pct in whole if pct is not None]
    full_years = [r["year_pct"] for r in rows.values() if not r["year_partial"] and r.get("year_pct") is not None]
    span = max((days[-1].day - first.day).days, 1) / 365.25
    cagr = ((days[-1].close / first.close) ** (1 / span) - 1) * 100 if first.close and span >= 1 else None
    return {
        "first": first.day.isoformat(), "last": days[-1].day.isoformat(),
        "years": [rows[y] for y in sorted(rows)],
        "by_month": per_month,
        "summary": {
            "cagr_pct": _round(cagr), "total_pct": _round((days[-1].close / first.close - 1) * 100),
            "months": len(all_months), "months_up": sum(1 for v in all_months if v > 0),
            "best_month": _round(max(all_months)) if all_months else None,
            "worst_month": _round(min(all_months)) if all_months else None,
            "best_year": _round(max(full_years)) if full_years else None,
            "worst_year": _round(min(full_years)) if full_years else None,
        },
    }


__all__ = ["Day", "FREQUENCIES", "InvestingError", "MONTH_NAMES", "daily_candles", "period_returns", "sip", "xirr"]
