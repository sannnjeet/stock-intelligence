"""What the stored option minutes look like - for comparing with another backtester.

Two views, for ``run.py --bars``:

* :func:`wick_summary` - per year, how many ATM option minutes have a high
  above both their open and close (or a low below both): a "wick". A minute
  bar built from every trade usually has one; bars built from a few samples,
  or with the high and low missing, mostly do not - and then a stop-loss
  that another backtester sees hit on a spike is never hit here.
* :func:`minute_bars` - one strike's stored minutes (open, high, low, close,
  IV, the index) between two times on one day, as the backtest reads them,
  to set beside another backtester's trade at that minute.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from typing import Any

from backend.market_data.history_store import IST, HistoryStore, ist_day, unpack


def _value(series: dict[str, Any], name: str, i: int) -> float | None:
    values = series.get(name) or []
    value = values[i] if i < len(values) else None
    return float(value) if value is not None else None


def wick_summary(store: HistoryStore, underlying: str, flag: str) -> list[dict[str, Any]]:
    """Per year: ATM minutes, the share with a wick, with no high / low stored, and the average range."""
    years: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    rows = store.query(
        "SELECT day, data FROM option_days WHERE underlying = ? AND expiry_flag = ? AND expiry_code = 1 "
        "AND offset = 0 AND interval = '1m' ORDER BY day", [underlying, flag])
    for row in rows:
        year = years[row["day"][:4]]
        series = unpack(row["data"])
        for i in range(len(series.get("timestamp") or [])):
            close = _value(series, "close", i)
            if close is None or close <= 0:
                continue
            opened, high, low = _value(series, "open", i), _value(series, "high", i), _value(series, "low", i)
            year["minutes"] += 1
            if high is None or low is None:
                year["no_high_low"] += 1
                continue
            top, bottom = max(close, opened if opened is not None else close), min(close, opened if opened is not None else close)
            if high > top + 1e-9 or low < bottom - 1e-9:
                year["wick"] += 1
            year["range_pct"] += (high - low) / close * 100
    out = []
    for year, n in sorted(years.items()):
        minutes = n["minutes"] or 1
        priced = minutes - n["no_high_low"] or 1
        out.append({"year": year, "minutes": int(n["minutes"]), "wick_pct": round(n["wick"] / priced * 100, 1),
                    "no_high_low_pct": round(n["no_high_low"] / minutes * 100, 1),
                    "average_range_pct": round(n["range_pct"] / priced, 2)})
    return out


def minute_bars(store: HistoryStore, underlying: str, flag: str, day: date, strike: float, kind: str,
                start: time, end: time, code: int = 1) -> list[dict[str, Any]]:
    """One strike's stored minutes from ``start`` to ``end`` (whichever offset held it each minute)."""
    stored = store.option_day(underlying=underlying, expiry_flag=flag, expiry_code=code, day=day.isoformat(),
                              option_types=[kind])
    first = int(datetime.combine(day, start, tzinfo=IST).timestamp())
    last = int(datetime.combine(day, end, tzinfo=IST).timestamp())
    by_minute: dict[int, dict[str, Any]] = {}
    for (offset, _), series in stored.items():
        for i, ts in enumerate(series.get("timestamp") or []):
            if ts is None or not first <= ts <= last or _value(series, "strike", i) != strike:
                continue
            by_minute[int(ts)] = {"time": datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M"), "offset": offset,
                                  **{name: _value(series, name, i) for name in ("open", "high", "low", "close", "iv", "spot")}}
    index = {int(r["ts"]): r for r in store.candles(underlying, "1m", first, last + 60)}
    out = []
    for ts in sorted(by_minute):
        candle = index.get(ts)
        out.append({**by_minute[ts], "index": None if candle is None else
                    [candle["open"], candle["high"], candle["low"], candle["close"]]})
    return out


def parse_strike(text: str) -> tuple[float, str]:
    """"25800CE" -> (25800.0, "CE")."""
    text = text.strip().upper()
    if len(text) < 3 or text[-2:] not in ("CE", "PE"):
        raise ValueError("a strike is written like 25800CE or 24750PE")
    return float(text[:-2]), text[-2:]


__all__ = ["minute_bars", "parse_strike", "wick_summary", "ist_day"]
