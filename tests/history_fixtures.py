"""Synthetic Dhan history for tests (and for looking at the Analysis view).

Deterministic: daily candles for the four indices on weekdays, and option
days priced with Black-Scholes from a minute-by-minute index path - so an
expiring contract's straddle really does decay to its intrinsic value by the
close, and one with a week left does not.
"""

from __future__ import annotations

import math
import random
from datetime import date, datetime, time, timedelta

from backend.market_data.history_store import IST, HistoryStore
from backend.options.strategy import black_scholes

STARTS = {"NIFTY": 17000.0, "BANKNIFTY": 40000.0, "SENSEX": 57000.0}


def weekdays(start: date, sessions: int) -> list[date]:
    days, day = [], start
    while len(days) < sessions:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def _midnight(day: date) -> int:
    return int(datetime.combine(day, time(0, 0), tzinfo=IST).timestamp())


def add_daily(store: HistoryStore, symbol: str, days: list[date], closes: list[float],
              opens: list[float] | None = None, highs: list[float] | None = None,
              lows: list[float] | None = None) -> None:
    opens = opens or closes
    store.put_candles(symbol, "1d", {
        "timestamp": [_midnight(d) for d in days],
        "open": opens,
        "high": highs or [max(o, c) for o, c in zip(opens, closes)],
        "low": lows or [min(o, c) for o, c in zip(opens, closes)],
        "close": closes,
        "volume": [0] * len(days),
    })


def build_daily(store: HistoryStore, *, start: date = date(2023, 1, 2), sessions: int = 700, seed: int = 7) -> list[date]:
    """Random-walk candles for NIFTY, BANKNIFTY, SENSEX and a mean-reverting INDIA VIX."""
    rng = random.Random(seed)
    days = weekdays(start, sessions)
    for symbol, level in STARTS.items():
        opens, highs, lows, closes = [], [], [], []
        close = level
        for _ in days:
            opened = close * (1 + rng.gauss(0, 0.004))
            close = opened * (1 + rng.gauss(0.0004, 0.009))
            opens.append(round(opened, 2))
            closes.append(round(close, 2))
            highs.append(round(max(opened, close) * (1 + abs(rng.gauss(0, 0.003))), 2))
            lows.append(round(min(opened, close) * (1 - abs(rng.gauss(0, 0.003))), 2))
        add_daily(store, symbol, days, closes, opens, highs, lows)
    vix, values = 15.0, []
    for _ in days:
        vix = max(9.0, vix + 0.1 * (15 - vix) + rng.gauss(0, 0.8))
        values.append(round(vix, 2))
    add_daily(store, "INDIAVIX", days, values)
    return days


def spot_path(open_level: float, close_level: float, minutes: int = 375, wiggle: float = 20.0) -> list[float]:
    return [
        round(open_level + (close_level - open_level) * m / (minutes - 1) + wiggle * math.sin(m / 30), 2)
        for m in range(minutes)
    ]


def add_option_day(store: HistoryStore, underlying: str, day: date, expiry: date, spots: list[float], *,
                   step: int = 50, offsets: range = range(-3, 4), iv: float = 13.0, flag: str = "WEEK",
                   opens_at: time = time(9, 15), code: int = 1) -> None:
    """One stored day from ``opens_at``: every offset's minute prices, the strike following the ATM.
    ``code`` 2: the next expiry's, as stored for an expiry day."""
    start = datetime.combine(day, opens_at, tzinfo=IST)
    settle = datetime.combine(expiry, time(15, 30), tzinfo=IST)
    stamps = [int((start + timedelta(minutes=m)).timestamp()) for m in range(len(spots))]
    for offset in offsets:
        for option_type in ("CE", "PE"):
            strikes, closes = [], []
            for m, spot in enumerate(spots):
                strike = round(spot / step) * step + step * offset
                years = (settle - (start + timedelta(minutes=m))).total_seconds() / (365 * 86400)
                strikes.append(strike)
                closes.append(round(black_scholes(option_type, spot, strike, years, iv), 2))
            store.put_option_series(
                underlying=underlying, expiry_flag=flag, expiry_code=code, offset=offset, option_type=option_type,
                interval="1m",
                series={"timestamp": stamps, "open": closes, "high": closes, "low": closes, "close": closes,
                        "iv": [iv] * len(spots), "oi": [100000] * len(spots), "volume": [1000] * len(spots),
                        "strike": strikes, "spot": spots},
            )


def option_price(option_type: str, spot: float, strike: float, day: date, at: time, expiry: date, iv: float = 13.0) -> float:
    """What :func:`add_option_day` stored for one strike at one minute."""
    years = (datetime.combine(expiry, time(15, 30), tzinfo=IST) - datetime.combine(day, at, tzinfo=IST)).total_seconds() / (365 * 86400)
    return round(black_scholes(option_type, spot, strike, years, iv), 2)


__all__ = ["weekdays", "add_daily", "build_daily", "spot_path", "add_option_day", "option_price"]
