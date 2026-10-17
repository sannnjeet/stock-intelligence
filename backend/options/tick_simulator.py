"""The Simulator, second by second: the option chain at any second of a recorded day, and a
strategy replayed from then to the close - from the tick recorder's prices (``data/ticks.db``).

The recorder keeps every update Upstox's live feed brought for the contracts it follows (NIFTY and
SENSEX weekly and next weekly, BANKNIFTY monthly, CRUDEOIL monthly and next monthly - calls and puts
ATM ± 5 strikes, more as the market moved - and the underlying itself) from 9 Oct 2026. So the chain
shows only the strikes recorded that day, each at its last update at or before the second asked;
the IV is worked out from that price. A replay follows each leg's own contract: its last update at
each second (the second it arrived), the strategy's P&L every second from the moment it was built to
the close - the chart gets at most :data:`POINTS` of them (each part's last, and the best and the
worst seconds kept exactly).
"""

from __future__ import annotations

import math
from datetime import date, datetime, time
from typing import Any

from backend.backtest import tick_bars
from backend.market_data.history_store import IST
from backend.market_data.tick_recorder import TickStore, full
from backend.options.strategy import Leg, payoff_at_expiry

#: Points of the day's P&L sent for the chart (the seconds are many more).
POINTS = 2400


def iv_percent(value: float | None) -> float | None:
    """Upstox's IV as a percent (a fraction - 0.1523 - is turned into 15.23)."""
    if value is None:
        return None
    return round(value * 100, 2) if 0 < value < 3 else round(value, 2)


def _ms(day: date, at: time) -> int:
    return int(datetime.combine(day, at, tzinfo=IST).timestamp() * 1000)


def _clock(second: int) -> str:
    return datetime.fromtimestamp(second, tz=IST).strftime("%H:%M:%S")


def days(ticks: TickStore | None, underlying: str) -> dict[str, Any]:
    found = tick_bars.recorded_days(ticks, underlying)
    return {"underlying": underlying, "series": "TICKS", "source": "ticks", "days": found,
            "first": found[0] if found else None, "last": found[-1] if found else None}


def _contracts(ticks: TickStore, underlying: str, day: str, expiry: str) -> list[dict[str, Any]]:
    return [c for c in ticks.contracts(underlying, day) if c["kind"] in ("CE", "PE") and c["expiry"] == expiry]


def _years(underlying: str, expiry: str, moment_ms: int) -> float:
    closes = tick_bars.EXPIRES_AT.get(underlying, time(15, 30))
    left = datetime.combine(date.fromisoformat(expiry), closes, tzinfo=IST).timestamp() - moment_ms / 1000
    return max(left / (365 * 86400), 1 / (365 * 24 * 60))


def chain_at(ticks: TickStore | None, *, underlying: str, day: date, at: time, expiry: str | None = None) -> dict[str, Any]:
    """Each recorded strike's call and put at the second ``at``: its last update then (price, bid, ask,
    volume, OI) and the IV from that price; the index's last; the expiries recorded that day."""
    from backend.market_data.upstox_history import implied_vol

    if ticks is None:
        raise LookupError("no ticks recorded yet - the tick recorder keeps them from the day it starts")
    text = day.isoformat()
    expiries = tick_bars.expiries_on(ticks, underlying, text)
    if not expiries:
        raise LookupError(f"no {underlying} options recorded on {day}")
    expiry = expiry if expiry in expiries else expiries[0]
    until = _ms(day, at) + 999                       # the whole second asked for
    own = tick_bars.underlying_contract(ticks, underlying, text)
    last = ticks.last_before(own["key"], text, until) if own else None
    spot = last[1] if last else None
    rows: dict[float, dict[str, Any]] = {}
    for contract in _contracts(ticks, underlying, text, expiry):
        tick = ticks.last_before(contract["key"], text, until)
        if tick is None or tick[1] is None:
            continue
        strike = float(contract["strike"])
        row = rows.setdefault(strike, {"strike": strike, "offset": None, "ce": None, "pe": None})
        _, _, _, _, _, _, _, _, kept_iv, delta, theta, gamma, vega = full(tick)
        # Upstox's own Greeks, kept with the tick; the IV worked out from the price for older days.
        iv = iv_percent(kept_iv) if kept_iv else (
            implied_vol(contract["kind"], tick[1], spot, strike, _years(underlying, expiry, until)) if spot else None)
        row["ce" if contract["kind"] == "CE" else "pe"] = {
            "ltp": tick[1], "iv": iv, "oi": tick[7], "volume": tick[6], "bid": tick[4], "ask": tick[5],
            "delta": delta, "theta": theta, "gamma": gamma, "vega": vega, "greeks_kept": kept_iv is not None or delta is not None,
            "at": _clock(int(tick[0] // 1000))}
    if not rows:
        raise LookupError(f"no {underlying} option prices recorded before {at:%H:%M:%S} on {day}")
    ordered = sorted(rows.values(), key=lambda r: r["strike"])
    levels = [r["strike"] for r in ordered]
    gaps = [b - a for a, b in zip(levels, levels[1:]) if b - a > 0]
    step = min(gaps) if gaps else None
    atm = min(levels, key=lambda k: abs(k - spot)) if spot else None
    for row in ordered:
        row["offset"] = round((row["strike"] - atm) / step) if atm is not None and step else None
    atm_row = next((r for r in ordered if r["strike"] == atm), None)
    ivs = [side["iv"] for side in ((atm_row or {}).get("ce"), (atm_row or {}).get("pe")) if side and side.get("iv")]
    days_left = _years(underlying, expiry, until) * 365
    return {
        "underlying": underlying, "series": "TICKS", "source": "ticks", "day": text, "time": at.strftime("%H:%M:%S"),
        "spot": spot, "expiry": expiry, "expiries": expiries, "expiry_estimated": False,
        "days_to_expiry": round(max(days_left, 0.0), 3), "atm_strike": atm,
        "atm_iv": round(sum(ivs) / len(ivs), 2) if ivs else None, "rows": ordered,
    }


def _last_each_second(rows: list[tuple]) -> dict[int, float]:
    out: dict[int, float] = {}
    for row in rows:
        if row[1] is not None:
            out[int(row[0] // 1000)] = row[1]
    return out


def replay(ticks: TickStore | None, *, underlying: str, day: date, at: time, legs: list[Leg], lot_size: int,
           expiry: str | None = None) -> dict[str, Any]:
    """The strategy's P&L every second from ``at`` to the close, each leg at its contract's last update."""
    if ticks is None:
        raise LookupError("no ticks recorded yet")
    text = day.isoformat()
    expiries = tick_bars.expiries_on(ticks, underlying, text)
    if not expiries:
        raise LookupError(f"no {underlying} options recorded on {day}")
    expiry = expiry if expiry in expiries else expiries[0]
    by_strike = {(c["kind"], float(c["strike"])): c for c in _contracts(ticks, underlying, text, expiry)}
    series = []
    for leg in legs:
        contract = by_strike.get((leg.option_type, float(leg.strike)))
        if contract is None:
            raise LookupError(f"the {leg.strike:g} {leg.option_type} of {expiry} was not recorded on {day} "
                              "(the recorder follows ATM ±5 strikes as the market moves)")
        series.append(_last_each_second(ticks.read(contract["key"], text)))
    own = tick_bars.underlying_contract(ticks, underlying, text)
    index = _last_each_second(ticks.read(own["key"], text)) if own else {}
    opens, closes = tick_bars.session_of(underlying)
    start = _ms(day, at) // 1000
    last_seen = max([max(s) for s in series if s] + [max(index) if index else 0])
    end = min(_ms(day, closes) // 1000, last_seen)
    if end < start:
        raise LookupError(f"no prices after {at:%H:%M:%S} on {day}")
    # Each leg (and the index) as it stood when the strategy was built.
    current = []
    for leg, prices in zip(legs, series):
        before = [s for s in prices if s <= start]
        current.append(prices[max(before)] if before else leg.premium)
    spot = index[max(s for s in index if s <= start)] if any(s <= start for s in index) else None
    pnls, spots, leg_prices = [], [], []
    updates = 0
    for second in range(start, end + 1):
        for k, prices in enumerate(series):
            price = prices.get(second)
            if price is not None:
                current[k] = price
                updates += 1
        spot = index.get(second, spot)
        total = sum(leg.sign * (current[k] - leg.premium) * leg.lots for k, leg in enumerate(legs)) * lot_size
        pnls.append(round(total, 2))
        spots.append(spot)
        leg_prices.append(tuple(current))
    best_k = max(range(len(pnls)), key=pnls.__getitem__)
    worst_k = min(range(len(pnls)), key=pnls.__getitem__)
    size = max(1, math.ceil(len(pnls) / POINTS))
    keep = sorted({*range(size - 1, len(pnls), size), 0, len(pnls) - 1, best_k, worst_k})
    path = [{"time": _clock(start + k), "spot": spots[k], "pnl": pnls[k], "legs": list(leg_prices[k])} for k in keep]
    final_spot = next((s for s in reversed(spots) if s is not None), None)
    on_expiry = expiry == text
    return {
        "source": "ticks", "expiry": expiry, "seconds": len(pnls), "updates": updates,
        "path": path, "close_pnl": pnls[-1],
        "best": pnls[best_k], "best_time": _clock(start + best_k),
        "worst": pnls[worst_k], "worst_time": _clock(start + worst_k),
        "end_time": _clock(end),
        "expiry_day": on_expiry,
        "settled_at_expiry": round(payoff_at_expiry(legs, final_spot, lot_size), 2) if on_expiry and final_spot else None,
        "carried": False,
        "note": (f"Second by second from the recorded ticks: {len(pnls):,} seconds from {_clock(start)} to "
                 f"{_clock(end)}, {updates:,} price updates of the legs; each leg at its last update every second. "
                 + (f"The chart shows {len(path):,} of the seconds (the best and the worst exactly)." if size > 1 else "")),
    }


__all__ = ["POINTS", "chain_at", "days", "iv_percent", "replay"]
