"""The tick recorder's prices (``data/ticks.db``) second by second - for tick-by-tick backtests and
the Simulator's second-by-second replay.

The recorder (:mod:`backend.market_data.tick_recorder`) keeps every update Upstox's live feed brought
for the contracts it follows - NIFTY and SENSEX weekly and next weekly, BANKNIFTY monthly, CRUDEOIL
monthly and next monthly, calls and puts ATM ± 5 strikes (more as the market moved) and the underlying
(the index; crude oil: its futures) - from the day it started (9 Oct 2026). Here each contract's
updates become one bar a second - the second it arrived: its first price, highest, lowest and last -
in the backtest's own shape (:class:`backend.backtest.engine.DayBars`), so the same replay runs on
seconds instead of minutes. A second without an update has no bar (the last price stands).

Implied volatility (the margin estimate, a hedge beyond the recorded strikes) is worked out from the
price when it is asked for (:func:`backend.market_data.upstox_history.implied_vol`).
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from backend.market_data.history_store import IST, HistoryStore
from backend.market_data.tick_recorder import SESSIONS, TickStore, segment

#: The underlyings the recorder follows.
TICK_UNDERLYINGS = ("NIFTY", "SENSEX", "BANKNIFTY", "CRUDEOIL")
#: When the options expire, for the years to expiry in implied volatility.
EXPIRES_AT = {"CRUDEOIL": time(23, 30)}

_stores: dict[str, TickStore] = {}


def tick_store(store: HistoryStore | None = None) -> TickStore | None:
    """``ticks.db`` beside the price history (where the recorder writes it), when there is one."""
    if store is None:
        from backend.market_data.history_store import history_store

        store = history_store()
    path = Path(store.path).parent / "ticks.db"
    if not path.exists():
        return None
    key = str(path)
    if key not in _stores:
        _stores[key] = TickStore(path)
    return _stores[key]


def recorded_days(ticks: TickStore | None, underlying: str) -> list[str]:
    return ticks.days(underlying) if ticks is not None else []


def expiries_on(ticks: TickStore, underlying: str, day: str) -> list[str]:
    """The option expiries recorded on ``day``, nearest first."""
    return sorted({c["expiry"] for c in ticks.contracts(underlying, day)
                   if c["kind"] in ("CE", "PE") and c["expiry"] and c["expiry"] >= day})


def underlying_contract(ticks: TickStore, underlying: str, day: str) -> dict[str, Any] | None:
    """The index's (or crude oil futures') own contract recorded that day."""
    found = [c for c in ticks.contracts(underlying, day) if c["kind"] in ("INDEX", "FUT")]
    return found[0] if found else None


def per_second(rows: list[tuple]) -> dict[int, tuple[float, float, float, float]]:
    """Ticks -> {epoch second: (first, highest, lowest, last price)}, by the second each arrived."""
    out: dict[int, list[float]] = {}
    for row in rows:
        price = row[1]
        if price is None:
            continue
        second = int(row[0] // 1000)
        bar = out.get(second)
        if bar is None:
            out[second] = [price, price, price, price]
        else:
            bar[1], bar[2], bar[3] = max(bar[1], price), min(bar[2], price), price
    return {second: (b[0], b[1], b[2], b[3]) for second, b in out.items()}


def session_of(underlying: str) -> tuple[time, time]:
    return SESSIONS["MCX"] if underlying == "CRUDEOIL" else SESSIONS["NSE"]


class _IVAt:
    """One second's implied volatilities, worked out from the price when asked for."""

    def __init__(self, owner: "LazyIVs", ts: int) -> None:
        self.owner, self.ts = owner, ts

    def get(self, strike: float, default: Any = None) -> float | None:
        return self.owner.at(self.ts, strike) or default

    def __bool__(self) -> bool:
        return bool(self.owner.bars.get(self.ts))


class LazyIVs:
    """``bars.iv[kind]``: second -> strike -> IV %, from the bar's price and the index then."""

    def __init__(self, kind: str, bars: dict[int, dict[float, tuple]], spot: dict[int, float], expiry: date,
                 closes: time) -> None:
        self.kind, self.bars, self.spot = kind, bars, spot
        self._spot_seconds = sorted(spot)
        self.expires = datetime.combine(expiry, closes, tzinfo=IST).timestamp()
        self._seen: dict[tuple[int, float], float | None] = {}

    def get(self, ts: int, default: Any = None) -> _IVAt:
        return _IVAt(self, ts)

    def update(self, other: Any) -> None:     # merge_bars - not used for ticks (intraday only)
        pass

    def at(self, ts: int, strike: float) -> float | None:
        if (ts, strike) in self._seen:
            return self._seen[(ts, strike)]
        from backend.market_data.upstox_history import implied_vol

        bar = self.bars.get(ts, {}).get(strike)
        k = bisect_right(self._spot_seconds, ts)          # the index's last update at or before then
        spot = self.spot[self._spot_seconds[k - 1]] if k else None
        iv = None
        if bar is not None and spot:
            years = max((self.expires - ts) / (365 * 86400), 1 / (365 * 24 * 60))
            try:
                iv = implied_vol(self.kind, bar[3], spot, strike, years)
            except (ValueError, ZeroDivisionError, OverflowError):
                iv = None
        if len(self._seen) > 20000:
            self._seen.clear()
        self._seen[(ts, strike)] = iv
        return iv


def option_bars(ticks: TickStore, underlying: str, day: date, expiry: str, kinds: set[str] | None = None) -> Any:
    """One recorded day of an expiry's options as the backtest's DayBars, a bar a second."""
    from backend.backtest.engine import DayBars

    text = day.isoformat()
    kinds = kinds or {"CE", "PE"}
    bars: dict[str, dict[int, dict[float, tuple]]] = {"CE": defaultdict(dict), "PE": defaultdict(dict)}
    strikes_seen: set[float] = set()
    for contract in ticks.contracts(underlying, text):
        if contract["kind"] not in kinds or contract["expiry"] != expiry or contract["strike"] is None:
            continue
        strike = float(contract["strike"])
        strikes_seen.add(strike)
        for second, bar in per_second(ticks.read(contract["key"], text)).items():
            bars[contract["kind"]][second][strike] = bar
    index: dict[int, tuple[float, float, float, float]] = {}
    spot: dict[int, float] = {}
    own = underlying_contract(ticks, underlying, text)
    if own is not None:
        index = per_second(ticks.read(own["key"], text))
        spot = {second: bar[3] for second, bar in index.items()}
    opens, closes = session_of(underlying)
    first = int(datetime.combine(day, opens, tzinfo=IST).timestamp())
    last = int(datetime.combine(day, closes, tzinfo=IST).timestamp())
    timeline = sorted(s for s in set(index) | set(bars["CE"]) | set(bars["PE"]) if first <= s <= last)
    levels = sorted(strikes_seen)
    gaps = [b - a for a, b in zip(levels, levels[1:]) if b - a > 0]
    when = date.fromisoformat(expiry)
    ivs = {kind: LazyIVs(kind, bars[kind], spot, when, EXPIRES_AT.get(underlying, time(15, 30))) for kind in ("CE", "PE")}
    return DayBars(timeline=timeline, bars=bars, strikes={}, spot=spot, iv=ivs, index=index,
                   step=min(gaps) if gaps else None)


def own_price_bars(ticks: TickStore, underlying: str, day: date) -> Any:
    """Crude oil futures' own price, a bar a second (the backtest's Futures strategies)."""
    from backend.backtest.engine import equity_bars

    own = underlying_contract(ticks, underlying, day.isoformat())
    if own is None:
        return equity_bars([])
    return equity_bars([{"ts": second, "open": b[0], "high": b[1], "low": b[2], "close": b[3]}
                        for second, b in sorted(per_second(ticks.read(own["key"], day.isoformat())).items())])


__all__ = ["LazyIVs", "TICK_UNDERLYINGS", "expiries_on", "option_bars", "own_price_bars", "per_second", "recorded_days",
           "session_of", "tick_store", "underlying_contract"]
