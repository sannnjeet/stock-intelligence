"""Saved backtest baskets and settings, per account.

A **basket** is a named list of strategies with notes. A strategy is stored
as the page sends it (name, index, expiry, entry/exit, legs, multiplier,
slippage, Day or DTE choice, overall stop-loss / target, Range Breakout); it
is checked properly when it runs, so a half-finished one can be saved.

**Settings** are per account: each index's lot size - fixed, or by date
(NSE and BSE have changed them over the years) - the default slippage,
whether the overall MTM is checked on candle close only, whether fills
past a gap are at the minute's open (StockMock fills at the level), and how
many minutes after the open a position carried overnight is first checked.

The **charges** of each segment (:func:`segment_charges`): equity delivery
(rule-based ETF / stock strategies, and timed ones held overnight), equity
intraday, index options (NSE / BSE), MCX crude futures and options -
brokerage, STT / CTT, stamp duty, the exchange's transaction charge, SEBI's
fee, GST and the DP charge of a delivery sale. Defaults as Dhan and Zerodha
published them (October 2026), each editable; three ticks take them from
rule-based, timed (ETF / stock / crude futures) and options backtests.

Every query is limited to the account's own rows: nobody sees another
person's baskets, like Hot Stocks.
"""

from __future__ import annotations

import json
from typing import Any

from backend.utils.timeutils import now_utc, to_db

MAX_BASKETS = 20
INDICES = ("NIFTY", "SENSEX", "CRUDEOIL")
#: The Backtest sub-tabs with baskets: index options, MCX crude oil options,
#: and the own price of an NSE ETF or stock.
KINDS = ("options", "crude", "etf", "stocks")
#: Strategies a basket holds, by sub-tab: options and crude baskets take a broker's whole
#: template; an ETF's or stock's fewer.
MAX_STRATEGIES = {"options": 1000, "crude": 1000, "etf": 50, "stocks": 50}
#: A basket's saved size, per strategy it may hold (a strategy is 700 to 1,600 characters;
#: six legs with journeys more).
CHARS_PER_STRATEGY = 7_000
EQUITY_KINDS = ("etf", "stocks")
#: A first strategy for each equity sub-tab: (symbol, quantity).
EQUITY_DEFAULTS = {"etf": ("NIFTYBEES", 100), "stocks": ("RELIANCE", 10)}
#: An MCX crude oil lot is 100 barrels: the P&L per point of one lot.
CRUDE_BARRELS = 100
#: How long a strategy holds: its own fields, passed to the engine as they are.
TRADE_FIELDS = ("trade_type", "exit_dte", "hold", "hold_unit", "period_day")
#: A rule-based ETF / stock strategy's own fields (``strategy["rules"]``), passed to backtest.rules as they are.
RULE_FIELDS = ("entry", "exit", "target_pct", "target_net", "stop_pct", "trail_pct", "trail_kind", "trail_after",
               "trail_after_kind", "max_days", "fill", "size_kind", "size", "max_positions", "new_per_day", "pyramid",
               "reverse_pyramid")

#: Charges, as Dhan's and Zerodha's charges pages listed them (October 2026). The top level is
#: equity delivery (and what every segment shares: SEBI ₹10 a crore, GST 18% on brokerage +
#: transaction charge + SEBI fee + DP): no delivery brokerage; STT 0.1% each side on stocks, 0.001%
#: on ETF sales (gold, silver, liquid and gilt ETFs pay none); stamp duty 0.015% on buys; NSE
#: transaction charge 0.00307%; Dhan's DP charge ₹12.50 + GST a sale (Zerodha's ₹13). Then
#: equity intraday (0.03% or ₹20 an order, STT 0.025% on sales, stamp 0.003%), index options (₹20
#: an order, STT 0.15% of the premium sold, stamp 0.003%, NSE 0.03553% / BSE 0.0325% of the
#: premium), MCX futures (0.03% or ₹20, CTT 0.01% on sales, stamp 0.002%, MCX 0.0021%) and MCX
#: options (₹20, CTT 0.05% on sales, stamp 0.003%, MCX 0.0418%). Three ticks: rule-based ETF /
#: stock strategies (``on``), timed ETF / stock / crude futures ones (``on_timed``), options
#: (``on_options``).
DEFAULT_CHARGES: dict[str, Any] = {
    "on": True, "on_timed": True, "on_options": True,
    "brokerage_pct": 0, "brokerage_max": 0, "stt_stock_pct": 0.1, "stt_etf_pct": 0.001,
    "stamp_pct": 0.015, "exchange_pct": 0.00307, "sebi_pct": 0.0001, "gst_pct": 18, "dp": 12.5,
    "intraday": {"brokerage_pct": 0.03, "brokerage_max": 20, "stt_sell_pct": 0.025, "stamp_pct": 0.003},
    "options": {"brokerage_flat": 20, "stt_sell_pct": 0.15, "stamp_pct": 0.003, "exchange_nse_pct": 0.03553,
                "exchange_bse_pct": 0.0325},
    "mcx_futures": {"brokerage_pct": 0.03, "brokerage_max": 20, "ctt_sell_pct": 0.01, "stamp_pct": 0.002,
                    "exchange_pct": 0.0021},
    "mcx_options": {"brokerage_flat": 20, "ctt_sell_pct": 0.05, "stamp_pct": 0.003, "exchange_pct": 0.0418},
}
#: (setting, what it is, the most it can be): delivery and shared, then each segment's own.
CHARGE_SETTINGS = (("brokerage_pct", "brokerage %", 5), ("brokerage_max", "the brokerage cap", 1000),
                   ("stt_stock_pct", "STT on stocks %", 1), ("stt_etf_pct", "STT on ETF sales %", 1),
                   ("stamp_pct", "stamp duty %", 1), ("exchange_pct", "the transaction charge %", 1),
                   ("sebi_pct", "the SEBI fee %", 1), ("gst_pct", "GST %", 50), ("dp", "the DP charge", 100))
CHARGE_GROUPS = {
    "intraday": (("brokerage_pct", "intraday brokerage %", 5), ("brokerage_max", "the intraday brokerage cap", 1000),
                 ("stt_sell_pct", "intraday STT %", 1), ("stamp_pct", "intraday stamp duty %", 1)),
    "options": (("brokerage_flat", "options brokerage", 1000), ("stt_sell_pct", "options STT %", 1),
                ("stamp_pct", "options stamp duty %", 1), ("exchange_nse_pct", "the NSE options charge %", 1),
                ("exchange_bse_pct", "the BSE options charge %", 1)),
    "mcx_futures": (("brokerage_pct", "futures brokerage %", 5), ("brokerage_max", "the futures brokerage cap", 1000),
                    ("ctt_sell_pct", "futures CTT %", 1), ("stamp_pct", "futures stamp duty %", 1),
                    ("exchange_pct", "the MCX futures charge %", 1)),
    "mcx_options": (("brokerage_flat", "crude options brokerage", 1000), ("ctt_sell_pct", "crude options CTT %", 1),
                    ("stamp_pct", "crude options stamp duty %", 1), ("exchange_pct", "the MCX options charge %", 1)),
}

#: The best-known lot-size history, offered for "Variable" - each row is the
#: last trading day a lot applied (None: from then on). Check against the
#: exchanges' circulars; every row can be edited in Settings.
DEFAULT_SCHEDULES: dict[str, list[dict[str, Any]]] = {
    "NIFTY": [
        {"until": "2021-07-29", "lot": 75},
        {"until": "2024-04-25", "lot": 50},
        {"until": "2024-11-19", "lot": 25},
        {"until": "2025-12-29", "lot": 75},
        {"until": None, "lot": 65},
    ],
    "SENSEX": [
        {"until": "2024-11-19", "lot": 10},
        {"until": None, "lot": 20},
    ],
    "CRUDEOIL": [
        {"until": None, "lot": CRUDE_BARRELS},
    ],
}


class BasketError(ValueError):
    """A basket or settings change that cannot be saved as given."""


def default_strategy(number: int = 1, kind: str = "options") -> dict[str, Any]:
    def leg(option_type: str) -> dict[str, Any]:
        return {"side": "SELL", "option_type": option_type, "offset": 0, "lots": 1, "sl": 30, "sl_kind": "pct",
                "target": "", "target_kind": "pct", "wait": "", "wait_kind": "pct", "wait_dir": "down", "on": "low"}

    strategy = {
        "id": f"s{number}", "name": "Short straddle 09:20", "underlying": "NIFTY", "series": "WEEK",
        "entry": "09:20", "exit": "15:15", "legs": [leg("CE"), leg("PE")], "multiplier": 1, "slippage_pct": None,
        "day_mode": "day", "weekdays": [0, 1, 2, 3, 4], "dte": [0, 1, 2, 3, 4],
        "overall_sl": "", "overall_target": "", "breakout": None,
    }
    if kind == "crude":
        strategy.update(name="Short straddle 10:00", underlying="CRUDEOIL", series="MONTH", entry="10:00", exit="23:00")
    if kind in EQUITY_DEFAULTS:
        # Rule-based: buy the dip below the 20-day average, sell 6% above the average buy.
        symbol, quantity = EQUITY_DEFAULTS[kind]
        buy = {**leg("CE"), "side": "BUY", "sl": 0.5, "target": 1, "on": "high"}
        strategy.update(name=f"{symbol}: buy the dip", underlying=symbol, series="EQ", quantity=quantity, legs=[buy],
                        slippage_pct=0.05, style="rules", rules=default_rules())
    return strategy


def default_rules() -> dict[str, Any]:
    return {"pick": "one", "symbols": [], "entry": [{"kind": "price", "ref": "ma", "days": 20, "side": "below", "pct": 3}],
            "exit": [], "target_pct": 6, "stop_pct": "", "trail_pct": "", "max_days": "", "fill": "close",
            "size_kind": "amount", "size": 10000, "max_positions": 5, "new_per_day": 1}


def default_settings(today_lots: dict[str, int]) -> dict[str, Any]:
    return {
        "lots": {
            index: {"mode": "fixed", "fixed": int(today_lots.get(index) or DEFAULT_SCHEDULES[index][-1]["lot"]),
                    "schedule": [dict(row) for row in DEFAULT_SCHEDULES[index]]}
            for index in INDICES
        },
        "slippage_pct": 0.5,
        "mtm_on_close": True,
        "gap_fills": False,
        # A minute reaching both a stop-loss and a target: the stop-loss first, as StockMock.
        "inside_minute": "sl_first",
        "trigger_slippage": True,
        "next_day_check": 0,
        "next_expiry": True,
        "regular_days": True,
        "charges": dict(DEFAULT_CHARGES),
    }


def check_strategies(strategies: Any, kind: str = "options") -> list[dict[str, Any]]:
    if not isinstance(strategies, list):
        raise BasketError("strategies is a list")
    most = MAX_STRATEGIES[_kind(kind)]
    if len(strategies) > most:
        raise BasketError(f"at most {most} strategies in a basket")
    seen = set()
    for item in strategies:
        if not isinstance(item, dict) or not str(item.get("id", "")).strip():
            raise BasketError("every strategy needs an id")
        if str(item["id"]) in seen:
            raise BasketError(f"two strategies have the id {item['id']}")
        seen.add(str(item["id"]))
        if len(str(item.get("name", ""))) > 80:
            raise BasketError("a strategy name is at most 80 characters")
    if len(json.dumps(strategies)) > most * CHARS_PER_STRATEGY:
        raise BasketError("this basket is too large to save")
    return strategies


def check_settings(settings: Any) -> dict[str, Any]:
    if not isinstance(settings, dict):
        raise BasketError("settings is an object")
    lots = settings.get("lots") or {}
    for index in INDICES:
        entry = lots.get(index) or {}
        if entry.get("mode") not in {"fixed", "variable"}:
            raise BasketError(f"{index} lot size is fixed or variable")
        try:
            fixed = int(entry.get("fixed") or 0)
        except (TypeError, ValueError):
            raise BasketError(f"{index} lot size is a whole number") from None
        if not 1 <= fixed <= 10000:
            raise BasketError(f"{index} lot size must be 1 to 10000")
        for row in entry.get("schedule") or []:
            try:
                if not 1 <= int(row["lot"]) <= 10000:
                    raise ValueError
                if row.get("until"):
                    from datetime import date

                    date.fromisoformat(str(row["until"]))
            except (KeyError, TypeError, ValueError):
                raise BasketError(f"{index}: each row needs a date (YYYY-MM-DD, or empty for 'after that') and a lot") from None
    try:
        slippage = float(settings.get("slippage_pct") or 0)
    except (TypeError, ValueError):
        raise BasketError("slippage is a percentage") from None
    if not 0 <= slippage <= 5:
        raise BasketError("slippage must be 0 to 5%")
    try:
        next_day_check = int(settings.get("next_day_check") or 0)
    except (TypeError, ValueError):
        raise BasketError("the next day's first check is minutes after the open") from None
    if not 0 <= next_day_check <= 120:
        raise BasketError("the next day's first check must be 0 to 120 minutes after the open")
    raw = settings.get("charges") if isinstance(settings.get("charges"), dict) else DEFAULT_CHARGES
    charges: dict[str, Any] = {key: raw.get(key, True) is not False for key in ("on", "on_timed", "on_options")}
    charges.update(_numbers(raw, CHARGE_SETTINGS))
    for group, fields in CHARGE_GROUPS.items():
        given = raw.get(group) if isinstance(raw.get(group), dict) else DEFAULT_CHARGES[group]
        charges[group] = _numbers(given, fields)
    return {"lots": {index: lots[index] for index in INDICES}, "slippage_pct": slippage, "charges": charges,
            "mtm_on_close": settings.get("mtm_on_close", True) is not False,
            "gap_fills": settings.get("gap_fills") is True,
            "inside_minute": _inside_setting(settings.get("inside_minute")),
            "trigger_slippage": settings.get("trigger_slippage", True) is not False,
            "next_day_check": next_day_check,
            "next_expiry": settings.get("next_expiry", True) is not False,
            "regular_days": settings.get("regular_days", True) is not False}


def _inside_setting(value: Any) -> str:
    from backend.backtest.engine import INSIDE_MINUTE

    text = str(value or "sl_first")
    if text not in INSIDE_MINUTE:
        raise BasketError("a minute reaching both the stop-loss and the target: stop-loss first, the candle's shape, "
                          "1-second prices or target first")
    return text


def _numbers(raw: dict[str, Any], fields: tuple[tuple[str, str, float], ...]) -> dict[str, float]:
    out = {}
    for key, what, most in fields:
        try:
            value = float(raw.get(key) if raw.get(key) not in (None, "") else 0)
        except (TypeError, ValueError):
            raise BasketError(f"charges: {what} is a number") from None
        if not 0 <= value <= most:
            raise BasketError(f"charges: {what} must be 0 to {most:g}")
        out[key] = value
    return out


def _kind(kind: str) -> str:
    if kind not in KINDS:
        raise BasketError(f"a basket is for {' or '.join(KINDS)}")
    return kind


class BasketRepository:
    """One account's baskets and settings."""

    def __init__(self, db: Any, user_id: int) -> None:
        self.db = db
        self.user_id = int(user_id)

    @staticmethod
    def _view(row: Any) -> dict[str, Any]:
        return {"id": row["id"], "name": row["name"], "kind": row["kind"], "notes": row["notes"] or "",
                "strategies": json.loads(row["strategies_json"] or "[]"), "updated_at": row["updated_at"]}

    def list(self, kind: str = "options") -> list[dict[str, Any]]:
        kind = _kind(kind)
        rows = self.db.query("SELECT * FROM backtest_baskets WHERE user_id = ? AND kind = ? ORDER BY id",
                             [self.user_id, kind])
        if not rows:
            name = {"options": "My strategies", "crude": "My crude strategies", "etf": "My ETF strategies",
                    "stocks": "My stock strategies"}[kind]
            return [self.create(name, [default_strategy(kind=kind)], kind=kind)]
        return [self._view(r) for r in rows]

    def get(self, basket_id: int) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM backtest_baskets WHERE id = ? AND user_id = ?", [basket_id, self.user_id])
        return self._view(row) if row else None

    def create(self, name: str, strategies: list[dict[str, Any]] | None = None, kind: str = "options") -> dict[str, Any]:
        kind = _kind(kind)
        name = (name or "").strip()[:60]
        if not name:
            raise BasketError("a basket needs a name")
        count = self.db.scalar("SELECT COUNT(*) FROM backtest_baskets WHERE user_id = ? AND kind = ?", [self.user_id, kind])
        if count >= MAX_BASKETS:
            raise BasketError(f"at most {MAX_BASKETS} baskets")
        stamp = to_db(now_utc())
        basket_id = self.db.insert("backtest_baskets", {
            "user_id": self.user_id, "name": name, "kind": kind, "notes": "",
            "strategies_json": json.dumps(check_strategies(strategies or [], kind)), "created_at": stamp, "updated_at": stamp,
        })
        return self.get(basket_id)  # type: ignore[return-value]

    def update(self, basket_id: int, *, name: str | None = None, notes: str | None = None,
               strategies: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        found = self.get(basket_id)
        if found is None:
            return None
        values: dict[str, Any] = {"updated_at": to_db(now_utc())}
        if name is not None:
            if not name.strip():
                raise BasketError("a basket needs a name")
            values["name"] = name.strip()[:60]
        if notes is not None:
            values["notes"] = notes[:5000]
        if strategies is not None:
            values["strategies_json"] = json.dumps(check_strategies(strategies, found["kind"]))
        sets = ", ".join(f"{column} = ?" for column in values)
        self.db.execute(f"UPDATE backtest_baskets SET {sets} WHERE id = ? AND user_id = ?",
                        [*values.values(), basket_id, self.user_id])
        return self.get(basket_id)

    def delete(self, basket_id: int) -> bool:
        return bool(self.db.execute("DELETE FROM backtest_baskets WHERE id = ? AND user_id = ?", [basket_id, self.user_id]))

    def settings(self, today_lots: dict[str, int]) -> dict[str, Any]:
        row = self.db.query_one("SELECT settings_json FROM backtest_settings WHERE user_id = ?", [self.user_id])
        defaults = default_settings(today_lots)
        if not row:
            return defaults
        saved = json.loads(row["settings_json"])
        return {**defaults, **saved, "lots": {**defaults["lots"], **(saved.get("lots") or {})},
                "charges": {**defaults["charges"], **(saved.get("charges") or {})}}  # older ones: the new segments' defaults

    def save_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        clean = check_settings(settings)
        self.db.execute(
            "INSERT OR REPLACE INTO backtest_settings (user_id, settings_json, updated_at) VALUES (?, ?, ?)",
            [self.user_id, json.dumps(clean), to_db(now_utc())],
        )
        return clean


def segment_charges(settings: dict[str, Any], segment: str) -> dict[str, Any]:
    """A segment's charges as backtest.charges.Charges reads them (``on`` false: not taken).
    Segments: delivery_stock, delivery_etf (rule-based, or timed and held overnight),
    intraday, nse_options, bse_options, mcx_futures, mcx_options; ``rules_*``: a rule-based
    strategy's delivery (its own tick)."""
    c = {**DEFAULT_CHARGES, **(settings.get("charges") or {})}
    shared = {"sebi_pct": c.get("sebi_pct"), "gst_pct": c.get("gst_pct")}
    group = lambda name: {**DEFAULT_CHARGES[name], **(c.get(name) or {})}  # noqa: E731
    if segment.startswith(("rules_", "delivery_")):
        stock = segment.endswith("stock")
        return {**shared, "on": c.get("on" if segment.startswith("rules_") else "on_timed"),
                **{key: c.get(key) for key in ("brokerage_pct", "brokerage_max", "stamp_pct", "exchange_pct", "dp")},
                "stt_buy_pct": c.get("stt_stock_pct") if stock else 0,
                "stt_sell_pct": c.get("stt_stock_pct") if stock else c.get("stt_etf_pct")}
    if segment == "intraday":
        g = group("intraday")
        return {**shared, "on": c.get("on_timed"), "brokerage_pct": g["brokerage_pct"], "brokerage_max": g["brokerage_max"],
                "stt_sell_pct": g["stt_sell_pct"], "stamp_pct": g["stamp_pct"], "exchange_pct": c.get("exchange_pct")}
    if segment in ("nse_options", "bse_options"):
        g = group("options")
        return {**shared, "on": c.get("on_options"), "brokerage_flat": g["brokerage_flat"],
                "stt_sell_pct": g["stt_sell_pct"], "stamp_pct": g["stamp_pct"],
                "exchange_pct": g["exchange_nse_pct" if segment == "nse_options" else "exchange_bse_pct"]}
    g = group(segment)
    return {**shared, "on": c.get("on_options" if segment == "mcx_options" else "on_timed"),
            **{key: g.get(key, 0) for key in ("brokerage_pct", "brokerage_max", "brokerage_flat", "stamp_pct", "exchange_pct")},
            "stt_sell_pct": g["ctt_sell_pct"]}


def segment_of(strategy: dict[str, Any], kind: str) -> str:
    """The charges segment of a saved (timed) strategy on a sub-tab."""
    if kind in EQUITY_KINDS:
        if (strategy.get("trade_type") or "intraday") == "intraday":
            return "intraday"
        return "delivery_stock" if kind == "stocks" else "delivery_etf"
    if kind == "crude":
        return "mcx_futures" if str(strategy.get("series", "")).upper() == "FUT" else "mcx_options"
    return "bse_options" if str(strategy.get("underlying", "")).upper() == "SENSEX" else "nse_options"


def strategy_spec(strategy: dict[str, Any], settings: dict[str, Any], *, start: str, end: str,
                  vix_min: Any = None, vix_max: Any = None, kind: str = "options", prices: str = "minutes") -> dict[str, Any]:
    """A saved strategy plus the run's dates and the account's settings, as the engine reads it
    (``prices``: the stored minutes, or the recorded ticks)."""
    charges = {"charges": segment_charges(settings, segment_of(strategy, kind))}
    if kind == "crude" and str(strategy.get("series", "")).upper() == "FUT":
        # Crude oil futures' own price: the lot is 100 barrels (Settings), each leg's lots as set.
        slippage = strategy.get("slippage_pct")
        lots = (settings.get("lots") or {}).get("CRUDEOIL") or {}
        return {
            **{key: strategy.get(key) for key in ("entry", "exit", "weekdays", "overall_sl", "overall_target",
                                                   "overall_sl_kind", "overall_target_kind", "multiplier", "breakout",
                                                   "protect")},
            "instrument": "future", "underlying": "CRUDEOIL",
            "legs": [dict(leg) for leg in strategy.get("legs") or []], "day_mode": "day",
            "start": start, "end": end, "vix_min": vix_min, "vix_max": vix_max, "prices": prices,
            "lot_size": int(lots.get("fixed") or CRUDE_BARRELS), "lot_schedule": [],
            "slippage_pct": settings.get("slippage_pct", 0) if slippage in (None, "") else slippage,
            "mtm_on_close": settings.get("mtm_on_close", True), "gap_fills": settings.get("gap_fills", False),
            "trigger_slippage": settings.get("trigger_slippage", True),
            "inside_minute": settings.get("inside_minute", "sl_first"),
            **_holding(strategy, settings), **charges,
        }
    if kind in EQUITY_KINDS:
        # A stock or ETF's own price: the quantity is the lot; no lot sizes, no days to expiry.
        slippage = strategy.get("slippage_pct")
        return {
            **{key: strategy.get(key) for key in ("entry", "exit", "weekdays", "overall_sl", "overall_target",
                                                   "overall_sl_kind", "overall_target_kind", "multiplier", "breakout")},
            "instrument": "equity", "underlying": str(strategy.get("underlying", "")).strip().upper(),
            "legs": [dict(leg) for leg in strategy.get("legs") or []], "day_mode": "day",
            "start": start, "end": end, "vix_min": vix_min, "vix_max": vix_max, "prices": prices,
            "lot_size": strategy.get("quantity") or 1, "lot_schedule": [],
            "slippage_pct": settings.get("slippage_pct", 0) if slippage in (None, "") else slippage,
            "mtm_on_close": settings.get("mtm_on_close", True), "gap_fills": settings.get("gap_fills", False),
            "trigger_slippage": settings.get("trigger_slippage", True),
            "inside_minute": settings.get("inside_minute", "sl_first"),
            **_holding(strategy, settings), **charges,
        }
    index = str(strategy.get("underlying", "NIFTY")).upper()
    lots = (settings.get("lots") or {}).get(index) or {}
    slippage = strategy.get("slippage_pct")
    breakout = strategy.get("breakout")
    # Each leg's associated hedge counts only while the strategy's "Associated hedge" is ticked.
    legs = [_hedged(leg, strategy.get("hedge") is True) for leg in strategy.get("legs") or []]
    return {
        **{key: strategy.get(key) for key in ("series", "entry", "exit", "weekdays", "day_mode", "dte",
                                               "overall_sl", "overall_target", "overall_sl_kind", "overall_target_kind",
                                               "multiplier", "move_sl_to_cost", "smart_journey", "smart_moves",
                                               "protect")},
        "underlying": index, "legs": legs, "breakout": breakout,
        "start": start, "end": end, "vix_min": vix_min, "vix_max": vix_max, "prices": prices,
        "lot_size": int(lots.get("fixed") or 1),
        "lot_schedule": lots.get("schedule") if lots.get("mode") == "variable" else [],
        "slippage_pct": settings.get("slippage_pct", 0) if slippage in (None, "") else slippage,
        "mtm_on_close": settings.get("mtm_on_close", True),
        "gap_fills": settings.get("gap_fills", False),
        "trigger_slippage": settings.get("trigger_slippage", True),
        "inside_minute": settings.get("inside_minute", "sl_first"),
        **_holding(strategy, settings), **charges,
    }


def rules_spec(strategy: dict[str, Any], settings: dict[str, Any], *, start: str, end: str,
               vix_min: Any = None, vix_max: Any = None, kind: str = "etf") -> dict[str, Any]:
    """A rule-based ETF / stock strategy plus the run's dates and the account's settings,
    as backtest.rules reads it: one symbol (the strategy's), or the rules' list; the charges
    of an ETF (STT on sales only) or a stock (on buys and sales)."""
    rules = strategy.get("rules") or {}
    charges = segment_charges(settings, "rules_stock" if kind == "stocks" else "rules_etf")
    symbols = rules.get("symbols") if rules.get("pick") == "list" else [strategy.get("underlying")]
    slippage = strategy.get("slippage_pct")
    return {**{key: rules.get(key) for key in RULE_FIELDS}, "symbols": symbols or [], "start": start, "end": end,
            "multiplier": strategy.get("multiplier"), "vix_min": vix_min, "vix_max": vix_max,
            "slippage_pct": settings.get("slippage_pct", 0) if slippage in (None, "") else slippage,
            "regular_days": settings.get("regular_days", True), "charges": charges}


def _hedged(leg: dict[str, Any], on: bool) -> dict[str, Any]:
    """A leg (and its journey's legs) with its hedge, or without when the strategy's tick is off."""
    out = dict(leg)
    if not on:
        out.pop("hedge", None)
    for key in ("on_sl", "on_tp"):
        rule = out.get(key)
        if isinstance(rule, dict) and isinstance(rule.get("leg"), dict):
            out[key] = {**rule, "leg": _hedged(rule["leg"], on)}
    if isinstance(out.get("journey_legs"), list):            # Smart Journey's own legs
        out["journey_legs"] = [_hedged(leg, on) if isinstance(leg, dict) else leg for leg in out["journey_legs"]]
    return out


def _holding(strategy: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Intraday, overnight or positional (and for how long), as the strategy sets it."""
    return {**{key: strategy.get(key) for key in TRADE_FIELDS},
            "next_day_check": settings.get("next_day_check", 0),
            "next_expiry": settings.get("next_expiry", True),
            "regular_days": settings.get("regular_days", True)}


__all__ = ["BasketError", "BasketRepository", "DEFAULT_SCHEDULES", "default_settings", "default_strategy",
           "strategy_spec", "rules_spec", "default_rules", "INDICES", "KINDS", "EQUITY_KINDS", "CRUDE_BARRELS",
           "RULE_FIELDS", "DEFAULT_CHARGES", "segment_charges", "segment_of"]
