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
   the minute the index broke, at the strike nearest the index then.
   Wait & Trade is always on the premium: with a premium range the range
   edge is its reference (e.g. range high + 10%); after an index breakout
   the leg waits for its premium to move from its price at the breakout.
   No break by the exit time: no trade.
4. **Stop-loss and target** per leg, in % of the entry price or points,
   checked on the high and low of every minute from the entry on - the entry
   minute too, as StockMock does; filled at the level. A minute touching both
   counts as the stop-loss - the cautious reading of a minute bar.
   **Fills** are at the level, as StockMock's are, even when a minute opened
   beyond it; with ``gap_fills`` an entry or exit is at that open instead
   (closer to what an order would have got). An entry triggered at a level
   (Wait & Trade, a breakout, a re-entry) fills, as StockMock's do, at the
   level plus the slippage - its stop-loss and target are set from that
   price - and the slippage is then counted on the P&L as on every fill
   (``trigger_slippage``; StockMock's exports show it on every such trade).
5. **Overall stop-loss / target** in rupees. Checked at each minute's close
   (the default) - every open leg exits at that close; or, with
   ``mtm_on_close`` off, on each minute's high and low as well (the worst case
   for the stop-loss, the best for the target), every open leg then exiting
   where the position's MTM equals the level.
   **Protect The Profits** (StockMock's): once the P&L reaches a profit, a
   minimum profit is locked (everything exits if the P&L falls back to it);
   or, for every rise in profit by an amount, the profit kept rises by
   another; or both. The profit kept follows the best P&L at a minute's
   close and is checked from the next minute, like the overall stop-loss.
6. **Exit time** closes whatever is still open at the price then.
   **Strike choice** per leg: ATM ± steps, the strike nearest the index ± %,
   the premium closest to a price (or the closest at or above / at or below
   it), ATM ± a multiple of the ATM straddle, or the premium closest to a % of
   the ATM straddle - chosen among the stored strikes (ATM-10..+10).
   **After a stop-loss or target** a leg can (up to N times each): re-enter
   (the same strike, when its premium comes back to the previous entry
   price), re-cost (back to the first entry price), or re-execute (its entry
   logic again at the close of the exit minute: a new strike, Wait & Trade as
   set - StockMock's candle-close method); or start its **journey**'s next
   leg (its own strike rule, stop-loss, target and what follows them) at the
   close of the exit minute. With Wait & Trade, a re-entry measures it from
   that minute's close and a re-cost from the previous entry price
   (Quantiply's rules).
7. **Slippage**: every fill is moved against the trade by the set % - a buy
   fills that much higher, a sell that much lower, on entry and on exit.
8. **Held over days** (StockMock / AlgoTest / Quantiply's positional trades).
   *Overnight* (BTST / STBT) exits at the exit time of the next trading day;
   *positional* options at the exit time ``exit_dte`` trading days before
   their expiry (0 = the expiry day), futures, stocks and ETFs after ``hold``
   trading days - the entry days chosen as for intraday (weekday or DTE). The
   days are one timeline: stop-loss, target, the overall MTM, Wait & Trade,
   breakouts and re-entries carry on until the exit. On each later day the
   position is first checked ``next_day_check`` minutes after the open (the
   minutes before pass unwatched - Quantiply's "check condition next day
   after", AlgoTest's delayed restart), and a level crossed overnight fills at
   the price then, as it never traded. Options stay within one expiry: the
   history is the nearest expiry's, so a trade entered on an expiry day is in
   the next expiry (``next_expiry``, StockMock's "next week for STBT") - that
   day from the next expiry's prices downloaded for the expiry days (expiry
   code 2), the days after from the history, whose nearest expiry it then is.
   Stocks and ETFs can also be held for months or years from their
   daily candles (back to 2010): in at the open of a month's or year's
   ``period_day``-th trading day, out at the close of its last.

A strike that leaves the stored ATM±10 window keeps its last price (the trade
is marked). P&L is points x lots x the lot size x the multiplier, after
slippage, before brokerage and taxes. The lot size is fixed for the run, or
follows a schedule (NSE and BSE have changed lot sizes over the years).

Days can be chosen by weekday or by days to expiry (DTE: 0 = the expiry day,
1 = the trading day before...), and by India VIX at that day's open. Trading
days are the days the index's daily candles were stored for (weekend and
Muhurat sessions not counted), and the expiry days are those the stored
history rolled to the next expiry on (:func:`observed_expiries`) - so an
expiry a holiday moved is the expiry day; the exchanges' rules fill in the
rest.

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

import contextvars
import math
import re
import threading
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from statistics import median
from typing import Any, Callable

from backend.backtest.special_days import GAP, GAP_MINUTES, exchange_of, not_a_regular_day, why_special
from backend.market_data.expiry_check import ROLL_RATIO, atm_days
from backend.market_data.crude_futures import KEY as CRUDE_FUTURES_KEY
from backend.market_data.equity_history import equity_key
from backend.backtest.charges import ChargeError, Charges
from backend.market_data.history_store import IST, HistoryStore, ist_day
from backend.options.simulator import _is_trading_day, crude_expiry, expiry_for
from backend.options.strategy import black_scholes

UNDERLYINGS = ("NIFTY", "SENSEX", "CRUDEOIL")
SERIES = ("WEEK", "MONTH")
#: Trading hours where they differ from NSE's (MCX crude: 09:00 to 23:30, 23:55 in the US winter).
SESSIONS = {"CRUDEOIL": (time(9, 0), time(23, 55))}
DEFAULT_SESSION = (time(9, 15), time(15, 30))
#: Underlyings with one expiry series only (crude options are monthly).
ONLY_SERIES = {"CRUDEOIL": "MONTH"}
#: The strikes stored each side of the ATM (Dhan keeps ATM±3 for options other than indices').
STRIKES_EACH_SIDE = {"CRUDEOIL": 3}
#: A leg's own expiry (options; StockMock's per-leg Weekly / Next Weekly / Monthly): where its
#: prices are stored - (series, expiry code: 1 the nearest, 2 the one after it).
LEG_EXPIRIES = {"WEEK": ("WEEK", 1), "NEXT_WEEK": ("WEEK", 2), "MONTH": ("MONTH", 1)}
LEG_EXPIRY_NAMES = {"WEEK": "Weekly", "NEXT_WEEK": "Next Weekly", "MONTH": "Monthly"}
#: The expiries a leg can be in, by underlying: what the history stores (SENSEX's monthly is not).
LEG_EXPIRY_CHOICES = {"NIFTY": ("WEEK", "NEXT_WEEK", "MONTH"), "SENSEX": ("WEEK", "NEXT_WEEK"), "CRUDEOIL": ("MONTH",)}
#: How far from the ATM an associated hedge's strike can be (steps); beyond the stored strikes
#: its premium is estimated (Black-Scholes, the outermost stored strike's implied volatility).
HEDGE_STEPS = 40
MAX_YEARS = 6
MAX_DAILY_YEARS = 20
MAX_LEGS = 6
#: The most adds a pyramid or reverse pyramid makes to one position.
MAX_ADDS = 20
MAX_SLIPPAGE_PCT = 5.0
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
#: The margin estimate's underlying moves (as parts of the largest) and IV shifts (SPAN-style scenarios).
MARGIN_STEPS = (-1, -0.75, -0.5, -0.25, 0, 0.25, 0.5, 0.75, 1)
#: The largest move: the indices' ±7%, crude's ±12% (it moves more).
MARGIN_SCAN = {"CRUDEOIL": 0.12}
MARGIN_IV_SHIFTS = (-4.0, 0.0, 4.0)
EXPOSURE_PCT = 2.0
TRADE_TYPES = ("intraday", "overnight", "positional")
#: A minute reaching both a leg's stop-loss and its target - a 1-minute candle cannot say which came
#: first: "sl_first" the stop-loss (the worst case, as StockMock), "tg_first" the target (the best case),
#: "shape" the level nearer the minute's open, "seconds" 1-second prices where kept (backtest.seconds),
#: else the shape. Each such minute is listed with the run, and the run's P&L both ways.
INSIDE_MINUTE = ("sl_first", "shape", "seconds", "tg_first")
INSIDE_WORDS = {"sl_first": "the stop-loss first (the worst case)", "tg_first": "the target first (the best case)",
                "shape": "the candle's shape (the level nearer the minute's open first)",
                "seconds": "1-second prices where kept, else the candle's shape"}
#: How long a positional stock or ETF trade may be held, per unit.
HOLD_LIMITS = {"day": 60, "month": 24, "year": 10}


def _inside(value: Any) -> str:
    text = str(value or "sl_first")
    if text not in INSIDE_MINUTE:
        raise SpecError(f"a minute reaching both the stop-loss and the target: one of {', '.join(INSIDE_MINUTE)}")
    return text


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


#: How a leg picks its strike (StockMock's ATM Point / ATM Percent / Closest
#: Premium / Straddle Width / CP based on Straddle Premium).
STRIKE_MODES = ("offset", "atm_pct", "premium", "straddle_width", "straddle_premium")
#: What follows a leg's stop-loss or target.
FOLLOW_ACTIONS = ("stop", "re_entry", "re_cost", "re_execute", "next_leg")
MAX_REENTRIES = 20
#: A journey's legs go at most this deep (as Quantiply's).
MAX_DEPTH = 5
#: Smart Journey: a branch waits for the next minute or for the premium to move X% (a sell's
#: to fall, a buy's to rise), repeats up to this many times, each leg's journey has at most
#: this many legs of its own, a path is at most this deep, and the moves a day are capped.
SMART_WAITS = ("next", "prem")
SMART_REPEATS = 3
SMART_LEGS = 9
SMART_DEPTH = 8
SMART_MOVES = (1, 10)


@dataclass(frozen=True, slots=True)
class Protect:
    """StockMock's "Protect The Profits", on the strategy's whole P&L in rupees:

    * ``lock`` - once the profit reaches ``reach``, it never falls below ``lock`` (exit all there);
    * ``trail`` - for every ``every`` of profit, the profit kept rises by ``trail``
      (1,000 -> 500 kept; 2,000 -> 1,000 kept ...);
    * ``lock_trail`` - both: ``reach`` locks ``lock``, then every further ``every`` raises it by ``trail``.

    The profit kept follows the best P&L at a minute's close; a minute is checked against
    what was kept before it (it cannot exit on its own high)."""

    kind: str
    reach: float = 0.0
    lock: float = 0.0
    every: float = 0.0
    trail: float = 0.0

    KINDS = ("lock", "trail", "lock_trail")

    @classmethod
    def from_dict(cls, data: Any) -> "Protect | None":
        if not isinstance(data, dict) or data.get("kind") in (None, "", "off"):
            return None
        kind = str(data.get("kind"))
        if kind not in cls.KINDS:
            raise SpecError("protect the profits: lock a minimum profit, trail it, or both")
        try:
            reach, lock = float(data.get("reach") or 0), float(data.get("lock") or 0)
            every, trail = float(data.get("every") or 0), float(data.get("trail") or 0)
        except (TypeError, ValueError):
            raise SpecError("protect the profits: the amounts are rupees (numbers)") from None
        if kind in ("lock", "lock_trail") and not (reach > 0 and 0 <= lock < reach):
            raise SpecError("protect the profits: the profit to reach is above 0, and the minimum profit locked "
                            "is 0 or more and below it")
        if kind in ("trail", "lock_trail") and not (every > 0 and 0 < trail <= every):
            raise SpecError("protect the profits: the increase in profit is above 0, and the trail is above 0 "
                            "and at most that increase")
        return cls(kind=kind, reach=reach if kind != "trail" else 0.0, lock=lock if kind != "trail" else 0.0,
                   every=every if kind != "lock" else 0.0, trail=trail if kind != "lock" else 0.0)

    def kept(self, peak: float | None) -> float | None:
        """The profit kept, in rupees, after the best P&L ``peak`` - None until the protection starts."""
        if peak is None:
            return None
        if self.kind == "lock":
            return self.lock if peak >= self.reach else None
        if self.kind == "trail":
            steps = int(peak // self.every)
            return steps * self.trail if steps >= 1 else None
        if peak < self.reach:
            return None
        return self.lock + int((peak - self.reach) // self.every) * self.trail

    def label(self, peak: float | None) -> str:
        if self.kind == "lock" or (self.kind == "lock_trail" and (peak or 0) < self.reach + self.every):
            return "Profit locked"
        return "Profit trailed"


@dataclass(slots=True)
class Branch:
    """Smart Journey: what follows one exit of a leg - a leg entered after a wait (the next
    minute, or the premium moving ``wait_pct`` % the leg's way from its price at the exit
    minute's close), then its own ``paths``; or, ``repeat`` times a day, a leg entered earlier
    on the path again, following that leg's paths again (``loop``)."""

    to: "LegSpec"
    wait: str = "next"
    wait_pct: float = 0.0
    repeat: int = 0
    paths: "Paths | None" = None
    loop: "Paths | None" = None


@dataclass(slots=True)
class Paths:
    """Smart Journey: what follows a leg's exits - its stop-loss (``sl``; with ``sl_profit``,
    only one in loss: "SL Loss"), a trailing stop-loss that exits in profit (``sl_profit``)
    and its target (``tp``). None: Stop."""

    sl: Branch | None = None
    sl_profit: Branch | None = None
    tp: Branch | None = None


@dataclass(slots=True)
class FollowUp:
    """After a stop-loss or a target: re-enter (same strike, at the previous
    entry price), re-cost (same strike, at the first entry price), re-execute
    (the leg's entry logic again: a new strike, Wait & Trade as set) - up to
    ``count`` times - or start the journey's next leg."""

    action: str
    count: int = 1
    leg: "LegSpec | None" = None


@dataclass(slots=True)
class Ladder:
    """Adding to an open position (stocks, ETFs, futures - their own price).

    A **pyramid** adds as the price moves the leg's way: each time it goes
    ``step`` (% or points) beyond the best fill so far. A **reverse pyramid**
    averages: each time it goes ``step`` against the leg beyond the worst fill
    so far. Up to ``max_adds`` adds; each is the previous one's size times
    ``size`` (1: equal sizes; 0.8: a shrinking pyramid, 100 -> 80 -> 64; above 1:
    averaging harder). Once a leg adds, its stop-loss and target are measured
    from the average price of all its fills, and the whole position exits
    together."""

    step: float
    step_kind: str = "pct"
    max_adds: int = 3
    size: float = 1.0

    @classmethod
    def from_dict(cls, data: Any, who: str) -> "Ladder | None":
        if not isinstance(data, dict) or not data.get("on"):
            return None
        try:
            step = float(data.get("step"))
            max_adds = int(data.get("max_adds") or 3)
            size = float(data.get("size") or 1)
        except (TypeError, ValueError):
            raise SpecError(f"{who}: give the step, the most adds and each add's size as numbers") from None
        kind = str(data.get("step_kind") or "pct")
        if kind not in {"pct", "points"}:
            raise SpecError(f"{who}: the step is in % or points")
        if not 0 < step <= (50 if kind == "pct" else 1_000_000):
            raise SpecError(f"{who}: the step must be above 0" + (" and at most 50%" if kind == "pct" else ""))
        if not 1 <= max_adds <= MAX_ADDS:
            raise SpecError(f"{who}: 1 to {MAX_ADDS} adds")
        if not 0.1 <= size <= 5:
            raise SpecError(f"{who}: each add's size is 0.1 to 5 times the one before")
        return cls(step=step, step_kind=kind, max_adds=max_adds, size=size)


@dataclass(frozen=True, slots=True)
class Trail:
    """A trailing stop-loss: StockMock's two kinds for options, and a stock's.

    * ``xy`` - every time the price moves ``x`` (% of the entry, or points) in the
      leg's favour, the stop-loss moves ``y`` (% of the entry, or points) the same way;
    * ``close`` - each minute that closes better than the entry (or the last such
      close) - lower for a sell, higher for a buy - the stop-loss is set again at the
      leg's SL % / points from that close: a sell at 100 with SL 25% -> 125; a close at
      90 -> 112.5; a close at 98 -> stays 112.5.
    * ``peak`` - a stock's (and an ETF's, a future's) trailing stop: ``x`` (% or
      rupees) below the highest price since the entry - above the lowest, for a
      sell - once the price has gone ``y`` (% or rupees; 0: at once) the leg's way.
      It needs no stop-loss of its own; with one, the tighter of the two holds.

    It only ever tightens. A minute is checked against the stop-loss as it stood when
    the minute began; the move within it trails the stop-loss for the next minutes."""

    kind: str
    x: float = 0.0
    x_kind: str = "pct"
    y: float = 0.0
    y_kind: str = "pct"

    @classmethod
    def from_dict(cls, data: Any, who: str) -> "Trail | None":
        if not isinstance(data, dict) or data.get("kind") in (None, "", "off"):
            return None
        kind = str(data.get("kind"))
        if kind not in {"xy", "close", "peak"}:
            raise SpecError(f"{who}: the trail moves by X & Y, revises on the close, or follows the best price")
        if kind == "close":
            return cls(kind="close")
        if kind == "peak":
            try:
                by, after = float(data.get("x") or 0), float(data.get("y") or 0)
            except (TypeError, ValueError):
                raise SpecError(f"{who}: the trailing distance and its start are numbers") from None
            by_kind, after_kind = str(data.get("x_kind") or "pct"), str(data.get("y_kind") or "pct")
            if by_kind not in {"pct", "points"} or after_kind not in {"pct", "points"}:
                raise SpecError(f"{who}: the trailing distance and its start are in % or rupees")
            if by <= 0 or (by_kind == "pct" and by >= 100) or after < 0:
                raise SpecError(f"{who}: the trailing distance is above 0 (under 100%), its start 0 or more")
            return cls(kind="peak", x=by, x_kind=by_kind, y=after, y_kind=after_kind)
        try:
            x, y = float(data.get("x") or 0), float(data.get("y") or 0)
        except (TypeError, ValueError):
            raise SpecError(f"{who}: X and Y are numbers") from None
        x_kind, y_kind = str(data.get("x_kind") or "pct"), str(data.get("y_kind") or "pct")
        if x_kind not in {"pct", "points"} or y_kind not in {"pct", "points"}:
            raise SpecError(f"{who}: X and Y are in % or points")
        if x <= 0 or y <= 0:
            raise SpecError(f"{who}: X and Y must be above 0")
        return cls(kind="xy", x=x, x_kind=x_kind, y=y, y_kind=y_kind)


def _book(option_type: str, expiry: str = "") -> str:
    """Where a leg's prices are in a day's bars: its type, or its type at its own expiry."""
    return f"{option_type}@{expiry}" if expiry else option_type


def _kind(book: str) -> str:
    """The option type of a book ("CE@NEXT_WEEK" -> "CE")."""
    return book.split("@", 1)[0]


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
    #: How the strike is picked, with its number: ATM ± steps ("offset"), the strike
    #: nearest the index ± % ("atm_pct"), the premium closest to a price
    #: ("premium"), ATM ± a multiple of the ATM straddle ("straddle_width"), or the
    #: premium closest to a % of the ATM straddle ("straddle_premium").
    strike_mode: str = "offset"
    strike_value: float = 0.0
    #: For the premium modes: the closest ("near"), the closest at or above ("gte") or at or below ("lte").
    strike_match: str = "near"
    on_sl: FollowUp | None = None
    on_tp: FollowUp | None = None
    #: "L1", "L2"... and a journey's legs "L1>SL", "L1>SL>TP".
    name: str = "L1"
    #: Adding as the price goes the leg's way, or averaging as it goes against it (:class:`Ladder`).
    pyramid: Ladder | None = None
    average: Ladder | None = None
    #: The leg's associated hedge (StockMock's): a protective option, usually bought, of the
    #: same type and expiry, entering with this leg and exiting with it - its own strike rule.
    hedge: "LegSpec | None" = None
    #: A trailing stop-loss (:class:`Trail`); it needs the leg's stop-loss.
    trail: Trail | None = None
    #: Smart Journey (a strategy's ``smart_journey``): the journey's own legs ("L1-1"...) and
    #: what follows each exit (:class:`Paths`) - instead of ``on_sl`` / ``on_tp``.
    journey: list["LegSpec"] = field(default_factory=list)
    paths: Paths | None = None
    #: The leg's own expiry (LEG_EXPIRIES), "" for the strategy's: its prices are a day's
    #: ``bars`` under ``book`` - "CE", or "CE@NEXT_WEEK" for another expiry's.
    expiry: str = ""

    @property
    def sign(self) -> int:
        return 1 if self.side == "BUY" else -1

    @property
    def book(self) -> str:
        return _book(self.option_type, self.expiry)

    def nodes(self):
        """This leg and every leg of its journey."""
        yield self
        for follow in (self.on_sl, self.on_tp):
            if follow is not None and follow.leg is not None:
                yield from follow.leg.nodes()
        for leg in self.journey:
            yield from leg.nodes()

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int = 0, *, name: str | None = None, depth: int = 0,
                  hedge: bool = False) -> "LegSpec":
        name = name or f"L{index + 1}"
        who = name if hedge else f"leg {index + 1}" if depth == 0 else f"journey leg {name}"
        if not isinstance(data, dict):
            raise SpecError(f"{who}: not a leg")
        side = str(data.get("side", "")).upper()
        option_type = str(data.get("option_type", "")).upper()
        if side not in {"BUY", "SELL"}:
            raise SpecError(f"{who}: side is BUY or SELL")
        if option_type not in {"CE", "PE"}:
            raise SpecError(f"{who}: type is CE or PE")
        try:
            offset, lots = int(data.get("offset", 0)), int(data.get("lots", 1))
        except (TypeError, ValueError):
            raise SpecError(f"{who}: offset and lots are whole numbers") from None
        if hedge and not -HEDGE_STEPS <= offset <= HEDGE_STEPS:
            raise SpecError(f"{who}: ATM-{HEDGE_STEPS} to ATM+{HEDGE_STEPS}")
        if not hedge and not -10 <= offset <= 10:
            raise SpecError(f"{who}: the stored history has ATM-10 to ATM+10 only")
        if not 1 <= lots <= 100:
            raise SpecError(f"{who}: lots must be 1 to 100")
        default_on = "high" if side == "BUY" else "low"
        on = str(data.get("on") or default_on)
        if on == "any":  # an older form's value
            on = default_on
        mode = str(data.get("strike_mode") or "offset")
        if mode not in STRIKE_MODES:
            raise SpecError(f"{who}: the strike is by ATM points, ATM %, closest premium, straddle width or straddle premium")
        value = 0.0
        if mode != "offset":
            try:
                value = float(data.get("strike_value"))
            except (TypeError, ValueError):
                raise SpecError(f"{who}: give the number for the strike choice") from None
            limits = {"atm_pct": (-30, 30), "premium": (0.05, 100000), "straddle_width": (-5, 5),
                      "straddle_premium": (1, 300)}[mode]
            if not limits[0] <= value <= limits[1]:
                raise SpecError(f"{who}: the strike's number must be {limits[0]:g} to {limits[1]:g}")
        match = str(data.get("strike_match") or "near")
        if match not in {"near", "gte", "lte"}:
            raise SpecError(f"{who}: a premium is matched as closest, at or above, or at or below")
        kinds = {"pct", "points"}
        leg = cls(
            side=side, option_type=option_type, offset=offset, lots=lots,
            sl=_positive(data.get("sl"), f"{who} stop-loss"), sl_kind=str(data.get("sl_kind", "pct")),
            target=_positive(data.get("target"), f"{who} target"), target_kind=str(data.get("target_kind", "pct")),
            wait=_positive(data.get("wait"), f"{who} Wait & Trade"), wait_kind=str(data.get("wait_kind", "pct")),
            wait_dir=str(data.get("wait_dir", "up")), on=on, strike_mode=mode, strike_value=value,
            strike_match=match, name=name,
            pyramid=Ladder.from_dict(data.get("pyramid"), f"{who} pyramid"),
            trail=Trail.from_dict(data.get("trail"), f"{who} trailing stop-loss"),
            average=Ladder.from_dict(data.get("reverse_pyramid"), f"{who} reverse pyramid"),
            expiry=str(data.get("expiry") or "").upper(),
        )
        if leg.expiry and leg.expiry not in LEG_EXPIRIES:
            raise SpecError(f"{who}: the expiry is weekly, next weekly or monthly")
        if leg.sl_kind not in kinds or leg.target_kind not in kinds or leg.wait_kind not in kinds:
            raise SpecError(f"{who}: stop-loss, target and Wait & Trade are in pct or points")
        if leg.wait_dir not in {"up", "down"}:
            raise SpecError(f"{who}: Wait & Trade waits for the premium to go up or down")
        if leg.on not in {"high", "low"}:
            raise SpecError(f"{who}: a breakout leg enters on the premium's range high or low")
        leg.on_sl = _follow_up(data.get("on_sl"), f"{name}>SL", who, depth)
        leg.on_tp = _follow_up(data.get("on_tp"), f"{name}>TP", who, depth)
        if leg.on_sl and not leg.sl:
            raise SpecError(f"{who}: what follows a stop-loss needs a stop-loss")
        if leg.on_tp and not leg.target:
            raise SpecError(f"{who}: what follows a target needs a target")
        if leg.trail and leg.trail.kind != "peak" and not leg.sl:
            raise SpecError(f"{who}: a trailing stop-loss moves the stop-loss - set one")
        hedge_data = data.get("hedge")
        if not hedge and isinstance(hedge_data, dict) and hedge_data.get("on", True) is not False:
            # Same type and expiry as the leg; no stop-loss, target or Wait & Trade - it goes with the leg.
            leg.hedge = cls.from_dict({**hedge_data, "option_type": option_type, "expiry": leg.expiry,
                                       "side": hedge_data.get("side") or "BUY",
                                       "sl": "", "target": "", "wait": "", "on_sl": None, "on_tp": None,
                                       "pyramid": None, "reverse_pyramid": None, "trail": None},
                                      name=f"{name} Hedge", depth=depth, hedge=True)
        return leg


def _follow_up(data: Any, child_name: str, who: str, depth: int) -> FollowUp | None:
    if not data:
        return None
    if not isinstance(data, dict):
        raise SpecError(f"{who}: what follows a stop-loss or target is an object")
    action = str(data.get("action") or "stop")
    if action not in FOLLOW_ACTIONS:
        raise SpecError(f"{who}: after a stop-loss or target the leg stops, re-enters, re-costs, re-executes "
                        "or starts its next leg")
    if action == "stop":
        return None
    if action == "next_leg":
        if depth + 1 >= MAX_DEPTH:
            raise SpecError(f"{who}: a journey goes at most {MAX_DEPTH} legs deep")
        if not isinstance(data.get("leg"), dict):
            raise SpecError(f"{who}: choose the journey's next leg")
        return FollowUp(action, 1, LegSpec.from_dict(data["leg"], name=child_name, depth=depth + 1))
    try:
        count = int(data.get("count") or 1)
    except (TypeError, ValueError):
        raise SpecError(f"{who}: the number of re-entries is a whole number") from None
    if not 1 <= count <= MAX_REENTRIES:
        raise SpecError(f"{who}: 1 to {MAX_REENTRIES} re-entries")
    return FollowUp(action, count)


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
    #: "points": the overall stop-loss / target in rupees; "pct": a % of the legs' entry premiums
    #: x the lot - CE 200 + PE 200, 2% -> 400 x 2% x 65 = ₹520.
    overall_sl_kind: str = "points"
    overall_target_kind: str = "points"
    #: StockMock's "Protect The Profits" (:class:`Protect`): lock / trail the strategy's profit.
    protect: Protect | None = None
    #: "minutes" - the stored 1-minute prices; "ticks" - the tick recorder's, a bar a second
    #: (recorded days only, intraday; backend/backtest/tick_bars.py).
    prices: str = "minutes"
    #: StockMock's "Move SL to cost": when any leg's stop-loss is hit, every other open leg's
    #: stop-loss moves to its own entry price (cost) - tightening only.
    move_sl_to_cost: bool = False
    #: Smart Journey: each leg's journey is a tree of paths (:class:`Paths`) - SL Loss / SL
    #: Profit / TP, waits, repeats - and a path stops after ``smart_moves`` moves a day.
    smart_journey: bool = False
    smart_moves: int = 2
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
    #: An entry triggered at a level fills at the level plus the slippage, as StockMock's do.
    trigger_slippage: bool = True
    #: A minute reaching both a stop-loss and a target: which came first (INSIDE_MINUTE).
    inside_minute: str = "sl_first"
    #: "option" (index or crude options); "equity": an NSE stock or ETF's own price, the
    #: underlying being its symbol and the lot size its quantity in shares; or "future":
    #: crude oil futures' own price (the near month), the lot size 100 barrels.
    instrument: str = "option"
    #: "intraday"; "overnight" (BTST / STBT: the exit time of the next trading day); or
    #: "positional": options to ``exit_dte`` trading days before their expiry, futures,
    #: stocks and ETFs for ``hold`` trading days - or (stocks and ETFs) ``hold`` months
    #: or years, entering on the ``period_day``-th trading day, from daily prices.
    trade_type: str = "intraday"
    exit_dte: int = 0
    hold: int = 1
    hold_unit: str = "day"
    period_day: int = 1
    #: Minutes after the open before a carried position is checked again on a later
    #: day (Quantiply's "check condition next day after", AlgoTest's delayed restart).
    next_day_check: int = 0
    #: Options carried over an expiry day are in the next expiry (StockMock's "consider next
    #: week for STBT"), from its prices downloaded for the expiry days; off: not carried.
    next_expiry: bool = True
    #: Leave out special sessions (weekends, Muhurat), halts and days with a big hole in the
    #: prices (backend/backtest/special_days.py). Weekend and Muhurat sessions are never
    #: trading days to expiry, either way.
    regular_days: bool = True
    #: Brokerage, taxes and fees of each order (backend/backtest/charges.py; Settings), or None.
    charges: Charges | None = None

    @property
    def multi_day(self) -> bool:
        return self.trade_type != "intraday"

    @property
    def by_day(self) -> bool:
        """Held for months or years: replayed on daily candles, entering at the open."""
        return self.trade_type == "positional" and self.hold_unit in ("month", "year")

    def lot_for(self, day: date) -> int:
        for until, lot in self.lot_schedule:
            if until is None or day <= until:
                return lot
        return self.lot_size

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Spec":
        instrument = str(data.get("instrument") or "option")
        if instrument not in {"option", "equity", "future"}:
            raise SpecError("the instrument is options, futures or a stock / ETF")
        underlying = str(data.get("underlying", "NIFTY")).strip().upper()
        series = str(data.get("series", "WEEK")).upper()
        if instrument == "equity":
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9&_.-]{0,24}", underlying):
                raise SpecError("give the stock or ETF's NSE symbol, like NIFTYBEES")
            series = "EQ"
        elif instrument == "future":
            if underlying not in FUTURES:
                raise SpecError(f"futures are backtested for {', '.join(FUTURES)}")
            series = "FUT"
        elif underlying not in UNDERLYINGS:
            raise SpecError(f"the backtest covers {', '.join(UNDERLYINGS)}")
        elif series not in SERIES:
            raise SpecError("series is WEEK or MONTH")
        if instrument == "option" and underlying in ONLY_SERIES and series != ONLY_SERIES[underlying]:
            raise SpecError(f"{underlying} options are {ONLY_SERIES[underlying].lower()}ly only")
        opens, closes = SESSIONS.get(underlying, DEFAULT_SESSION)
        hours = f"{opens:%H:%M} and {closes:%H:%M}"
        try:
            start, end = date.fromisoformat(str(data["start"])), date.fromisoformat(str(data["end"]))
        except (KeyError, ValueError):
            raise SpecError("start and end are dates, YYYY-MM-DD") from None
        if end < start:
            raise SpecError("the end date is before the start date")
        # Months or years of a stock or ETF are replayed on daily candles: back to 2010 in one run.
        on_daily = (instrument == "equity" and data.get("trade_type") == "positional"
                    and data.get("hold_unit") in ("month", "year"))
        most_years = MAX_DAILY_YEARS if on_daily else MAX_YEARS
        if (end - start).days > 366 * most_years:
            raise SpecError(f"at most {most_years} years per run")
        entry, exit_ = _time(data.get("entry", "09:20"), "entry"), _time(data.get("exit", "15:15"), "exit")
        if not opens <= exit_ <= closes:
            raise SpecError(f"the exit time must be between {hours}")
        raw_legs = data.get("legs") or []
        if not 1 <= len(raw_legs) <= MAX_LEGS:
            raise SpecError(f"add 1 to {MAX_LEGS} legs")
        legs = [LegSpec.from_dict(leg, i) for i, leg in enumerate(raw_legs)]
        smart = data.get("smart_journey") is True
        smart_moves = 2
        if smart:
            if instrument != "option":
                raise SpecError("Smart Journey is for options legs")
            try:
                smart_moves = int(data.get("smart_moves") or 2)
            except (TypeError, ValueError):
                raise SpecError("a journey's moves a day is a whole number") from None
            if not SMART_MOVES[0] <= smart_moves <= SMART_MOVES[1]:
                raise SpecError(f"a journey's moves a day: {SMART_MOVES[0]} to {SMART_MOVES[1]}")
            for raw, leg in zip(raw_legs, legs):
                _smart_journey(raw, leg)
        own_expiry = False
        for node in (node for leg in legs for node in leg.nodes()):
            if node.expiry and instrument != "option":
                raise SpecError(f"{node.name}: an expiry of its own is for options legs")
            if node.expiry == series:
                node.expiry = ""                       # the strategy's own expiry
            if node.expiry and node.expiry not in LEG_EXPIRY_CHOICES.get(underlying, ()):
                raise SpecError(f"{node.name}: {underlying} {LEG_EXPIRY_NAMES[node.expiry].lower()} prices are not stored "
                                f"- choose {' or '.join(LEG_EXPIRY_NAMES[e].lower() for e in LEG_EXPIRY_CHOICES.get(underlying, (series,)))}")
            if node.hedge is not None:
                node.hedge.expiry = node.expiry
            own_expiry = own_expiry or bool(node.expiry)
        each_side = STRIKES_EACH_SIDE.get(underlying, 10)
        for leg in legs if instrument != "option" else ():
            if any(node.strike_mode != "offset" for node in leg.nodes()):
                raise SpecError(f"{leg.name}: a {'future' if instrument == 'future' else 'stock or ETF'} has no strikes"
                                " - its own price is traded")
        for leg in legs if instrument != "option" else ():
            if any(node.hedge for node in leg.nodes()):
                raise SpecError(f"{leg.name}: an associated hedge is for options legs")
        for leg in legs if instrument == "option" else ():
            if any(node.pyramid or node.average for node in leg.nodes()):
                raise SpecError(f"{leg.name}: pyramiding is for stocks, ETFs and futures - their own price")
        for leg in legs if instrument == "option" else ():
            for node in leg.nodes():
                if node.strike_mode == "offset" and abs(node.offset) > each_side:
                    raise SpecError(f"{node.name}: {underlying} history has ATM-{each_side} to ATM+{each_side} only")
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
        if instrument != "option" and (dte is not None or days != "all"):
            raise SpecError("days to expiry are for options - choose weekdays")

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

        def whole(name: str, default: int, low: int, high: int, what: str) -> int:
            value = data.get(name)
            try:
                number = default if value in (None, "") else int(value)
            except (TypeError, ValueError):
                raise SpecError(f"{what} is a whole number") from None
            if not low <= number <= high:
                raise SpecError(f"{what} must be {low} to {high}")
            return number

        trade_type = str(data.get("trade_type") or "intraday")
        if trade_type not in TRADE_TYPES:
            raise SpecError("the trade type is intraday, overnight (BTST / STBT) or positional")
        hold_unit = str(data.get("hold_unit") or "day") if trade_type == "positional" and instrument == "equity" else "day"
        if hold_unit not in HOLD_LIMITS:
            raise SpecError("a stock or ETF is held for days, months or years")
        exit_dte = whole("exit_dte", 0, 0, 30, "the exit's trading days before expiry") if trade_type == "positional" else 0
        hold = (whole("hold", 1, 1, HOLD_LIMITS[hold_unit], f"the {hold_unit}s held")
                if trade_type == "positional" and instrument != "option" else 1)
        period_day = whole("period_day", 1, 1, 20, "the entry's trading day of the month or year") if hold_unit != "day" else 1
        next_day_check = whole("next_day_check", 0, 0, 120, "the minutes after the open before the next day's check")
        multi_day = trade_type != "intraday"
        if own_expiry and multi_day:
            raise SpecError("a leg in another expiry than the strategy's is for intraday strategies (a carried "
                            "position's next days are in the strategy's own expiry)")
        if hold_unit != "day":
            # Months or years: daily candles - in at the entry day's open, out at the exit day's close.
            if data.get("breakout"):
                raise SpecError("a range breakout needs minutes - hold for days to use one")
            entry, exit_, next_day_check = opens, closes, 0
        breakout = None
        if data.get("breakout"):
            raw = data["breakout"]
            breakout = Breakout(_time(raw.get("start", "09:15"), "range start"), _time(raw.get("end", "09:30"), "range end"),
                                str(raw.get("on") or "premium"))
            if not opens <= breakout.start < breakout.end < (closes if multi_day else exit_):
                raise SpecError(f"the range must start at {opens:%H:%M} or later and end before the "
                                + ("close" if multi_day else "exit time"))
            if breakout.on not in {"premium", "underlying"}:
                raise SpecError("a range breakout is on the premium or the underlying index")
        elif multi_day and not opens <= entry < closes:
            raise SpecError(f"the entry must be between {hours}")
        elif not multi_day and not opens <= entry < exit_:
            raise SpecError(f"entry must be before exit, both between {hours}")
        prices = str(data.get("prices") or "minutes")
        if prices not in {"minutes", "ticks"}:
            raise SpecError("prices are the stored minutes or the recorded ticks")
        if prices == "ticks":
            from backend.backtest.tick_bars import TICK_UNDERLYINGS

            if instrument == "equity" or underlying not in TICK_UNDERLYINGS:
                raise SpecError(f"tick-by-tick backtests are for {', '.join(TICK_UNDERLYINGS)} (the recorded contracts)")
            if multi_day:
                raise SpecError("tick-by-tick backtests are intraday (the recorded days are single days)")
        return cls(
            underlying=underlying, series=series, start=start, end=end, entry=entry, exit=exit_, legs=legs,
            lot_size=lot_size, weekdays=weekdays, days=days,
            overall_sl=_positive(data.get("overall_sl"), "overall stop-loss"),
            overall_target=_positive(data.get("overall_target"), "overall target"),
            overall_sl_kind=_mtm_kind(data.get("overall_sl_kind"), "overall stop-loss"),
            overall_target_kind=_mtm_kind(data.get("overall_target_kind"), "overall target"),
            protect=Protect.from_dict(data.get("protect")),
            move_sl_to_cost=data.get("move_sl_to_cost") is True, smart_journey=smart, smart_moves=smart_moves,
            breakout=breakout, slippage_pct=slippage, multiplier=multiplier, lot_schedule=tuple(schedule),
            dte=dte, vix_min=vix_min, vix_max=vix_max, mtm_on_close=data.get("mtm_on_close", True) is not False,
            gap_fills=data.get("gap_fills") is True, instrument=instrument,
            trigger_slippage=data.get("trigger_slippage", True) is not False,
            inside_minute=_inside(data.get("inside_minute")),
            trade_type=trade_type, exit_dte=exit_dte, hold=hold, hold_unit=hold_unit, period_day=period_day,
            next_day_check=next_day_check, next_expiry=data.get("next_expiry", True) is not False,
            regular_days=data.get("regular_days", True) is not False, charges=_charges(data.get("charges")),
            prices=prices,
        )


def _smart_journey(raw: dict[str, Any], leg: LegSpec) -> None:
    """Smart Journey: a top-level leg's journey legs ("L1-1"...) and its tree of paths."""
    items = raw.get("journey_legs") or []
    if not isinstance(items, list) or len(items) > SMART_LEGS:
        raise SpecError(f"{leg.name}: a journey has at most {SMART_LEGS} legs of its own")
    known: dict[str, LegSpec] = {leg.name: leg}
    for item in items:
        name = str((item or {}).get("name") or "").strip() if isinstance(item, dict) else ""
        if not re.fullmatch(rf"{re.escape(leg.name)}-\d{{1,2}}", name) or name in known:
            raise SpecError(f"{leg.name}: its journey legs are named {leg.name}-1, {leg.name}-2...")
        known[name] = LegSpec.from_dict({**item, "on_sl": None, "on_tp": None}, name=name, depth=1)
    leg.journey = [known[name] for name in known if name != leg.name]
    leg.on_sl = leg.on_tp = None          # the paths say what follows
    leg.paths = Paths()
    _fill_paths(raw.get("paths"), leg, known, [(leg, leg.paths)], leg.paths, leg.name)


def _fill_paths(data: Any, leg: LegSpec, known: dict[str, LegSpec], ancestors: list[tuple[LegSpec, Paths]],
                into: Paths, who: str) -> None:
    """What follows ``leg``'s exits, from ``data``: {"sl", "sl_profit", "tp"} - each a branch or Stop."""
    data = data if isinstance(data, dict) else {}
    for key, label in (("sl", "SL"), ("sl_profit", "SL Profit"), ("tp", "TP")):
        branch = _branch(data.get(key), known, ancestors, f"{who} {label}")
        if branch is None:
            continue
        if key == "tp" and not leg.target:
            raise SpecError(f"{who} {label}: {leg.name} has no target")
        if key == "sl" and not (leg.sl or (leg.trail and leg.trail.kind == "peak")):
            raise SpecError(f"{who} {label}: {leg.name} has no stop-loss")
        if key == "sl_profit" and not (leg.trail and leg.sl):
            raise SpecError(f"{who} {label}: SL on Profit follows a trailing stop-loss - {leg.name} has none")
        setattr(into, key, branch)


def _branch(data: Any, known: dict[str, LegSpec], ancestors: list[tuple[LegSpec, Paths]], who: str) -> Branch | None:
    if not isinstance(data, dict):
        return None
    to = str(data.get("to") or "stop")
    if to == "stop":
        return None
    target = known.get(to)
    if target is None:
        raise SpecError(f"{who}: no leg {to} in this journey")
    wait = str(data.get("wait") or "next")
    if wait not in SMART_WAITS:
        raise SpecError(f"{who}: wait for the next minute or for the premium to move")
    pct = 0.0
    if wait == "prem":
        try:
            pct = float(data.get("wait_pct"))
        except (TypeError, ValueError):
            raise SpecError(f"{who}: the premium's move is a % (a number)") from None
        if not 0 < pct < 100:
            raise SpecError(f"{who}: the premium's move is above 0% and under 100%")
    try:
        repeat = int(data.get("repeat") or 0)
    except (TypeError, ValueError):
        raise SpecError(f"{who}: repeat is a whole number") from None
    if not 0 <= repeat <= SMART_REPEATS:
        raise SpecError(f"{who}: no repeat, or repeat 1 to {SMART_REPEATS} times")
    branch = Branch(to=target, wait=wait, wait_pct=pct, repeat=repeat)
    if repeat:
        branch.loop = next((paths for leg, paths in reversed(ancestors) if leg is target), None)
        if branch.loop is None:
            raise SpecError(f"{who}: a repeat enters a leg met earlier on its path again - {to} is not")
        return branch
    if len(ancestors) >= SMART_DEPTH:
        raise SpecError(f"{who}: a journey's path goes at most {SMART_DEPTH} legs deep")
    branch.paths = Paths()
    _fill_paths(data.get("paths"), target, known, [*ancestors, (target, branch.paths)], branch.paths, f"{who} > {to}")
    return branch


def _mtm_kind(value: Any, who: str) -> str:
    kind = str(value or "points")
    if kind not in {"points", "pct"}:
        raise SpecError(f"the {who} is in rupees (points) or a % of the premiums")
    return kind


def _charges(data: Any) -> Charges | None:
    try:
        return Charges.from_dict(data)
    except ChargeError as exc:
        raise SpecError(str(exc)) from None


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
    #: Legs' own expiries whose prices are not stored for the day (LEG_EXPIRY_NAMES' names).
    missing: list[str] = field(default_factory=list)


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


def add_expiry(bars: DayBars, expiry: str, stored: dict[tuple[int, str], dict[str, list[Any]]]) -> None:
    """A leg's own expiry's prices for the day, beside the strategy's: under "CE@<expiry>" /
    "PE@<expiry>" (minutes, strikes and implied volatility); its index levels fill gaps."""
    other = day_bars(stored)
    if not other.timeline:
        bars.missing.append(LEG_EXPIRY_NAMES.get(expiry, expiry))
        return
    for kind in ("CE", "PE"):
        bars.bars[_book(kind, expiry)] = other.bars[kind]
        bars.iv[_book(kind, expiry)] = other.iv[kind]
    for (offset, kind), by_minute in other.strikes.items():
        bars.strikes[(offset, _book(kind, expiry))] = by_minute
    for ts, level in other.spot.items():
        bars.spot.setdefault(ts, level)


#: Futures backtested on their own price, and how their minutes are stored.
FUTURES = {"CRUDEOIL": CRUDE_FUTURES_KEY}


def candle_key(spec: "Spec") -> str:
    """Where a stock's, ETF's or future's own minutes are stored."""
    return FUTURES[spec.underlying] if spec.instrument == "future" else equity_key(spec.underlying)


def future_minutes(store: HistoryStore, spec: "Spec", day: date) -> tuple[DayBars, bool]:
    """A future's minutes for one day: its stored candles, or - Dhan has no old
    crude futures minutes - the crude options' underlying price, one a minute
    (open = high = low = close). The flag says which."""
    rows = store.candles(candle_key(spec), "1m", _epoch(day, time(0, 0)), _epoch(day, time(23, 59)))
    if rows:
        return equity_bars(rows), False
    stored = store.option_day(underlying=spec.underlying, expiry_flag=ONLY_SERIES.get(spec.underlying, "MONTH"),
                              expiry_code=1, day=day.isoformat())
    by_ts: dict[int, float] = {}
    for (offset, _kind), data in sorted(stored.items(), key=lambda item: abs(item[0][0])):  # ATM first
        for ts, level in zip(data.get("timestamp") or [], data.get("spot") or []):
            if ts is not None and level is not None and int(ts) not in by_ts:
                by_ts[int(ts)] = float(level)
    return equity_bars([{"ts": ts, "open": v, "high": v, "low": v, "close": v} for ts, v in sorted(by_ts.items())]), True


def future_days(store: HistoryStore, spec: "Spec") -> list[str]:
    """Days a future can be replayed: with its own minutes, or with its options' underlying price."""
    days = set(store.candle_days(candle_key(spec)))
    if spec.underlying in ONLY_SERIES:
        days |= set(store.option_days_available(spec.underlying, ONLY_SERIES[spec.underlying]))
    return sorted(days)


def equity_bars(rows: Any) -> DayBars:
    """A stock's or ETF's minutes as day bars: its own price is the one
    "strike" (0) that every leg trades, and the "index" too."""
    bars: dict[str, dict[int, dict[float, tuple[float, float, float, float]]]] = {
        "CE": defaultdict(dict), "PE": defaultdict(dict)}
    strikes: dict[tuple[int, str], dict[int, float]] = {(0, "CE"): {}, (0, "PE"): {}}
    spot: dict[int, float] = {}
    index: dict[int, tuple[float, float, float, float]] = {}
    for row in rows:
        if row["close"] is None:
            continue
        close = float(row["close"])
        opened, high, low = (float(row[k]) if row[k] is not None else close for k in ("open", "high", "low"))
        candle = (opened, max(high, close), min(low, close), close)
        ts = int(row["ts"])
        for kind in ("CE", "PE"):
            bars[kind][ts][0.0] = candle
            strikes[(0, kind)][ts] = 0.0
        spot[ts], index[ts] = close, candle
    return DayBars(timeline=sorted(spot), bars=bars, strikes=strikes, spot=spot,
                   iv={"CE": defaultdict(dict), "PE": defaultdict(dict)}, index=index, step=None)


def merge_bars(days: list[DayBars]) -> DayBars:
    """Several stored days as one timeline, for a position held over them. The
    days must be of one expiry: strikes are matched by price level alone."""
    if len(days) == 1:
        return days[0]
    bars: dict[str, dict[int, dict[float, tuple[float, float, float, float]]]] = {"CE": {}, "PE": {}}
    ivs: dict[str, dict[int, dict[float, float]]] = {"CE": {}, "PE": {}}
    strikes: dict[tuple[int, str], dict[int, float]] = defaultdict(dict)
    spot: dict[int, float] = {}
    index: dict[int, tuple[float, float, float, float]] = {}
    for one in days:
        for kind in ("CE", "PE"):
            bars[kind].update(one.bars[kind])
            ivs[kind].update(one.iv[kind])
        for key, labels in one.strikes.items():
            strikes[key].update(labels)
        spot.update(one.spot)
        index.update(one.index or {})
    timeline = sorted({ts for one in days for ts in one.timeline})
    step = next((one.step for one in days if one.step), None)
    return DayBars(timeline=timeline, bars=bars, strikes=dict(strikes), spot=spot, iv=ivs, index=index, step=step)


def daily_bars(rows: Any, opens: time = DEFAULT_SESSION[0]) -> DayBars:
    """Daily candles as day bars, one "minute" per day at its open time: a
    price at the open is the day's open, the last price before the next day is
    its close, and each day's high and low are watched."""
    by_day: dict[str, Any] = {}
    for row in rows:
        if row["close"] is not None:
            by_day[ist_day(row["ts"])] = row  # one candle a day, however it was stamped
    return equity_bars([{**{k: row[k] for k in ("open", "high", "low", "close")},
                         "ts": _epoch(date.fromisoformat(day), opens)} for day, row in sorted(by_day.items())])


def _epoch(day: date, at: time) -> int:
    return int(datetime.combine(day, at, tzinfo=IST).timestamp())


#: A tick-by-tick run's times are to the second (the run sets it for itself).
_SECONDS = contextvars.ContextVar("backtest_clock_seconds", default=False)


def _clock(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M:%S" if _SECONDS.get() else "%H:%M")


def _level(price: float, amount: float, kind: str, up: bool) -> float:
    move = price * amount / 100 if kind == "pct" else amount
    return max(0.05, price + move if up else price - move)


@dataclass(slots=True)
class LegState:
    """One position of a leg - a leg that re-enters, or starts its journey's
    next leg, has several in a day."""

    spec: LegSpec
    slip: float = 0.0
    #: "L1", "L1 re-execute 2", "L1>SL"...
    label: str = ""
    #: The first entry of this leg's chain (what Re-cost returns to).
    first_entry: float | None = None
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
    #: Pyramid / reverse pyramid: lots added on top of the leg's own, how many adds each
    #: made, the first fill's market price, and the best and worst fill prices so far
    #: (where the next adds are measured from). ``entry_market`` is then the average.
    added_lots: float = 0.0
    pyramided: int = 0
    averaged: int = 0
    pyramided_lots: float = 0.0
    averaged_lots: float = 0.0
    opened_at: float | None = None
    best_fill: float | None = None
    worst_fill: float | None = None
    #: The furthest the price went against the first fill, and with it, while open.
    adverse: float | None = None
    favourable: float | None = None
    #: The exit price estimated (the strike had left the stored range), not traded.
    estimated: bool = False
    #: Smart Journey: what follows this position's exits, how many moves its path has made, and
    #: the branch that entered it (its wait).
    paths: Paths | None = None
    moves: int = 0
    via: str = ""
    #: An associated hedge: the position it goes with; a leg: its hedge, once entered.
    parent: "LegState | None" = None
    hedge_state: "LegState | None" = None
    #: A trailing stop-loss: the stop-loss now (None: not moved yet), the best price since
    #: entry (move by X & Y) and the close it was last revised from (revise on close).
    sl_level: float | None = None
    trail_best: float | None = None
    trail_ref: float | None = None
    #: Its stop-loss was moved to its cost when another leg's stop-loss was hit (already past it then:
    #: ``cost_gap``, filled at the next minute's open).
    at_cost: bool = False
    cost_gap: bool = False
    #: The stop-loss before it moved to cost, still in force until the minute ``cost_from``.
    pre_cost_sl: float | None = None
    cost_from: int = 0

    @property
    def lots(self) -> float:
        return self.spec.lots + self.added_lots

    @property
    def entry(self) -> float | None:
        """The fill after slippage: a buy pays more, a sell gets less (the average, after adds)."""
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
        return self.spec.sign * (price - self.entry) * self.lots

    def slippage_points(self) -> float:
        if self.entry_market is None:
            return 0.0
        exit_market = self.exit_market if self.exit_market is not None else self.last
        return (self.entry_market + (exit_market or 0)) * self.slip * self.lots

    def add(self, market: float, lots: float, with_trend: bool) -> None:
        """Another fill at ``market``: the position's average and size grow."""
        if self.opened_at is None:
            self.opened_at = self.entry_market
        total = self.lots + lots
        self.entry_market = (self.entry_market * self.lots + market * lots) / total
        self.added_lots += lots
        if with_trend:
            self.pyramided += 1
            self.pyramided_lots += lots
        else:
            self.averaged += 1
            self.averaged_lots += lots

    def ladder_stats(self) -> dict[str, Any]:
        """For a leg that can add: its adds, and how far the price went from its first fill."""
        first = self.opened_at if self.opened_at is not None else self.entry_market
        out: dict[str, Any] = {"pyramided": self.pyramided, "averaged": self.averaged,
                               "pyramided_lots": round(self.pyramided_lots, 4), "averaged_lots": round(self.averaged_lots, 4),
                               "first_fill": round(first, 2) if first is not None else None}
        if first and self.adverse is not None:
            against = (first - self.adverse) / first * 100 * self.spec.sign
            out["against_pct"] = round(max(0.0, against), 2)
            out["steps_against"] = _steps(first, self.adverse, self.spec.average, self.spec.sign > 0)
        if first and self.favourable is not None:
            out["with_pct"] = round(max(0.0, (self.favourable - first) / first * 100 * self.spec.sign), 2)
            out["steps_with"] = _steps(first, self.favourable, self.spec.pyramid, self.spec.sign < 0)
        return out

    def to_dict(self) -> dict[str, Any]:
        r2 = lambda v: None if v is None else round(v, 2)  # noqa: E731
        return {
            "label": self.label or self.spec.name,
            "side": self.spec.side, "option_type": self.spec.option_type, "offset": self.spec.offset,
            **({"expiry": LEG_EXPIRY_NAMES[self.spec.expiry]} if self.spec.expiry else {}),
            "lots": round(self.lots, 4), "strike": self.strike, "entry": r2(self.entry), "exit": r2(self.exit),
            **(self.ladder_stats() if self.spec.pyramid or self.spec.average else {}),
            "entry_time": _clock(self.entry_ts) if self.entry_ts else None,
            "exit_time": _clock(self.exit_ts) if self.exit_ts else None,
            "entry_date": ist_day(self.entry_ts) if self.entry_ts else None,
            "exit_date": ist_day(self.exit_ts) if self.exit_ts else None,
            "range": [r2(self.range_low), r2(self.range_high)] if self.range_high is not None else None,
            "reason": self.reason, "points": round(self.pnl_points(), 2), "carried": self.carried,
            **({"estimated": True} if self.estimated else {}),
            **({"hedge": True} if self.parent is not None else {}),
        }


def _steps(first: float, extreme: float, ladder: Ladder | None, down: bool) -> int | None:
    """How many of ``ladder``'s steps the price went from ``first`` to ``extreme`` (down or up)."""
    if ladder is None:
        return None
    count, level = 0, first
    while count < 1000:
        level = _level(level, ladder.step, ladder.step_kind, up=not down)
        if not ((extreme <= level) if down else (extreme >= level)):
            break
        count += 1
    return count


def _ladder(state: LegState, bar: tuple[float, float, float, float], gaps: bool, slip: float,
            trigger_slippage: bool, unit: float) -> None:
    """A pyramid or reverse pyramid in one minute: the adds whose levels it reached,
    each at its level (or the open, when the minute opened past it with ``gaps``).
    A stop-loss (when averaging) or target (when pyramiding) nearer than the next
    add is reached first: no add then - the exit check that follows takes it.
    ``unit``: lots are rounded so a stock's shares stay whole (its quantity), a
    future's lots whole (1)."""
    leg = state.spec
    opened, high, low, _ = bar
    buying = leg.sign > 0
    against, towards = (low, high) if buying else (high, low)
    state.adverse = against if state.adverse is None else (min if buying else max)(state.adverse, against)
    state.favourable = towards if state.favourable is None else (max if buying else min)(state.favourable, towards)
    if state.best_fill is None:
        state.best_fill = state.worst_fill = state.entry_market
    for ladder, with_trend in ((leg.average, False), (leg.pyramid, True)):
        if ladder is None:
            continue
        while (state.pyramided if with_trend else state.averaged) < ladder.max_adds:
            up = buying == with_trend
            level = _level(state.best_fill if with_trend else state.worst_fill, ladder.step, ladder.step_kind, up)
            if not _broke(high, low, level, up, strict=False):
                break
            guard, guard_kind = (leg.target, leg.target_kind) if with_trend else (leg.sl, leg.sl_kind)
            if guard and ((_level(state.entry_market, guard, guard_kind, up) <= level) if up
                          else (_level(state.entry_market, guard, guard_kind, up) >= level)):
                break
            fill = opened if gaps and (opened > level if up else opened < level) else level
            if trigger_slippage:
                fill *= 1 + leg.sign * slip
            done = state.pyramided if with_trend else state.averaged
            lots = max(1.0, round(leg.lots * ladder.size ** (done + 1) * unit)) / unit
            state.add(fill, lots, with_trend)
            if with_trend:
                state.best_fill = level
            else:
                state.worst_fill = level


def position_charges(charges: Charges, state: LegState, lot: float) -> float:
    """The charges of one position's orders: the opening order and each pyramid / averaging add
    (their total is the average fill x every lot), then the closing order - a buy's opening
    orders are buys and its exit a sale, a sell's the other way round."""
    quantity = state.lots * lot
    opened = state.entry * quantity
    price = state.exit if state.exit is not None else (state.last if state.last is not None else state.entry_market)
    closed = price * quantity
    orders = 1 + state.pyramided + state.averaged
    if state.spec.sign > 0:
        return charges.buy(opened, orders) + charges.sell(closed)
    return charges.sell(opened, orders) + charges.buy(closed)


def _trail(state: LegState, bar: tuple[float, float, float, float]) -> None:
    """After a minute: tighten the leg's stop-loss by its trail (see :class:`Trail`)."""
    leg, trail = state.spec, state.spec.trail
    buying = leg.sign > 0
    _, high, low, close = bar
    first = _level(state.entry_market, leg.sl, leg.sl_kind, up=not buying) if leg.sl else None
    current = state.sl_level if state.sl_level is not None else first
    if trail.kind == "peak":
        # A stock's: below the best price since the entry, once it has gone far enough.
        best = high if buying else low
        state.trail_best = best if state.trail_best is None else (max if buying else min)(state.trail_best, best)
        gained = (state.trail_best - state.entry_market) * leg.sign
        start = state.entry_market * trail.y / 100 if trail.y_kind == "pct" else trail.y
        if trail.y and gained < start:
            return
        new = _level(state.trail_best, trail.x, trail.x_kind, up=not buying)
    elif trail.kind == "close":
        ref = state.trail_ref if state.trail_ref is not None else state.entry_market
        if not ((close > ref) if buying else (close < ref)):
            return
        state.trail_ref = close
        new = _level(close, leg.sl, leg.sl_kind, up=not buying)
    else:
        best = high if buying else low
        state.trail_best = best if state.trail_best is None else (max if buying else min)(state.trail_best, best)
        moved = (state.trail_best - state.entry_market) * leg.sign
        step = state.entry_market * trail.x / 100 if trail.x_kind == "pct" else trail.x
        if step <= 0 or moved < step:
            return
        shift = (state.entry_market * trail.y / 100 if trail.y_kind == "pct" else trail.y) * int(moved // step)
        new = first + shift * leg.sign
    if current is None or ((new > current) if buying else (new < current)):
        state.sl_level = new


def estimate_margin(states: list[LegState], spot: float | None, years: float, lot_size: int,
                    scan: float = 0.07) -> float | None:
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
    worst = max(base - value(spot * (1 + step * scan), shift) for step in MARGIN_STEPS for shift in MARGIN_IV_SHIFTS)
    exposure = sum(spot * s.spec.lots * lot_size for s in shorts) * EXPOSURE_PCT / 100
    return max(0.0, worst) + exposure + premium_paid


def _atm(spot: float, step: float) -> float:
    """The strike nearest the index; exactly half-way rounds down, as StockMock's
    does (NIFTY at 17375.00 -> 17350: every half-way day in its export)."""
    return math.ceil(spot / step - 0.5) * step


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


def _priced_near(bars: DayBars, kind: str, strike: float | None, ts: int, within: int = 900) -> bool:
    """Whether the strike has a price within ``within`` seconds up to the instant ``ts`` - or
    nothing does (the stored prices end there): only a strike the other strikes' prices go
    on without has left the stored range."""
    others = False
    for k in range(bisect_right(bars.timeline, ts) - 1, -1, -1):
        if ts - bars.timeline[k] > within:
            break
        minute = bars.bars[kind].get(bars.timeline[k], {})
        if strike in minute:
            return True
        others = others or bool(minute)
    return not others


def _estimate(bars: DayBars, state: "LegState", ts: int, expiry: date) -> float | None:
    """A held strike's price at ``ts`` when the stored prices no longer reach it (Dhan keeps
    ATM±N each minute): Black-Scholes from the index then and the strike's last implied
    volatility (its entry's, or 15%, when none is stored)."""
    spot = _spot_at(bars, ts)
    if spot is None or state.strike is None:
        return None
    iv = None
    for k in range(bisect_right(bars.timeline, ts) - 1, -1, -1):
        iv = bars.iv[state.spec.book].get(bars.timeline[k], {}).get(state.strike)
        if iv:
            break
    years = max((datetime.combine(expiry, time(15, 30), tzinfo=IST).timestamp() - ts) / (365 * 86400), 1 / (365 * 24 * 60))
    return max(0.05, black_scholes(state.spec.option_type, spot, state.strike, years, iv or state.entry_iv or 15.0))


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


def _choose_strike(bars: DayBars, leg: LegSpec, ts: int, spot: float | None, at_close: bool) -> float | None:
    """The leg's strike at the instant ``ts`` (or, with ``at_close``, at the close
    of the minute ``ts``), by its strike rule. The premium rules choose among the
    strikes stored then (ATM-10..+10). A leg in its own expiry chooses among that expiry's."""
    kind = leg.book
    if leg.strike_mode == "offset":
        return _strike_at(bars, kind, leg.offset, ts, spot, at_close=at_close)
    if spot is None or not bars.step:
        return None

    def price(option_type: str, strike: float) -> float | None:
        if at_close:
            bar = bars.bars[option_type].get(ts, {}).get(strike)
            return bar[3] if bar is not None else None
        return _price_at(bars, option_type, strike, ts)

    i = min(bisect_left(bars.timeline, ts), len(bars.timeline) - 1)
    stored = sorted(bars.bars[kind].get(bars.timeline[i], {})) if bars.timeline else []
    if not stored:
        return None
    atm = _atm(spot, bars.step)

    def nearest(level: float) -> float:
        return min(stored, key=lambda s: (abs(s - level), s))

    if leg.strike_mode == "atm_pct":
        return nearest(_atm(spot * (1 + leg.strike_value / 100), bars.step))
    straddle = None
    if leg.strike_mode in {"straddle_width", "straddle_premium"}:
        call, put = price(_book("CE", leg.expiry), atm), price(_book("PE", leg.expiry), atm)
        if call is None or put is None:
            return None
        straddle = call + put
    if leg.strike_mode == "straddle_width":
        return nearest(_atm(atm + leg.strike_value * straddle, bars.step))
    target = leg.strike_value if leg.strike_mode == "premium" else straddle * leg.strike_value / 100
    priced = [(s, p) for s in stored if (p := price(kind, s)) is not None]
    if leg.strike_match == "gte":
        priced = [(s, p) for s, p in priced if p >= target]
    elif leg.strike_match == "lte":
        priced = [(s, p) for s, p in priced if p <= target]
    if not priced:
        return None
    return min(priced, key=lambda sp: (abs(sp[1] - target), abs(sp[0] - atm)))[0]


def _hedge_strike(bars: DayBars, leg: LegSpec, ts: int, spot: float | None, at_close: bool,
                  expiry: date, parent_strike: float | None = None) -> tuple[float, float, float | None, bool] | None:
    """An associated hedge's strike at ``ts`` by its rule: (strike, premium, implied volatility,
    estimated). The stored strikes (ATM±10) and, beyond them up to ATM±HEDGE_STEPS, strikes priced
    by Black-Scholes from the index with the outermost stored strike's implied volatility on that
    side - a far hedge (a ₹5 premium, ATM+5%) is usually out there. ATM % is of the leg's own
    strike, as StockMock's hedges: a CE sold at 22700, +2.5% -> 23267.5 -> the 23250 strike; a PE
    sold at 22600, -2.5% -> 22035 -> 22050."""
    kind = leg.book
    if spot is None or not bars.step or not bars.timeline:
        return None
    i = min(bisect_left(bars.timeline, ts), len(bars.timeline) - 1)
    minute = bars.timeline[i]

    def stored_price(option_type: str, strike: float) -> float | None:
        if at_close:
            bar = bars.bars[option_type].get(ts, {}).get(strike)
            return bar[3] if bar is not None else None
        return _price_at(bars, option_type, strike, ts)

    stored = sorted(bars.bars[kind].get(minute, {}))
    if not stored:
        return None
    ivs = bars.iv[kind].get(minute, {})
    low_iv, high_iv = ivs.get(stored[0]), ivs.get(stored[-1])
    years = max((datetime.combine(expiry, time(15, 30), tzinfo=IST).timestamp() - ts) / (365 * 86400), 1 / (365 * 24 * 60))
    atm = _atm(spot, bars.step)
    chain: dict[float, tuple[float, float | None, bool]] = {}
    for k in range(-HEDGE_STEPS, HEDGE_STEPS + 1):
        strike = atm + k * bars.step
        price = stored_price(kind, strike) if strike in bars.bars[kind].get(minute, {}) else None
        if price is not None:
            chain[strike] = (price, ivs.get(strike), False)
        elif strike < stored[0] or strike > stored[-1]:
            iv = (low_iv if strike < stored[0] else high_iv) or 15.0
            chain[strike] = (max(0.05, black_scholes(leg.option_type, spot, strike, years, iv)), iv, True)
    if not chain:
        return None

    def at(level: float) -> tuple[float, float, float | None, bool]:
        strike = min(chain, key=lambda s: (abs(s - level), s))
        return (strike, *chain[strike])

    if leg.strike_mode == "offset":
        return at(atm + leg.offset * bars.step)
    if leg.strike_mode == "atm_pct":
        return at(_atm((parent_strike or spot) * (1 + leg.strike_value / 100), bars.step))
    straddle = None
    if leg.strike_mode in {"straddle_width", "straddle_premium"}:
        call, put = stored_price(_book("CE", leg.expiry), atm), stored_price(_book("PE", leg.expiry), atm)
        if call is None or put is None:
            return None
        straddle = call + put
    if leg.strike_mode == "straddle_width":
        return at(_atm(atm + leg.strike_value * straddle, bars.step))
    target = leg.strike_value if leg.strike_mode == "premium" else straddle * leg.strike_value / 100
    priced = list(chain.items())
    if leg.strike_match == "gte":
        priced = [(s, v) for s, v in priced if v[0] >= target]
    elif leg.strike_match == "lte":
        priced = [(s, v) for s, v in priced if v[0] <= target]
    if not priced:
        return None
    strike, value = min(priced, key=lambda sv: (abs(sv[1][0] - target), abs(sv[0] - atm)))
    return (strike, *value)


def _carry_checks(spec: Spec, timeline: list[int], i0: int, end: int, start_at: int) -> tuple[set[int], set[int]]:
    """For a position carried overnight: the minutes of later days before their
    first check (the open + ``next_day_check`` minutes), which pass unwatched, and
    each later day's first watched minute, where a level crossed overnight fills
    at the price then - it never traded."""
    paused: set[int] = set()
    first: set[int] = set()
    opens = SESSIONS.get(spec.underlying, DEFAULT_SESSION)[0]
    check = (opens.hour * 60 + opens.minute + spec.next_day_check) * 60
    entry_day = (start_at + 19800) // 86400
    seen: set[int] = set()
    for j in range(i0, end):
        day_number = (timeline[j] + 19800) // 86400
        if day_number == entry_day:
            continue
        if timeline[j] < day_number * 86400 - 19800 + check:
            paused.add(j)
        elif day_number not in seen:
            seen.add(day_number)
            first.add(j)
    return paused, first


def play_day(store: HistoryStore, spec: Spec, day: date, bars: DayBars, calendar=None,
             exit_day: date | None = None, expiry: date | None = None,
             seconds: Callable[..., tuple[str | None, str | None]] | None = None) -> dict[str, Any]:
    """One trade of the strategy, entered on ``day``: what was traded, when it
    exited and why. ``bars`` run to ``exit_day`` (a later day for an overnight
    or positional trade), whose exit time closes what is still open; ``expiry``
    is the options' (the next one for a trade carried over an expiry day).
    ``seconds`` (backtest.seconds.Resolver) settles a minute that reached both a
    stop-loss and a target from 1-second prices, with ``spec.inside_minute`` "seconds"."""
    base = {"date": day.isoformat(), "weekday": WEEKDAY_NAMES[day.weekday()]}
    timeline = bars.timeline
    start_at = _epoch(day, spec.breakout.start if spec.breakout else spec.entry)
    stop_at = _epoch(exit_day or day, spec.exit)
    i0 = bisect_left(timeline, start_at)
    end = bisect_left(timeline, stop_at)  # the minutes before the exit time are watched
    if i0 >= len(timeline) or timeline[i0] - start_at > 300 or end <= i0:
        return {**base, "traded": False, "reason": "no stored prices at the entry time"}
    paused, overnight = _carry_checks(spec, timeline, i0, end, start_at) if exit_day not in (None, day) else (set(), set())
    range_end_at = _epoch(day, spec.breakout.end) if spec.breakout else start_at
    watch_from = bisect_left(timeline, range_end_at)
    slip = spec.slippage_pct / 100
    spot0 = _spot_at(bars, start_at)
    positions: list[LegState] = []
    #: (leg, "sl" | "tp") -> re-entries used
    used: dict[tuple[int, str], int] = defaultdict(int)
    #: Minutes that reached both a stop-loss and a target, and how each was decided.
    both_minutes: list[dict[str, Any]] = []

    def inside_order(state: LegState, ts: int, opened: float, sl: float, target: float, buying: bool) -> str:
        """A minute reached both the stop-loss and the target: which came first (spec.inside_minute)."""
        policy = spec.inside_minute
        decided = by = None
        if policy in ("shape", "seconds"):
            # The open is the minute's first price: a level it opened past came first.
            if (buying and opened <= sl) or (not buying and opened >= sl):
                decided, by = "sl", "the minute opened past the stop-loss"
            elif (buying and opened >= target) or (not buying and opened <= target):
                decided, by = "tp", "the minute opened past the target"
            elif policy == "seconds" and seconds is not None:
                decided, by = seconds(state, ts, sl, target, buying, expiry_of(state.spec))
            if decided is None:
                decided = "sl" if abs(opened - sl) <= abs(opened - target) else "tp"
                by = "the candle's shape" + (" (no 1-second prices kept)" if policy == "seconds" else "")
        elif policy == "tg_first":
            decided, by = "tp", "the target first (best case)"
        else:
            decided, by = "sl", "the stop-loss first (worst case)"
        both_minutes.append({"time": ts, "clock": _clock(ts), "leg": state.label, "strike": state.strike,
                       "type": state.spec.option_type, "sl": round(sl, 2), "target": round(target, 2),
                       "first": decided, "by": by,
                       "settled": by.startswith("1-second") or by.startswith("the minute opened")})
        return decided

    def begin(leg: LegSpec, j: int, at_close: bool, label: str, branch: Branch | None = None) -> LegState:
        """A position of ``leg``: at the entry time (the first tick of minute ``j``),
        or at the close of minute ``j`` (re-execute, a journey's next leg). A Smart Journey
        ``branch`` waiting for the premium to move: from its price at that close."""
        state = LegState(spec=leg, slip=slip, label=label)
        positions.append(state)
        ts = timeline[j]
        if at_close:
            candle = _spot_bar(bars, ts)
            spot = candle[3] if candle is not None else bars.spot.get(ts)
        else:
            ts, spot = start_at, spot0
        strike = _choose_strike(bars, leg, ts, spot, at_close)
        if at_close:
            bar = bars.bars[leg.book].get(ts, {}).get(strike) if strike is not None else None
            price = bar[3] if bar is not None else None
        else:
            price = _price_at(bars, leg.book, strike, ts)
        if price is None:
            state.status, state.reason = "skipped", "no price for this strike at the start"
            return state
        state.strike, state.last = strike, price
        after = j + 1 if at_close else j
        if branch is not None and branch.wait == "prem":
            # Smart Journey: until the premium moves the leg's way - a sell's falls, a buy's rises.
            state.status, state.watch_index, state.via = "waiting", after, "prem"
            state.trigger_up = leg.sign > 0
            state.trigger = _level(price, branch.wait_pct, "pct", state.trigger_up)
        elif leg.wait:
            # Wait & Trade from the strike's price then.
            state.status, state.watch_index = "waiting", after
            state.trigger_up = leg.wait_dir == "up"
            state.trigger = _level(price, leg.wait, leg.wait_kind, state.trigger_up)
        else:
            # As StockMock (Settings, on by default): filled at the price less the slippage for a sell
            # (plus for a buy), the stop-loss and target measured from that fill, and the slippage
            # counted again on the P&L - its exports show the entry 2 x the slippage from the price.
            fill = price * (1 + leg.sign * slip) if spec.trigger_slippage else price
            state.status, state.entry_market, state.entry_ts, state.first_entry = "open", fill, ts, fill
            state.watch_index, state.gap_from = after, j + 1
            state.entry_iv = bars.iv[leg.book].get(timeline[j], {}).get(strike)
        return state

    def edge_trigger(state: LegState, high: float, low: float) -> None:
        """The level a breakout leg waits for: its range edge, or (a premium's
        range) Wait & Trade from that edge. Wait & Trade is always on the
        premium: after an index breakout it measures from the premium then."""
        leg = state.spec
        state.range_high, state.range_low = high, low
        edge = high if leg.on == "high" else low
        if leg.wait and not state.on_index:
            state.trigger_up = leg.wait_dir == "up"
            state.trigger = _level(edge, leg.wait, leg.wait_kind, state.trigger_up)
        else:
            state.trigger_up, state.trigger, state.strict = leg.on == "high", edge, True
        state.status, state.watch_index = "waiting", watch_from

    def smart_follow(state: LegState, j: int, why: str) -> None:
        """Smart Journey: the branch for this exit - a stop-loss in profit takes SL Profit when
        there is one - then its leg, after its wait; a repeat at most its times a day, a path at
        most ``spec.smart_moves`` moves."""
        paths, leg = state.paths, state.spec
        if why == "tp":
            branch = paths.tp
        else:
            profit = (state.exit_market is not None and state.entry_market is not None
                      and (state.exit_market - state.entry_market) * leg.sign > 0)
            branch = paths.sl_profit if profit and paths.sl_profit is not None else paths.sl
        if branch is None or state.moves >= spec.smart_moves:
            return
        if branch.repeat:
            if used[(id(branch), "repeat")] >= branch.repeat:
                return
            used[(id(branch), "repeat")] += 1
            label, then = f"{branch.to.name} repeat {used[(id(branch), 'repeat')]}", branch.loop
        else:
            label, then = branch.to.name, branch.paths
        entered = begin(branch.to, j, at_close=True, label=label, branch=branch)
        entered.paths, entered.moves = then, state.moves + 1
        entered.via = entered.via or "journey"

    def follow(state: LegState, j: int, why: str) -> None:
        """What the leg does after its stop-loss ("sl") or target ("tp") in minute ``j``."""
        if state.paths is not None:
            smart_follow(state, j, why)
            return
        leg = state.spec
        rule = leg.on_sl if why == "sl" else leg.on_tp
        if rule is None:
            return
        if rule.action == "next_leg":
            begin(rule.leg, j, at_close=True, label=rule.leg.name)
            return
        key = (id(leg), why)
        if used[key] >= rule.count:
            return
        used[key] += 1
        label = f"{leg.name} {rule.action.replace('_', '-')} {used[key]}"
        if rule.action == "re_execute":
            begin(leg, j, at_close=True, label=label)
            return
        # Re-entry and re-cost: the same strike, at a price it comes back to.
        bar = bars.bars[leg.book].get(timeline[j], {}).get(state.strike)
        close = bar[3] if bar is not None else state.exit_market
        again = LegState(spec=leg, slip=slip, label=label, strike=state.strike, last=close,
                         first_entry=state.first_entry, status="waiting", watch_index=j + 1)
        if leg.wait:
            # Quantiply: Wait & Trade from this minute's close (re-entry), or from the previous entry (re-cost).
            reference = close if rule.action == "re_entry" else state.entry_market
            again.trigger_up = leg.wait_dir == "up"
            again.trigger = _level(reference, leg.wait, leg.wait_kind, again.trigger_up)
        else:
            again.trigger = state.entry_market if rule.action == "re_entry" else state.first_entry
            again.trigger_up = again.trigger > close
        positions.append(again)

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

    for leg in spec.legs:
        if not spec.breakout:
            begin(leg, i0, at_close=False, label=leg.name)
            continue
        state = LegState(spec=leg, slip=slip, label=leg.name)
        positions.append(state)
        if spec.breakout.on == "underlying":
            if index_range is None or watch_from >= end:
                state.status, state.reason = "skipped", "no index prices in the range"
            else:
                state.on_index = True
                edge_trigger(state, *index_range)
            continue
        strike = _choose_strike(bars, leg, start_at, spot0, at_close=False)
        price = _price_at(bars, leg.book, strike, start_at)
        if price is None:
            state.status, state.reason = "skipped", "no price for this strike at the start"
            continue
        state.strike, state.last = strike, price
        # The premium's own range, from the first tick of the start time to the first of the end time.
        inside = [b for b in (bars.bars[leg.book].get(ts, {}).get(strike) for ts in timeline[i0:watch_from])
                  if b is not None]
        if not inside or watch_from >= end:
            state.status, state.reason = "skipped", "no prices in the range"
            continue
        highs, lows = [b[1] for b in inside], [b[2] for b in inside]
        tick = bars.bars[leg.book].get(range_end_at, {}).get(strike)
        if tick is not None:
            highs.append(tick[0])
            lows.append(tick[0])
        edge_trigger(state, max(highs), min(lows))
    if spec.smart_journey:
        for state in positions:          # the strategy's own legs, as entered: their journeys' roots
            state.paths = state.spec.paths
    if all(s.status == "skipped" for s in positions):
        return {**base, "traded": False, "reason": "; ".join(sorted({s.reason for s in positions}))}

    lot = spec.lot_for(day) * spec.multiplier
    best = worst = 0.0
    profit_peak: float | None = None     # the best P&L at a minute's close, for Protect The Profits
    overall = ""
    held_expiry = (expiry or _expiry(spec.underlying, spec.series, day, calendar)) if spec.instrument == "option" else None

    def expiry_of(leg: LegSpec) -> date | None:
        """A leg's contract's expiry: the trade's, or its own expiry's (next weekly, monthly...)."""
        if held_expiry is None or not leg.expiry:
            return held_expiry
        return _leg_expiry(spec.underlying, leg.expiry, day, calendar)

    def to_cost(hit: LegState, j: int) -> None:
        """Move SL to cost: every other open leg's stop-loss to its entry price, if that is tighter -
        from the next minute (the rest of this one came before the stop-loss that moved it)."""
        for other in positions:
            if other is hit or other.parent is not None or other.status != "open" or other.entry_market is None:
                continue
            buying = other.spec.sign > 0
            current = (other.sl_level if other.sl_level is not None
                       else _level(other.entry_market, other.spec.sl, other.spec.sl_kind, up=not buying) if other.spec.sl else None)
            cost = other.entry_market
            if current is None or ((cost > current) if buying else (cost < current)):
                # Already past its cost (in loss too): it fills where the next minute opens, not at the cost.
                beyond = other.last is not None and ((other.last <= cost) if buying else (other.last >= cost))
                other.pre_cost_sl, other.cost_from = current, j + 1
                other.sl_level, other.at_cost, other.cost_gap = cost, True, beyond

    def mtm_level(value: float | None, kind: str) -> float:
        """The overall stop-loss / target in rupees: as set, or a % of the strategy's legs' entry
        premiums (their first entries, lots counted) x the lot - the lot size (NIFTY 65, SENSEX 20,
        crude oil 100) x the multiplier: (CE + PE) x MTM % x lot. None until a leg has entered."""
        if not value:
            return 0.0
        if kind != "pct":
            return value
        base = sum(s.entry * s.spec.lots for s in positions
                   if s.parent is None and s.spec in spec.legs and s.label == s.spec.name and s.entry is not None) * lot
        return base * value / 100

    def hedge_pass(ts: int) -> None:
        """Associated hedges: one enters when its leg has (at the same instant - a time entry's
        first tick, else the close of the entry's minute) and exits when the leg has."""
        for parent in list(positions):
            hedge = parent.spec.hedge
            if hedge is None or parent.hedge_state is not None or parent.entry_ts is None or held_expiry is None:
                continue
            at_open = parent.entry_ts == start_at and not parent.spec.wait and not spec.breakout
            spot = _spot_at(bars, parent.entry_ts) if at_open else (
                (_spot_bar(bars, parent.entry_ts) or (None, None, None, bars.spot.get(parent.entry_ts)))[3])
            chosen = _hedge_strike(bars, hedge, parent.entry_ts, spot, not at_open, expiry_of(hedge), parent.strike)
            state = LegState(spec=hedge, slip=slip, label=hedge.name, parent=parent)
            parent.hedge_state = state
            positions.append(state)
            if chosen is None:
                state.status, state.reason = "skipped", "no strike for the hedge"
                continue
            strike, price, iv, estimated = chosen
            fill = price * (1 + hedge.sign * slip) if spec.trigger_slippage else price
            state.strike, state.status, state.entry_ts, state.entry_market = strike, "open", parent.entry_ts, fill
            state.first_entry, state.last, state.entry_iv, state.estimated = fill, price, iv, estimated
            state.watch_index = len(timeline)  # nothing of its own to watch
        for state in positions:
            parent = state.parent
            if parent is None or state.status != "open" or parent.status != "closed":
                continue
            closing = parent.exit_ts
            bar = bars.bars[state.spec.book].get(closing, {}).get(state.strike)
            if parent.reason in ("Exit time", "Period end"):
                price = _price_at(bars, state.spec.book, state.strike, closing) if bar is not None else None
            else:
                price = bar[3] if bar is not None else None
            if price is None and held_expiry is not None:
                price = _estimate(bars, state, closing, expiry_of(state.spec))
                state.estimated = state.estimated or price is not None
            state.status, state.exit_ts, state.reason = "closed", closing, f"with {parent.label}"
            state.exit_market = price if price is not None else state.last
            state.last = state.exit_market

    for j in range(i0, end):
        if j in paused:
            continue
        ts = timeline[j]
        carried_in = j in overnight  # the first watched minute of a later day
        for state in list(positions):  # a re-entry made in this minute starts after it
            leg = state.spec
            if state.status == "waiting":
                if j < state.watch_index:
                    continue
                if state.on_index:
                    candle = _spot_bar(bars, ts)
                    if candle is None or not _broke(candle[1], candle[2], state.trigger, state.trigger_up, state.strict):
                        continue
                    # At the end of this minute: the leg's strike by the index then, at its close.
                    strike = _choose_strike(bars, leg, ts, candle[3], at_close=True)
                    bar = bars.bars[leg.book].get(ts, {}).get(strike) if strike is not None else None
                    if bar is None:
                        state.status, state.reason = "skipped", "no price for the strike at the breakout"
                        continue
                    if leg.wait:
                        # Wait & Trade on the premium, from its price at the breakout.
                        state.on_index, state.strict, state.strike, state.last = False, False, strike, bar[3]
                        state.trigger_up = leg.wait_dir == "up"
                        state.trigger = _level(bar[3], leg.wait, leg.wait_kind, state.trigger_up)
                        state.watch_index = j + 1
                        continue
                    state.strike, state.status, state.entry_market, state.entry_ts = strike, "open", bar[3], ts
                    state.first_entry = bar[3]
                    state.watch_index = state.gap_from = j + 1
                    state.entry_iv = bars.iv[leg.book].get(ts, {}).get(strike)
                    state.last = bar[3]
                    continue
                bar = bars.bars[leg.book].get(ts, {}).get(state.strike)
                if bar is None:
                    continue
                opened, high, low, close = bar
                if not _broke(high, low, state.trigger, state.trigger_up, state.strict):
                    state.last = close
                    continue
                level, up = state.trigger, state.trigger_up
                past = (spec.gap_fills or carried_in) and (opened > level if up else opened < level)
                fill = opened if past else level
                if spec.trigger_slippage:
                    # As StockMock: the fill is the level plus the slippage, and SL / target follow from it.
                    fill *= 1 + leg.sign * slip
                state.status, state.entry_market, state.entry_ts = "open", fill, ts
                if state.first_entry is None:
                    state.first_entry = state.entry_market
                # Stop-loss and target count from this minute on (the rest of it came after the entry).
                state.watch_index, state.gap_from = j, j + 1
                state.entry_iv = bars.iv[leg.book].get(ts, {}).get(state.strike)
            if state.status != "open":
                continue
            bar = bars.bars[leg.book].get(ts, {}).get(state.strike)
            if bar is None and state.parent is not None:
                # A hedge beyond the stored strikes: its value now, for the MTM (overall stop-loss / target).
                if (spec.overall_sl or spec.overall_target) and held_expiry is not None:
                    state.last = _estimate(bars, state, ts, expiry_of(state.spec)) or state.last
                continue
            if bar is None:
                state.carried = True
                continue
            opened, high, low, close = bar
            if j >= state.watch_index:
                buying = leg.sign > 0
                gaps = (spec.gap_fills and j >= state.gap_from) or carried_in
                if leg.pyramid or leg.average:
                    _ladder(state, bar, gaps, slip, spec.trigger_slippage,
                            float(spec.lot_size) if spec.instrument == "equity" else 1.0)
                waiting_cost = state.at_cost and j < state.cost_from     # moved this minute: from the next
                sl = None
                if leg.sl or (state.sl_level is not None and not waiting_cost):
                    sl = (state.pre_cost_sl if waiting_cost else state.sl_level if state.sl_level is not None
                          else _level(state.entry_market, leg.sl, leg.sl_kind, up=not buying))
                tgt = _level(state.entry_market, leg.target, leg.target_kind, up=buying) if leg.target else None
                sl_hit = sl is not None and ((buying and low <= sl) or (not buying and high >= sl))
                tp_hit = tgt is not None and ((buying and high >= tgt) or (not buying and low <= tgt))
                # One minute reaching both: which came first is the setting's (the stop-loss, as always, by default).
                first = (inside_order(state, ts, opened, sl, tgt, buying) if sl_hit and tp_hit
                         else "sl" if sl_hit else "tp" if tp_hit else None)
                if first == "sl":
                    # A stop moved to cost after the price had passed it fills where the price opens.
                    gapped = ((gaps or (state.cost_gap and not waiting_cost))
                              and ((buying and opened <= sl) or (not buying and opened >= sl)))
                    state.status, state.exit_market, state.exit_ts = "closed", opened if gapped else sl, ts
                    state.reason = ("SL at cost" if state.at_cost and not waiting_cost
                                    else "Trailing SL" if state.sl_level is not None and not state.at_cost else "Stop-loss")
                    follow(state, j, "sl")
                    if spec.move_sl_to_cost:
                        to_cost(state, j)
                    continue
                if first == "tp":
                    gapped = gaps and ((buying and opened >= tgt) or (not buying and opened <= tgt))
                    state.status, state.exit_market, state.exit_ts, state.reason = "closed", opened if gapped else tgt, ts, "Target"
                    follow(state, j, "tp")
                    continue
                if leg.trail and (leg.sl or leg.trail.kind == "peak"):
                    _trail(state, bar)
            state.last = close
        hedge_pass(ts)
        mtm = sum(s.pnl_points() for s in positions) * lot
        best, worst = max(best, mtm), min(worst, mtm)
        exits = {id(s): s.last for s in positions if s.status == "open"}
        sl_level, target_level = mtm_level(spec.overall_sl, spec.overall_sl_kind), mtm_level(spec.overall_target, spec.overall_target_kind)
        # The floor the P&L may not fall to: the overall stop-loss (a loss), or the profit kept by
        # "Protect The Profits" (as the minutes before this one left it) - whichever is higher.
        floors = [(-sl_level, "Overall stop-loss")] if sl_level else []
        kept = spec.protect.kept(profit_peak) if spec.protect is not None else None
        if kept is not None:
            floors.append((kept, spec.protect.label(profit_peak)))
        floor, floor_label = max(floors) if floors else (None, "")
        hit = (floor_label if floor is not None and mtm <= floor
               else "Overall target" if target_level and mtm >= target_level else "")
        if not hit and not spec.mtm_on_close and (floor is not None or target_level):
            # Within the minute: the worst case (each open leg at its adverse
            # extreme) for the stop-loss, the best case for the target; exits
            # are where the MTM equals the level, between close and extreme.
            moving = [s for s in positions if s.status == "open" and j >= s.watch_index
                      and bars.bars[s.spec.book].get(ts, {}).get(s.strike) is not None]

            def extreme(s: LegState, adverse: bool) -> float:
                _, high, low, _ = bars.bars[s.spec.book][ts][s.strike]
                return (low if s.spec.sign > 0 else high) if adverse else (high if s.spec.sign > 0 else low)

            for level, adverse, label in ((floor, True, floor_label), (target_level, False, "Overall target")):
                if level is None or (not adverse and not level):
                    continue
                far = mtm + sum(s.spec.sign * (extreme(s, adverse) - s.last) * s.spec.lots for s in moving) * lot
                if (adverse and far <= level) or (not adverse and far >= level):
                    f = (level - mtm) / (far - mtm) if far != mtm else 0.0
                    for s in moving:
                        exits[id(s)] = s.last + f * (extreme(s, adverse) - s.last)
                    hit = label
                    break
        if hit:
            for s in positions:
                if s.status == "open":
                    s.status, s.exit_market, s.exit_ts, s.reason = "closed", exits[id(s)], ts, hit
                elif s.status == "waiting":
                    s.status, s.reason = "skipped", "not entered before the overall exit"
            overall = hit
            break
        if spec.protect is not None:
            profit_peak = mtm if profit_peak is None else max(profit_peak, mtm)
    for s in positions:
        if s.status == "open" and s.parent is not None:
            continue  # a hedge exits with its leg, below
        if s.status == "open":
            # The exit time's first tick: that minute's open, or the last close before it.
            price = _price_at(bars, s.spec.book, s.strike, stop_at)
            if held_expiry is not None and not _priced_near(bars, s.spec.book, s.strike, stop_at):
                # The strike left the stored ATM±N (the index moved far): its last price is stale.
                estimate = _estimate(bars, s, stop_at, expiry_of(s.spec))
                if estimate is not None:
                    price, s.estimated = estimate, True
            s.status, s.exit_ts, s.reason = "closed", stop_at, "Period end" if spec.by_day else "Exit time"
            s.exit_market = price if price is not None else s.last
            s.last = s.exit_market
        elif s.status == "waiting":
            s.status = "skipped"
            s.reason = ("journey's premium move not reached" if s.via == "prem"
                        else "re-entry level not reached" if s.label != s.spec.name
                        else "no range break before the exit time" if spec.breakout and s.spec in spec.legs
                        else "Wait & Trade level not reached")
    hedge_pass(stop_at)  # hedges whose legs closed at the exit time
    entered = [s for s in positions if s.entry_market is not None]
    if not entered:
        return {**base, "traded": False,
                "reason": "; ".join(sorted({s.reason for s in positions if s.spec in spec.legs}))}
    first_entry = min(s.entry_ts for s in entered)
    last_exit = max(s.exit_ts for s in entered)
    points = sum(s.pnl_points() for s in positions)
    charged = sum(position_charges(spec.charges, s, lot) for s in entered) if spec.charges else 0.0
    # The margin of the position as first entered (re-entries replace legs that have exited).
    opening = [s for s in entered if s.entry_ts == first_entry]
    if spec.instrument == "equity":
        # A stock or ETF: the capital the position takes (price x quantity), no leverage counted -
        # every add included (the average price x all the lots is what was paid).
        margin = sum(s.entry_market * s.lots for s in opening) * lot
    elif spec.instrument == "future":
        # A future: the notional at the scan's move (crude ±12%), as the exchange's margin roughly is.
        margin = sum(s.entry_market * s.lots for s in opening) * lot * MARGIN_SCAN.get(spec.underlying, 0.12)
    else:
        expiry = expiry or _expiry(spec.underlying, spec.series, day, calendar)
        years = (datetime.combine(expiry, time(15, 30), tzinfo=IST).timestamp() - first_entry) / (365 * 86400)
        margin = estimate_margin(opening, _spot_at(bars, first_entry), years, lot, MARGIN_SCAN.get(spec.underlying, 0.07))
    shown = [s for s in positions if s.entry_market is not None or s.label == s.spec.name]
    return {
        **base,
        "traded": True,
        "lot": lot,
        "entry_time": _clock(first_entry),
        "exit_time": _clock(last_exit),
        "exit_date": ist_day(last_exit),
        "expiry": expiry.isoformat() if spec.instrument == "option" else None,
        # The sessions the trade was open in (1 for one closed the day it began).
        "sessions": len({(ts + 19800) // 86400 for ts in (first_entry, last_exit, *timeline[i0:end])
                         if first_entry <= ts <= last_exit}),
        "points": round(points, 2),
        # After the charges (Settings), when they are taken; the points are before them.
        "pnl": round(points * lot - charged, 2),
        "charges": round(charged, 2),
        "slippage": round(sum(s.slippage_points() for s in entered) * lot, 2),
        "margin": round(margin, 0) if margin is not None else None,
        "best": round(best, 2),
        "worst": round(worst, 2),
        "exit_reason": overall or ", ".join(sorted({s.reason for s in entered if s.parent is None})),
        "carried": any(s.carried for s in entered),
        # Positions after the first ones: re-entries and journey legs.
        "follow_ups": len([s for s in entered if s.parent is None])
        - len([s for s in entered if s.label == s.spec.name and s.spec in spec.legs]),
        # Pyramid / reverse pyramid: adds made to the positions.
        "pyramided": sum(s.pyramided for s in entered),
        "averaged": sum(s.averaged for s in entered),
        "estimated": sum(s.estimated for s in entered if s.parent is None),
        # Minutes that reached both a stop-loss and a target, and how each was decided.
        "inside_minute": both_minutes,
        # Associated hedges: their P&L (the cost of the protection), and how many were priced beyond the stored strikes.
        "hedge_pnl": round(sum(s.pnl_points() for s in entered if s.parent is not None) * lot, 2),
        "hedges_estimated": sum(s.estimated for s in entered if s.parent is not None),
        "legs": [s.to_dict() for s in shown],
    }


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #

class StoredCalendar:
    """Trading days as the stored daily index candles record them - a holiday
    has none, so an expiry a holiday moved lands on the day it really was -
    and the exchange calendar (or weekdays) outside the stored years. Weekend
    and Muhurat sessions are not trading days here, as in the exchanges'
    holiday lists. With ``store``, the expiry dates of the stored history are
    the days it really rolled to the next expiry (:func:`observed_expiries`)."""

    def __init__(self, days: set[date], fallback=None, store: HistoryStore | None = None,
                 underlying: str | None = None) -> None:
        self.days = days
        self.first, self.last = min(days), max(days)
        self.fallback = fallback
        self.store, self.underlying = store, underlying
        self._expiries: dict[str, tuple[list[date], date] | None] = {}

    def is_trading_day(self, day: date) -> bool:
        if self.first <= day <= self.last:
            return day in self.days
        return _is_trading_day(day, self.fallback)

    def expiries(self, series: str) -> tuple[list[date], date] | None:
        if series not in self._expiries:
            self._expiries[series] = (observed_expiries(self.store, self.underlying, series, self)
                                      if self.store is not None and self.underlying else None)
        return self._expiries[series]


def stored_calendar(store: HistoryStore, underlying: str, calendar=None):
    """A :class:`StoredCalendar` from the index's daily candles (MCX crude: the
    days its prices were stored), without weekend and Muhurat sessions (halted
    days count - they were normal days); ``calendar`` when none are stored."""
    if isinstance(calendar, StoredCalendar) or underlying not in UNDERLYINGS:
        return calendar
    if underlying in ONLY_SERIES:
        days = {date.fromisoformat(d) for d in store.option_days_available(underlying, ONLY_SERIES[underlying])}
    else:
        days = {date.fromisoformat(ist_day(row["ts"])) for row in store.candles(underlying, "1d", 0, 2**31)}
    days = {d for d in days if not not_a_regular_day(d)}
    return StoredCalendar(days, calendar, store, underlying) if days else calendar


#: (history file, underlying, series, days stored, last day) -> the observed expiries, so runs share them.
_OBSERVED: dict[tuple[str, str, str, int, str], tuple[list[date], date] | None] = {}


def observed_expiries(store: HistoryStore, underlying: str, series: str, calendar=None) -> tuple[list[date], date] | None:
    """The stored history's expiry days - where it rolled to the next expiry (its
    ATM straddle closing near nothing and opening many times larger the next
    morning) - and the last stored day. A rule-estimated expiry with no roll
    within a few days of it is kept (a roll the data does not show). Holiday-
    and Diwali-moved expiries, MCX's crude calendar and contracts like April
    2025's NIFTY monthly (rolled on Wednesday the 30th) come out as traded."""
    available = store.option_days_available(underlying, series)
    if len(available) < 2:
        return None
    key = (str(store.path), underlying, series, len(available), available[-1])
    if key not in _OBSERVED:
        days = atm_days(store, underlying, series)
        rolls = {today.day for today, tomorrow in zip(days, days[1:])
                 if today.close and tomorrow.open and tomorrow.open / today.close >= ROLL_RATIO}
        rules = {d.day for d in days[:-1] if expiry_for(underlying, series, d.day, calendar) == d.day}
        near = 3 if series == "WEEK" else 10
        kept = {r for r in rules if not any(abs((r - o).days) <= near for o in rolls)}
        _OBSERVED[key] = (sorted(rolls | kept), days[-1].day)
    return _OBSERVED[key]


def _leg_expiry(underlying: str, expiry: str, day: date, calendar=None) -> date:
    """The expiry of a leg's own contract on ``day``: the nearest of its series, or the one after it."""
    series, code = LEG_EXPIRIES[expiry]
    nearest = _expiry(underlying, series, day, calendar)
    return nearest if code == 1 else _expiry(underlying, series, date.fromordinal(nearest.toordinal() + 1), calendar)


def _expiry(underlying: str, series: str, day: date, calendar=None) -> date:
    """The expiry of the nearest contract on ``day``: as the stored history rolled,
    where it is stored; else by the exchanges' rules."""
    if isinstance(calendar, StoredCalendar) and calendar.underlying == underlying:
        observed = calendar.expiries(series)
        if observed and day <= observed[1]:
            k = bisect_left(observed[0], day)
            if k < len(observed[0]):
                return observed[0][k]
    return expiry_for(underlying, series, day, calendar)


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


def _stored_days(store: HistoryStore, spec: Spec) -> list[str]:
    """The days the strategy's prices are stored for (daily candles for a hold of months or years;
    the recorded days for a tick-by-tick run)."""
    if spec.prices == "ticks":
        from backend.backtest import tick_bars

        return tick_bars.recorded_days(tick_bars.tick_store(store), spec.underlying)
    if spec.instrument == "future":
        return future_days(store, spec)
    if spec.instrument == "equity":
        return store.candle_days(candle_key(spec), "1d" if spec.by_day else "1m")
    return store.option_days_available(spec.underlying, spec.series)


def _period(day: str, unit: str) -> str:
    return day[:7] if unit == "month" else day[:4]


def _period_entries(available: list[str], spec: Spec) -> list[date]:
    """A hold of months or years: the ``period_day``-th trading day of each month
    (or year) in the range - counted among all its stored days."""
    seen: dict[str, int] = defaultdict(int)
    out = []
    for text in available:
        key = _period(text, spec.hold_unit)
        seen[key] += 1
        if seen[key] == spec.period_day and spec.start <= date.fromisoformat(text) <= spec.end:
            out.append(date.fromisoformat(text))
    return out


def _shift_period(key: str, unit: str, by: int) -> str:
    if unit == "year":
        return str(int(key) + by)
    year, month = int(key[:4]), int(key[5:7]) - 1 + by
    return f"{year + month // 12:04d}-{month % 12 + 1:02d}"


#: Expiry code of the next expiry's prices, stored for the expiry days (backend/market_data/next_expiry.py).
NEXT_EXPIRY_CODE = 2
NO_NEXT_EXPIRY = ("the next expiry's prices are not stored for this expiry day "
                  "(run.py --next-expiry-history, COMMANDS.txt N3e)")


def _trade_expiry(spec: Spec, day: date, calendar=None) -> date:
    """The expiry a trade entered on ``day`` is in: the nearest - or, carried over
    an expiry day with ``next_expiry``, the one after it (a positional trade out
    on the expiry day itself stays a trade of that day's expiring contract)."""
    expiry = _expiry(spec.underlying, spec.series, day, calendar)
    carried = spec.trade_type == "overnight" or (spec.trade_type == "positional" and spec.exit_dte > 0)
    if expiry == day and spec.instrument == "option" and carried and spec.next_expiry:
        expiry = _expiry(spec.underlying, spec.series, date.fromordinal(day.toordinal() + 1), calendar)
    return expiry


def _exit_position(spec: Spec, available: list[str], at: int, calendar=None) -> tuple[int | None, str | None]:
    """Where in ``available`` a trade entered on ``available[at]`` exits, or why it cannot be held.

    Options never cross an expiry: the stored prices are the nearest expiry's,
    so after it they would be another contract's. Crude futures (the near
    month, whose options' expiry stands for the roll) do not either."""
    day = date.fromisoformat(available[at])
    if spec.trade_type == "intraday":
        return at, None
    if spec.by_day:
        last = _period(available[-1], spec.hold_unit)
        target = _shift_period(_period(available[at], spec.hold_unit), spec.hold_unit, spec.hold - 1)
        if target >= last:
            return None, "the holding period is not over yet"
        ends = [k for k in range(at, len(available)) if _period(available[k], spec.hold_unit) <= target]
        return ends[-1], None
    if spec.instrument == "option" and spec.trade_type == "positional":
        expiry = _trade_expiry(spec, day, calendar)
        to_go = days_to_expiry(day, expiry, calendar)
        if to_go < spec.exit_dte:
            return None, f"fewer than {spec.exit_dte} trading days to expiry - past the exit day"
        for k in range(at, len(available)):
            here = date.fromisoformat(available[k])
            left = days_to_expiry(here, expiry, calendar) if here <= expiry else -1
            if left == spec.exit_dte:
                return k, None
            if left < spec.exit_dte:
                break
        return None, "no stored prices for the exit day"
    k = at + (1 if spec.trade_type == "overnight" else spec.hold)
    expiry = None
    if spec.instrument == "option":
        expiry = _trade_expiry(spec, day, calendar)
        if expiry == day:
            return None, "an expiry day: its options expire before the next day (carrying into the next expiry is off in Settings)"
    elif spec.instrument == "future":
        expiry = _expiry(spec.underlying, ONLY_SERIES.get(spec.underlying, "MONTH"), day, calendar)
    if k >= len(available):
        return None, "the holding period is not over yet"
    if expiry is not None and date.fromisoformat(available[k]) > expiry:
        return None, "the contract expires before the exit day"
    return k, None


def _days(store: HistoryStore, spec: Spec, calendar=None) -> tuple[list[date], dict[str, int], list[dict[str, str]]]:
    """The days the strategy trades, how many others the filters left out, and
    which special sessions or halts were left out (and why)."""
    out = []
    left_out: dict[str, int] = defaultdict(int)
    special: list[dict[str, str]] = []
    vix = vix_by_day(store) if spec.vix_min is not None or spec.vix_max is not None else {}
    available = _stored_days(store, spec)
    if spec.by_day:
        return _period_entries(available, spec), {}, []
    exchange = exchange_of(spec.underlying, spec.instrument)
    for text in available:
        day = date.fromisoformat(text)
        if not spec.start <= day <= spec.end:
            continue
        if spec.regular_days:
            irregular = why_special(day, exchange)
            if irregular:
                left_out[irregular[0]] += 1
                special.append({"date": text, "why": irregular[1]})
                continue
        if spec.dte is not None:
            dte = days_to_expiry(day, _expiry(spec.underlying, spec.series, day, calendar), calendar)
            if dte not in spec.dte:
                continue
        else:
            if day.weekday() not in spec.weekdays:
                continue
            if spec.days != "all":
                is_expiry = _expiry(spec.underlying, spec.series, day, calendar) == day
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
    return out, dict(left_out), special


def _session_gap(bars: DayBars, day: date, session: tuple[time, time] = DEFAULT_SESSION) -> tuple[int, str] | None:
    """The longest stretch of the regular session without prices between two
    that have them - trading stopped and started again, as in a halt (prices
    that only begin late or end early are not counted): (minutes, "HH:MM-HH:MM")."""
    opens, closes = _epoch(day, session[0]), _epoch(day, session[1])
    longest, window = 0, None
    for before, after in zip(bars.timeline, bars.timeline[1:]):
        start, end = max(before + 60, opens), min(after, closes)
        if end - start > longest * 60:
            longest, window = (end - start) // 60, (start, end)
    return (longest, f"{_clock(window[0])}-{_clock(window[1])}") if window else None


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
    # MDD % as Investopedia defines it: (trough value - peak value) / peak value, the value
    # being the account - the margin (capital) plus the P&L so far - so a fall after gains
    # counts against the larger account it came from.
    drawdown_pct = None
    if margin:
        peak_value, deepest = float(margin), 0.0
        for value in values:
            account = margin + value
            peak_value = max(peak_value, account)
            deepest = max(deepest, (peak_value - account) / peak_value)
        drawdown_pct = deepest * 100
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
        "max_drawdown_pct": _round(drawdown_pct, 1),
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


def ladder_summary(spec: Spec, trades: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A run's pyramiding and averaging: how often each added, how many shares (or
    lots) that bought, and how often - and how far - the price went a step against
    (or with) the first buy. None when no leg adds."""
    nodes = [node for leg in spec.legs for node in leg.nodes()]
    used = [kind for kind, attr in (("averaged", "average"), ("pyramided", "pyramid"))
            if any(getattr(node, attr) for node in nodes)]
    if not used:
        return None
    out: dict[str, Any] = {"used": used}
    unit = "shares" if spec.instrument == "equity" else "lots"
    for kind, steps_key, pct_key in (("averaged", "steps_against", "against_pct"), ("pyramided", "steps_with", "with_pct")):
        if kind not in out["used"]:
            continue
        per_trade, added, steps, furthest, reached = [], 0.0, 0, 0.0, 0
        for t in trades:
            legs = [leg for leg in t["legs"] if leg.get("first_fill") is not None and leg.get("entry") is not None]
            count = sum(leg.get(kind, 0) for leg in legs)
            per_trade.append(count)
            # Shares (or lots) the adds bought: their lots times the trade's lot (quantity x multiplier).
            added += sum(leg.get(f"{kind}_lots", 0.0) for leg in legs) * t["lot"]
            moved = [leg.get(steps_key) or 0 for leg in legs]
            steps += sum(moved)
            reached += any(moved)
            furthest = max([furthest] + [leg.get(pct_key) or 0.0 for leg in legs])
        sides = {node.side for node in nodes if getattr(node, "average" if kind == "averaged" else "pyramid")}
        out[kind] = {
            # BUY or SELL when every leg that adds this way is on that side: "below the buy" / "above the sell".
            "side": sides.pop() if len(sides) == 1 else None,
            "adds": sum(per_trade), "trades_with_adds": sum(1 for c in per_trade if c),
            "most_in_a_trade": max(per_trade, default=0),
            "average_per_trade": round(sum(per_trade) / len(per_trade), 2) if per_trade else None,
            unit: round(added, 2), "by_count": {str(k): v for k, v in sorted(Counter(per_trade).items())},
            # How often the price went a step (or more) from the first fill, and how far at most.
            "steps": steps, "trades_reaching_a_step": reached, "furthest_pct": round(furthest, 2),
        }
    out["unit"] = unit
    # The most held at once: a trade's legs' lots after their adds, times its lot.
    out["most_held"] = round(max((sum(leg["lots"] for leg in t["legs"] if leg.get("entry") is not None) * t["lot"]
                                  for t in trades), default=0), 2)
    return out


def trade_text(spec: Spec) -> str:
    """How long a trade is held, in a few words."""
    if spec.trade_type == "intraday":
        return "Intraday"
    if spec.trade_type == "overnight":
        return "Overnight (BTST / STBT): out at the exit time of the next trading day"
    if spec.instrument == "option":
        return (f"Positional: out at {spec.exit:%H:%M} on "
                + ("the expiry day" if spec.exit_dte == 0 else
                   f"the trading day {spec.exit_dte} before expiry" if spec.exit_dte == 1 else
                   f"the {spec.exit_dte}th trading day before expiry"))
    if spec.by_day:
        unit = spec.hold_unit
        nth = {1: "1st", 2: "2nd", 3: "3rd"}.get(spec.period_day, f"{spec.period_day}th")
        return (f"Positional: in at the open of each {unit}'s {nth} trading day, out at the close of the "
                + (f"{unit}'s last trading day" if spec.hold == 1 else f"last trading day {spec.hold} {unit}s on (counting the first)"))
    return f"Positional: out at the exit time {spec.hold} trading day{'s' if spec.hold != 1 else ''} later"


def carry_note(spec: Spec) -> str:
    """What a run's note says about holding over days."""
    if spec.trade_type == "intraday":
        return ""
    text = f"{trade_text(spec)}. "
    if spec.by_day:
        return text + ("From daily candles (NSE, from Dhan): each day's high and low are watched from the entry day "
                       "on; a level a day opens past fills at that open. ")
    check = "at the open" if not spec.next_day_check else f"{spec.next_day_check} minute{'s' if spec.next_day_check != 1 else ''} after the open"
    text += (f"A position carried overnight is checked again each later day {check}; a level crossed overnight fills "
             "at the price then (it never traded), and Wait & Trade, breakouts and re-entries keep waiting until the exit. ")
    if spec.instrument == "option":
        text += (("An expiry day's trade is in the next expiry (StockMock's 'next week for STBT'): that day from the "
                  "next expiry's prices downloaded for the expiry days, the days after from the history. "
                  if spec.next_expiry else "An expiry day carries nothing overnight (the next expiry is off in Settings). ")
                 + "A position is held within one expiry; a strike the stored ATM±"
                 f"{STRIKES_EACH_SIDE.get(spec.underlying, 10)} no longer reaches by the exit is priced from the index "
                 "and its last implied volatility (Black-Scholes) - marked 'estimated'. ")
    elif spec.instrument == "future":
        text += "A trade the near-month contract's expiry would cut short is left out. "
    return text


def _grouped(trades: list[dict[str, Any]], key) -> list[dict[str, Any]]:
    """P&L per group, and its % - the trades' returns on their margin (capital)
    added up, None when a trade has none."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        groups[key(t)].append(t)
    out = []
    for k, group in sorted(groups.items()):
        pnls = [t["pnl"] for t in group]
        pcts = [t.get("return_pct") for t in group]
        out.append({"key": k, "days": len(group), "pnl": round(sum(pnls), 2),
                    "win_rate": round(sum(1 for p in pnls if p > 0) / len(pnls) * 100, 1),
                    "pct": round(sum(pcts), 2) if all(p is not None for p in pcts) else None})
    return out


def _inside_summary(store: HistoryStore, spec: Spec, calendar, trades: list[dict[str, Any]],
                    prepare: Callable[[date], Any]) -> dict[str, Any] | None:
    """The minutes that reached both a stop-loss and a target: how many, how they were decided, and the
    run's P&L had every one gone the stop-loss's way (worst case) or the target's (best case) - only
    those trades played again, each on its own day."""
    events = [(t, e) for t in trades for e in t.get("inside_minute") or []]
    if not events:
        return None
    total = sum(t["pnl"] for t in trades)
    touched = [t for t in trades if t.get("inside_minute")]
    ways: dict[str, float] = {}
    for name in ("sl_first", "tg_first"):
        if name == spec.inside_minute:
            ways[name] = total
            continue
        other, changed = replace(spec, inside_minute=name), 0.0
        for trade in touched:
            day = date.fromisoformat(trade["date"])
            prepared = prepare(day)
            if isinstance(prepared, str):
                continue
            bars, exit_day, expiry = prepared
            again = play_day(store, other, day, bars, calendar, exit_day=exit_day, expiry=expiry)
            changed += (again["pnl"] if again.get("traded") else 0.0) - trade["pnl"]
        ways[name] = total + changed
    unsettled = [{"underlying": spec.underlying, "expiry": t["expiry"], "strike": e["strike"], "type": e["type"],
                  "minute": e["time"]} for t, e in events
                 if not e["settled"] and t.get("expiry") and e.get("strike") is not None and e.get("type") in ("CE", "PE")]
    return {
        "policy": spec.inside_minute,
        "words": INSIDE_WORDS[spec.inside_minute],
        "trades": len(touched),
        "minutes": len(events),
        "settled": sum(1 for _, e in events if e["settled"]),
        "pnl": round(total, 2),
        "worst_case_pnl": round(ways["sl_first"], 2),
        "best_case_pnl": round(ways["tg_first"], 2),
        # For fetching their 1-second prices (backtest.seconds.fetch), with the "1-second prices" setting.
        "unsettled": unsettled[:5000] if spec.inside_minute == "seconds" else [],
        "events": [{"date": t["date"], **e} for t, e in events[:300]],
    }


def run(store: HistoryStore, spec: Spec, calendar=None,
        progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
    """Play every day in the range. ``progress(done, total)`` is called after
    each day; returning True stops the run (:class:`Cancelled`). With ``spec.prices`` "ticks", the
    recorded days second by second (:mod:`backend.backtest.tick_bars`), times to the second."""
    if spec.prices == "ticks":
        token = _SECONDS.set(True)
        try:
            return _run(store, spec, calendar, progress)
        finally:
            _SECONDS.reset(token)
    return _run(store, spec, calendar, progress)


def _run(store: HistoryStore, spec: Spec, calendar=None,
         progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
    calendar = stored_calendar(store, spec.underlying, calendar)
    days, filtered, special = _days(store, spec, calendar)
    trades: list[dict[str, Any]] = []
    skipped: dict[str, int] = defaultdict(int)
    # Only the option types the legs trade (their ATM series also give the
    # day's minutes and the index level): a calls-only run reads half. A
    # strike picked from the ATM straddle needs both.
    nodes = [node for leg in spec.legs for node in leg.nodes()]
    kinds = {node.option_type for node in nodes if not node.expiry}
    # Legs in their own expiries (next weekly, monthly...): those prices too, the types they trade.
    own_kinds: dict[str, set[str]] = defaultdict(set)
    for node in nodes + [node.hedge for node in nodes if node.hedge is not None]:
        if node.expiry:
            own_kinds[node.expiry] |= ({"CE", "PE"} if node.strike_mode in {"straddle_width", "straddle_premium"}
                                       else {node.option_type})
    if any(node.strike_mode in {"straddle_width", "straddle_premium"} for node in nodes if not node.expiry):
        kinds = {"CE", "PE"}
    kinds = kinds or {"CE"}                    # the day's minutes and index level come from the strategy's expiry
    available = _stored_days(store, spec) if spec.multi_day else []
    if available and spec.regular_days:
        # Left out for entries, and for carries too: a position is next checked on the next regular
        # day (StockMock has no such days - 24 Feb 2021's halt, Muhurat evenings, weekend sessions).
        exchange = exchange_of(spec.underlying, spec.instrument)
        available = [text for text in available if not why_special(date.fromisoformat(text), exchange)]
    where = {text: k for k, text in enumerate(available)}
    derived_days: set[date] = set()  # futures days replayed from the options' underlying price
    #: A position held over several days reads each of them; overlapping ones share them.
    cache: dict[tuple[date, int], DayBars] = {}

    def one_day(day: date, code: int = 1) -> DayBars:
        """A day's prices; ``code`` 2: an expiry day's next-expiry options."""
        if (day, code) in cache:
            return cache[(day, code)]
        if spec.prices == "ticks":
            bars = _tick_day(day)
        elif spec.instrument == "future":
            bars, derived = future_minutes(store, spec, day)
            if derived:
                derived_days.add(day)
        elif spec.instrument == "equity":
            bars = equity_bars(store.candles(candle_key(spec), "1m", _epoch(day, time(0, 0)),
                                             _epoch(day, time(23, 59))))
        else:
            stored = store.option_day(underlying=spec.underlying, expiry_flag=spec.series, expiry_code=code,
                                      day=day.isoformat(), option_types=kinds)
            index = store.candles(spec.underlying, "1m", _epoch(day, time(0, 0)), _epoch(day, time(23, 59)))
            bars = day_bars(stored, index)
            for own, own_types in own_kinds.items():
                flag, own_code = LEG_EXPIRIES[own]
                add_expiry(bars, own, store.option_day(underlying=spec.underlying, expiry_flag=flag, expiry_code=own_code,
                                                       day=day.isoformat(), option_types=own_types))
        if len(cache) >= 40:
            cache.pop(next(iter(cache)))
        cache[(day, code)] = bars
        return bars

    ticks = None
    if spec.prices == "ticks":
        from backend.backtest import tick_bars

        ticks = tick_bars.tick_store(store)

    def _tick_day(day: date) -> DayBars:
        """A recorded day, a bar a second: the strategy's expiry - the nearest recorded (the one after it
        for a Next Weekly / next month leg) - or crude oil futures' own price."""
        from backend.backtest import tick_bars

        if ticks is None:
            return DayBars(timeline=[], bars={"CE": {}, "PE": {}}, strikes={}, spot={}, iv={"CE": {}, "PE": {}})
        if spec.instrument == "future":
            return tick_bars.own_price_bars(ticks, spec.underlying, day)
        expiries = tick_bars.expiries_on(ticks, spec.underlying, day.isoformat())
        empty = DayBars(timeline=[], bars={"CE": {}, "PE": {}}, strikes={}, spot={}, iv={"CE": {}, "PE": {}})
        if not expiries:
            return empty
        held = expiries[0]
        if spec.series == "MONTH" and spec.underlying != "CRUDEOIL":
            # An index's monthly contract is recorded only while it is one of the two nearest expiries.
            held = _expiry(spec.underlying, "MONTH", day, calendar).isoformat()
            if held not in expiries:
                return empty
        bars = tick_bars.option_bars(ticks, spec.underlying, day, held)   # calls and puts (a leg's own expiry may be this)
        for own, own_types in own_kinds.items():
            # A leg's own expiry among the recorded ones: the nearest weekly, the one after it, the monthly.
            target = (expiries[0] if own == "WEEK" else expiries[1] if own == "NEXT_WEEK" and len(expiries) > 1
                      else _expiry(spec.underlying, "MONTH", day, calendar).isoformat() if own == "MONTH" else None)
            if target not in expiries:
                bars.missing.append(LEG_EXPIRY_NAMES.get(own, own))
                continue
            other = bars if target == held else tick_bars.option_bars(ticks, spec.underlying, day, target, own_types)
            for kind in ("CE", "PE"):
                bars.bars[_book(kind, own)] = other.bars[kind]
                bars.iv[_book(kind, own)] = other.iv[kind]
        return bars

    every_day = (daily_bars(store.candles(candle_key(spec), "1d", 0, 2**31), SESSIONS.get(spec.underlying, DEFAULT_SESSION)[0])
                 if spec.by_day else None)
    # An index options day with a long hole in its prices (a halt not on the list, or missing data).
    gap_check = spec.regular_days and spec.instrument == "option" and spec.underlying not in SESSIONS
    resolver = None
    if spec.inside_minute == "seconds" and spec.instrument == "option" and spec.prices != "ticks":
        from backend.backtest.seconds import Resolver

        resolver = Resolver(store, spec.underlying)

    def prepare(day: date) -> tuple[DayBars, date, date | None] | str:
        """A day's prices to the trade's exit day, that day and the options' expiry - or why it is not traded."""
        if not spec.multi_day:
            bars = one_day(day)
            if bars.missing and bars.timeline:
                return (f"no {' / '.join(bars.missing).lower()} prices stored for the day "
                        "(run.py --next-week-history, COMMANDS.txt N3e)" if "Next Weekly" in bars.missing
                        else f"no {' / '.join(bars.missing).lower()} prices stored for the day")
            return bars, day, None
        at, why = _exit_position(spec, available, where[day.isoformat()], calendar)
        if at is None:
            return why
        exit_day = date.fromisoformat(available[at])
        if exit_day == day and spec.exit <= (spec.breakout.start if spec.breakout else spec.entry):
            return "the exit time is before the entry on the exit day"
        # Carried over an expiry day: that day in the next expiry's prices, the days after in the history's.
        expiry = _trade_expiry(spec, day, calendar) if spec.instrument == "option" else None
        first = (one_day(day, NEXT_EXPIRY_CODE)
                 if expiry is not None and expiry != _expiry(spec.underlying, spec.series, day, calendar) else None)
        if first is not None and not first.timeline:
            return NO_NEXT_EXPIRY
        start = where[day.isoformat()]
        bars = every_day if every_day is not None else merge_bars(
            [first if k == start and first is not None else one_day(date.fromisoformat(available[k]))
             for k in range(start, at + 1)])
        return bars, exit_day, expiry

    for done, day in enumerate(days, start=1):
        if gap_check:
            gap = _session_gap(one_day(day), day)
            if gap and gap[0] >= GAP_MINUTES:
                filtered[GAP] = filtered.get(GAP, 0) + 1
                special.append({"date": day.isoformat(), "why": f"no prices {gap[1]} ({gap[0]} minutes)"})
                if progress is not None and progress(done, len(days)):
                    raise Cancelled()
                continue
        prepared = prepare(day)
        if isinstance(prepared, str):
            skipped[prepared] += 1
            if progress is not None and progress(done, len(days)):
                raise Cancelled()
            continue
        bars, exit_day, expiry = prepared
        result = play_day(store, spec, day, bars, calendar, exit_day=exit_day, expiry=expiry, seconds=resolver)
        if progress is not None and progress(done, len(days)):
            raise Cancelled()
        if result["traded"]:
            result["return_pct"] = round(result["pnl"] / result["margin"] * 100, 2) if result.get("margin") else None
            # Carried over an expiry day into the next expiry.
            result["next_expiry"] = bool(expiry is not None and expiry != _expiry(spec.underlying, spec.series, day, calendar))
            if spec.instrument == "option":
                current = _expiry(spec.underlying, spec.series, day, calendar)
                result["dte"] = days_to_expiry(day, date.fromisoformat(result["expiry"]), calendar)
                result["cw_dte"] = days_to_expiry(day, current, calendar)
            trades.append(result)
        else:
            skipped[result["reason"]] += 1
    from_options = len(derived_days)
    inside = _inside_summary(store, spec, calendar, trades, prepare)
    margins = [t["margin"] for t in trades if t.get("margin")]
    margin = median(margins) if margins else None
    years = max((spec.end - spec.start).days + 1, 1) / 365.25
    summary = _summary(trades, margin=margin, years=years)
    returns = [t["return_pct"] for t in trades if t.get("return_pct") is not None]
    return {
        "underlying": spec.underlying,
        "series": spec.series,
        "instrument": spec.instrument,
        "trade_type": spec.trade_type,
        "by_day": spec.by_day,
        "holding": trade_text(spec),
        "returns_added_pct": _round(sum(returns)) if returns else None,
        "average_return_pct": _round(sum(returns) / len(returns), 3) if returns else None,
        "futures_from_options_days": from_options if spec.instrument == "future" else None,
        "start": spec.start.isoformat(),
        "end": spec.end.isoformat(),
        "lot_size": spec.lot_size,
        "lot_schedule": [{"until": until.isoformat() if until else None, "lot": lot} for until, lot in spec.lot_schedule],
        "multiplier": spec.multiplier,
        "slippage_pct": spec.slippage_pct,
        "days_in_range": len(days),
        "filtered_out": filtered,
        # Special sessions, halts and holes in the prices left out (Settings can include them).
        "left_out_days": sorted(special, key=lambda d: d["date"]),
        "regular_days": spec.regular_days,
        "not_traded": dict(skipped),
        # Minutes that reached both a stop-loss and a target: how they were decided, the P&L both ways.
        "inside_minute": inside,
        "margin": _round(margin, 0),
        "margin_max": _round(max(margins), 0) if margins else None,
        "slippage_cost": _round(sum(t["slippage"] for t in trades)),
        "estimated_trades": sum(1 for t in trades if t.get("estimated")),
        "hedge_cost": _round(sum(t.get("hedge_pnl", 0) for t in trades))
        if any(node.hedge for leg in spec.legs for node in leg.nodes()) else None,
        "hedges_estimated": sum(t.get("hedges_estimated", 0) for t in trades),
        "charges_paid": _round(sum(t.get("charges", 0) for t in trades)),
        "charges_text": spec.charges.text() if spec.charges else None,
        "ladders": ladder_summary(spec, trades),
        **summary,
        "by_year": _grouped(trades, lambda t: t["date"][:4]),
        "by_month": _grouped(trades, lambda t: t["date"][:7]),
        "by_weekday": _grouped(trades, lambda t: f"{date.fromisoformat(t['date']).weekday()}-{t['weekday']}"),
        "trades": list(reversed(trades)),
        "prices": spec.prices,
        "note": carry_note(spec) + (
            (f"Tick by tick: the tick recorder's prices of {spec.underlying} (Upstox's live feed, recorded from 9 Oct "
             "2026) - each contract a bar a second (the second each update arrived), so stop-loss, target, Wait & "
             "Trade and range breaks are watched every second and times are to the second; the nearest recorded "
             "expiry (the next for a Next Weekly leg), the strikes recorded that day (ATM ±5 as the market moved). "
             f"Slippage {spec.slippage_pct:g}% on every fill. {_costs(spec)} Fewer days than the minute history, and "
             "results differ from minute-based backtesters (StockMock). What would have happened - not a forecast.")
            if spec.prices == "ticks" else
            ("Crude oil futures (MCX, the near month), their own price traded: "
             + (f"on {from_options} of the days one price a minute - the crude options' underlying (Dhan has no old "
                "futures minutes) - so a level counts when a minute's price crosses it, not on a touch within the "
                "minute; " if from_options else "from stored 1-minute candles from Dhan; ")
             + f"{spec.lot_size} barrels a lot x the legs' lots x{spec.multiplier}. A time is its first second. "
             "Wait & Trade from the price at the entry time; stop-loss, target, Wait & Trade and range breaks fill at "
             f"their level. Slippage {spec.slippage_pct:g}% on every fill. 'Margin' is an estimate: the notional at a "
             f"12% move. {_costs(spec)} What would have happened - not a forecast.")
            if spec.instrument == "future" else
            (f"From stored {'daily' if spec.by_day else '1-minute'} candles of {spec.underlying} (NSE) from Dhan, its own price traded: a "
             f"quantity of {spec.lot_size} x{spec.multiplier}. A time is its first second (09:20 = the 09:20 "
             "minute's open). Wait & Trade from the price at the entry time; stop-loss, target, Wait & Trade and "
             "range breaks fill at their level" + (", or at the open of a minute that opened past it" if spec.gap_fills else "")
             + f". Slippage {spec.slippage_pct:g}% on every fill. 'Margin' is the capital the position takes "
             f"(price x quantity). {_costs(spec)} What would have happened - not a forecast.")
            if spec.instrument == "equity" else
            f"From stored minute prices of the nearest {'weekly' if spec.series == 'WEEK' else 'monthly'} expiry "
            f"(strikes ATM-{STRIKES_EACH_SIDE.get(spec.underlying, 10)}..+{STRIKES_EACH_SIDE.get(spec.underlying, 10)}). A time is "
            "its first second (09:20 = the 09:20 minute's open); the ATM is the strike nearest the index then. "
            "Wait & Trade from the price at the entry time; range breaks, stop-loss, target and Wait & Trade fill "
            + ("at their level, or at the open of a minute that opened past it" if spec.gap_fills else "at their level")
            + "; stop-loss and target watched from the entry minute on; a minute touching both: "
            + INSIDE_WORDS[spec.inside_minute] + ". "
            f"Slippage {spec.slippage_pct:g}% on every fill. "
            + (f"Lot sizes follow the schedule given; x{spec.multiplier}. " if spec.lot_schedule
               else f"One lot size ({spec.lot_size}) for the whole run; x{spec.multiplier}. ")
            + f"{_costs(spec)} Margin is an estimate (index ±7%, IV ±4 points, plus 2% exposure on "
            "sold options and the premium of bought ones) - the % figures are measured against the median day's "
            "estimate. What would have happened - not a forecast."
        ),
    }


def _costs(spec: Spec) -> str:
    """What a run's note says about charges."""
    if spec.charges:
        return f"Charges (Settings): {spec.charges.text()} - taken from each trade's P&L."
    return "Before brokerage, taxes and charges (Settings can take them)."


class _Tally:
    """A basket run's progress in days: each strategy's own count once it has begun, the rest
    estimated from the average so far - so the run starts at once instead of counting first."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.done: dict[int, int] = {}
        self.total: dict[int, int] = {}

    def set(self, index: int, done: int, total: int) -> None:
        self.done[index], self.total[index] = done, total

    def finish(self, index: int) -> None:
        self.done[index] = self.total[index] = self.total.get(index, 0)

    def days(self) -> tuple[int, int]:
        known = sum(self.total.values())
        waiting = self.count - len(self.total)
        estimate = round(known / len(self.total) * waiting) if self.total and waiting else 0
        return sum(self.done.values()), known + estimate


#: What a strategy's lean result leaves out (a big run's: its trades and its curve - fetched when opened).
LEAN_LEAVES_OUT = ("trades", "equity_curve")


def slim(result: dict[str, Any]) -> dict[str, Any]:
    """A strategy's result without its trades and curve: its figures, months, years and weekdays."""
    return {**{key: value for key, value in result.items() if key not in LEAN_LEAVES_OUT}, "lean": True}


class Combiner:
    """The basket's P&L added up day by day as each strategy finishes (:func:`combine`) - so a run
    of hundreds of strategies keeps one total, not every strategy's trades. ``per_strategy``: each
    day also lists every strategy's P&L (a small basket's day-by-day table)."""

    def __init__(self, specs: list[Any], *, per_strategy: bool = True) -> None:
        self.specs, self.per_strategy = specs, per_strategy
        self._lock = threading.Lock()
        self._days: dict[str, dict[str, Any]] = {}
        self._margin = self._slippage = self._charges = self._hedge = 0.0
        self._hedged = False
        self.count = 0

    def add(self, item: dict[str, Any]) -> None:
        result = item["result"]
        with self._lock:
            for trade in result["trades"]:
                day = self._days.setdefault(trade["date"], {"date": trade["date"], "weekday": trade["weekday"],
                                                            "pnl": 0.0, "strategies": [], "traded": 0})
                day["pnl"] += trade["pnl"]
                day["traded"] += 1
                if self.per_strategy:
                    day["strategies"].append({"id": item["id"], "name": item["name"], "pnl": trade["pnl"],
                                              "exit_reason": trade["exit_reason"]})
            self._margin += result["margin"] or 0
            self._slippage += result["slippage_cost"] or 0
            self._charges += result.get("charges_paid") or 0
            if result.get("hedge_cost") is not None:
                self._hedged = True
                self._hedge += result["hedge_cost"] or 0
            self.count += 1

    def result(self) -> dict[str, Any]:
        with self._lock:
            days = [{**self._days[d], "strategies": list(self._days[d]["strategies"])} for d in sorted(self._days)]
            margin = self._margin or None
            totals = (self._slippage, self._charges, self._hedge if self._hedged else None)
        for day in days:
            day["pnl"] = round(day["pnl"], 2)
            day["return_pct"] = round(day["pnl"] / margin * 100, 2) if margin else None
            del day["traded" if self.per_strategy else "strategies"]     # a small basket's days as they always were
        starts = [spec.start for spec in self.specs]
        ends = [spec.end for spec in self.specs]
        years = max((max(ends) - min(starts)).days + 1, 1) / 365.25 if self.specs else None
        return {
            "margin": _round(margin, 0),
            "slippage_cost": _round(totals[0]),
            "charges_paid": _round(totals[1]),
            "hedge_cost": _round(totals[2]) if totals[2] is not None else None,
            **_summary(days, margin=margin, years=years),
            "by_year": _grouped(days, lambda t: t["date"][:4]),
            "by_month": _grouped(days, lambda t: t["date"][:7]),
            "by_weekday": _grouped(days, lambda t: f"{date.fromisoformat(t['date']).weekday()}-{t['weekday']}"),
            "days": list(reversed(days)),
        }


def run_basket(store: HistoryStore, strategies: list[tuple[str, str, Spec]], calendar=None,
               progress: Callable[[int, int], bool | None] | None = None, *,
               on_start: Callable[[int], None] | None = None,
               on_result: Callable[[int, dict[str, Any]], None] | None = None,
               workers: int = 1, lean: bool = False, combiner: Combiner | None = None) -> dict[str, Any]:
    """Run each (id, name, spec) and add their daily P&L into one combined result.

    ``progress(done, total)`` sees the days of all strategies together (one not yet begun
    estimated from the others); True back stops the run. ``on_start(index)`` and
    ``on_result(index, {id, name, result})`` are told as each strategy begins and ends, so a
    page can show each one's results while the rest wait. ``workers`` > 1 runs that many at
    once, each in its own process (:mod:`backend.backtest.pool`) - still begun in the basket's
    order. The combined margin is the sum of the strategies' (median-day) margins; a day
    counts once, with every strategy's P&L that day added up (:func:`combine`) - as each
    finishes, into ``combiner`` (one is made when none is given). ``lean`` (a big run): each
    strategy is kept without its trades and curve once ``on_result`` has seen it whole
    (:func:`slim`), and the basket's days do not list every strategy.
    """
    tally = _Tally(len(strategies))
    results: list[dict[str, Any] | None] = [None] * len(strategies)
    combiner = combiner or Combiner([spec for _, _, spec in strategies], per_strategy=not lean)

    def finished(index: int, result: dict[str, Any]) -> None:
        tally.finish(index)
        strategy_id, name, _ = strategies[index]
        item = {"id": strategy_id, "name": name, "result": result}
        combiner.add(item)
        if on_result is not None:
            on_result(index, item)
        results[index] = {**item, "result": slim(result)} if lean else item

    if workers > 1 and len(strategies) > 1:
        from backend.backtest import pool

        pool.run_all(store, [spec for _, _, spec in strategies], calendar, workers=workers, tally=tally,
                     progress=progress, on_start=on_start, on_result=finished)
    else:
        for index, (_, _, spec) in enumerate(strategies):
            if on_start is not None:
                on_start(index)

            def step(done: int, total: int, index: int = index) -> bool | None:
                tally.set(index, done, total)
                return progress(*tally.days()) if progress is not None else None

            # A rule-based ETF / stock strategy (backtest.rules.RuleSpec) runs itself.
            finished(index, run(store, spec, calendar, progress=step) if isinstance(spec, Spec)
                     else spec.run(store, calendar, progress=step))
    return {"strategies": results, "combined": combiner.result(), "lean": lean}


def combine(results: list[dict[str, Any]], specs: list[Any]) -> dict[str, Any]:
    """The strategies' ({id, name, result}) P&L added up day by day - the basket's figures, its
    months, years, weekdays and days; ``specs`` give the span the yearly figures divide by."""
    combiner = Combiner(specs)
    for item in results:
        combiner.add(item)
    return combiner.result()


__all__ = ["Breakout", "Cancelled", "Combiner", "FollowUp", "LEAN_LEAVES_OUT", "slim", "INSIDE_MINUTE", "INSIDE_WORDS", "LegSpec", "Trail", "Spec", "crude_expiry",
           "candle_key", "equity_bars",
           "FUTURES", "SpecError", "StoredCalendar", "day_bars", "days_to_expiry", "daily_bars", "merge_bars",
           "trade_text", "TRADE_TYPES", "HOLD_LIMITS",
           "combine", "estimate_margin", "play_day", "run", "run_basket", "stored_calendar", "vix_by_day", "UNDERLYINGS",
           "SERIES"]
