"""Stock Analysis -> Day Trader: the rules of the Day Trader skill, on NSE prices.

Ported from "The Day Trader skill" by Jake Schincariol (MIT licence,
github.com/Jakeschincariol/day-trader-skill, read 30 Oct 2026): its chart scanner
(daily setups, opening-range breakouts), entry timer, exit planner, Time Machine,
budget manager and risk manager - the same rules and the same arithmetic, moved
from New York's session to NSE's and from US dollars to rupees. Its data tools
(Yahoo Finance, Nasdaq Trader, SEC EDGAR, the House Clerk) are not used: the
prices here are this dashboard's own (Dhan, else Upstox; NSE's daily closes).
Its broker, alerts, earnings and Congress skills are not ported: nothing here
places, sends or schedules an order - a plan, a size and a PASS are information.

NSE's session is 09:15-15:30: 75 five-minute bars, the 09:15 bar is slot 0.
The opening range is the first 15 minutes (the 09:15, 09:20 and 09:25 bars);
no new entries before 09:30 or after 15:00; out by 15:15 (brokers square
intraday positions off from about 15:20). Prices round to NSE's tick, 0.05.

Every function here is pure: bars and numbers in, a dict out. The data comes
from :mod:`backend.analysis.day_trader_service`.

MIT License - Copyright (c) 2026 Jake Schincariol. Permission is hereby granted,
free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction,
including without limitation the rights to use, copy, modify, merge, publish,
distribute, sublicense, and/or sell copies of the Software, and to permit persons
to whom the Software is furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software. THE SOFTWARE IS PROVIDED "AS IS",
WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR
ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
OTHER DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import math
import random
import statistics
from datetime import datetime
from typing import Any, Iterable

from backend.utils.timeutils import IST

OPEN_MIN = 9 * 60 + 15            # 09:15
CLOSE_MIN = 15 * 60 + 30          # 15:30
BAR_MIN = 5
SESSION_BARS = (CLOSE_MIN - OPEN_MIN) // BAR_MIN      # 75
TICK = 0.05
OR_MINUTES = 15
#: The defaults the page starts from (each one the person can change).
DEFAULTS: dict[str, Any] = {
    "no_entries_before": "09:30", "no_entries_after": "15:00", "flat_by": "15:15",
    "budget": 100000.0, "cash_buffer_pct": 10.0, "max_loss_per_trade": 1000.0, "max_position_pct": 75.0,
    "max_order": 80000.0, "min_order": 500.0, "max_daily_loss": 3000.0, "max_trades_per_day": 3,
    "min_reward_risk": 1.0,
}
STOP_RULES = ("or-mid", "or-low", "pct", "atr", "price")
#: Time Machine.
REPLAYS = 10000
SEED = 19
WINDOW = 2
MIN_SESSIONS = 20
SESSIONS = 60
SAMPLE_PATHS = 160
BAND_PATHS = 2000
BAND_Q = (0.05, 0.25, 0.5, 0.75, 0.95)
HIST_BINS = 24
COIN_FLIP = 0.05
STRONG = 0.15
MANY_NEITHER = 0.40
#: A stop closer than this share of the price is too tight to survive the spread.
TIGHTEST = 0.0005


class PlanError(ValueError):
    """A plan, size or replay that cannot be made: the message says why, in one plain line."""


# --------------------------------------------------------------------------- #
# clocks and bars
# --------------------------------------------------------------------------- #

def minutes_of(text: str) -> int:
    hours, minutes = str(text).split(":")[:2]
    return int(hours) * 60 + int(minutes)


def clock(minutes: float) -> str:
    whole = int(round(minutes))
    return f"{whole // 60:02d}:{whole % 60:02d}"


def slot_start(slot: int) -> int:
    return OPEN_MIN + BAR_MIN * slot


def to_tick_down(price: float) -> float:
    """Down to NSE's 0.05 tick (a long's stop: away from the entry)."""
    return round(math.floor(round(price / TICK, 6)) * TICK, 2)


def to_tick(price: float) -> float:
    """To the nearest 0.05, half up (a target)."""
    return round(math.floor(price / TICK + 0.5 + 1e-9) * TICK, 2)


def five_minute(rows: Iterable[Any]) -> dict[str, list[dict[str, Any]]]:
    """1-minute candles - (epoch seconds, open, high, low, close, volume), or the history
    store's rows - as each day's 5-minute bars in session order: {"YYYY-MM-DD": [bar, ...]};
    a bar is {slot, start, end, o, h, l, c, v, last_minute}."""
    days: dict[str, dict[int, dict[str, Any]]] = {}
    for row in rows:
        if isinstance(row, dict):
            ts, o, h, l, c, v = (row.get("ts"), row.get("open"), row.get("high"), row.get("low"), row.get("close"),
                                 row.get("volume"))
        else:
            ts, o, h, l, c, v = (list(row) + [None] * 6)[:6]
        if ts is None or c is None or o is None or h is None or l is None:
            continue
        moment = datetime.fromtimestamp(float(ts), IST)
        minute = moment.hour * 60 + moment.minute
        if not OPEN_MIN <= minute < CLOSE_MIN:
            continue
        slot = (minute - OPEN_MIN) // BAR_MIN
        day = days.setdefault(moment.date().isoformat(), {})
        bar = day.get(slot)
        o, h, l, c = float(o), float(h), float(l), float(c)
        if bar is None:
            day[slot] = {"slot": slot, "start": slot_start(slot), "end": slot_start(slot) + BAR_MIN, "o": o, "h": h,
                         "l": l, "c": c, "v": float(v or 0), "first_minute": minute, "last_minute": minute}
            continue
        if minute < bar["first_minute"]:
            bar["o"], bar["first_minute"] = o, minute
        if minute >= bar["last_minute"]:
            bar["c"], bar["last_minute"] = c, minute
        bar["h"], bar["l"] = max(bar["h"], h), min(bar["l"], l)
        bar["v"] += float(v or 0)
    return {day: [bars[s] for s in sorted(bars)] for day, bars in sorted(days.items())}


def closed_bars(bars: list[dict[str, Any]], now_min: float | None) -> list[dict[str, Any]]:
    """The bars that have finished by ``now_min`` (None: a past day, all of them). A bar is
    finished once its end has passed and its last minute came in, or a minute after its end."""
    if now_min is None:
        return list(bars)
    return [b for b in bars if now_min >= b["end"] and (b["last_minute"] == b["end"] - 1 or now_min >= b["end"] + 1)]


def full_sessions(days: dict[str, list[dict[str, Any]]], before: str, most: int = SESSIONS) -> tuple[list, list]:
    """Sessions with all 75 bars strictly before the day ``before`` (the newest ``most``, oldest
    first), and the short ones left out (half days, gaps, a thin stock)."""
    full, short = [], []
    for day in sorted(days):
        if day >= before:
            continue
        bars = days[day]
        if len(bars) == SESSION_BARS:
            full.append((day, bars))
        else:
            short.append({"date": day, "bars": len(bars)})
    return full[-most:], short


def opening_range(bars: list[dict[str, Any]], n: int) -> tuple[float, float] | None:
    rows = [b for b in bars if b["slot"] < n]
    if not rows:
        return None
    return max(b["h"] for b in rows), min(b["l"] for b in rows)


# --------------------------------------------------------------------------- #
# the scanner
# --------------------------------------------------------------------------- #

def rsi(closes: list[float], n: int = 14) -> float | None:
    """Wilder's RSI on closes."""
    if len(closes) < n + 1:
        return None
    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    avg_gain, avg_loss = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(gains)):
        avg_gain = (avg_gain * (n - 1) + gains[i]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i]) / n
    return 100 - 100 / (1 + avg_gain / avg_loss) if avg_loss else 100.0


SETUP_NAMES = {
    "breakout_20d": "20-day closing-high breakout", "bull_flag": "bull flag",
    "reclaim_ma20": "reclaimed the 20-day average", "oversold": "oversold (RSI under 30)",
    "oversold_bounce": "oversold bounce",
}


def daily_setups(closes: list[float]) -> tuple[list[str], dict[str, Any]]:
    """Closes, oldest first (at least 30) -> (the setups it matches, its numbers)."""
    c = closes
    last = c[-1]
    high20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_before = sum(c[-21:-1]) / 20.0
    run = c[-6] / c[-16] - 1
    range5 = (max(c[-5:]) - min(c[-5:])) / last
    now, before = rsi(c), rsi(c[:-1])
    tags = []
    if last > high20:
        tags.append("breakout_20d")
    if run > 0.10 and range5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_before and last > ma20:
        tags.append("reclaim_ma20")
    if now is not None and now < 30:
        tags.append("oversold")
    if before is not None and before < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {"rsi": round(now, 1) if now is not None else None, "high20": round(high20, 2),
                  "ma20": round(ma20, 2), "run_pct": round(run * 100, 2), "range5_pct": round(range5 * 100, 2)}


def orb_hit(bars: list[dict[str, Any]], now_min: float | None, *, or_minutes: int = OR_MINUTES,
            before: str = DEFAULTS["no_entries_before"], after: str = DEFAULTS["no_entries_after"]) -> dict[str, Any] | None:
    """The first finished bar after the opening range to CLOSE above its high, inside the entry window."""
    n = or_minutes // BAR_MIN
    done = closed_bars(bars, now_min)
    if len([b for b in done if b["slot"] < n]) < n:
        return None
    high, low = opening_range(done, n)
    for b in done:
        if b["slot"] < n or b["end"] < minutes_of(before) or b["end"] > minutes_of(after):
            continue
        if b["c"] > high:
            return {"time": clock(b["end"]), "bar_start": clock(b["start"]), "price": round(b["c"], 2),
                    "range_high": round(high, 2), "range_low": round(low, 2),
                    "pct_over": round((b["c"] / high - 1) * 100, 2), "slot": b["slot"]}
    return None


# --------------------------------------------------------------------------- #
# the entry timer
# --------------------------------------------------------------------------- #

def entry_check(bars: list[dict[str, Any]], now_min: float | None, *, setup: str = "orb", level: float | None = None,
                or_minutes: int = OR_MINUTES, min_volume_x: float | None = None,
                before: str = DEFAULTS["no_entries_before"], after: str = DEFAULTS["no_entries_after"]) -> dict[str, Any]:
    """Waiting (and how far), triggered (the bar, its close time and price), expired, still forming,
    not open yet, or no data - the first finished bar after the range to CLOSE above the range high
    (or ``level``). ``now_min`` None: a past day, replayed whole."""
    n = or_minutes // BAR_MIN
    out: dict[str, Any] = {"status": "waiting", "setup": setup, "or_minutes": or_minutes, "opening_range": None,
                           "level": None, "trigger": None, "last": None, "forming": None, "min_volume_x": min_volume_x,
                           "no_entries_before": before, "no_entries_after": after}
    if now_min is not None and now_min < OPEN_MIN:
        out.update(status="not-open", reason=f"NSE opens at 09:15; the range is set at {clock(OPEN_MIN + or_minutes)}.")
        return out
    done = closed_bars(bars, now_min)
    pending = next((b for b in bars if b not in done), None)
    if pending is not None:
        out["forming"] = {"bar_start": clock(pending["start"]), "so_far": round(pending["c"], 2),
                          "closes": clock(pending["end"])}
    range_bars = [b for b in done if b["slot"] < n]
    avg_volume = sum(b["v"] for b in range_bars) / len(range_bars) if range_bars else None
    range_end = OPEN_MIN + or_minutes
    if range_bars:
        high, low = opening_range(range_bars, n)
        out["opening_range"] = {"high": round(high, 2), "low": round(low, 2), "minutes": or_minutes,
                                "bars": len(range_bars), "of": n, "complete": now_min is None or now_min >= range_end,
                                "avg_volume": round(avg_volume) if avg_volume else 0}
    if setup == "orb":
        if now_min is not None and now_min < range_end:
            out.update(status="forming", reason=f"{len(range_bars)} of {n} range bars closed; the range is set at "
                                                 f"{clock(range_end)}.")
            return out
        if not range_bars:
            out.update(status="no-data", reason="no prices for the opening range")
            return out
        target_level = max(b["h"] for b in range_bars)
    else:
        if not level or level <= 0:
            raise PlanError("a level setup needs the level to beat")
        target_level = float(level)
    out["level"] = round(target_level, 2)
    first = n if setup == "orb" else 0
    start_min, cutoff = minutes_of(before), minutes_of(after)
    trigger, thin = None, []
    for b in done:
        if b["slot"] < first or b["end"] < start_min or b["end"] > cutoff:
            continue
        if b["c"] > target_level:
            volume_x = b["v"] / avg_volume if avg_volume else None
            if min_volume_x and (volume_x is None or volume_x < min_volume_x):
                thin.append(b)
                continue
            trigger = b
            break
    last = done[-1] if done else None
    if last:
        out["last"] = {"bar_start": clock(last["start"]), "close": round(last["c"], 2),
                       "vs_level_pct": round((last["c"] / target_level - 1) * 100, 2)}
    beat = "the range high" if setup == "orb" else "the level"
    if trigger:
        volume_x = trigger["v"] / avg_volume if avg_volume else None
        out.update(status="triggered", reason=f"the {clock(trigger['start'])} bar closed above {beat}")
        out["trigger"] = {"time": clock(trigger["end"]), "bar_start": clock(trigger["start"]), "slot": trigger["slot"],
                          "price": round(trigger["c"], 2), "volume_x": round(volume_x, 2) if volume_x else None,
                          "pct_over": round((trigger["c"] / target_level - 1) * 100, 2)}
        if now_min is not None:
            out["minutes_since"] = int(now_min - trigger["end"])
        return out
    if not done:
        out.update(status="no-data", reason="no prices for the day yet")
        return out
    what = f"close above {beat} ₹{target_level:,.2f}"
    if now_min is None or now_min >= cutoff:
        out.update(status="expired", reason=f"no {what} by {after}, the last time for a new entry")
        return out
    if last["c"] > target_level and last in thin:
        out["reason"] = (f"the {clock(last['start'])} bar closed above at ₹{last['c']:,.2f} but on "
                         f"{last['v'] / avg_volume if avg_volume else 0:.2f}x the range's volume, under your {min_volume_x:g}x")
    elif last["c"] > target_level and last["end"] < start_min:
        out["reason"] = f"the {clock(last['start'])} bar closed above at ₹{last['c']:,.2f}, but no entries before {before}"
    else:
        gap = target_level - last["c"]
        out["reason"] = (f"last close ₹{last['c']:,.2f} ({clock(last['start'])} bar), ₹{abs(gap):,.2f} "
                         f"{'under' if gap >= 0 else 'over'} {beat} ₹{target_level:,.2f} "
                         f"({(last['c'] / target_level - 1) * 100:+.2f}%)")
    return out


# --------------------------------------------------------------------------- #
# the exit planner
# --------------------------------------------------------------------------- #

def atr(bars: list[dict[str, Any]], n: int = 14) -> tuple[float, int] | None:
    """The average true range of the last ``n`` bars (all of them with fewer), and how many."""
    if len(bars) < 2:
        return None
    ranges = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])) for a, b in zip(bars, bars[1:])]
    used = ranges[-n:]
    return sum(used) / len(used), len(used)


def target_r(rule: str) -> float | None:
    text = str(rule).strip().upper()
    if text.endswith("R"):
        try:
            value = float(text[:-1])
        except ValueError:
            return None
        return value if value > 0 else None
    return None


def exit_plan(*, entry: float, entry_min: float | None, or_high: float | None = None, or_low: float | None = None,
              stop_rule: str = "or-mid", stop_value: float | None = None, target: str = "2R",
              target_price: float | None = None, flat_by: str = DEFAULTS["flat_by"],
              bars_to_entry: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The stop (where the setup has failed) and the target, before the entry - long only.
    Refuses, with the reason: a stop at or above the entry, a target at or below it, a stop too
    tight to survive the spread, an entry at or after the flat-by time."""
    if not entry or entry <= 0:
        raise PlanError("there is no entry price yet - wait for the trigger, or plan ahead with your own entry")
    flat_min = minutes_of(flat_by)
    if entry_min is not None and entry_min >= flat_min:
        raise PlanError(f"the entry at {clock(entry_min)} is at or after the flat-by time {flat_by}: no new trade")
    if stop_rule == "or-mid":
        if or_high is None or or_low is None:
            raise PlanError("the range-midpoint stop needs the opening range")
        raw, why = (or_high + or_low) / 2, f"opening-range midpoint: (₹{or_high:,.2f} + ₹{or_low:,.2f}) / 2"
    elif stop_rule == "or-low":
        if or_low is None:
            raise PlanError("the range-low stop needs the opening range")
        raw, why = or_low, "opening-range low"
    elif stop_rule == "pct":
        if not stop_value or not 0 < stop_value < 50:
            raise PlanError("a percent stop needs a percent between 0 and 50")
        raw, why = entry * (1 - stop_value / 100), f"{stop_value:g}% under the entry"
    elif stop_rule == "atr":
        if not stop_value or stop_value <= 0:
            raise PlanError("an ATR stop needs a multiple, like 1.5")
        got = atr(bars_to_entry or [])
        if got is None:
            raise PlanError("an ATR stop needs the session's bars up to the entry")
        value, used = got
        raw = entry - stop_value * value
        why = f"{stop_value:g} x the ATR of {used} five-minute bars (₹{value:,.2f})" + (
            " - fewer than 14 bars by then, so all of them" if used < 14 else "")
    elif stop_rule == "price":
        if not stop_value or stop_value <= 0:
            raise PlanError("give the stop price")
        raw, why = float(stop_value), "your price"
    else:
        raise PlanError(f"no stop rule {stop_rule!r} (one of {', '.join(STOP_RULES)})")
    stop = to_tick_down(raw)
    if stop >= entry:
        raise PlanError(f"the stop ₹{stop:,.2f} is not under the entry ₹{entry:,.2f} (long trades only)")
    risk = round(entry - stop, 2)
    if risk < entry * TIGHTEST:
        raise PlanError(f"a ₹{risk:,.2f} risk ({risk / entry * 100:.3f}% of the price) is too tight to survive the "
                        "spread - normal wiggle would stop you out; use a wider stop")
    multiple = target_r(target)
    if target_price:
        target_value = to_tick(float(target_price))
        target_why = "your price"
    elif multiple:
        target_value = to_tick(entry + multiple * risk)
        target_why = f"{multiple:g}R ({multiple:g} x the risk)"
    else:
        raise PlanError(f"no target {target!r}: 1R, 1.5R, 2R, 3R or a price")
    if target_value <= entry:
        raise PlanError(f"the target ₹{target_value:,.2f} is not above the entry ₹{entry:,.2f}")
    return {"entry": round(entry, 2), "entry_time": clock(entry_min) if entry_min is not None else None,
            "stop": stop, "stop_rule": stop_rule, "stop_value": stop_value, "stop_why": why + (
                f" = ₹{raw:,.3f}, down to the tick" if abs(raw - stop) > 1e-9 else ""),
            "target": target_value, "target_why": target_why,
            "target_r": round((target_value - entry) / risk, 2), "risk_per_share": risk,
            "risk_pct": round(risk / entry * 100, 2), "reward_risk": round((target_value - entry) / risk, 2),
            "flat_by": flat_by, "or_high": or_high, "or_low": or_low}


# --------------------------------------------------------------------------- #
# the Time Machine
# --------------------------------------------------------------------------- #

def build_pool(sessions: list[tuple[str, list[dict[str, Any]]]]) -> list[list[tuple[float, float, float, float]]]:
    """pool[i]: every past session's bar i as (open, high, low, close) over bar i-1's close."""
    pool: list[list[tuple[float, float, float, float]]] = [[] for _ in range(SESSION_BARS)]
    for _, bars in sessions:
        for i in range(1, SESSION_BARS):
            prev = bars[i - 1]["c"]
            if prev:
                b = bars[i]
                pool[i].append((b["o"] / prev, b["h"] / prev, b["l"] / prev, b["c"] / prev))
    return pool


def _pct(values: list[float], q: float) -> float:
    return values[min(len(values) - 1, int(q * len(values)))]


def simulate(pool, entry: float, stop: float, target: float, k: int, last: int, *, replays: int = REPLAYS,
             seed: int = SEED, window: int = WINDOW) -> dict[str, Any]:
    """Replays of bars k+1..last from ``entry``: each bar a past bar from the same time of day
    (plus or minus ``window`` bars) scaled to the price; the stop checked before the target, so a
    bar touching both counts as the stop."""
    risk = entry - stop
    r_target = round((target - entry) / risk, 4)

    def slot(rng: random.Random, i: int) -> int:
        return i if window == 0 else min(SESSION_BARS - 1, max(1, i + rng.randint(-window, window)))

    rng = random.Random(seed)
    choice = rng.choice
    outcomes, closes, paths = [], [], []
    for n in range(replays):
        price, outcome, keep = entry, None, n < SAMPLE_PATHS
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            high, low = price * h, price * l
            if outcome is None:
                if low <= stop:
                    outcome = "stop"
                elif high >= target:
                    outcome = "target"
            price = price * c
            if keep:
                path.append(round(price, 2))
        outcomes.append(outcome or "close")
        closes.append(price)
        if keep:
            paths.append(path)
    count = {x: outcomes.count(x) for x in ("target", "stop", "close")}
    green = sum(1 for o, p in zip(outcomes, closes) if o == "target" or (o == "close" and p > entry))
    rs = [r_target if o == "target" else -1.0 if o == "stop" else (p - entry) / risk for o, p in zip(outcomes, closes)]
    ordered = sorted(closes)
    rng = random.Random(seed)
    choice = rng.choice
    every = []
    for _ in range(BAND_PATHS):
        price, path = entry, [entry]
        for i in range(k + 1, last + 1):
            price = price * choice(pool[slot(rng, i)])[3]
            path.append(price)
        every.append(path)
    bands = []
    for j in range(last - k + 1):
        column = sorted(p[j] for p in every)
        bands.append([round(_pct(column, q), 2) for q in BAND_Q])
    low, high = _pct(ordered, 0.01), _pct(ordered, 0.99)
    width = (high - low) / HIST_BINS
    bins = [0] * HIST_BINS
    for c in ordered:
        b = int((c - low) / width) if width > 0 else 0
        if 0 <= b < HIST_BINS:
            bins[b] += 1
    return {"replays": replays, "seed": seed, "window": window, "bars_left": last - k,
            "p_target": round(count["target"] / replays, 4), "p_stop": round(count["stop"] / replays, 4),
            "p_neither": round(count["close"] / replays, 4), "p_green": round(green / replays, 4),
            "median_close": round(_pct(ordered, 0.5), 2), "p5_close": round(_pct(ordered, 0.05), 2),
            "p95_close": round(_pct(ordered, 0.95), 2), "avg_R": round(statistics.mean(rs), 3),
            "r_at_target": r_target, "bands": bands, "sample_paths": paths,
            "hist": {"lo": round(low, 2), "hi": round(high, 2), "bins": bins}}


def rule_stop(rule: dict[str, Any], or_high: float, or_low: float, entry: float) -> float:
    if rule["stop_rule"] == "or-mid":
        return to_tick_down((or_high + or_low) / 2)
    if rule["stop_rule"] == "or-low":
        return to_tick_down(or_low)
    return to_tick_down(entry * (1 - rule["stop_pct"] / 100))


def history_replay(sessions, rule: dict[str, Any], last: int) -> dict[str, Any]:
    """The plan's own rule on each past session: the first bar after the range to close above it
    (up to the ``last`` bar) is the entry; then the stop first, then the target, bar by bar; else
    the close of the ``last`` bar."""
    n = rule["or_minutes"] // BAR_MIN
    trades = []
    for day, bars in sessions:
        or_high, or_low = opening_range(bars, n)
        k = next((i for i in range(n, last + 1) if bars[i]["c"] > or_high), None)
        if k is None:
            continue
        entry = round(bars[k]["c"], 2)
        stop = rule_stop(rule, or_high, or_low, entry)
        risk = entry - stop
        if risk <= 0:
            continue
        target = to_tick(entry + rule["target_r"] * risk)
        outcome = None
        for b in bars[k + 1:last + 1]:
            if b["l"] <= stop:
                outcome = "stop"
                break
            if b["h"] >= target:
                outcome = "target"
                break
        close = bars[last]["c"]
        r = (target - entry) / risk if outcome == "target" else -1.0 if outcome == "stop" else (close - entry) / risk
        trades.append({"date": day, "time": clock(slot_start(k) + BAR_MIN), "entry": entry, "stop": stop,
                       "target": target, "outcome": outcome or "close", "R": round(r, 2)})
    return {"sessions": len(sessions), "triggered": len(trades),
            "target": sum(1 for t in trades if t["outcome"] == "target"),
            "stop": sum(1 for t in trades if t["outcome"] == "stop"),
            "close": sum(1 for t in trades if t["outcome"] == "close"),
            "green": sum(1 for t in trades if t["R"] > 0),
            "avg_R": round(statistics.mean(t["R"] for t in trades), 3) if trades else None,
            "rule": rule, "trades": trades}


def lean(mc: dict[str, Any]) -> tuple[float, float, float] | None:
    """(gap, share, break-even): the target's share of the replays that hit a side, minus the
    share that breaks even at the target's R - 1 / (1 + R)."""
    hit = mc["p_target"] + mc["p_stop"]
    if hit <= 0:
        return None
    r = mc.get("r_at_target") or 1.0
    share, even = mc["p_target"] / hit, 1.0 / (1.0 + r)
    return share - even, share, even


def verdict(mc: dict[str, Any]) -> str:
    until = mc.get("until") or "15:30"
    gap = lean(mc)
    if gap is None:
        return f"No replay reached the target or the stop by {until}: the price at {until} decides every one."
    d, share, even = gap
    r = mc.get("r_at_target") or 1.0
    one_r = abs(r - 1.0) < 0.005
    if abs(d) < COIN_FLIP:
        head = "Close to a coin flip" if one_r else "Close to break-even"
    elif abs(d) < STRONG:
        head = "Leans toward the target" if d > 0 else "Leans toward the stop"
    else:
        head = "Strongly toward the target" if d > 0 else "Strongly toward the stop"
    odds = f"target first {100 * mc['p_target']:.1f}% vs stop first {100 * mc['p_stop']:.1f}%"
    if one_r:
        return f"{head}: {odds}."
    return (f"{head}: at {round(r, 2):g}R the target has to come first in {100 * even:.0f}% of the replays that hit "
            f"one side; it did in {100 * share:.0f}% ({odds}).")


def verdict_notes(mc: dict[str, Any]) -> list[str]:
    notes = []
    until = mc.get("until") or "15:30"
    gap = lean(mc)
    if mc.get("p_neither", 0) > MANY_NEITHER and gap is not None:
        notes.append(f"{100 * mc['p_neither']:.1f}% of the replays hit neither by {until}; the price at {until} "
                     "decides those.")
    avg = mc.get("avg_R")
    if gap and abs(gap[0]) >= COIN_FLIP and avg and (avg > 0) != (gap[0] > 0):
        notes.append(f"Average R is {avg:+.3f} all the same: the replays that hit neither pull it the other way.")
    return notes


def last_slot(until: str) -> int:
    """The last bar that has closed by ``until`` (15:15 -> the 15:10 bar)."""
    return max(0, min(SESSION_BARS - 1, (minutes_of(until) - OPEN_MIN) // BAR_MIN - 1))


def time_machine(sessions, plan: dict[str, Any], *, entry_slot: int, until: str | None = None,
                 replays: int = REPLAYS, seed: int = SEED, window: int = WINDOW, or_minutes: int = OR_MINUTES) -> dict[str, Any]:
    """10,000 replays of the rest of the day from the plan's entry, built from the stock's own
    5-minute bars of the last sessions, and the same rule on each of those sessions."""
    if len(sessions) < MIN_SESSIONS:
        raise PlanError(f"only {len(sessions)} full sessions of 5-minute bars - the Time Machine needs at least "
                        f"{MIN_SESSIONS} for a fair pool")
    until = until or plan.get("flat_by") or "15:30"
    last = last_slot(until)
    if entry_slot >= last:
        raise PlanError(f"no bars left between the entry and {until}")
    mc = simulate(build_pool(sessions), plan["entry"], plan["stop"], plan["target"], entry_slot, last,
                  replays=replays, seed=seed, window=window)
    mc["until"] = until
    mc["from"] = clock(slot_start(entry_slot) + BAR_MIN)
    rule = {"or_minutes": or_minutes, "stop_rule": plan["stop_rule"] if plan["stop_rule"] in ("or-mid", "or-low") else "pct",
            "stop_pct": plan["risk_pct"], "target_r": plan["target_r"]}
    history = history_replay(sessions, rule, last)
    return {"mc": mc, "history": history, "verdict": verdict(mc), "notes": verdict_notes(mc),
            "sessions": len(sessions), "first_session": sessions[0][0], "last_session": sessions[-1][0]}


# --------------------------------------------------------------------------- #
# the budget manager and the risk manager
# --------------------------------------------------------------------------- #

def limits_of(given: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULTS)
    for key, value in (given or {}).items():
        if key in out and value not in (None, ""):
            out[key] = type(DEFAULTS[key])(value) if not isinstance(DEFAULTS[key], str) else str(value)
    return out


def size(plan: dict[str, Any], limits: dict[str, Any], *, price_now: float | None = None) -> dict[str, Any]:
    """Whole shares inside four limits - the max loss per trade, the position cap, the max order and
    the cash after the buffer - and which one decided it. A fresh price above the plan's entry is
    a bigger risk at the same stop, so fewer shares; a lower one never shrinks it."""
    entry = plan["entry"]
    used_price = max(entry, price_now) if price_now else entry
    stop, target = plan["stop"], plan["target"]
    risk = round(used_price - stop, 2)
    if risk <= 0:
        raise PlanError(f"the price ₹{used_price:,.2f} is at or under the stop ₹{stop:,.2f}: the setup has failed")
    reward = target - used_price
    if reward <= 0:
        raise PlanError(f"the price ₹{used_price:,.2f} is at or over the target ₹{target:,.2f}: the move already happened")
    reward_risk = round(reward / risk, 2)
    if reward_risk < limits["min_reward_risk"]:
        raise PlanError(f"reward:risk {reward_risk:.2f} at ₹{used_price:,.2f} is under your minimum "
                        f"{limits['min_reward_risk']:g}" + (" - the move it was waiting for has mostly happened"
                                                             if used_price > entry else ""))
    budget = limits["budget"]
    buffer = budget * limits["cash_buffer_pct"] / 100
    rows = [
        ("max loss", f"₹{limits['max_loss_per_trade']:,.0f} / ₹{risk:,.2f}", int(limits["max_loss_per_trade"] // risk)),
        ("position cap", f"{limits['max_position_pct']:g}% of ₹{budget:,.0f} / ₹{used_price:,.2f}",
         int(budget * limits["max_position_pct"] / 100 // used_price)),
        ("max order", f"₹{limits['max_order']:,.0f} / ₹{used_price:,.2f}", int(limits["max_order"] // used_price)),
        ("cash", f"₹{budget:,.0f} minus ₹{buffer:,.0f} / ₹{used_price:,.2f}", int((budget - buffer) // used_price)),
    ]
    qty = min(r[2] for r in rows)
    decided = next(r[0] for r in rows if r[2] == qty)
    table = [{"limit": r[0], "math": r[1], "shares": r[2], "decides": r[0] == decided} for r in rows]
    if qty <= 0:
        raise PlanError(f"zero shares: one share risks ₹{risk:,.2f}, and your {decided} allows none")
    value = round(qty * used_price, 2)
    if value < limits["min_order"]:
        raise PlanError(f"₹{value:,.2f} is under your smallest order ₹{limits['min_order']:,.0f}")
    return {"qty": qty, "price": used_price, "value": value, "risk_per_share": risk, "max_loss": round(qty * risk, 2),
            "reward_risk": reward_risk, "decided_by": decided, "limits": table,
            "fresher_price": used_price > entry,
            "order": {"side": "buy", "qty": qty, "product": "intraday", "type": "market", "stop_loss": stop,
                      "target": target, "flat_by": plan["flat_by"],
                      "why": f"{qty} shares, bound by your {decided} ({qty} x ₹{risk:,.2f} = "
                             f"₹{qty * risk:,.2f} at the stop)"}}


def risk_check(sized: dict[str, Any], plan: dict[str, Any], limits: dict[str, Any], *, entry_min: float | None,
               market_open: bool | None, trades_today: int = 0, risk_today: float = 0.0) -> dict[str, Any]:
    """PASS or BLOCK, with each reason: the stop, the loss at the stop, reward:risk, the day's loss
    limit and trades, the entry window, the order's size, the position cap and the cash buffer.
    A PASS only means the plan keeps to your limits - it is not a yes, and nothing is placed."""
    checks = []

    def check(name: str, ok: bool, text: str) -> None:
        checks.append({"check": name, "ok": ok, "text": text})

    qty, price, stop = sized["qty"], sized["price"], plan["stop"]
    loss = round(qty * (price - stop), 2)
    check("stop", stop < price, f"stop ₹{stop:,.2f} under the entry ₹{price:,.2f}")
    check("loss", loss <= limits["max_loss_per_trade"] + 1e-9,
          f"{qty} x ₹{price - stop:,.2f} = ₹{loss:,.2f} at the stop (limit ₹{limits['max_loss_per_trade']:,.0f})")
    rr = sized["reward_risk"]
    check("reward:risk", rr >= limits["min_reward_risk"], f"reward:risk {rr:.2f} (minimum {limits['min_reward_risk']:g})")
    day_total = round(risk_today + loss, 2)
    check("daily loss", day_total <= limits["max_daily_loss"] + 1e-9,
          f"₹{risk_today:,.0f} already at risk today + ₹{loss:,.2f} = ₹{day_total:,.2f} (limit ₹{limits['max_daily_loss']:,.0f})")
    check("trades", trades_today < limits["max_trades_per_day"],
          f"{trades_today} of {limits['max_trades_per_day']} trades taken today")
    start, end = minutes_of(limits["no_entries_before"]), minutes_of(limits["no_entries_after"])
    if entry_min is None:
        check("window", True, "planned ahead: the window is checked when it triggers")
    else:
        inside = start <= entry_min <= end
        check("window", inside and market_open is not False,
              f"entry at {clock(entry_min)}: new entries {limits['no_entries_before']}-{limits['no_entries_after']}"
              + ("" if market_open is not False else " - and NSE is closed now"))
    value = sized["value"]
    check("order size", limits["min_order"] <= value <= limits["max_order"],
          f"₹{value:,.2f} (between ₹{limits['min_order']:,.0f} and ₹{limits['max_order']:,.0f})")
    cap = limits["budget"] * limits["max_position_pct"] / 100
    check("position", value <= cap + 1e-9, f"₹{value:,.2f} of a ₹{cap:,.0f} cap ({limits['max_position_pct']:g}% of the budget)")
    cash_after = limits["budget"] - value
    buffer = limits["budget"] * limits["cash_buffer_pct"] / 100
    check("cash", cash_after >= buffer - 1e-9, f"₹{cash_after:,.2f} left in cash (keep ₹{buffer:,.0f})")
    blocked = [c for c in checks if not c["ok"]]
    return {"verdict": "BLOCK" if blocked else "PASS", "checks": checks, "blocked": [c["check"] for c in blocked],
            "max_loss": loss}


__all__ = ["DEFAULTS", "PlanError", "SESSION_BARS", "STOP_RULES", "clock", "closed_bars", "daily_setups", "entry_check",
           "exit_plan", "five_minute", "full_sessions", "history_replay", "limits_of", "minutes_of", "opening_range",
           "orb_hit", "risk_check", "rsi", "simulate", "size", "time_machine", "verdict", "verdict_notes"]
