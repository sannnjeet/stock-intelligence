"""ETF and Stocks Backtest: strategies by rules, replayed on daily candles.

A **rule-based** strategy holds an NSE ETF or stock while its rules say so:

* **entry** - every entry rule true at a day's close (all of them):
  - ``price``: the close X% below (or above) its N-day high, low or moving
    average, or its close N days before - dip buying ("3% below the 20-day
    average", "1% below the previous close"; a 1-day high is the day's own);
    with 0% it is a trend filter ("above the 200-day average");
  - ``ma_cross``: a short moving average crossing above (or below) a long one
    that day (a 1-day "average" is the price itself);
  - ``rsi``: RSI(N) below (or above) a level - Wilder's RSI;
  - ``breakout``: the close above the previous N days' highest high (or below
    their lowest low).
* **exit** - whichever comes first: a target or stop-loss % from the average
  buying price (the target can be net: the sale, after slippage, X% above the
  average price paid), a trailing stop % below the highest price since
  buying, N trading days held, or any exit rule true at a close (the same
  kinds).
* **buying more** - a reverse pyramid (averaging: each time the price falls a
  step below the lowest buy) and a pyramid (each step above the highest), up
  to N adds, each the previous one's size times a factor
  (:class:`backend.backtest.engine.Ladder`).
* **size** - rupees per buy (whole shares: what the amount buys) or a number
  of shares, times the row's multiplier.
* **one symbol, or a list** (rotation): each day the symbols whose entry rules
  are true and are not held are ranked by the first entry rule - the deepest
  dip, the lowest RSI, the largest breakout or cross - and the top ones
  bought: at most N new a day, N held at once.

Signals are read on a day's close; they fill at that close (as the popular
"buy near 3:20" ETF routines do) or at the next day's open (``fill``) - or,
for a single "X% below the close N days before" rule, whose level is known
before the day opens, at that level during the day (a limit order: at the
open when the day opened below it; exit rules then sell at the close). The
stop-loss, target, trailing stop and adds fill at their level during a day -
or at the open, when the day opened past it. A daily candle does not say
whether its high or its low came first: an up day (close at or above the
open) is read open -> low -> high -> close, a down day open -> high -> low ->
close; two levels at one price: the exit first. Slippage on every fill.
Positions still open on the last day are valued at its close ("still held").

**Charges** (:class:`Charges`, from the account's Settings): the delivery
charges of every buy and sale - brokerage, STT, stamp duty on buys, the
exchange's transaction charge, SEBI's fee, GST on brokerage + transaction +
SEBI (+ DP), and the DP charge on each sale - are taken from the P&L, the
capital and the money in and out; a net target counts them as well.

Figures: the capital it needed (the most money in positions at once, at
cost), the P&L, XIRR on the money in and out, CAGR on that capital against
buying and holding the same symbols with it, the deepest fall of the daily
value - realised plus open P&L, so an averaged position's losing months show
here and not only in the closed trades - time in the market, and the trades.
What would have happened, before brokerage and taxes - not a forecast.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable

from backend.backtest.engine import (MAX_DAILY_YEARS, WEEKDAY_NAMES, Cancelled, Ladder, SpecError, _grouped, _level,
                                     _round, _steps, _summary, vix_by_day)
from backend.backtest.investing import Day, daily_candles, xirr
from backend.backtest.special_days import SPECIAL, why_special
from backend.market_data.history_store import HistoryStore

RULE_KINDS = ("price", "ma_cross", "rsi", "breakout")
FILLS = ("close", "next_open", "level")
SIZE_KINDS = ("amount", "qty")
MAX_SYMBOLS = 50
MAX_RULES = 4
#: The longest look-back: an N-day average, high, low or breakout.
MAX_DAYS = 250
MAX_AMOUNT = 10_000_000
MAX_HOLD_DAYS = 2500
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9&_.-]{0,24}")
ADD = "add"


# --------------------------------------------------------------------------- #
# indicators
# --------------------------------------------------------------------------- #

def _rolling(values: list[float], n: int, highest: bool) -> list[float | None]:
    """The highest (or lowest) of the ``n`` values ending at each one; None before a full window."""
    out: list[float | None] = [None] * len(values)
    window: deque[int] = deque()
    for i, value in enumerate(values):
        while window and ((values[window[-1]] <= value) if highest else (values[window[-1]] >= value)):
            window.pop()
        window.append(i)
        if window[0] <= i - n:
            window.popleft()
        if i >= n - 1:
            out[i] = values[window[0]]
    return out


def _sma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    total = 0.0
    for i, value in enumerate(values):
        total += value
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def _ema(values: list[float], n: int) -> list[float | None]:
    """Started from the first ``n`` values' simple average, then 2/(n+1) of each new value."""
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    alpha = 2 / (n + 1)
    current = sum(values[:n]) / n
    out[n - 1] = current
    for i in range(n, len(values)):
        current += alpha * (values[i] - current)
        out[i] = current
    return out


def _average(values: list[float], n: int, kind: str) -> list[float | None]:
    if n == 1:
        return list(values)
    return _ema(values, n) if kind == "ema" else _sma(values, n)


def _rsi(closes: list[float], n: int) -> list[float | None]:
    """Wilder's RSI: the first average gain and loss over ``n`` changes, then smoothed (n-1)/n."""
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= n:
        return out

    def value(gain: float, loss: float) -> float:
        if loss == 0:
            return 50.0 if gain == 0 else 100.0
        return 100 - 100 / (1 + gain / loss)

    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gain = sum(max(c, 0.0) for c in changes[:n]) / n
    loss = sum(max(-c, 0.0) for c in changes[:n]) / n
    out[n] = value(gain, loss)
    for i in range(n + 1, len(closes)):
        change = changes[i - 1]
        gain = (gain * (n - 1) + max(change, 0.0)) / n
        loss = (loss * (n - 1) + max(-change, 0.0)) / n
        out[i] = value(gain, loss)
    return out


# --------------------------------------------------------------------------- #
# charges
# --------------------------------------------------------------------------- #

#: (field, what it is, the most it can be) - rates in % of the order's value, the DP charge in rupees.
CHARGE_FIELDS = (("brokerage_pct", "brokerage %", 5), ("brokerage_max", "the brokerage cap (₹)", 1000),
                 ("stt_buy_pct", "STT on buys %", 1), ("stt_sell_pct", "STT on sales %", 1),
                 ("exchange_pct", "the transaction charge %", 1), ("sebi_pct", "the SEBI fee %", 1),
                 ("stamp_pct", "stamp duty %", 1), ("gst_pct", "GST %", 50), ("dp", "the DP charge (₹)", 100))


@dataclass(frozen=True, slots=True)
class Charges:
    """Delivery charges on each buy and sale: rates in % of the order's value, the DP charge
    in rupees a sale (before GST). Brokerage is a % of the order, capped at ``brokerage_max``
    rupees when that is set. GST is on brokerage + transaction charge + SEBI fee + DP."""

    brokerage_pct: float = 0.0
    brokerage_max: float = 0.0
    stt_buy_pct: float = 0.0
    stt_sell_pct: float = 0.0
    exchange_pct: float = 0.0
    sebi_pct: float = 0.0
    stamp_pct: float = 0.0
    gst_pct: float = 0.0
    dp: float = 0.0

    @classmethod
    def from_dict(cls, data: Any) -> "Charges | None":
        """None unless ``data`` is given and on."""
        if not isinstance(data, dict) or not data.get("on"):
            return None
        values = {}
        for key, what, most in CHARGE_FIELDS:
            try:
                value = float(data.get(key) or 0)
            except (TypeError, ValueError):
                raise SpecError(f"charges: {what} is a number") from None
            if not 0 <= value <= most:
                raise SpecError(f"charges: {what} must be 0 to {most:g}")
            values[key] = value
        return cls(**values)

    def _brokerage(self, value: float) -> float:
        brokerage = value * self.brokerage_pct / 100
        return min(brokerage, self.brokerage_max) if self.brokerage_max else brokerage

    def buy(self, value: float) -> float:
        """The charges of buying shares worth ``value``."""
        brokerage, fees = self._brokerage(value), value * (self.exchange_pct + self.sebi_pct) / 100
        return (brokerage + fees + value * (self.stt_buy_pct + self.stamp_pct) / 100
                + (brokerage + fees) * self.gst_pct / 100)

    def sell(self, value: float) -> float:
        """The charges of selling shares worth ``value`` (one DP charge: one scrip, one day)."""
        brokerage, fees = self._brokerage(value), value * (self.exchange_pct + self.sebi_pct) / 100
        return (brokerage + fees + value * self.stt_sell_pct / 100 + self.dp
                + (brokerage + fees + self.dp) * self.gst_pct / 100)

    def sale_for(self, net: float) -> float:
        """The sale value that leaves ``net`` once its charges are paid."""
        gst = self.gst_pct / 100
        rate = (self.stt_sell_pct + (self.exchange_pct + self.sebi_pct) * (1 + gst)) / 100
        fixed = self.dp * (1 + gst)
        value = (net + fixed) / (1 - rate - self.brokerage_pct / 100 * (1 + gst))
        if self.brokerage_max and value * self.brokerage_pct / 100 > self.brokerage_max:
            value = (net + fixed + self.brokerage_max * (1 + gst)) / (1 - rate)
        return value

    def text(self) -> str:
        brokerage = (f"brokerage {self.brokerage_pct:g}%" + (f" (at most ₹{self.brokerage_max:g})" if self.brokerage_max else "")
                     if self.brokerage_pct else "no brokerage")
        stt = (f"STT {self.stt_buy_pct:g}% on buys and {self.stt_sell_pct:g}% on sales" if self.stt_buy_pct
               else f"STT {self.stt_sell_pct:g}% on sales")
        return (f"{brokerage}, {stt}, stamp duty {self.stamp_pct:g}% on buys, transaction charge "
                f"{self.exchange_pct:g}%, SEBI {self.sebi_pct:g}%, GST {self.gst_pct:g}% and a DP charge of "
                f"₹{self.dp:g} + GST a sale")


# --------------------------------------------------------------------------- #
# rules and the strategy
# --------------------------------------------------------------------------- #

@dataclass(frozen=True, slots=True)
class Rule:
    """One condition on a day's close (see the module notes)."""

    kind: str
    days: int = 20
    ref: str = "ma"
    side: str = "below"
    pct: float = 0.0
    level: float = 30.0
    fast: int = 20
    slow: int = 50
    average: str = "sma"

    @classmethod
    def from_dict(cls, data: Any, who: str) -> "Rule":
        if not isinstance(data, dict):
            raise SpecError(f"{who}: a rule is an object")
        kind = str(data.get("kind") or "")
        if kind not in RULE_KINDS:
            raise SpecError(f"{who}: a rule is one of {', '.join(RULE_KINDS)}")
        try:
            days = int(data.get("days") or (14 if kind == "rsi" else 20))
            pct = float(data.get("pct") or 0)
            level = float(data.get("level") if data.get("level") not in (None, "") else 30)
            fast = int(data.get("fast") or 20)
            slow = int(data.get("slow") or 50)
        except (TypeError, ValueError):
            raise SpecError(f"{who}: its days, % and levels are numbers") from None
        side = str(data.get("side") or ("below" if kind in {"price", "rsi"} else "above"))
        ref = str(data.get("ref") or "ma")
        average = str(data.get("average") or "sma")
        if side not in {"below", "above"}:
            raise SpecError(f"{who}: below or above")
        if average not in {"sma", "ema"}:
            raise SpecError(f"{who}: the average is simple (sma) or exponential (ema)")
        if kind == "rsi":
            if not 2 <= days <= 50:
                raise SpecError(f"{who}: RSI over 2 to 50 days")
            if not 1 <= level <= 99:
                raise SpecError(f"{who}: an RSI level is 1 to 99")
        elif kind == "ma_cross":
            if not 1 <= fast < slow <= MAX_DAYS:
                raise SpecError(f"{who}: the short average must be shorter than the long one (at most {MAX_DAYS} days)")
        elif kind == "price" and ref in {"high", "low", "close"}:
            # A 1-day high or low is the day's own; the close 1 day before is the previous close.
            if not 1 <= days <= MAX_DAYS:
                raise SpecError(f"{who}: 1 to {MAX_DAYS} days")
        elif not 2 <= days <= MAX_DAYS:
            raise SpecError(f"{who}: 2 to {MAX_DAYS} days")
        if kind == "price":
            if ref not in {"high", "low", "ma", "close"}:
                raise SpecError(f"{who}: measured from the N-day high, low or average, or the close N days before")
            if (ref, side) in {("high", "above"), ("low", "below")}:
                raise SpecError(f"{who}: a close cannot be above its own N-day high or below its N-day low - "
                                "choose below the high, above the low, or the average")
            if not 0 <= pct <= 90:
                raise SpecError(f"{who}: 0 to 90%")
        return cls(kind=kind, days=days, ref=ref, side=side, pct=pct, level=level, fast=fast, slow=slow, average=average)

    def text(self) -> str:
        average = "EMA" if self.average == "ema" else "average"
        if self.kind == "price":
            what = {"high": "the day's high" if self.days == 1 else f"its {self.days}-day high",
                    "low": "the day's low" if self.days == 1 else f"its {self.days}-day low",
                    "ma": f"its {self.days}-day {average}",
                    "close": "the previous close" if self.days == 1 else f"its close {self.days} days before"}[self.ref]
            return f"close {self.pct:g}% {self.side} {what}" if self.pct else f"close {self.side} {what}"
        if self.kind == "ma_cross":
            short = "the price" if self.fast == 1 else f"the {self.fast}-day {average}"
            return f"{short} crosses {self.side} the {self.slow}-day {average}"
        if self.kind == "rsi":
            return f"RSI({self.days}) {self.side} {self.level:g}"
        return f"close {self.side} the previous {self.days} days' {'high' if self.side == 'above' else 'low'}"

    @property
    def known_at_open(self) -> bool:
        """A level the day's prices cannot move: "X% below the close N days before"."""
        return self.kind == "price" and self.ref == "close" and self.side == "below"

    def scores(self, days: list[Day]) -> list[float | None]:
        """Each day: how strongly the rule holds at its close (0 or more), None when it does not."""
        closes = [d.close for d in days]
        out: list[float | None] = [None] * len(days)
        below = self.side == "below"
        if self.kind == "price":
            ref = (_rolling([d.high for d in days], self.days, True) if self.ref == "high"
                   else _rolling([d.low for d in days], self.days, False) if self.ref == "low"
                   else [closes[i - self.days] if i >= self.days else None for i in range(len(days))]
                   if self.ref == "close" else _average(closes, self.days, self.average))
            for i, level in enumerate(ref):
                if level:
                    away = (level - closes[i]) / level * 100 if below else (closes[i] - level) / level * 100
                    if away >= self.pct - 1e-9:
                        out[i] = max(away, 0.0)
        elif self.kind == "ma_cross":
            fast, slow = _average(closes, self.fast, self.average), _average(closes, self.slow, self.average)
            for i in range(1, len(days)):
                if None in (fast[i - 1], slow[i - 1], fast[i], slow[i]) or not slow[i]:
                    continue
                if below and fast[i - 1] >= slow[i - 1] and fast[i] < slow[i]:
                    out[i] = (1 - fast[i] / slow[i]) * 100
                elif not below and fast[i - 1] <= slow[i - 1] and fast[i] > slow[i]:
                    out[i] = (fast[i] / slow[i] - 1) * 100
        elif self.kind == "rsi":
            for i, value in enumerate(_rsi(closes, self.days)):
                if value is not None and (value < self.level if below else value > self.level):
                    out[i] = abs(self.level - value)
        else:
            edge = _rolling([d.low for d in days] if below else [d.high for d in days], self.days, not below)
            for i in range(1, len(days)):
                level = edge[i - 1]  # the previous N days, not this one
                if level and (closes[i] < level if below else closes[i] > level):
                    out[i] = abs(closes[i] / level - 1) * 100
        return out


def _number(data: dict[str, Any], key: str, who: str, low: float, high: float, *, whole: bool = False) -> float | None:
    """An optional number from ``data`` ("" or 0: not set), checked to lie in [low, high]."""
    raw = data.get(key)
    if raw in (None, "", 0, "0"):
        return None
    try:
        value = int(raw) if whole else float(raw)
    except (TypeError, ValueError):
        raise SpecError(f"{who} is a number") from None
    if not low <= value <= high:
        raise SpecError(f"{who} must be {low:g} to {high:g}")
    return value


@dataclass(slots=True)
class RuleSpec:
    """A rule-based strategy as it runs (see the module notes)."""

    symbols: list[str]
    start: date
    end: date
    entry: list[Rule]
    exits: list[Rule] = field(default_factory=list)
    target_pct: float | None = None
    #: The target net of slippage: the sale, after it, X% above the average price paid.
    target_net: bool = False
    stop_pct: float | None = None
    trail_pct: float | None = None
    max_days: int | None = None
    fill: str = "close"
    size_kind: str = "amount"
    size: float = 10_000.0
    multiplier: int = 1
    max_positions: int = 1
    new_per_day: int = 1
    pyramid: Ladder | None = None
    average: Ladder | None = None
    slippage_pct: float = 0.0
    regular_days: bool = True
    vix_min: float | None = None
    vix_max: float | None = None
    charges: Charges | None = None

    @property
    def rotation(self) -> bool:
        return len(self.symbols) > 1

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RuleSpec":
        raw = data.get("symbols")
        if isinstance(raw, str):
            raw = re.split(r"[\s,;]+", raw)
        symbols: list[str] = []
        for item in raw or []:
            symbol = str(item or "").strip().upper()
            if not symbol:
                continue
            if not SYMBOL.fullmatch(symbol):
                raise SpecError(f"{symbol[:30]} is not an NSE symbol")
            if symbol not in symbols:
                symbols.append(symbol)
        if not symbols:
            raise SpecError("give the ETF or stock (its NSE symbol)")
        if len(symbols) > MAX_SYMBOLS:
            raise SpecError(f"at most {MAX_SYMBOLS} symbols in a list")
        try:
            start, end = date.fromisoformat(str(data.get("start"))), date.fromisoformat(str(data.get("end")))
        except ValueError:
            raise SpecError("start and end are dates (YYYY-MM-DD)") from None
        if end < start:
            raise SpecError("the end date is before the start date")
        if (end - start).days > 366 * MAX_DAILY_YEARS:
            raise SpecError(f"at most {MAX_DAILY_YEARS} years per run")
        entry_raw, exit_raw = data.get("entry") or [], data.get("exit") or []
        if not isinstance(entry_raw, list) or not isinstance(exit_raw, list):
            raise SpecError("the entry and exit rules are lists")
        if not entry_raw:
            raise SpecError("add an entry rule: when to buy")
        if len(entry_raw) > MAX_RULES or len(exit_raw) > MAX_RULES:
            raise SpecError(f"at most {MAX_RULES} entry and {MAX_RULES} exit rules")
        entry = [Rule.from_dict(r, f"entry rule {i + 1}") for i, r in enumerate(entry_raw)]
        exits = [Rule.from_dict(r, f"exit rule {i + 1}") for i, r in enumerate(exit_raw)]
        target = _number(data, "target_pct", "the target %", 0.1, 500)
        stop = _number(data, "stop_pct", "the stop-loss %", 0.1, 99)
        trail = _number(data, "trail_pct", "the trailing stop %", 0.1, 99)
        max_days = _number(data, "max_days", "days held", 1, MAX_HOLD_DAYS, whole=True)
        if not (target or stop or trail or max_days or exits):
            raise SpecError("add a way out: a target, stop-loss, trailing stop, days held or an exit rule")
        fill = str(data.get("fill") or "close")
        if fill not in FILLS:
            raise SpecError("signals fill at the day's close, the next day's open, or the level during the day")
        if fill == "level" and not (len(entry) == 1 and entry[0].known_at_open):
            raise SpecError("buying at the level during the day needs one buy rule: the close X% below its close "
                            "N days before (that level is known when the day opens)")
        size_kind = str(data.get("size_kind") or "amount")
        if size_kind not in SIZE_KINDS:
            raise SpecError("each buy is an amount in rupees or a number of shares")
        try:
            size = float(data.get("size") or 0)
            multiplier = int(data.get("multiplier") or 1)
            slippage = float(data.get("slippage_pct") or 0)
        except (TypeError, ValueError):
            raise SpecError("the size, multiplier and slippage are numbers") from None
        if size_kind == "amount" and not 100 <= size <= MAX_AMOUNT:
            raise SpecError(f"each buy must be ₹100 to ₹{MAX_AMOUNT:,}")
        if size_kind == "qty" and not 1 <= size <= 1_000_000:
            raise SpecError("each buy must be 1 to 10,00,000 shares")
        if not 1 <= multiplier <= 50:
            raise SpecError("the multiplier must be 1 to 50")
        if not 0 <= slippage <= 5:
            raise SpecError("slippage must be 0 to 5%")
        max_positions = 1
        new_per_day = 1
        if len(symbols) > 1:
            # More than the list holds is all of it.
            max_positions = min(int(_number(data, "max_positions", "the most held at once", 1, MAX_SYMBOLS, whole=True)
                                    or 5), len(symbols))
            new_per_day = int(_number(data, "new_per_day", "new buys a day", 1, 10, whole=True) or 1)
        vix_min = _number(data, "vix_min", "VIX from", 1, 99)
        vix_max = _number(data, "vix_max", "VIX to", 1, 99)
        return cls(symbols=symbols, start=start, end=end, entry=entry, exits=exits, target_pct=target,
                   target_net=bool(data.get("target_net")) and bool(target), stop_pct=stop,
                   trail_pct=trail, max_days=int(max_days) if max_days else None, fill=fill, size_kind=size_kind,
                   size=size if size_kind == "amount" else float(int(size)), multiplier=multiplier,
                   max_positions=max_positions, new_per_day=new_per_day,
                   pyramid=Ladder.from_dict(data.get("pyramid"), "pyramid"),
                   average=Ladder.from_dict(data.get("reverse_pyramid"), "reverse pyramid"),
                   slippage_pct=slippage, regular_days=data.get("regular_days", True) is not False,
                   vix_min=vix_min, vix_max=vix_max, charges=Charges.from_dict(data.get("charges")))

    # What the basket runner asks of a strategy (engine.run_basket).
    def day_count(self, store: HistoryStore | None = None) -> int:
        """The weekdays in the range - the run's progress counts them."""
        return sum(1 for k in range((self.end - self.start).days + 1) if (self.start + timedelta(days=k)).weekday() < 5)

    def run(self, store: HistoryStore, calendar=None,
            progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
        return run(store, self, progress=progress)

    def exit_text(self) -> list[str]:
        out = []
        if self.target_pct:
            net = f"net (after slippage{' and charges' if self.charges else ''}) " if self.target_net else ""
            out.append(f"target {self.target_pct:g}% {net}above the average {'price paid' if self.target_net else 'buy'}")
        if self.stop_pct:
            out.append(f"stop-loss {self.stop_pct:g}% below the average buy")
        if self.trail_pct:
            out.append(f"trailing stop {self.trail_pct:g}% below the highest price since buying")
        if self.max_days:
            out.append(f"after {self.max_days} trading day{'s' if self.max_days != 1 else ''}")
        out.extend(rule.text() for rule in self.exits)
        return out


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class Position:
    symbol: str
    opened: date
    opened_at: int           # the opening day's place in the symbol's days
    first: float             # the first fill's market price
    shares: int = 0
    market: float = 0.0      # market price x shares, every fill: the average the levels are measured from
    cost: float = 0.0        # money paid for the shares, slippage included
    fees: float = 0.0        # the buys' charges
    best: float = 0.0        # the highest and lowest fill levels (the next adds are measured from them)
    worst: float = 0.0
    peak: float = 0.0        # the highest price since buying (the trailing stop's)
    low: float = 0.0         # the lowest and highest prices while held
    high: float = 0.0
    averaged: int = 0
    pyramided: int = 0
    averaged_shares: int = 0
    pyramided_shares: int = 0
    most_shares: int = 0
    fills: list[dict[str, Any]] = field(default_factory=list)

    @property
    def average(self) -> float:
        return self.market / self.shares if self.shares else self.first


def _path(d: Day) -> list[float]:
    """The order a day's prices are read in: an up day dips first, a down day rises first."""
    return [d.open, d.low, d.high, d.close] if d.close >= d.open else [d.open, d.high, d.low, d.close]


def run(store: HistoryStore, spec: RuleSpec, progress: Callable[[int, int], bool | None] | None = None) -> dict[str, Any]:
    """Replay ``spec`` over its range (see the module notes). ``progress(done, total)``
    after each weekday; returning True stops the run (:class:`Cancelled`)."""
    slip = spec.slippage_pct / 100
    series: dict[str, list[Day]] = {}
    left_out: dict[str, str] = {}
    sources: set[str] = set()
    for symbol in spec.symbols:
        days, source = daily_candles(store, symbol)
        kept = []
        for d in days:
            special = why_special(d.day, "NSE") if spec.regular_days else None
            # A weekend or Muhurat session is not a regular day; a halted day still traded.
            if special and special[0] == SPECIAL:
                if spec.start <= d.day <= spec.end:
                    left_out[d.day.isoformat()] = special[1]
                continue
            kept.append(d)
        series[symbol] = kept
        if kept:
            sources.add(source)
    missing = [s for s in spec.symbols if not any(spec.start <= d.day <= spec.end for d in series[s])]
    place = {s: {d.day: i for i, d in enumerate(days)} for s, days in series.items()}
    signal: dict[str, list[float | None]] = {}
    exiting: dict[str, list[str | None]] = {}
    for symbol, days in series.items():
        scores = [rule.scores(days) for rule in spec.entry]
        signal[symbol] = [scores[0][i] if all(s[i] is not None for s in scores) else None for i in range(len(days))]
        exit_scores = [(rule, rule.scores(days)) for rule in spec.exits]
        exiting[symbol] = [next((f"Exit rule: {rule.text()}" for rule, s in exit_scores if s[i] is not None), None)
                           for i in range(len(days))]
    calendar = sorted({d.day for days in series.values() for d in days if spec.start <= d.day <= spec.end})
    vix = vix_by_day(store) if spec.vix_min or spec.vix_max else {}
    weekday_dates = [spec.start + timedelta(days=k) for k in range((spec.end - spec.start).days + 1)
                     if (spec.start + timedelta(days=k)).weekday() < 5]

    positions: dict[str, Position] = {}
    pending_buy: dict[str, float] = {}
    pending_sell: dict[str, str] = {}
    last_close: dict[str, float] = {}
    trades: list[dict[str, Any]] = []
    flows: list[tuple[date, float]] = []
    curve: list[tuple[date, float]] = []
    not_traded: Counter[str] = Counter()
    money = {"realised": 0.0, "invested": 0.0, "capital": 0.0, "slippage": 0.0, "charges": 0.0}
    charges = spec.charges
    in_market = 0

    def base(n: int, ladder: Ladder | None) -> float:
        """The n-th buy's size (0 = the first): rupees or shares."""
        return spec.size * spec.multiplier * (ladder.size ** n if ladder and n else 1)

    def buy(pos: Position, day: date, market: float, size: float, kind: str) -> int:
        price = market * (1 + slip)
        shares = int(size // price) if spec.size_kind == "amount" else max(1, round(size))
        if shares <= 0:
            return 0
        pos.shares += shares
        pos.most_shares = max(pos.most_shares, pos.shares)
        fee = charges.buy(price * shares) if charges else 0.0
        pos.market += market * shares
        pos.cost += price * shares
        pos.fees += fee
        money["invested"] += price * shares + fee
        money["capital"] = max(money["capital"], money["invested"])
        money["slippage"] += market * slip * shares
        money["charges"] += fee
        flows.append((day, -(price * shares + fee)))
        pos.fills.append({"date": day.isoformat(), "price": round(price, 2), "shares": shares, "kind": kind})
        return shares

    def open_position(symbol: str, d: Day, market: float) -> None:
        pos = Position(symbol=symbol, opened=d.day, opened_at=place[symbol][d.day], first=market,
                       best=market, worst=market, peak=market, low=market, high=market)
        if buy(pos, d.day, market, base(0, None), "buy"):
            positions[symbol] = pos
        else:
            not_traded[f"the amount buys no {symbol} share"] += 1

    def add(pos: Position, d: Day, market: float, with_trend: bool) -> None:
        ladder = spec.pyramid if with_trend else spec.average
        done = pos.pyramided if with_trend else pos.averaged
        shares = buy(pos, d.day, market, base(done + 1, ladder), "pyramid" if with_trend else "average")
        if shares and with_trend:
            pos.pyramided += 1
            pos.pyramided_shares += shares
        elif shares:
            pos.averaged += 1
            pos.averaged_shares += shares

    def down(pos: Position, cur: float, to: float, d: Day) -> tuple[float, str] | None:
        """The price falling from ``cur`` to ``to``: stops and averaging adds, highest level first."""
        for _ in range(1000):  # a level stuck at the 0.05 floor cannot loop for ever
            levels = []
            if spec.stop_pct:
                levels.append((pos.average * (1 - spec.stop_pct / 100), "Stop-loss"))
            if spec.trail_pct:
                levels.append((pos.peak * (1 - spec.trail_pct / 100), "Trailing stop"))
            if spec.average and pos.averaged < spec.average.max_adds:
                levels.append((_level(pos.worst, spec.average.step, spec.average.step_kind, up=False), ADD))
            reached = [item for item in levels if item[0] >= to]
            if not reached:
                break
            level, what = max(reached, key=lambda item: (item[0], item[1] != ADD))
            price = min(level, cur)
            if what != ADD:
                pos.low = min(pos.low, price)
                return price, what
            add(pos, d, price, with_trend=False)
            pos.worst = level
            cur = price
        pos.low = min(pos.low, to)
        return None

    def up(pos: Position, cur: float, to: float, d: Day) -> tuple[float, str] | None:
        """The price rising from ``cur`` to ``to``: targets and pyramid adds, lowest level first."""
        for _ in range(1000):  # a level stuck at the 0.05 floor cannot loop for ever
            levels = []
            if spec.target_pct and spec.target_net:
                # Sold here, less the slippage and the sale's charges, it returns X% more than was paid
                # (slippage and the buys' charges included).
                net = (pos.cost + pos.fees) * (1 + spec.target_pct / 100)
                sale = charges.sale_for(net) if charges else net
                levels.append((sale / pos.shares / (1 - slip), "Target"))
            elif spec.target_pct:
                levels.append((pos.average * (1 + spec.target_pct / 100), "Target"))
            if spec.pyramid and pos.pyramided < spec.pyramid.max_adds:
                levels.append((_level(pos.best, spec.pyramid.step, spec.pyramid.step_kind, up=True), ADD))
            reached = [item for item in levels if item[0] <= to]
            if not reached:
                break
            level, what = min(reached, key=lambda item: (item[0], item[1] == ADD))
            price = max(level, cur)
            if what != ADD:
                pos.high = max(pos.high, price)
                return price, what
            add(pos, d, price, with_trend=True)
            pos.best = level
            cur = price
        pos.high = max(pos.high, to)
        pos.peak = max(pos.peak, to)
        return None

    def walk(pos: Position, d: Day, from_open: bool) -> tuple[float, str] | None:
        """One day of a held position: what its levels caught, in the day's order."""
        if from_open:
            hit = down(pos, d.open, d.open, d) or up(pos, d.open, d.open, d)
            if hit:
                return hit
        return rest(pos, d, _path(d), 0, d.open)

    def rest(pos: Position, d: Day, path: list[float], start: int, cur: float) -> tuple[float, str] | None:
        """The day from ``cur``, part-way along the move path[start] -> path[start + 1], to its close."""
        for j in range(start, len(path) - 1):
            a, b = (cur if j == start else path[j]), path[j + 1]
            hit = down(pos, a, b, d) if b < a else up(pos, a, b, d) if b > a else None
            if hit:
                return hit
        return None

    def buy_at_level(symbol: str, d: Day, level: float) -> tuple[float, str] | None:
        """A limit order at ``level``: filled at the open when the day opened below it, else when
        the price first fell to it; the rest of the day is then watched."""
        path = _path(d)
        if d.open <= level:
            start, price = 0, d.open
        else:
            start = next(j for j in range(len(path) - 1) if path[j] > level >= path[j + 1])
            price = level
        open_position(symbol, d, price)
        pos = positions.get(symbol)
        return rest(pos, d, path, start, price) if pos else None

    def at_close(symbol: str, k: int, d: Day, pos: Position, sold_today: set[str]) -> None:
        """The close: days held, then the exit rules (sold now, or at the next open)."""
        if spec.max_days and k - pos.opened_at >= spec.max_days:
            sell(symbol, d.day, d.close, f"Held {spec.max_days} day{'s' if spec.max_days != 1 else ''}")
            sold_today.add(symbol)
            return
        why = exiting[symbol][k]
        if why and spec.fill != "next_open":
            sell(symbol, d.day, d.close, why)
            sold_today.add(symbol)
        elif why:
            pending_sell[symbol] = why

    def trade(pos: Position, day: date, market: float, reason: str, still_held: bool = False) -> dict[str, Any]:
        price = market * (1 - slip)
        proceeds = price * pos.shares
        # A position still held is valued at the close: no sale, no sale charges.
        sale_fee = charges.sell(proceeds) if charges and not still_held else 0.0
        pnl = proceeds - sale_fee - pos.cost - pos.fees
        held = place[pos.symbol].get(day, pos.opened_at) - pos.opened_at
        first = pos.first
        out = {
            "symbol": pos.symbol, "date": day.isoformat(), "weekday": WEEKDAY_NAMES[day.weekday()],
            "entry_date": pos.opened.isoformat(), "exit_date": day.isoformat(),
            "first_fill": round(first, 2), "entry": round(pos.cost / pos.shares, 2), "exit": round(price, 2),
            "shares": pos.shares, "most_shares": pos.most_shares, "capital": round(pos.cost + pos.fees, 2),
            "pnl": round(pnl, 2), "return_pct": round(pnl / (pos.cost + pos.fees) * 100, 2) if pos.cost else None,
            "charges": round(pos.fees + sale_fee, 2),
            "exit_reason": reason, "days_held": held, "open": still_held,
            "averaged": pos.averaged, "pyramided": pos.pyramided,
            "averaged_shares": pos.averaged_shares, "pyramided_shares": pos.pyramided_shares,
            # How far the price went from the first buy while held: against it, and with it.
            "against_pct": round(max(0.0, (first - pos.low) / first * 100), 2),
            "with_pct": round(max(0.0, (pos.high - first) / first * 100), 2),
            "steps_against": _steps(first, pos.low, spec.average, True),
            "steps_with": _steps(first, pos.high, spec.pyramid, False),
            "slippage": round(pos.cost - pos.market + pos.shares * market * slip, 2),
            "fills": pos.fills,
        }
        return out

    def sell(symbol: str, day: date, market: float, reason: str) -> None:
        pos = positions.pop(symbol)
        out = trade(pos, day, market, reason)
        sale_fee = out["charges"] - pos.fees
        money["realised"] += out["pnl"]
        money["invested"] -= pos.cost + pos.fees
        money["slippage"] += market * slip * pos.shares
        money["charges"] += sale_fee
        flows.append((day, market * (1 - slip) * pos.shares - sale_fee))
        trades.append(out)

    for today in calendar:
        sold_today: set[str] = set()
        for symbol in spec.symbols:
            k = place[symbol].get(today)
            if k is None:
                continue
            d = series[symbol][k]
            last_close[symbol] = d.close
            if symbol in pending_sell and symbol in positions:
                sell(symbol, today, d.open, pending_sell.pop(symbol))
                sold_today.add(symbol)
                continue
            pending_sell.pop(symbol, None)
            if symbol in pending_buy:
                pending_buy.pop(symbol)
                open_position(symbol, d, d.open)
                pos = positions.get(symbol)
                hit = walk(pos, d, from_open=False) if pos else None
            elif symbol in positions:
                pos = positions[symbol]
                hit = walk(pos, d, from_open=pos.opened != today)
            else:
                continue
            if pos is None:
                continue
            if hit:
                sell(symbol, today, hit[0], hit[1])
                sold_today.add(symbol)
                continue
            at_close(symbol, k, d, pos, sold_today)
        # New buys on today's signals: the strongest first, within the slots left.
        level = vix.get(today.isoformat())
        vix_ok = not vix or (level is not None and (not spec.vix_min or level >= spec.vix_min)
                             and (not spec.vix_max or level <= spec.vix_max))
        candidates = []
        for order, symbol in enumerate(spec.symbols):
            k = place[symbol].get(today)
            if k is None or symbol in positions or symbol in pending_buy or symbol in sold_today:
                continue
            if spec.fill == "level":
                # The day reached the level: ranked by how far below the reference it went.
                rule = spec.entry[0]
                if k >= rule.days:
                    reference = series[symbol][k - rule.days].close
                    level = reference * (1 - rule.pct / 100)
                    if series[symbol][k].low <= level:
                        candidates.append(((series[symbol][k].low - reference) / reference, order, symbol))
            elif signal[symbol][k] is not None:
                candidates.append((-signal[symbol][k], order, symbol))
        if candidates and not vix_ok:
            not_traded["India VIX outside the range"] += 1
            candidates = []
        room = spec.max_positions - len(positions) - len(pending_buy)
        slots = min(spec.new_per_day, room)
        for _, _, symbol in sorted(candidates)[:max(slots, 0)]:
            if spec.fill == "level":
                k = place[symbol][today]
                d = series[symbol][k]
                rule = spec.entry[0]
                hit = buy_at_level(symbol, d, series[symbol][k - rule.days].close * (1 - rule.pct / 100))
                if hit:
                    sell(symbol, today, hit[0], hit[1])
                    sold_today.add(symbol)
                elif symbol in positions:
                    at_close(symbol, k, d, positions[symbol], sold_today)
            elif spec.fill == "close":
                d = series[symbol][place[symbol][today]]
                open_position(symbol, d, d.close)
            elif today == calendar[-1]:
                not_traded["a signal on the last day (it would fill the next morning)"] += 1
            else:
                pending_buy[symbol] = 0.0
        if len(candidates) > max(slots, 0) and spec.rotation:
            not_traded["signals beyond the new buys a day" if spec.new_per_day < room
                       else "signals with no slot free (most held at once)"] += len(candidates) - max(slots, 0)
        # The day's value: what was made, plus the open positions at their close.
        value = money["realised"] + sum(p.shares * last_close[s] * (1 - slip) - p.cost - p.fees
                                        for s, p in positions.items())
        curve.append((today, value))
        in_market += bool(positions)
        if progress is not None and progress(bisect_right(weekday_dates, today), len(weekday_dates)):
            raise Cancelled()

    # Still held on the last day: valued at its close.
    still_held = []
    for symbol, pos in positions.items():
        days = series[symbol]
        last = max((d for d in days if d.day <= spec.end), key=lambda d: d.day)
        out = trade(pos, last.day, last.close, "Still held", still_held=True)
        still_held.append(out)
        flows.append((last.day, last.close * (1 - slip) * pos.shares))
    return _result(spec, series, calendar, trades, still_held, curve, flows, money, in_market, not_traded,
                   left_out, missing, sources)


def _buy_and_hold(spec: RuleSpec, series: dict[str, list[Day]], calendar: list[date], capital: float,
                  slip: float) -> tuple[dict[str, Any] | None, dict[date, float]]:
    """The same capital split evenly over the symbols on their first day in the range, held to the end."""
    if not capital or not calendar:
        return None, {}
    present = [s for s in spec.symbols if any(spec.start <= d.day <= spec.end for d in series[s])]
    if not present:
        return None, {}
    each = capital / len(present)
    shares: dict[str, int] = {}
    cash = capital
    last: dict[str, float] = {}
    by_day = {s: {d.day: d for d in series[s]} for s in present}
    values: dict[date, float] = {}
    for today in calendar:
        for symbol in present:
            d = by_day[symbol].get(today)
            if d is None:
                continue
            last[symbol] = d.close
            if symbol not in shares:
                price = d.close * (1 + slip)
                shares[symbol] = int(each // price)
                cash -= shares[symbol] * price + (spec.charges.buy(shares[symbol] * price) if spec.charges else 0.0)
        values[today] = cash + sum(n * last[s] * (1 - slip) for s, n in shares.items()) - capital
    final = values[calendar[-1]]
    years = (calendar[-1] - calendar[0]).days / 365.25
    peak, deepest = capital, 0.0
    for value in values.values():
        peak = max(peak, capital + value)
        deepest = max(deepest, (peak - capital - value) / peak)
    return {
        "pnl": round(final, 2), "return_pct": round(final / capital * 100, 2),
        "cagr_pct": _round((((capital + final) / capital) ** (1 / years) - 1) * 100) if years >= 1 and capital + final > 0 else None,
        "max_drawdown_pct": round(deepest * 100, 1),
    }, values


def _drawdown(curve: list[tuple[date, float]], capital: float) -> dict[str, Any]:
    """The deepest fall of the daily value (realised + open P&L) from a peak, in rupees and as
    Investopedia's MDD % of the account (the capital plus the P&L)."""
    values = [0.0] + [v for _, v in curve]
    dates = [None] + [d.isoformat() for d, _ in curve]
    peak_i, drawdown, dd_peak, dd_trough = 0, 0.0, 0, 0
    for i, value in enumerate(values):
        if value > values[peak_i]:
            peak_i = i
        if values[peak_i] - value > drawdown:
            drawdown, dd_peak, dd_trough = values[peak_i] - value, peak_i, i
    pct = None
    if capital:
        peak_value, deepest = capital, 0.0
        for value in values:
            peak_value = max(peak_value, capital + value)
            deepest = max(deepest, (peak_value - capital - value) / peak_value)
        pct = deepest * 100
    recovery = next((k - dd_trough for k in range(dd_trough + 1, len(values)) if values[k] >= values[dd_peak]), None)
    return {
        "max_drawdown": _round(drawdown), "max_drawdown_pct": _round(pct, 1),
        "drawdown_from": (dates[dd_peak] or "start") if drawdown else None,
        "drawdown_to": dates[dd_trough] if drawdown else None,
        "drawdown_days": dd_trough - dd_peak if drawdown else 0,
        "recovery_days": recovery if drawdown else 0,
        "recovered": recovery is not None if drawdown else True,
    }


def _ladder_summary(spec: RuleSpec, trades: list[dict[str, Any]]) -> dict[str, Any] | None:
    """As engine.ladder_summary: how often each added, the shares that bought, and how
    often - and how far - the price went a step below (above) the first buy."""
    used = [kind for kind, ladder in (("averaged", spec.average), ("pyramided", spec.pyramid)) if ladder]
    if not used:
        return None
    out: dict[str, Any] = {"used": used, "unit": "shares",
                           "most_held": max((t["most_shares"] for t in trades), default=0)}
    for kind, steps_key, pct_key in (("averaged", "steps_against", "against_pct"), ("pyramided", "steps_with", "with_pct")):
        if kind not in used:
            continue
        per_trade = [t[kind] for t in trades]
        moved = [t[steps_key] or 0 for t in trades]
        out[kind] = {
            "side": "BUY", "adds": sum(per_trade), "trades_with_adds": sum(1 for c in per_trade if c),
            "most_in_a_trade": max(per_trade, default=0),
            "average_per_trade": round(sum(per_trade) / len(per_trade), 2) if per_trade else None,
            "shares": sum(t[f"{kind}_shares"] for t in trades),
            "by_count": {str(k): v for k, v in sorted(Counter(per_trade).items())},
            "steps": sum(moved), "trades_reaching_a_step": sum(1 for m in moved if m),
            "furthest_pct": round(max((t[pct_key] for t in trades), default=0.0), 2),
        }
    return out


def _result(spec: RuleSpec, series: dict[str, list[Day]], calendar: list[date], closed: list[dict[str, Any]],
            still_held: list[dict[str, Any]], curve: list[tuple[date, float]], flows: list[tuple[date, float]],
            money: dict[str, float], in_market: int, not_traded: Counter, left_out: dict[str, str],
            missing: list[str], sources: set[str]) -> dict[str, Any]:
    slip = spec.slippage_pct / 100
    capital = money["capital"]
    trades = sorted(closed + still_held, key=lambda t: (t["date"], t["symbol"]))
    years = max((spec.end - spec.start).days + 1, 1) / 365.25
    summary = _summary(trades, margin=capital or None, years=years)
    drawdown = _drawdown(curve, capital)
    hold, hold_values = _buy_and_hold(spec, series, calendar, capital, slip)
    total = sum(t["pnl"] for t in trades)
    span = (calendar[-1] - calendar[0]).days / 365.25 if calendar else 0
    rate = xirr(sorted(flows)) if flows else None
    held_days = [t["days_held"] for t in closed]
    # The daily value, with buying and holding the same capital beside it (thinned to about 1,500 points).
    step = max(1, len(curve) // 1500)
    points = [{"date": d.isoformat(), "equity": round(v, 2),
               "hold": round(hold_values[d], 2) if d in hold_values else None}
              for n, (d, v) in enumerate(curve) if n % step == 0 or n == len(curve) - 1]
    yearly = summary.get("yearly_pnl")
    fill_text = {"close": "at that day's close", "next_open": "at the next day's open",
                 "level": "at their level during the day, like a limit order (at the open when it opened below it)"}[spec.fill]
    return {
        "style": "rules", "instrument": "equity",
        "underlying": spec.symbols[0] if not spec.rotation else f"{len(spec.symbols)} symbols",
        "symbols": spec.symbols, "rotation": spec.rotation,
        "start": spec.start.isoformat(), "end": spec.end.isoformat(),
        "entry_rules": [rule.text() for rule in spec.entry], "exit_rules": spec.exit_text(),
        "fill": spec.fill, "target_net": spec.target_net, "size_kind": spec.size_kind, "size": spec.size, "multiplier": spec.multiplier,
        "max_positions": spec.max_positions, "new_per_day": spec.new_per_day,
        "slippage_pct": spec.slippage_pct, "days_in_range": len(calendar), "missing": missing,
        "filtered_out": {SPECIAL: len(left_out)} if left_out else {},
        "left_out_days": [{"date": d, "why": why} for d, why in sorted(left_out.items())],
        "not_traded": dict(not_traded),
        "margin": _round(capital, 0), "capital": _round(capital, 0), "margin_max": None,
        "slippage_cost": _round(money["slippage"]),
        "charges_paid": _round(money["charges"]),
        "charges_text": spec.charges.text() if spec.charges else None,
        **summary, **drawdown,
        "return_to_mdd": _round(yearly / drawdown["max_drawdown"]) if yearly is not None and drawdown["max_drawdown"] else None,
        "equity_curve": points,
        "closed_trades": len(closed), "still_held": len(still_held),
        "open_pnl": _round(sum(t["pnl"] for t in still_held)),
        "xirr_pct": _round(rate * 100) if rate is not None else None,
        "cagr_pct": _round((((capital + total) / capital) ** (1 / span) - 1) * 100)
        if capital and span >= 1 and capital + total > 0 else None,
        "years": round(span, 2),
        "buy_hold": hold,
        "time_in_market_pct": round(in_market / len(calendar) * 100, 1) if calendar else None,
        "average_days_held": round(sum(held_days) / len(held_days), 1) if held_days else None,
        "ladders": _ladder_summary(spec, trades),
        "returns_added_pct": _round(sum(t["return_pct"] or 0 for t in trades)) if trades else None,
        "average_return_pct": _round(sum(t["return_pct"] or 0 for t in trades) / len(trades), 3) if trades else None,
        "by_year": _grouped(trades, lambda t: t["date"][:4]),
        "by_month": _grouped(trades, lambda t: t["date"][:7]),
        "by_symbol": _grouped(trades, lambda t: t["symbol"]) if spec.rotation else [],
        "trades": list(reversed(trades)),
        "note": (
            f"From the stored daily candles of {', '.join(spec.symbols[:6])}{' and more' if len(spec.symbols) > 6 else ''} "
            f"(NSE, from Dhan{'; some built from stored minutes' if 'days built from the stored minutes' in sources else ''}). "
            f"Signals are read on a day's close and filled {fill_text}; stop-loss, target, trailing stop and adds fill "
            "at their level during the day, or at the open when it opened past one. A day's high and low are taken in "
            "the order an up day (low first) or a down day (high first) usually makes them. "
            f"Slippage {spec.slippage_pct:g}% on every buy and sell. "
            + (f"Charges (Settings): {spec.charges.text()} - taken from every trade, and from buying and holding. "
               if spec.charges else "Before brokerage, taxes and charges (Settings can include them). ")
            + "'Capital' is the most money in positions at once, at cost; CAGR is on it, as if it were set aside for "
            "the whole run, against buying and holding the same symbols with it. Positions still open on the last "
            "day are valued at its close. What would have happened - not a forecast."
        ),
    }


__all__ = ["CHARGE_FIELDS", "Charges", "FILLS", "MAX_SYMBOLS", "RULE_KINDS", "Rule", "RuleSpec", "SIZE_KINDS", "run"]
