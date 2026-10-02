"""The backtest engine.

How one day is played, from the stored minute bars (open, high, low, close,
IV) of the nearest weekly or monthly expiry, strikes ATM-10..+10, and the
index's own minute candles. A time is its first second, as StockMock and
Quantiply read it: "09:20" is the price at 09:20:00 - the open of the 09:20
minute - and that minute's high and low come after it.

1. **Entry.** At the entry time each leg takes the strike its ATM offset gives
   from the index then (the ATM is the strike nearest the index), at that
   strike's price then.
2. **Wait & Trade.** The reference is the strike's price at the entry time; the
   leg enters when the premium has moved the set % or points up or down from
   it - from the entry minute itself on - at the level.
3. **Range Breakout.** The range runs from the first tick of its start time to
   the first tick of its end time: the high and low of each leg's own premium
   (its strike fixed at the range start), or of the index. From the end time a
   premium leg enters at the level when the premium goes beyond the range high
   or low (chosen per leg); an index breakout enters each leg at the end of
   the minute the index broke, at the strike nearest the index then. With
   Wait & Trade as well, the range edge is its reference (e.g. range high
   + 10%). No break by the exit time: no trade.
4. **Stop-loss and target** per leg, in % of the entry price or points,
   checked on the high and low of every minute from the entry on - the entry
   minute too, as StockMock does; filled at the level. A minute touching both
   counts as the stop-loss - the cautious reading of a minute bar.
   **Fills** are at the level, as StockMock's are, even when a minute opened
   beyond it; with ``gap_fills`` an entry or exit is at that open instead
   (closer to what an order would have got).
5. **Overall stop-loss / target** in rupees. Checked at each minute's close
   (the default) - every open leg exits at that close; or, with
   ``mtm_on_close`` off, on each minute's high and low as well (the worst case
   for the stop-loss, the best for the target), every open leg then exiting
   where the position's MTM equals the level.
6. **Exit time** closes whatever is still open at the price then.
7. **Slippage**: every fill is moved against the trade by the set % - a buy
   fills that much higher, a sell that much lower, on entry and on exit.

A strike that leaves the stored ATM±10 window keeps its last price (the trade
is marked). P&L is points x lots x the lot size x the multiplier, after
slippage, before brokerage and taxes. The lot size is fixed for the run, or
follows a schedule (NSE and BSE have changed lot sizes over the years).

Days can be chosen by weekday or by days to expiry (DTE: 0 = the expiry day,
1 = the trading day before...), and by India VIX at that day's open. Trading
days are the days the index's daily candles were stored for, so an expiry a
holiday moved (a Wednesday instead of a Thursday) is the expiry day.

A **basket** runs several strategies over the same dates and adds their
daily P&L into one combined result (:func:`run_basket`).

**Margin is estimated**, because the exchange's SPAN files are not stored:
for sold options, the worst loss of the position when the index moves up to
±7% with IV ±4 points (Black-Scholes, at that day's entry IVs and days to
expiry), plus the 2% exposure margin on sold options' notional; plus the
premium paid for bought options. A position of bought options only needs its
premium. Brokers' figures differ.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from statistics import median
from typing import Any, Callable

from backend.market_data.history_store import IST, HistoryStore, ist_day
from backend.options.simulator import _is_trading_day, expiry_for
from backend.options.strategy import black_scholes

UNDERLYINGS = ("NIFTY", "SENSEX")
SERIES = ("WEEK", "MONTH")
MAX_YEARS = 6
MAX_LEGS = 6
MAX_SLIPPAGE_PCT = 5.0
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
#: The margin estimate's index moves and IV shifts (SPAN-style scenarios).
MARGIN_MOVES = tuple(m / 100 for m in (-7, -5.25, -3.5, -1.75, 0, 1.75, 3.5, 5.25, 7))
MARGIN_IV_SHIFTS = (-4.0, 0.0, 4.0)
EXPOSURE_PCT = 2.0


class SpecError(ValueError):
    """A backtest request that cannot be run as given."""


class Cancelled(Exception):
    """The run was stopped before the last day."""


def _time(value: Any, name: str) -> time:
    try:
        return value if isinstance(value, time) else time.fromisoformat(str(value))
    except ValueError:
        raise SpecError(f"{name} must be HH:MM") from None


def _positive(value: Any, name: str) -> float | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise SpecError(f"{name} must be a number") from None
    if number <= 0:
        raise SpecError(f"{name} must be more than 0")
    return number


@dataclass(slots=True)
class LegSpec:
    side: str
    option_type: str
    offset: int = 0
    lots: int = 1
    sl: float | None = None
    sl_kind: str = "pct"
    target: float | None = None
    target_kind: str = "pct"
    wait: float | None = None
    wait_kind: str = "pct"
    wait_dir: str = "up"
    #: With a Range Breakout: enter when the premium breaks the range "high" or "low".
    on: str = "high"

    @property
    def sign(self) -> int:
        return 1 if self.side == "BUY" else -1

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int) -> "LegSpec":
        name = f"leg {index + 1}"
        side = str(data.get("side", "")).upper()
        option_type = str(data.get("option_type", "")).upper()
        if side not in {"BUY", "SELL"}:
            raise SpecError(f"{name}: side is BUY or SELL")
        if option_type not in {"CE", "PE"}:
            raise SpecError(f"{name}: type is CE or PE")
        try:
            offset, lots = int(data.get("offset", 0)), int(data.get("lots", 1))
        except (TypeError, ValueError):
            raise SpecError(f"{name}: offset and lots are whole numbers") from None
        if not -10 <= offset <= 10:
            raise SpecError(f"{name}: the stored history has ATM-10 to ATM+10 only")
        if not 1 <= lots <= 100:
            raise SpecError(f"{name}: lots must be 1 to 100")
        default_on = "high" if side == "BUY" else "low"
        on = str(data.get("on") or default_on)
        if on == "any":  # an older form's value
            on = default_on
        kinds = {"pct", "points"}
        leg = cls(
            side=side, option_type=option_type, offset=offset, lots=lots,
            sl=_positive(data.get("sl"), f"{name} stop-loss"), sl_kind=str(data.get("sl_kind", "pct")),
            target=_positive(data.get("target"), f"{name} target"), target_kind=str(data.get("target_kind", "pct")),
            wait=_positive(data.get("wait"), f"{name} Wait & Trade"), wait_kind=str(data.get("wait_kind", "pct")),
            wait_dir=str(data.get("wait_dir", "up")), on=on,
        )
        if leg.sl_kind not in kinds or leg.target_kind not in kinds or leg.wait_kind not in kinds:
            raise SpecError(f"{name}: stop-loss, target and Wait & Trade are in pct or points")
        if leg.wait_dir not in {"up", "down"}:
            raise SpecError(f"{name}: Wait & Trade waits for the premium to go up or down")
        if leg.on not in {"high", "low"}:
            raise SpecError(f"{name}: a breakout leg enters on the premium's range high or low")
        return leg


@dataclass(slots=True)
class Breakout:
    start: time
    end: time
    #: The range of each leg's own "premium", or of the "underlying" index.
    on: str = "premium"


@dataclass(slots=True)
class Spec:
    underlying: str
    series: str
    start: date
    end: date
    entry: time
    exit: time
    legs: list[LegSpec]
    lot_size: int
    weekdays: frozenset[int] = frozenset({0, 1, 2, 3, 4})
    days: str = "all"  # all | expiry | non_expiry
    overall_sl: float | None = None
    overall_target: float | None = None
    breakout: Breakout | None = None
    slippage_pct: float = 0.0
    multiplier: int = 1
    #: [(last day it applies, lot)], the last one open-ended (None); empty = lot_size throughout.
    lot_schedule: tuple[tuple[date | None, int], ...] = ()
    #: Days to expiry to trade (0 = expiry day); None = by weekday.
    dte: frozenset[int] | None = None
    vix_min: float | None = None
    vix_max: float | None = None
    mtm_on_close: bool = True
    #: Fill at a minute's open when it opened past a level (StockMock fills at the level).
    gap_fills: bool = False

    def lot_for(self, day: date) -> int:
        for until, lot in self.lot_schedule:
            if until is None or day <= until:
                return lot
        return self.lot_size

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Spec":
        underlying = str(data.get("underlying", "NIFTY")).upper()
        series = str(data.get("series", "WEEK")).upper()
        if underlying not in UNDERLYINGS:
            raise SpecError(f"the backtest covers {', '.join(UNDERLYINGS)}")
        if series not in SERIES:
            raise SpecError("series is WEEK or MONTH")
        try:
            start, end = date.fromisoformat(str(data["start"])), date.fromisoformat(str(data["end"]))
        except (KeyError, ValueError):
            raise SpecError("start and end are dates, YYYY-MM-DD") from None
        if end < start:
            raise SpecError("the end date is before the start date")
        if (end - start).days > 366 * MAX_YEARS:
            raise SpecError(f"at most {MAX_YEARS} years per run")
        entry, exit_ = _time(data.get("entry", "09:20"), "entry"), _time(data.get("exit", "15:15"), "exit")
        if not time(9, 15) <= exit_ <= time(15, 30):
            raise SpecError("the exit time must be between 09:15 and 15:30")
        raw_legs = data.get("legs") or []
        if not 1 <= len(raw_legs) <= MAX_LEGS:
            raise SpecError(f"add 1 to {MAX_LEGS} legs")
        legs = [LegSpec.from_dict(leg, i) for i, leg in enumerate(raw_legs)]
        try:
            lot_size = int(data.get("lot_size") or 0)
        except (TypeError, ValueError):
            raise SpecError("lot size is a whole number") from None
        if not 1 <= lot_size <= 10000:
            raise SpecError("lot size must be 1 to 10000")
        weekdays = frozenset(int(d) for d in (data.get("weekdays") or [0, 1, 2, 3, 4]))
        if not weekdays or not weekdays <= set(range(7)):
            raise SpecError("weekdays are 0 (Monday) to 6")
        days = str(data.get("days", "all"))
        if days not in {"all", "expiry", "non_expiry"}:
            raise SpecError("days is all, expiry or non_expiry")
        try:
            slippage = float(data.get("slippage_pct") or 0)
        except (TypeError, ValueError):
            raise SpecError("slippage is a percentage") from None
        if not 0 <= slippage <= MAX_SLIPPAGE_PCT:
            raise SpecError(f"slippage must be 0 to {MAX_SLIPPAGE_PCT:g}%")
        try:
            multiplier = int(data.get("multiplier") or 1)
        except (TypeError, ValueError):
            raise SpecError("the multiplier is a whole number") from None
        if not 1 <= multiplier <= 50:
            raise SpecError("the multiplier must be 1 to 50")
        schedule = []
        for row in data.get("lot_schedule") or []:
            try:
                until = date.fromisoformat(str(row["until"])) if row.get("until") else None
                lot = int(row["lot"])
            except (KeyError, TypeError, ValueError):
                raise SpecError("each lot-size row has a date (YYYY-MM-DD, or none for 'after that') and a lot") from None
            if not 1 <= lot <= 10000:
                raise SpecError("a lot size must be 1 to 10000")
            schedule.append((until, lot))
        schedule.sort(key=lambda row: (row[0] is None, row[0] or date.max))
        if schedule and schedule[-1][0] is not None:
            schedule.append((None, lot_size))
        dte = None
        if str(data.get("day_mode", "day")) == "dte":
            try:
                dte = frozenset(int(d) for d in (data.get("dte") or []))
            except (TypeError, ValueError):
                raise SpecError("days to expiry are whole numbers") from None
            if not dte or not dte <= set(range(31)):
                raise SpecError("choose at least one day to expiry (0 = the expiry day)")

        def vix(name: str) -> float | None:
            value = data.get(name)
            if value in (None, ""):
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                raise SpecError("the VIX range is two numbers") from None

        vix_min, vix_max = vix("vix_min"), vix("vix_max")
        if vix_min is not None and vix_max is not None and vix_min > vix_max:
            raise SpecError("the VIX 'from' is above its 'to'")
        breakout = None
        if data.get("breakout"):
            raw = data["breakout"]
            breakout = Breakout(_time(raw.get("start", "09:15"), "range start"), _time(raw.get("end", "09:30"), "range end"),
                                str(raw.get("on") or "premium"))
            if not time(9, 15) <= breakout.start < breakout.end < exit_:
                raise SpecError("the range must start at 09:15 or later and end before the exit time")
            if breakout.on not in {"premium", "underlying"}:
                raise SpecError("a range breakout is on the premium or the underlying index")
        elif not time(9, 15) <= entry < exit_:
            raise SpecError("entry must be before exit, both between 09:15 and 15:30")
        return cls(
            underlying=underlying, series=series, start=start, end=end, entry=entry, exit=exit_, legs=legs,
            lot_size=lot_size, weekdays=weekdays, days=days,
            overall_sl=_positive(data.get("overall_sl"), "overall stop-loss"),
            overall_target=_positive(data.get("overall_target"), "overall target"),
            breakout=breakout, slippage_pct=slippage, multiplier=multiplier, lot_schedule=tuple(schedule),
            dte=dte, vix_min=vix_min, vix_max=vix_max, mtm_on_close=data.get("mtm_on_close", True) is not False,
            gap_fills=data.get("gap_fills") is True,
        )


# --------------------------------------------------------------------------- #
# one day
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class DayBars:
    """One stored day, indexed for the replay."""

    timeline: list[int]
    #: option type -> minute -> strike -> (open, high, low, close)
    bars: dict[str, dict[int, dict[float, tuple[float, float, float, float]]]]
    #: (offset, type) -> minute -> strike at that offset then
    strikes: dict[tuple[int, str], dict[int, float]]
    #: minute -> index level (from the option data)
    spot: dict[int, float]
    #: option type -> minute -> strike -> implied volatility (%)
    iv: dict[str, dict[int, dict[float, float]]]
    #: minute -> the index's own candle (open, high, low, close), when stored
    index: dict[int, tuple[float, float, float, float]] = None  # type: ignore[assignment]
    #: the gap between strikes (50 for NIFTY), from the stored strikes
    step: float | None = None


def day_bars(stored: dict[tuple[int, str], dict[str, list[Any]]], index_rows: Any = ()) -> DayBars:
    bars: dict[str, dict[int, dict[float, tuple[float, float, float, float]]]] = {
        "CE": defaultdict(dict), "PE": defaultdict(dict)}
    ivs: dict[str, dict[int, dict[float, float]]] = {"CE": defaultdict(dict), "PE": defaultdict(dict)}
    strikes: dict[tuple[int, str], dict[int, float]] = {}
    spot: dict[int, float] = {}
    for (offset, kind), data in stored.items():
        stamps = data.get("timestamp") or []
        columns = {name: data.get(name) or [] for name in ("open", "high", "low", "close", "strike", "spot", "iv")}

        def at(name: str, i: int) -> Any:
            values = columns[name]
            return values[i] if i < len(values) else None

        by_minute: dict[int, float] = {}
        for i, ts in enumerate(stamps):
            strike, close = at("strike", i), at("close", i)
            if ts is None or strike is None or close is None:
                continue
            high, low, opened = at("high", i), at("low", i), at("open", i)
            bars[kind][ts][strike] = (
                opened if opened is not None else close,
                max(high, close) if high is not None else close,
                min(low, close) if low is not None else close,
                close,
            )
            iv = at("iv", i)
            if iv:
                ivs[kind][ts][strike] = iv
            by_minute[ts] = strike
            level = at("spot", i)
            if level is not None and (offset == 0 or ts not in spot):
                spot[ts] = level
        strikes[(offset, kind)] = by_minute
    timeline = sorted(set(strikes.get((0, "CE"), {})) | set(strikes.get((0, "PE"), {})))
    step = None
    for kind in ("CE", "PE"):
        if timeline and bars[kind].get(timeline[0]):
            levels = sorted(bars[kind][timeline[0]])
            gaps = [b - a for a, b in zip(levels, levels[1:]) if b - a > 0]
            if gaps:
                step = min(gaps)
                break
    index = {}
    for row in index_rows or ():
        if row["close"] is not None:
            close = float(row["close"])
            index[int(row["ts"])] = tuple(float(row[k]) if row[k] is not None else close
                                          for k in ("open", "high", "low")) + (close,)
    return DayBars(timeline=timeline, bars=bars, strikes=strikes, spot=spot, iv=ivs, index=index, step=step)


def _epoch(day: date, at: time) -> int:
    return int(datetime.combine(day, at, tzinfo=IST).timestamp())


def _clock(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M")


def _level(price: float, amount: float, kind: str, up: bool) -> float:
    move = price * amount / 100 if kind == "pct" else amount
    return max(0.05, price + move if up else price - move)


@dataclass(slots=True)
class LegState:
    spec: LegSpec
    slip: float = 0.0
    status: str = "pending"   # waiting | open | closed | skipped
    strike: float | None = None
    #: What a waiting leg watches for: the premium going above ("up") or below ("down") this level.
    trigger: float | None = None
    trigger_up: bool = True
    #: A range breakout must go beyond its edge; Wait & Trade enters on touching its level.
    strict: bool = False
    #: Waiting for the index (not the premium) to break its range.
    on_index: bool = False
    #: Minute index from which the leg is watched (its trigger, or its stop-loss and target once in).
    watch_index: int = 0
    #: Minute index from which a stop-loss or target fills at the open when the minute opened past it.
    gap_from: int = 0
    range_high: float | None = None
    range_low: float | None = None
    #: Market prices (before slippage) - stop-loss and target are set from these.
    entry_market: float | None = None
    exit_market: float | None = None
    entry_ts: int | None = None
    exit_ts: int | None = None
    entry_iv: float | None = None
    reason: str = ""
    last: float | None = None
    carried: bool = False

    @property
    def entry(self) -> float | None:
        """The fill after slippage: a buy pays more, a sell gets less."""
        if self.entry_market is None:
            return None
        return self.entry_market * (1 + self.spec.sign * self.slip)

    @property
    def exit(self) -> float | None:
        if self.exit_market is None:
            return None
        return self.exit_market * (1 - self.spec.sign * self.slip)

    def pnl_points(self) -> float:
        if self.entry is None:
            return 0.0
        price = self.exit if self.exit is not None else (self.last if self.last is not None else self.entry_market)
        return self.spec.sign * (price - self.entry) * self.spec.lots

    def slippage_points(self) -> float:
        if self.entry_market is None:
            return 0.0
        exit_market = self.exit_market if self.exit_market is not None else self.last
        return (self.entry_market + (exit_market or 0)) * self.slip * self.spec.lots

    def to_dict(self) -> dict[str, Any]:
        r2 = lambda v: None if v is None else round(v, 2)  # noqa: E731
        return {
            "side": self.spec.side, "option_type": self.spec.option_type, "offset": self.spec.offset,
            "lots": self.spec.lots, "strike": self.strike, "entry": r2(self.entry), "exit": r2(self.exit),
            "entry_time": _clock(self.entry_ts) if self.entry_ts else None,
            "exit_time": _clock(self.exit_ts) if self.exit_ts else None,
            "range": [r2(self.range_low), r2(self.range_high)] if self.range_high is not None else None,
            "reason": self.reason, "points": round(self.pnl_points(), 2), "carried": self.carried,
        }


def estimate_margin(states: list[LegState], spot: float | None, years: float, lot_size: int) -> float | None:
    """The SPAN-style estimate for the legs as entered (see the module notes)."""
    entered = [s for s in states if s.entry_market is not None and s.strike is not None]
    if not entered or not spot:
        return None
    premium_paid = sum(s.entry_market * s.spec.lots * lot_size for s in entered if s.spec.sign > 0)
    shorts = [s for s in entered if s.spec.sign < 0]
    if not shorts:
        return premium_paid
    t = max(years, 1 / (365 * 24))

    def value(level: float, shift: float) -> float:
        total = 0.0
        for s in entered:
            iv = max(1.0, (s.entry_iv or 15.0) + shift)
            total += s.spec.sign * black_scholes(s.spec.option_type, level, s.strike, t, iv) * s.spec.lots * lot_size
        return total

    base = value(spot, 0.0)
    worst = max(base - value(spot * (1 + move), shift) for move in MARGIN_MOVES for shift in MARGIN_IV_SHIFTS)
    exposure = sum(spot * s.spec.lots * lot_size for s in shorts) * EXPOSURE_PCT / 100
    return max(0.0, worst) + exposure + premium_paid


def _atm(spot: float, step: float) -> float:
    """The strike nearest the index (half-way rounds up)."""
    return math.floor(spot / step + 0.5) * step


def _price_at(bars: DayBars, kind: str, strike: float | None, ts: int) -> float | None:
    """A strike's price at the instant ``ts``: the open of the minute starting
    then, or else the last close before it that day."""
    if strike is None:
        return None
    bar = bars.bars[kind].get(ts, {}).get(strike)
    if bar is not None:
        return bar[0]
    for i in range(bisect_left(bars.timeline, ts) - 1, -1, -1):
        bar = bars.bars[kind].get(bars.timeline[i], {}).get(strike)
        if bar is not None:
            return bar[3]
    return None


def _spot_at(bars: DayBars, ts: int) -> float | None:
    """The index at the instant ``ts``: the open of its minute candle, or the
    option data's index level of the minute before (or of this one)."""
    candle = (bars.index or {}).get(ts)
    if candle is not None:
        return candle[0]
    i = bisect_left(bars.timeline, ts)
    for j in (i - 1, i):
        if 0 <= j < len(bars.timeline) and bars.timeline[j] in bars.spot:
            return bars.spot[bars.timeline[j]]
    return None


def _spot_bar(bars: DayBars, ts: int) -> tuple[float, float, float, float] | None:
    """The index's minute: its candle, or the option data's level for all four."""
    candle = (bars.index or {}).get(ts)
    if candle is not None:
        return candle
    level = bars.spot.get(ts)
    return None if level is None else (level, level, level, level)


def _strike_at(bars: DayBars, kind: str, offset: int, ts: int, spot: float | None,
               at_close: bool = False) -> float | None:
    """The strike ``offset`` steps from the ATM of ``spot``, if it is stored then
    (at the instant ``ts``, or for the minute ``ts`` with ``at_close``); else the
    strike stored at that offset."""
    if spot is not None and bars.step:
        strike = _atm(spot, bars.step) + offset * bars.step
        if bars.bars[kind].get(ts, {}).get(strike) is not None or (
                not at_close and _price_at(bars, kind, strike, ts) is not None):
            return strike
    labels = bars.strikes.get((offset, kind), {})
    i = bisect_left(bars.timeline, ts)
    return labels.get(bars.timeline[i]) if i < len(bars.timeline) else None


def _broke(high: float, low: float, level: float, up: bool, strict: bool) -> bool:
    if up:
        return high > level if strict else high >= level
    return low < level if strict else low <= level


def play_day(store: HistoryStore, spec: Spec, day: date, bars: DayBars, calendar=None) -> dict[str, Any]:
    """One day of the strategy: what was traded, when it exited and why."""
    base = {"date": day.isoformat(), "weekday": WEEKDAY_NAMES[day.weekday()]}
    timeline = bars.timeline
    start_at = _epoch(day, spec.breakout.start if spec.breakout else spec.entry)
    stop_at = _epoch(day, spec.exit)
    i0 = bisect_left(timeline, start_at)
    end = bisect_left(timeline, stop_at)  # the minutes before the exit time are watched
    if i0 >= len(timeline) or timeline[i0] - start_at > 300 or end <= i0:
        return {**base, "traded": False, "reason": "no stored prices at the entry time"}
    range_end_at = _epoch(day, spec.breakout.end) if spec.breakout else start_at
    watch_from = bisect_left(timeline, range_end_at)
    slip = spec.slippage_pct / 100
    spot0 = _spot_at(bars, start_at)

    def edge_trigger(state: LegState, high: float, low: float) -> None:
        """The level a breakout leg waits for: its range edge, or Wait & Trade from that edge."""
        leg = state.spec
        state.range_high, state.range_low = high, low
        edge = high if leg.on == "high" else low
        if leg.wait:
            state.trigger_up = leg.wait_dir == "up"
            state.trigger = _level(edge, leg.wait, leg.wait_kind, state.trigger_up)
        else:
            state.trigger_up, state.trigger, state.strict = leg.on == "high", edge, True
        state.status, state.watch_index = "waiting", watch_from

    index_range = None
    if spec.breakout and spec.breakout.on == "underlying":
        candles = [c for c in (_spot_bar(bars, ts) for ts in timeline[i0:watch_from]) if c is not None]
        if candles:
            highs, lows = [c[1] for c in candles], [c[2] for c in candles]
            tick = bars.index.get(range_end_at)
            if tick is not None:  # the range runs to the first tick of its end time
                highs.append(tick[0])
                lows.append(tick[0])
            index_range = (max(highs), min(lows))

    states = []
    for leg in spec.legs:
        state = LegState(spec=leg, slip=slip)
        states.append(state)
        if spec.breakout and spec.breakout.on == "underlying":
            if index_range is None or watch_from >= end:
                state.status, state.reason = "skipped", "no index prices in the range"
            else:
                state.on_index = True
                edge_trigger(state, *index_range)
            continue
        strike = _strike_at(bars, leg.option_type, leg.offset, start_at, spot0)
        price = _price_at(bars, leg.option_type, strike, start_at) if strike is not None else None
        if price is None:
            state.status, state.reason = "skipped", "no price for this strike at the start"
            continue
        state.strike, state.last = strike, price
        if spec.breakout:
            # The premium's own range, from the first tick of the start time to the first of the end time.
            inside = [b for b in (bars.bars[leg.option_type].get(ts, {}).get(strike) for ts in timeline[i0:watch_from])
                      if b is not None]
            if not inside or watch_from >= end:
                state.status, state.reason = "skipped", "no prices in the range"
                continue
            highs, lows = [b[1] for b in inside], [b[2] for b in inside]
            tick = bars.bars[leg.option_type].get(range_end_at, {}).get(strike)
            if tick is not None:
                highs.append(tick[0])
                lows.append(tick[0])
            edge_trigger(state, max(highs), min(lows))
        elif leg.wait:
            # Wait & Trade from the strike's price at the entry time, watched from that minute on.
            state.status, state.watch_index = "waiting", i0
            state.trigger_up = leg.wait_dir == "up"
            state.trigger = _level(price, leg.wait, leg.wait_kind, state.trigger_up)
        else:
            state.status, state.entry_market, state.entry_ts = "open", price, start_at
            state.watch_index, state.gap_from = i0, i0 + 1
            state.entry_iv = bars.iv[leg.option_type].get(timeline[i0], {}).get(strike)
    if all(s.status == "skipped" for s in states):
        return {**base, "traded": False, "reason": "; ".join(sorted({s.reason for s in states}))}

    lot = spec.lot_for(day) * spec.multiplier
    best = worst = 0.0
    overall = ""
    for j in range(i0, end):
        ts = timeline[j]
        for state in states:
            leg = state.spec
            if state.status == "waiting":
                if j < state.watch_index:
                    continue
                if state.on_index:
                    candle = _spot_bar(bars, ts)
                    if candle is None or not _broke(candle[1], candle[2], state.trigger, state.trigger_up, state.strict):
                        continue
                    # Entered at the end of this minute: the strike by the index then, at its close.
                    strike = _strike_at(bars, leg.option_type, leg.offset, ts, candle[3], at_close=True)
                    bar = bars.bars[leg.option_type].get(ts, {}).get(strike) if strike is not None else None
                    if bar is None:
                        state.status, state.reason = "skipped", "no price for the strike at the breakout"
                        continue
                    state.strike, state.status, state.entry_market, state.entry_ts = strike, "open", bar[3], ts
                    state.watch_index = state.gap_from = j + 1
                    state.entry_iv = bars.iv[leg.option_type].get(ts, {}).get(strike)
                    state.last = bar[3]
                    continue
                bar = bars.bars[leg.option_type].get(ts, {}).get(state.strike)
                if bar is None:
                    continue
                opened, high, low, close = bar
                if not _broke(high, low, state.trigger, state.trigger_up, state.strict):
                    state.last = close
                    continue
                level, up = state.trigger, state.trigger_up
                past = spec.gap_fills and (opened > level if up else opened < level)
                state.status, state.entry_market, state.entry_ts = "open", opened if past else level, ts
                # Stop-loss and target count from this minute on (the rest of it came after the entry).
                state.watch_index, state.gap_from = j, j + 1
                state.entry_iv = bars.iv[leg.option_type].get(ts, {}).get(state.strike)
            if state.status != "open":
                continue
            bar = bars.bars[leg.option_type].get(ts, {}).get(state.strike)
            if bar is None:
                state.carried = True
                continue
            opened, high, low, close = bar
            if j >= state.watch_index:
                buying = leg.sign > 0
                gaps = spec.gap_fills and j >= state.gap_from
                if leg.sl:
                    sl = _level(state.entry_market, leg.sl, leg.sl_kind, up=not buying)
                    if (buying and low <= sl) or (not buying and high >= sl):
                        gapped = gaps and ((buying and opened <= sl) or (not buying and opened >= sl))
                        state.status, state.exit_market, state.exit_ts, state.reason = "closed", opened if gapped else sl, ts, "Stop-loss"
                        continue
                if leg.target:
                    tgt = _level(state.entry_market, leg.target, leg.target_kind, up=buying)
                    if (buying and high >= tgt) or (not buying and low <= tgt):
                        gapped = gaps and ((buying and opened >= tgt) or (not buying and opened <= tgt))
                        state.status, state.exit_market, state.exit_ts, state.reason = "closed", opened if gapped else tgt, ts, "Target"
                        continue
            state.last = close
        mtm = sum(s.pnl_points() for s in states) * lot
        best, worst = max(best, mtm), min(worst, mtm)
        exits = {id(s): s.last for s in states if s.status == "open"}
        hit = ("Overall stop-loss" if spec.overall_sl and mtm <= -spec.overall_sl
               else "Overall target" if spec.overall_target and mtm >= spec.overall_target else "")
        if not hit and not spec.mtm_on_close and (spec.overall_sl or spec.overall_target):
            # Within the minute: the worst case (each open leg at its adverse
            # extreme) for the stop-loss, the best case for the target; exits
            # are where the MTM equals the level, between close and extreme.
            moving = [s for s in states if s.status == "open" and j >= s.watch_index
                      and bars.bars[s.spec.option_type].get(ts, {}).get(s.strike) is not None]

            def extreme(s: LegState, adverse: bool) -> float:
                _, high, low, _ = bars.bars[s.spec.option_type][ts][s.strike]
                return (low if s.spec.sign > 0 else high) if adverse else (high if s.spec.sign > 0 else low)

            for level, adverse, label in ((-(spec.overall_sl or 0), True, "Overall stop-loss"),
                                          (spec.overall_target or 0, False, "Overall target")):
                if not level:
                    continue
                far = mtm + sum(s.spec.sign * (extreme(s, adverse) - s.last) * s.spec.lots for s in moving) * lot
                if (adverse and far <= level) or (not adverse and far >= level):
                    f = (level - mtm) / (far - mtm) if far != mtm else 0.0
                    for s in moving:
                        exits[id(s)] = s.last + f * (extreme(s, adverse) - s.last)
                    hit = label
                    break
        if hit:
            for s in states:
                if s.status == "open":
                    s.status, s.exit_market, s.exit_ts, s.reason = "closed", exits[id(s)], ts, hit
                elif s.status == "waiting":
                    s.status, s.reason = "skipped", "not entered before the overall exit"
            overall = hit
            break
    for s in states:
        if s.status == "open":
            # The exit time's first tick: that minute's open, or the last close before it.
            price = _price_at(bars, s.spec.option_type, s.strike, stop_at)
            s.status, s.exit_ts, s.reason = "closed", stop_at, "Exit time"
            s.exit_market = price if price is not None else s.last
            s.last = s.exit_market
        elif s.status == "waiting":
            s.status = "skipped"
            s.reason = "no range break before the exit time" if spec.breakout else "Wait & Trade level not reached"
    entered = [s for s in states if s.entry_market is not None]
    if not entered:
        return {**base, "traded": False, "reason": "; ".join(sorted({s.reason for s in states}))}
    first_entry = min(s.entry_ts for s in entered)
    expiry = expiry_for(spec.underlying, spec.series, day, calendar)
    years = (datetime.combine(expiry, time(15, 30), tzinfo=IST).timestamp() - first_entry) / (365 * 86400)
    points = sum(s.pnl_points() for s in states)
    return {
        **base,
        "traded": True,
        "lot": lot,
        "entry_time": _clock(first_entry),
        "exit_time": _clock(max(s.exit_ts for s in entered)),
        "points": round(points, 2),
        "pnl": round(points * lot, 2),
        "slippage": round(sum(s.slippage_points() for s in entered) * lot, 2),
        "margin": round(m, 0) if (m := estimate_margin(entered, _spot_at(bars, first_entry), years, lot)) is not None else None,
        "best": round(best, 2),
        "worst": round(worst, 2),
        "exit_reason": overall or ", ".join(sorted({s.reason for s in entered})),
        "carried": any(s.carried for s in entered),
        "legs": [s.to_dict() for s in states],
    }


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #

class StoredCalendar:
    """Trading days as the stored daily index candles record them - a holiday
    has none, so an expiry a holiday moved lands on the day it really was -
    and the exchange calendar (or weekdays) outside the stored years."""

    def __init__(self, days: set[date], fallback=None) -> None:
        self.days = days
        self.first, self.last = min(days), max(days)
        self.fallback = fallback

    def is_trading_day(self, day: date) -> bool:
        if self.first <= day <= self.last:
            return day in self.days
        return _is_trading_day(day, self.fallback)


def stored_calendar(store: HistoryStore, underlying: str, calendar=None):
    """A :class:`StoredCalendar` from the index's daily candles; ``calendar`` when none are stored."""
    if isinstance(calendar, StoredCalendar):
        return calendar
    days = {date.fromisoformat(ist_day(row["ts"])) for row in store.candles(underlying, "1d", 0, 2**31)}
    return StoredCalendar(days, calendar) if days else calendar


def days_to_expiry(day: date, expiry: date, calendar=None) -> int:
    """Trading days after ``day`` up to the expiry: 0 on the expiry day itself."""
    count, cursor = 0, day
    while cursor < expiry:
        cursor = date.fromordinal(cursor.toordinal() + 1)
        count += _is_trading_day(cursor, calendar)
    return count


def vix_by_day(store: HistoryStore) -> dict[str, float]:
    """India VIX as a day began: its open, or the previous close when no open is stored."""
    out: dict[str, float] = {}
    previous = None
    for row in store.candles("INDIAVIX", "1d", 0, 2**31):
        level = row["open"] if row["open"] else previous
        if level:
            out[ist_day(row["ts"])] = float(level)
        previous = row["close"] or previous
    return out


def _days(store: HistoryStore, spec: Spec, calendar=None) -> tuple[list[date], dict[str, int]]:
    """The days the strategy trades, and how many others the filters left out."""
    out = []
    left_out: dict[str, int] = defaultdict(int)
    vix = vix_by_day(store) if spec.vix_min is not None or spec.vix_max is not None else {}
    for text in store.option_days_available(spec.underlying, spec.series):
        day = date.fromisoformat(text)
        if not spec.start <= day <= spec.end:
            continue
        if spec.dte is not None:
            dte = days_to_expiry(day, expiry_for(spec.underlying, spec.series, day, calendar), calendar)
            if dte not in spec.dte:
                continue
        else:
            if day.weekday() not in spec.weekdays:
                continue
            if spec.days != "all":
                is_expiry = expiry_for(spec.underlying, spec.series, day, calendar) == day
                if (spec.days == "expiry") != is_expiry:
                    continue
        if vix:
            level = vix.get(text)
            if level is None:
                left_out["no India VIX stored for the day"] += 1
                continue
            if (spec.vix_min is not None and level < spec.vix_min) or (spec.vix_max is not None and level > spec.vix_max):
                left_out["India VIX outside the range"] += 1
                continue
        out.append(day)
    return out, dict(left_out)


def _round(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


def _summary(trades: list[dict[str, Any]], *, margin: float | None = None, years: float | None = None) -> dict[str, Any]:
    """The run's figures. ``margin`` (an estimate) is what the % figures are
    measured against; ``years`` (the range) turns the profit into a yearly one."""
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    curve = []
    streak = longest_win = longest_loss = 0
    # values[0] is the start (nothing made yet); values[i] is after trade i.
    values = [0.0]
    for t in trades:
        values.append(values[-1] + t["pnl"])
        curve.append({"date": t["date"], "equity": round(values[-1], 2)})
        if t["pnl"] > 0:
            streak = streak + 1 if streak > 0 else 1
            longest_win = max(longest_win, streak)
        elif t["pnl"] < 0:
            streak = streak - 1 if streak < 0 else -1
            longest_loss = max(longest_loss, -streak)
        else:
            streak = 0
    # The worst fall from a peak: how deep, the trading days from that peak to
    # the bottom, and from the bottom until the peak was regained (None: not yet).
    peak_i, drawdown, dd_peak, dd_trough = 0, 0.0, None, None
    for i, value in enumerate(values):
        if value > values[peak_i]:
            peak_i = i
        if values[peak_i] - value > drawdown:
            drawdown, dd_peak, dd_trough = values[peak_i] - value, peak_i, i
    drawdown_days = recovery_days = None
    if dd_trough is not None:
        drawdown_days = dd_trough - dd_peak
        recovery_days = next((k - dd_trough for k in range(dd_trough + 1, len(values))
                              if values[k] >= values[dd_peak]), None)
    months: dict[str, float] = defaultdict(float)
    for t in trades:
        months[t["date"][:7]] += t["pnl"]
    total = sum(pnls)
    win_rate = len(wins) / len(trades) if trades else None
    average_win = sum(wins) / len(wins) if wins else None
    average_loss = sum(losses) / len(losses) if losses else None
    expectancy = None
    if trades:
        expectancy = (win_rate or 0) * (average_win or 0) + (len(losses) / len(trades)) * (average_loss or 0)
    yearly = total / years if years else None
    return {
        "days_traded": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": _round(win_rate * 100, 1) if win_rate is not None else None,
        "total_pnl": _round(total),
        "average_pnl": _round(total / len(pnls)) if pnls else None,
        "average_month": _round(sum(months.values()) / len(months)) if months else None,
        "months": len(months),
        "best_month": _round(max(months.values())) if months else None,
        "worst_month": _round(min(months.values())) if months else None,
        "average_win": _round(average_win),
        "average_loss": _round(average_loss),
        "best_day": max(trades, key=lambda t: t["pnl"])["date"] if trades else None,
        "best_pnl": _round(max(pnls)) if pnls else None,
        "worst_day": min(trades, key=lambda t: t["pnl"])["date"] if trades else None,
        "worst_pnl": _round(min(pnls)) if pnls else None,
        "profit_factor": _round(sum(wins) / -sum(losses)) if losses else None,
        "expectancy": _round(expectancy),
        "expectancy_ratio": _round(expectancy / -average_loss) if expectancy is not None and average_loss else None,
        "max_drawdown": _round(drawdown),
        "max_drawdown_pct": _round(drawdown / margin * 100, 1) if margin else None,
        # The peak is the last day before the fall (or the start); the bottom is a trading day.
        "drawdown_from": (trades[dd_peak - 1]["date"] if dd_peak else "start") if drawdown else None,
        "drawdown_to": trades[dd_trough - 1]["date"] if drawdown else None,
        "drawdown_days": drawdown_days if drawdown else 0,
        "recovery_days": recovery_days if drawdown else 0,
        "recovered": bool(recovery_days is not None) if drawdown else True,
        "yearly_pnl": _round(yearly),
        "return_to_mdd": _round(yearly / drawdown) if yearly is not None and drawdown else None,
        "return_on_margin_pct": _round(total / margin * 100, 1) if margin else None,
        "longest_win_streak": longest_win,
        "longest_loss_streak": longest_loss,
        "equity_curve": curve,
    }


def _grouped(trades: list[dict[str, Any]], key) -> list[dict[str, Any]]:
    groups: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        groups[key(t)].append(t["pnl"])
    return [
        {"key": k, "days": len(v), "pnl": round(sum(v), 2), "win_rate": round(sum(1 for p in v if p > 0) / len(v) * 100, 1)}
        for k, v in sorted(groups.items())
    ]


def run(store: HistoryStore, spec: Spec, calendar=None,
        progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
    """Play every day in the range. ``progress(done, total)`` is called after
    each day; returning True stops the run (:class:`Cancelled`)."""
    calendar = stored_calendar(store, spec.underlying, calendar)
    days, filtered = _days(store, spec, calendar)
    trades: list[dict[str, Any]] = []
    skipped: dict[str, int] = defaultdict(int)
    # Only the option types the legs trade (their ATM series also give the
    # day's minutes and the index level): a calls-only run reads half.
    kinds = {leg.option_type for leg in spec.legs}
    for done, day in enumerate(days, start=1):
        stored = store.option_day(underlying=spec.underlying, expiry_flag=spec.series, expiry_code=1,
                                  day=day.isoformat(), option_types=kinds)
        index = store.candles(spec.underlying, "1m", _epoch(day, time(9, 0)), _epoch(day, time(16, 0)))
        result = play_day(store, spec, day, day_bars(stored, index), calendar)
        if progress is not None and progress(done, len(days)):
            raise Cancelled()
        if result["traded"]:
            trades.append(result)
        else:
            skipped[result["reason"]] += 1
    margins = [t["margin"] for t in trades if t.get("margin")]
    margin = median(margins) if margins else None
    years = max((spec.end - spec.start).days + 1, 1) / 365.25
    summary = _summary(trades, margin=margin, years=years)
    return {
        "underlying": spec.underlying,
        "series": spec.series,
        "start": spec.start.isoformat(),
        "end": spec.end.isoformat(),
        "lot_size": spec.lot_size,
        "lot_schedule": [{"until": until.isoformat() if until else None, "lot": lot} for until, lot in spec.lot_schedule],
        "multiplier": spec.multiplier,
        "slippage_pct": spec.slippage_pct,
        "days_in_range": len(days),
        "filtered_out": filtered,
        "not_traded": dict(skipped),
        "margin": _round(margin, 0),
        "margin_max": _round(max(margins), 0) if margins else None,
        "slippage_cost": _round(sum(t["slippage"] for t in trades)),
        **summary,
        "by_year": _grouped(trades, lambda t: t["date"][:4]),
        "by_month": _grouped(trades, lambda t: t["date"][:7]),
        "by_weekday": _grouped(trades, lambda t: f"{date.fromisoformat(t['date']).weekday()}-{t['weekday']}"),
        "trades": list(reversed(trades)),
        "note": (
            "From stored minute prices of the nearest weekly or monthly expiry (strikes ATM-10..+10). A time is "
            "its first second (09:20 = the 09:20 minute's open); the ATM is the strike nearest the index then. "
            "Wait & Trade from the price at the entry time; range breaks, stop-loss, target and Wait & Trade fill "
            + ("at their level, or at the open of a minute that opened past it" if spec.gap_fills else "at their level")
            + "; stop-loss and target watched from the entry minute on; a minute touching both counts as the "
            "stop-loss. "
            f"Slippage {spec.slippage_pct:g}% on every fill. "
            + (f"Lot sizes follow the schedule given; x{spec.multiplier}. " if spec.lot_schedule
               else f"One lot size ({spec.lot_size}) for the whole run; x{spec.multiplier}. ")
            + "Before brokerage and taxes. Margin is an estimate (index ±7%, IV ±4 points, plus 2% exposure on "
            "sold options and the premium of bought ones) - the % figures are measured against the median day's "
            "estimate. What would have happened - not a forecast."
        ),
    }


def run_basket(store: HistoryStore, strategies: list[tuple[str, str, Spec]], calendar=None,
               progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
    """Run each (id, name, spec) and add their daily P&L into one combined result.

    ``progress`` sees the days of all strategies together. The combined
    margin is the sum of the strategies' (median-day) margins; a day counts
    once, with every strategy's P&L that day added up.
    """
    counted = [len(_days(store, spec, stored_calendar(store, spec.underlying, calendar))[0]) for _, _, spec in strategies]
    total = sum(counted)
    done_before = 0
    results = []
    for (strategy_id, name, spec), size in zip(strategies, counted):
        offset = done_before

        def step(done: int, _total: int, offset: int = offset) -> bool | None:
            return progress(offset + done, total) if progress is not None else None

        result = run(store, spec, calendar, progress=step)
        results.append({"id": strategy_id, "name": name, "result": result})
        done_before += size
    by_date: dict[str, dict[str, Any]] = {}
    for item in results:
        for trade in item["result"]["trades"]:
            day = by_date.setdefault(trade["date"], {"date": trade["date"], "weekday": trade["weekday"], "pnl": 0.0,
                                                     "strategies": []})
            day["pnl"] += trade["pnl"]
            day["strategies"].append({"id": item["id"], "name": item["name"], "pnl": trade["pnl"],
                                      "exit_reason": trade["exit_reason"]})
    days = [by_date[d] for d in sorted(by_date)]
    for day in days:
        day["pnl"] = round(day["pnl"], 2)
    margin = sum(item["result"]["margin"] or 0 for item in results) or None
    starts = [spec.start for _, _, spec in strategies]
    ends = [spec.end for _, _, spec in strategies]
    years = max((max(ends) - min(starts)).days + 1, 1) / 365.25 if strategies else None
    combined = {
        "margin": _round(margin, 0),
        "slippage_cost": _round(sum(item["result"]["slippage_cost"] or 0 for item in results)),
        **_summary(days, margin=margin, years=years),
        "by_year": _grouped(days, lambda t: t["date"][:4]),
        "by_month": _grouped(days, lambda t: t["date"][:7]),
        "by_weekday": _grouped(days, lambda t: f"{date.fromisoformat(t['date']).weekday()}-{t['weekday']}"),
        "days": list(reversed(days)),
    }
    return {"strategies": results, "combined": combined}


__all__ = ["Breakout", "Cancelled", "LegSpec", "Spec", "SpecError", "StoredCalendar", "day_bars", "days_to_expiry",
           "estimate_margin", "play_day", "run", "run_basket", "stored_calendar", "vix_by_day", "UNDERLYINGS", "SERIES"]
