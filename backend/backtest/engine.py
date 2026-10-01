"""The backtest engine.

How one day is played, from the stored minute bars (open, high, low, close)
of the nearest weekly or monthly expiry, strikes ATM-10..+10:

1. **Entry.** At the entry time - or, with a Range Breakout, at the first
   minute after the range whose index high breaks above the range high (or
   low below the range low) - each leg takes the strike that was at its ATM
   offset in that minute, at that minute's close. A Range Breakout leg can be
   limited to the high or the low break.
2. **Wait & Trade.** A leg with it waits until its own premium has moved the
   set % or points up or down from that price, and enters at the level (at
   the open, if the minute opened beyond it). Not reached by exit time: no
   trade for that leg.
3. **Stop-loss and target** per leg, in % of the entry price or points,
   checked on each later minute's high and low; filled at the level (or the
   open, past a gap). When one minute touches both, the stop-loss is assumed
   first - the cautious reading of a minute bar.
4. **Overall stop-loss / target** in rupees on the whole position, checked at
   each minute's close; when hit, every open leg exits at that close.
5. **Exit time** closes whatever is still open.

A strike that leaves the stored ATM±10 window keeps its last price (the day
is marked). P&L is in points x lots x the lot size given, before brokerage,
taxes and slippage; lot sizes have changed over the years, so the rupee
figures use the one chosen for the whole run.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from backend.market_data.history_store import IST, HistoryStore
from backend.options.simulator import expiry_for

UNDERLYINGS = ("NIFTY", "SENSEX")
SERIES = ("WEEK", "MONTH")
MAX_YEARS = 6
MAX_LEGS = 6
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class SpecError(ValueError):
    """A backtest request that cannot be run as given."""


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
    on: str = "any"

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
        kinds = {"pct", "points"}
        leg = cls(
            side=side, option_type=option_type, offset=offset, lots=lots,
            sl=_positive(data.get("sl"), f"{name} stop-loss"), sl_kind=str(data.get("sl_kind", "pct")),
            target=_positive(data.get("target"), f"{name} target"), target_kind=str(data.get("target_kind", "pct")),
            wait=_positive(data.get("wait"), f"{name} Wait & Trade"), wait_kind=str(data.get("wait_kind", "pct")),
            wait_dir=str(data.get("wait_dir", "up")), on=str(data.get("on", "any")),
        )
        if leg.sl_kind not in kinds or leg.target_kind not in kinds or leg.wait_kind not in kinds:
            raise SpecError(f"{name}: stop-loss, target and Wait & Trade are in pct or points")
        if leg.wait_dir not in {"up", "down"}:
            raise SpecError(f"{name}: Wait & Trade waits for the premium to go up or down")
        if leg.on not in {"any", "high", "low"}:
            raise SpecError(f"{name}: a breakout leg enters on any, high or low")
        if leg.sl_kind == "pct" and leg.sl and leg.sign < 0 and leg.sl > 1000:
            raise SpecError(f"{name}: stop-loss above 1000% is not a stop-loss")
        return leg


@dataclass(slots=True)
class Breakout:
    start: time
    end: time
    side: str = "either"  # high | low | either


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
        if not time(9, 15) <= entry < exit_ <= time(15, 30):
            raise SpecError("entry must be before exit, both between 09:15 and 15:30")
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
        breakout = None
        if data.get("breakout"):
            raw = data["breakout"]
            breakout = Breakout(_time(raw.get("start", "09:15"), "range start"), _time(raw.get("end", "09:30"), "range end"),
                                str(raw.get("side", "either")))
            if breakout.side not in {"high", "low", "either"}:
                raise SpecError("the breakout side is high, low or either")
            if not time(9, 15) <= breakout.start < breakout.end < exit_:
                raise SpecError("the range must start at 09:15 or later and end before the exit time")
        return cls(
            underlying=underlying, series=series, start=start, end=end, entry=entry, exit=exit_, legs=legs,
            lot_size=lot_size, weekdays=weekdays, days=days,
            overall_sl=_positive(data.get("overall_sl"), "overall stop-loss"),
            overall_target=_positive(data.get("overall_target"), "overall target"),
            breakout=breakout,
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


def day_bars(stored: dict[tuple[int, str], dict[str, list[Any]]]) -> DayBars:
    bars: dict[str, dict[int, dict[float, tuple[float, float, float, float]]]] = {
        "CE": defaultdict(dict), "PE": defaultdict(dict)}
    strikes: dict[tuple[int, str], dict[int, float]] = {}
    spot: dict[int, float] = {}
    for (offset, kind), data in stored.items():
        stamps = data.get("timestamp") or []
        columns = {name: data.get(name) or [] for name in ("open", "high", "low", "close", "strike", "spot")}

        def at(name: str, i: int) -> Any:
            values = columns[name]
            return values[i] if i < len(values) else None

        by_minute: dict[int, float] = {}
        for i, ts in enumerate(stamps):
            strike, close = at("strike", i), at("close", i)
            if ts is None or strike is None or close is None:
                continue
            high = at("high", i)
            low = at("low", i)
            opened = at("open", i)
            bars[kind][ts][strike] = (
                opened if opened is not None else close,
                max(high, close) if high is not None else close,
                min(low, close) if low is not None else close,
                close,
            )
            by_minute[ts] = strike
            level = at("spot", i)
            if level is not None and (offset == 0 or ts not in spot):
                spot[ts] = level
        strikes[(offset, kind)] = by_minute
    timeline = sorted(set(strikes.get((0, "CE"), {})) | set(strikes.get((0, "PE"), {})))
    return DayBars(timeline=timeline, bars=bars, strikes=strikes, spot=spot)


def _epoch(day: date, at: time) -> int:
    return int(datetime.combine(day, at, tzinfo=IST).timestamp())


def _clock(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M")


@dataclass(slots=True)
class LegState:
    spec: LegSpec
    status: str = "pending"   # pending | waiting | open | closed | skipped
    strike: float | None = None
    reference: float | None = None
    entry: float | None = None
    entry_ts: int | None = None
    exit: float | None = None
    exit_ts: int | None = None
    reason: str = ""
    last: float | None = None
    carried: bool = False

    def pnl_points(self) -> float:
        if self.entry is None:
            return 0.0
        price = self.exit if self.exit is not None else self.last
        return self.spec.sign * ((price if price is not None else self.entry) - self.entry) * self.spec.lots

    def to_dict(self) -> dict[str, Any]:
        r2 = lambda v: None if v is None else round(v, 2)  # noqa: E731
        return {
            "side": self.spec.side, "option_type": self.spec.option_type, "offset": self.spec.offset,
            "lots": self.spec.lots, "strike": self.strike, "entry": r2(self.entry), "exit": r2(self.exit),
            "entry_time": _clock(self.entry_ts) if self.entry_ts else None,
            "exit_time": _clock(self.exit_ts) if self.exit_ts else None,
            "reason": self.reason, "points": round(self.pnl_points(), 2), "carried": self.carried,
        }


def _level(price: float, amount: float, kind: str, up: bool) -> float:
    move = price * amount / 100 if kind == "pct" else amount
    return max(0.05, price + move if up else price - move)


def _breakout(store: HistoryStore, spec: Spec, day: date, bars: DayBars) -> tuple[int | None, str | None, str]:
    """The minute and side of the first break of the range, from the index's
    1-minute candles (or the option data's index level when none are stored)."""
    assert spec.breakout is not None
    start, end, stop = (_epoch(day, spec.breakout.start), _epoch(day, spec.breakout.end), _epoch(day, spec.exit))
    candles = [(int(r["ts"]), r["high"], r["low"], r["close"]) for r in store.candles(spec.underlying, "1m", start, stop + 60)
               if r["close"] is not None]
    if not candles:
        candles = [(ts, level, level, level) for ts, level in sorted(bars.spot.items()) if start <= ts <= stop]
    inside = [c for c in candles if start <= c[0] < end]
    if not inside:
        return None, None, "no index prices in the range"
    high = max(c[1] if c[1] is not None else c[3] for c in inside)
    low = min(c[2] if c[2] is not None else c[3] for c in inside)
    for ts, hi, lo, close in candles:
        if ts < end or ts > stop:
            continue
        broke_high = (hi if hi is not None else close) > high
        broke_low = (lo if lo is not None else close) < low
        if broke_high and broke_low:  # both in one minute: the half of the range it closed in decides
            broke_high = close >= (high + low) / 2
            broke_low = not broke_high
        side = "high" if broke_high else "low" if broke_low else None
        if side and (spec.breakout.side == "either" or spec.breakout.side == side):
            return ts, side, ""
    return None, None, "no breakout before the exit time"


def play_day(store: HistoryStore, spec: Spec, day: date, bars: DayBars) -> dict[str, Any]:
    """One day of the strategy: what was traded, when it exited and why."""
    base = {"date": day.isoformat(), "weekday": WEEKDAY_NAMES[day.weekday()]}
    timeline = bars.timeline
    stop_ts = _epoch(day, spec.exit)
    breakout_side = None
    if spec.breakout:
        start_ts, breakout_side, why = _breakout(store, spec, day, bars)
        if start_ts is None:
            return {**base, "traded": False, "reason": why}
    else:
        start_ts = _epoch(day, spec.entry)
    i0 = bisect_left(timeline, start_ts)
    last = bisect_right(timeline, stop_ts) - 1
    if i0 >= len(timeline) or timeline[i0] - start_ts > 300 or last < i0:
        return {**base, "traded": False, "reason": "no stored prices at the entry time"}

    states = []
    for leg in spec.legs:
        state = LegState(spec=leg)
        if breakout_side and leg.on not in {"any", breakout_side}:
            state.status, state.reason = "skipped", f"enters on a {leg.on} breakout"
        else:
            strike = bars.strikes.get((leg.offset, leg.option_type), {}).get(timeline[i0])
            bar = bars.bars[leg.option_type].get(timeline[i0], {}).get(strike) if strike is not None else None
            if bar is None:
                state.status, state.reason = "skipped", "no price for this strike at entry"
            else:
                state.strike, state.reference, state.last = strike, bar[3], bar[3]
                if leg.wait:
                    state.status = "waiting"
                else:
                    state.status, state.entry, state.entry_ts = "open", bar[3], timeline[i0]
        states.append(state)
    if all(s.status == "skipped" for s in states):
        return {**base, "traded": False, "reason": "; ".join(sorted({s.reason for s in states}))}

    lot = spec.lot_size
    best = worst = 0.0
    overall = ""
    for j in range(i0, last + 1):
        ts = timeline[j]
        for state in states:
            if state.status not in {"waiting", "open"}:
                continue
            bar = bars.bars[state.spec.option_type].get(ts, {}).get(state.strike)
            if bar is None:
                state.carried = True
                continue
            opened, high, low, close = bar
            if state.status == "waiting" and j > i0:
                leg = state.spec
                up = leg.wait_dir == "up"
                level = _level(state.reference, leg.wait, leg.wait_kind, up)
                if (up and high >= level) or (not up and low <= level):
                    fill = opened if (up and opened >= level) or (not up and opened <= level) else level
                    state.status, state.entry, state.entry_ts = "open", fill, ts
                    state.last = close
                    continue
            elif state.status == "open" and ts > state.entry_ts:
                leg = state.spec
                buying = leg.sign > 0
                if leg.sl:
                    sl = _level(state.entry, leg.sl, leg.sl_kind, up=not buying)
                    if (buying and low <= sl) or (not buying and high >= sl):
                        gapped = (buying and opened <= sl) or (not buying and opened >= sl)
                        state.status, state.exit, state.exit_ts, state.reason = "closed", opened if gapped else sl, ts, "Stop-loss"
                        continue
                if leg.target:
                    tgt = _level(state.entry, leg.target, leg.target_kind, up=buying)
                    if (buying and high >= tgt) or (not buying and low <= tgt):
                        gapped = (buying and opened >= tgt) or (not buying and opened <= tgt)
                        state.status, state.exit, state.exit_ts, state.reason = "closed", opened if gapped else tgt, ts, "Target"
                        continue
            state.last = close
        mtm = sum(s.pnl_points() for s in states) * lot
        best, worst = max(best, mtm), min(worst, mtm)
        hit = ("Overall stop-loss" if spec.overall_sl and mtm <= -spec.overall_sl
               else "Overall target" if spec.overall_target and mtm >= spec.overall_target else "")
        if hit:
            for s in states:
                if s.status == "open":
                    s.status, s.exit, s.exit_ts, s.reason = "closed", s.last, ts, hit
                elif s.status == "waiting":
                    s.status, s.reason = "skipped", "Wait & Trade not reached before the overall exit"
            overall = hit
            break
    for s in states:
        if s.status == "open":
            s.status, s.exit, s.exit_ts, s.reason = "closed", s.last, timeline[last], "Exit time"
        elif s.status == "waiting":
            s.status, s.reason = "skipped", "Wait & Trade level not reached"
    entered = [s for s in states if s.entry is not None]
    if not entered:
        return {**base, "traded": False, "reason": "; ".join(sorted({s.reason for s in states}))}
    points = sum(s.pnl_points() for s in states)
    return {
        **base,
        "traded": True,
        "entry_time": _clock(min(s.entry_ts for s in entered)),
        "exit_time": _clock(max(s.exit_ts for s in entered)),
        "breakout": breakout_side,
        "points": round(points, 2),
        "pnl": round(points * lot, 2),
        "best": round(best, 2),
        "worst": round(worst, 2),
        "exit_reason": overall or ", ".join(sorted({s.reason for s in entered})),
        "carried": any(s.carried for s in entered),
        "legs": [s.to_dict() for s in states],
    }


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #

def _days(store: HistoryStore, spec: Spec, calendar=None) -> list[date]:
    out = []
    for text in store.option_days_available(spec.underlying, spec.series):
        day = date.fromisoformat(text)
        if not spec.start <= day <= spec.end or day.weekday() not in spec.weekdays:
            continue
        if spec.days != "all":
            is_expiry = expiry_for(spec.underlying, spec.series, day, calendar) == day
            if (spec.days == "expiry") != is_expiry:
                continue
        out.append(day)
    return out


def _summary(trades: list[dict[str, Any]]) -> dict[str, Any]:
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    equity, peak, drawdown = 0.0, 0.0, 0.0
    curve = []
    streak = longest_win = longest_loss = 0
    for t in trades:
        equity += t["pnl"]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        curve.append({"date": t["date"], "equity": round(equity, 2)})
        if t["pnl"] > 0:
            streak = streak + 1 if streak > 0 else 1
            longest_win = max(longest_win, streak)
        elif t["pnl"] < 0:
            streak = streak - 1 if streak < 0 else -1
            longest_loss = max(longest_loss, -streak)
        else:
            streak = 0
    r = lambda v: None if v is None else round(v, 2)  # noqa: E731
    return {
        "days_traded": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "total_pnl": r(sum(pnls)),
        "average_pnl": r(sum(pnls) / len(pnls)) if pnls else None,
        "average_win": r(sum(wins) / len(wins)) if wins else None,
        "average_loss": r(sum(losses) / len(losses)) if losses else None,
        "best_day": max(trades, key=lambda t: t["pnl"])["date"] if trades else None,
        "best_pnl": r(max(pnls)) if pnls else None,
        "worst_day": min(trades, key=lambda t: t["pnl"])["date"] if trades else None,
        "worst_pnl": r(min(pnls)) if pnls else None,
        "profit_factor": r(sum(wins) / -sum(losses)) if losses else None,
        "max_drawdown": r(drawdown),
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


class Cancelled(Exception):
    """The run was stopped before the last day."""


def run(store: HistoryStore, spec: Spec, calendar=None,
        progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
    """Play every day in the range. ``progress(done, total)`` is called after
    each day; returning True stops the run (:class:`Cancelled`)."""
    days = _days(store, spec, calendar)
    trades: list[dict[str, Any]] = []
    skipped: dict[str, int] = defaultdict(int)
    # Only the option types the legs trade (their ATM series also give the
    # day's minutes and the index level): a calls-only run reads half.
    kinds = {leg.option_type for leg in spec.legs}
    for done, day in enumerate(days, start=1):
        stored = store.option_day(underlying=spec.underlying, expiry_flag=spec.series, expiry_code=1,
                                  day=day.isoformat(), option_types=kinds)
        result = play_day(store, spec, day, day_bars(stored))
        if progress is not None and progress(done, len(days)):
            raise Cancelled()
        if result["traded"]:
            trades.append(result)
        else:
            skipped[result["reason"]] += 1
    summary = _summary(trades)
    return {
        "underlying": spec.underlying,
        "series": spec.series,
        "start": spec.start.isoformat(),
        "end": spec.end.isoformat(),
        "lot_size": spec.lot_size,
        "days_in_range": len(days),
        "not_traded": dict(skipped),
        **summary,
        "by_year": _grouped(trades, lambda t: t["date"][:4]),
        "by_month": _grouped(trades, lambda t: t["date"][:7]),
        "by_weekday": _grouped(trades, lambda t: f"{date.fromisoformat(t['date']).weekday()}-{t['weekday']}"),
        "trades": list(reversed(trades)),
        "note": (
            "From stored minute prices of the nearest weekly or monthly expiry (strikes ATM-10..+10). "
            "Entries at the minute's close; stop-loss, target and Wait & Trade at their level (or the open "
            "past a gap); a minute touching both stop-loss and target counts as the stop-loss. P&L uses "
            f"one lot size ({spec.lot_size}) for the whole run and is before brokerage, taxes and slippage. "
            "What would have happened - not a forecast."
        ),
    }


__all__ = ["Breakout", "Cancelled", "LegSpec", "Spec", "SpecError", "day_bars", "play_day", "run", "UNDERLYINGS", "SERIES"]
