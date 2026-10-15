"""A backtest's Excel workbook, laid out like StockMock's export.

* **Basket Strategies** - the basket, the dates, every setting (lot sizes,
  slippage, how fills and stop-losses are read, charges), each strategy's
  row, the run's notes, and a summary per strategy and for the basket.
* **Basket Result** - each day: its DTE (current week's), the basket's P&L and
  each strategy's.
* per strategy, **# S-n - Strategy** - its settings in full (legs, strike
  rules, stop-loss / target / Wait & Trade, what follows them, breakouts,
  holding; a rule-based one's rules) and its figures (profit, MDD, win rate,
  streaks, by DTE / weekday / year);
* and **# S-n - Result** - every trade: date, day, DTE, expiry, entry and exit
  times, profit (after charges), points, charges, margin, best / worst, the
  exit reason, then each leg - side, strike, entry and exit time and price,
  why it exited, its P&L. A rule-based strategy: each holding's buys and sale.

Built from what the page holds after a run (its results and the strategies
as saved), so nothing is re-run.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from backend.backtest.xlsx import Cell, Sheet, money, workbook

MAX_ROWS = 60_000
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _inside_words(value: Any) -> str:
    from backend.backtest.engine import INSIDE_WORDS

    return INSIDE_WORDS.get(str(value or "sl_first"), INSIDE_WORDS["sl_first"])


def _b(text: Any) -> Cell:
    return Cell(text, "head")


def _num(value: Any) -> Any:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else (value if value not in (None, "") else None)


def _pct(value: Any, digits: int = 2) -> str:
    return "" if value is None else f"{value:.{digits}f}%"


# --------------------------------------------------------------------------- #
# a strategy's settings, in words
# --------------------------------------------------------------------------- #

def _strike(leg: dict[str, Any]) -> str:
    mode = leg.get("strike_mode") or "offset"
    value = leg.get("strike_value")
    if mode == "offset":
        offset = int(leg.get("offset") or 0)
        return "ATM" if not offset else f"ATM{offset:+d}"
    match = {"gte": "≥", "lte": "≤"}.get(leg.get("strike_match") or "near", "≈")
    return {"atm_pct": f"ATM {value:+}%" if isinstance(value, (int, float)) else f"ATM {value}%",
            "premium": f"closest premium {match} ₹{value}",
            "straddle_width": f"ATM ± {value} × straddle",
            "straddle_premium": f"{match} {value}% of the straddle premium"}.get(mode, mode)


def _level(value: Any, kind: Any) -> str:
    if value in (None, "", 0, "0"):
        return ""
    return f"{value}%" if (kind or "pct") == "pct" else f"{value} pts"


def _protect(protect: Any) -> str:
    """Protect The Profits, as StockMock words it."""
    if not isinstance(protect, dict) or protect.get("kind") not in ("lock", "trail", "lock_trail"):
        return "off"
    lock = f"if profit reaches ₹{protect.get('reach')}, lock minimum profit at ₹{protect.get('lock')}"
    trail = f"for every increase in profit by ₹{protect.get('every')}, trail minimum profit by ₹{protect.get('trail')}"
    return {"lock": f"Lock minimum profit: {lock}", "trail": f"Trail profits: {trail}",
            "lock_trail": f"Lock & trail profits: {lock}, then {trail}"}[protect["kind"]]


def _follow(rule: Any) -> str:
    if not isinstance(rule, dict) or rule.get("action", "stop") == "stop":
        return ""
    action = {"re_entry": "Re-entry", "re_cost": "Re-cost", "re_execute": "Re-execute", "next_leg": "Next leg"}.get(
        rule.get("action"), rule.get("action"))
    return f"{action} × {rule.get('count') or 1}" if rule.get("action") != "next_leg" else action


def _branch_text(branch: Any) -> str:
    """One Smart Journey path: "L1-1 (after the premium moves 10%) then [SL -> Stop]"."""
    if not isinstance(branch, dict) or (branch.get("to") or "stop") == "stop":
        return "Stop"
    wait = f"after the premium moves {branch.get('wait_pct')}%" if branch.get("wait") == "prem" else "next minute"
    repeat = f", repeat ×{branch.get('repeat')}" if branch.get("repeat") else ""
    inner = "" if branch.get("repeat") else _paths_text(branch.get("paths"))
    return f"{branch['to']} ({wait}{repeat})" + (f" then [{inner}]" if inner else "")


def _paths_text(paths: Any, keys: tuple[str, ...] = ("sl", "sl_profit", "tp")) -> str:
    """What follows a leg's exits on a Smart Journey (the paths that go somewhere)."""
    paths = paths if isinstance(paths, dict) else {}
    on = lambda key: isinstance(paths.get(key), dict) and (paths[key].get("to") or "stop") != "stop"  # noqa: E731
    labels = {"sl": "SL Loss" if on("sl_profit") else "SL", "sl_profit": "SL Profit", "tp": "TP"}
    return "; ".join(f"{labels[key]} → {_branch_text(paths[key])}" for key in keys if on(key))


def _ladder(ladder: Any) -> str:
    if not isinstance(ladder, dict) or not ladder.get("on"):
        return ""
    unit = "%" if (ladder.get("step_kind") or "pct") == "pct" else " pts"
    return f"every {ladder.get('step')}{unit}, up to {ladder.get('max_adds') or 3} adds, × {ladder.get('size') or 1}"


def _trail(trail: Any) -> str:
    if not isinstance(trail, dict) or trail.get("kind") in (None, "", "off"):
        return ""
    if trail["kind"] == "peak":
        return (f"{_level(trail.get('x'), trail.get('x_kind'))} below the best price"
                + (f", once {_level(trail.get('y'), trail.get('y_kind'))} in profit" if trail.get("y") else ""))
    if trail["kind"] == "close":
        return "revise on close"
    return f"every {_level(trail.get('x'), trail.get('x_kind'))} move {_level(trail.get('y'), trail.get('y_kind'))}"


def _legs(legs: list[dict[str, Any]], own_price: bool, prefix: str = "L", hedged: bool = False,
          smart: bool = False) -> list[list[Any]]:
    rows = []
    for i, leg in enumerate(legs, start=1):
        name = f"{prefix}{i}" if prefix == "L" else prefix
        after_sl, after_tp = ((_paths_text(leg.get("paths"), ("sl", "sl_profit")), _paths_text(leg.get("paths"), ("tp",)))
                              if smart else (_follow(leg.get("on_sl")), _follow(leg.get("on_tp"))))
        own_expiry = {"WEEK": "Weekly", "NEXT_WEEK": "Next Weekly", "MONTH": "Monthly"}.get(str(leg.get("expiry") or ""))
        rows.append([name, leg.get("lots") or 1, leg.get("side"), "" if own_price else _strike(leg),
                     "" if own_price else f"{leg.get('option_type')}{f' · {own_expiry}' if own_expiry else ''}",
                     _level(leg.get("sl"), leg.get("sl_kind")),
                     _level(leg.get("target"), leg.get("target_kind")), _trail(leg.get("trail")),
                     f"{'up' if leg.get('wait_dir') == 'up' else 'down'} {_level(leg.get('wait'), leg.get('wait_kind'))}" if leg.get("wait") else "",
                     after_sl, after_tp, _ladder(leg.get("pyramid")),
                     _ladder(leg.get("reverse_pyramid"))])
        if smart:
            for child in leg.get("journey_legs") or []:
                if isinstance(child, dict):
                    rows += _legs([child], own_price, prefix=f"↳ {child.get('name')}", hedged=hedged)
        hedge = leg.get("hedge")
        if hedged and isinstance(hedge, dict):
            pct = hedge.get("strike_value")
            text_ = (f"{float(pct):+g}% of the leg's strike" if (hedge.get("strike_mode") == "atm_pct" and pct not in (None, ""))
                     else _strike(hedge))
            rows.append([f"↳ {name} Hedge", hedge.get("lots") or 1, hedge.get("side") or "BUY", text_,
                         leg.get("option_type"), "", "", "", "", "with the leg", "with the leg"])
        for key, short in (("on_sl", "SL"), ("on_tp", "TP")):
            rule = leg.get(key)
            if isinstance(rule, dict) and rule.get("action") == "next_leg" and isinstance(rule.get("leg"), dict):
                rows += _legs([rule["leg"]], own_price, prefix=f"{name}>{short}", hedged=hedged)
    return rows


def _mtm(value: Any, kind: Any) -> str:
    if value in (None, "", 0, "0"):
        return ""
    return f"{value}% of the entry premiums" if kind == "pct" else f"₹{value}"


def _holding(s: dict[str, Any]) -> str:
    kind = s.get("trade_type") or "intraday"
    if kind == "intraday":
        return "Intraday"
    if kind == "overnight":
        return "Overnight (BTST / STBT): out at the exit time of the next trading day"
    if str(s.get("series")) in ("WEEK", "MONTH"):
        n = int(s.get("exit_dte") or 0)
        return f"Positional: out {n} trading day{'s' if n != 1 else ''} before expiry" if n else "Positional: out on the expiry day"
    return f"Positional: {s.get('hold') or 1} {s.get('hold_unit') or 'day'}(s)"


def _rule(rule: dict[str, Any]) -> str:
    kind = rule.get("kind")
    avg = "EMA" if rule.get("average") == "ema" else "average"
    if kind == "price":
        ref = {"high": "high", "low": "low", "close": "close before"}.get(rule.get("ref"), avg)
        return f"close {rule.get('pct') or 0}% {rule.get('side')} its {rule.get('days')}-day {ref}"
    if kind == "ma_cross":
        return f"{rule.get('fast')}-day {avg} crosses {rule.get('side')} the {rule.get('slow')}-day"
    if kind == "rsi":
        return f"RSI({rule.get('days')}) {rule.get('side')} {rule.get('level')}"
    return f"close {rule.get('side')} the previous {rule.get('days')} days' {'high' if rule.get('side') == 'above' else 'low'}"


def strategy_rows(s: dict[str, Any], kind: str) -> list[list[Any]]:
    """A saved strategy's settings, as rows."""
    own = s.get("series") in ("EQ", "FUT")
    rows: list[list[Any]] = [[Cell(s.get("name") or "Strategy", "title")], []]
    if s.get("style") == "rules" and s.get("series") == "EQ":
        r = s.get("rules") or {}
        rows += [[_b("Rule-based")], ["Trades", ", ".join(r.get("symbols") or []) if r.get("pick") == "list" else s.get("underlying")],
                 ["Buy when (all at a close)", " and ".join(_rule(x) for x in r.get("entry") or [])],
                 ["Sell when (first)", ", ".join(filter(None, [
                     f"target {r['target_pct']}%{' net' if r.get('target_net') else ''}" if r.get("target_pct") else "",
                     f"stop-loss {r['stop_pct']}%" if r.get("stop_pct") else "",
                     (f"trailing stop {r['trail_pct']}{'%' if (r.get('trail_kind') or 'pct') == 'pct' else ' Rs'}"
                      + (f" after {r['trail_after']}{'%' if (r.get('trail_after_kind') or 'pct') == 'pct' else ' Rs'}"
                         if r.get("trail_after") else "")) if r.get("trail_pct") else "",
                     f"after {r['max_days']} days" if r.get("max_days") else "",
                     *(_rule(x) for x in r.get("exit") or [])]))],
                 ["Each buy", f"₹{r.get('size')}" if (r.get("size_kind") or "amount") == "amount" else f"{r.get('size')} shares"],
                 ["Fills at", {"close": "that day's close", "next_open": "the next day's open",
                               "level": "the level, during the day"}.get(r.get("fill") or "close")],
                 ["Pyramid", _ladder(r.get("pyramid")) or "off"], ["Reverse pyramid", _ladder(r.get("reverse_pyramid")) or "off"]]
        if r.get("pick") == "list":
            rows.append(["At most", f"{r.get('max_positions')} held, {r.get('new_per_day')} new a day"])
    else:
        breakout = s.get("breakout")
        rows += [
            ["Underlying", s.get("underlying"), "Expiry" if not own else "", "" if own else {"WEEK": "Weekly", "MONTH": "Monthly"}.get(s.get("series"), s.get("series"))],
            ["Entry time", s.get("entry"), "Exit time", s.get("exit")],
            ["Holding", _holding(s)],
            ["Range breakout", f"{breakout.get('start')} - {breakout.get('end')} on the {'index' if breakout.get('on') == 'underlying' else 'premium' if not own else 'price'}"
             if isinstance(breakout, dict) else "off"],
            ["Overall stop-loss", _mtm(s.get("overall_sl"), s.get("overall_sl_kind")),
             "Overall target", _mtm(s.get("overall_target"), s.get("overall_target_kind"))],
            *([["Protect the profits", _protect(s.get("protect"))]] if isinstance(s.get("protect"), dict) else []),
            ["Quantity" if s.get("series") == "EQ" else "Associated hedge",
             s.get("quantity") if s.get("series") == "EQ" else ("on" if s.get("hedge") is True else "off"),
             "" if s.get("series") == "EQ" else "Move SL to cost", "" if s.get("series") == "EQ" else ("on" if s.get("move_sl_to_cost") is True else "off")],
            *([["Smart Journey", f"on - at most {s.get('smart_moves') or 2} moves a day"]] if s.get("smart_journey") is True else []),
            [],
            [_b("Leg"), _b("Lots"), _b("Side"), _b("Strike"), _b("Type"), _b("Stop-loss"), _b("Target"), _b("Trail SL"), _b("Wait & Trade"),
             _b("After SL"), _b("After target"), _b("Pyramid"), _b("Reverse pyramid")],
            *_legs(s.get("legs") or [], own, hedged=s.get("hedge") is True, smart=s.get("smart_journey") is True),
        ]
    days = (f"DTE {', '.join(str(d) for d in s.get('dte') or [])}" if s.get("day_mode") == "dte"
            else ", ".join(WEEKDAYS[d] for d in s.get("weekdays") or []))
    rows += [[], ["Multiplier", s.get("multiplier") or 1, "Slippage %", s.get("slippage_pct") if s.get("slippage_pct") not in (None, "") else "Settings'"],
             ["Days", days]]
    return rows


# --------------------------------------------------------------------------- #
# figures
# --------------------------------------------------------------------------- #

SUMMARY = (
    ("Trades", "days_traded"), ("Won", "wins"), ("Lost", "losses"), ("Win %", "win_rate"),
    ("Net profit ₹", "total_pnl"), ("Average trade ₹", "average_pnl"), ("Average month ₹", "average_month"),
    ("Max drawdown ₹", "max_drawdown"), ("MDD %", "max_drawdown_pct"), ("Drawdown from", "drawdown_from"),
    ("Drawdown to", "drawdown_to"), ("Recovery (days)", "recovery_days"), ("Margin / capital ₹", "margin"),
    ("Return on margin %", "return_on_margin_pct"), ("Yearly profit ₹", "yearly_pnl"), ("Return / MDD", "return_to_mdd"),
    ("Expectancy ₹", "expectancy"), ("Profit factor", "profit_factor"), ("Best trade ₹", "best_pnl"), ("Best day", "best_day"),
    ("Worst trade ₹", "worst_pnl"), ("Worst day", "worst_day"), ("Win streak", "longest_win_streak"),
    ("Loss streak", "longest_loss_streak"), ("Slippage ₹", "slippage_cost"), ("Charges ₹", "charges_paid"),
    ("Associated hedge cost ₹", "hedge_cost"),
    ("CAGR %", "cagr_pct"), ("XIRR %", "xirr_pct"), ("Time in market %", "time_in_market_pct"),
)
MONEY = {"total_pnl", "average_pnl", "average_month", "yearly_pnl", "expectancy", "best_pnl", "worst_pnl", "hedge_cost"}
#: The basket sheet's summary table: the main figures, the charges and the hedge cost.
FRONT = (*SUMMARY[:16], ("Charges ₹", "charges_paid"), ("Associated hedge cost ₹", "hedge_cost"))


def _figure(result: dict[str, Any], key: str) -> Any:
    value = result.get(key)
    if key == "max_drawdown" and isinstance(value, (int, float)):
        return money(-value)
    return money(value) if key in MONEY and isinstance(value, (int, float)) else _num(value)


def _groups(trades: list[dict[str, Any]], key) -> list[list[Any]]:
    groups: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        k = key(t)
        if k is not None:
            groups[k].append(t)
    rows = []
    for k in sorted(groups, key=lambda x: (str(type(x)), x)):
        pnls = [t["pnl"] for t in groups[k]]
        rows.append([k, len(pnls), sum(1 for p in pnls if p > 0), round(sum(1 for p in pnls if p > 0) / len(pnls) * 100, 1),
                     money(sum(pnls)), money(sum(pnls) / len(pnls))])
    return rows


def _summary_rows(result: dict[str, Any], trades: list[dict[str, Any]]) -> list[list[Any]]:
    rows: list[list[Any]] = [[_b("Figure"), _b("Value")]]
    rows += [[label, _figure(result, key)] for label, key in SUMMARY if result.get(key) is not None]
    hold = result.get("buy_hold")
    if isinstance(hold, dict):
        rows += [["Buy & hold ₹", money(hold.get("pnl"))], ["Buy & hold CAGR %", hold.get("cagr_pct")]]
    head = [_b("Group"), _b("Trades"), _b("Won"), _b("Win %"), _b("Profit ₹"), _b("Average ₹")]
    if any("cw_dte" in t for t in trades):
        rows += [[], [_b("By DTE (current week)")], head, *_groups(trades, lambda t: t.get("cw_dte"))]
    rows += [[], [_b("By weekday (entry)")], head,
             *_groups(trades, lambda t: f"{WEEKDAYS.index(t['weekday']) if t.get('weekday') in WEEKDAYS else 9}-{t.get('weekday')}")]
    rows += [[], [_b("By year")], head, *_groups(trades, lambda t: t["date"][:4])]
    for row in rows:
        if row and isinstance(row[0], str) and row[0][:2] in {f"{i}-" for i in range(10)}:
            row[0] = row[0][2:]
    return rows


# --------------------------------------------------------------------------- #
# trades
# --------------------------------------------------------------------------- #

def _timed_rows(result: dict[str, Any]) -> list[list[Any]]:
    trades = list(reversed(result.get("trades") or []))[:MAX_ROWS]
    option = (result.get("instrument") or "option") == "option"
    most = max((len(t.get("legs") or []) for t in trades), default=0)
    head = [_b(h) for h in ("Date", "Day", "DTE", "CW DTE", "Expiry", "Entry time", "Exit date", "Exit time", "Profit ₹",
                            "Points", "Charges ₹", "Slippage ₹", "Return %", "Lot", "Margin ₹", "Max profit ₹", "Max loss ₹",
                            "Exit reason")]
    for n in range(1, most + 1):
        head += [_b(f"Leg {n}"), _b("Side"), _b("Strike" if option else "Price"), _b("Type"), _b("Entry time"), _b("Entry"),
                 _b("Exit time"), _b("Exit"), _b("Why"), _b("P&L ₹")]
    rows = [head]
    for t in trades:
        row = [t["date"], t.get("weekday"), t.get("dte"), t.get("cw_dte"), t.get("expiry"), t.get("entry_time"),
               t.get("exit_date") or t["date"], t.get("exit_time"), money(t.get("pnl")), t.get("points"), t.get("charges"),
               t.get("slippage"), t.get("return_pct"), t.get("lot"), t.get("margin"), money(t.get("best")), money(t.get("worst")),
               t.get("exit_reason") + (" (price estimated)" if t.get("estimated") else "")]
        for leg in t.get("legs") or []:
            entered = leg.get("entry") is not None
            row += [leg.get("label"), leg.get("side"), leg.get("strike") if option else "", leg.get("option_type") if option else "",
                    f"{leg['entry_date']} {leg.get('entry_time')}" if leg.get("entry_date") and leg.get("entry_date") != t["date"] else leg.get("entry_time"),
                    leg.get("entry"),
                    f"{leg['exit_date']} {leg.get('exit_time')}" if leg.get("exit_date") and leg.get("exit_date") != t["date"] else leg.get("exit_time"),
                    leg.get("exit"), (leg.get("reason") or "") + (" (estimated)" if leg.get("estimated") else ""),
                    money(leg["points"] * t["lot"]) if entered and isinstance(leg.get("points"), (int, float)) else None]
        rows.append(row)
    return rows


def _rule_rows(result: dict[str, Any]) -> list[list[Any]]:
    trades = list(reversed(result.get("trades") or []))[:MAX_ROWS]
    rows = [[_b(h) for h in ("Symbol", "Bought", "First buy", "Average price", "Shares", "Averaged", "Pyramided", "Sold",
                             "Price", "Reason", "Days held", "Capital ₹", "Charges ₹", "Profit ₹", "Return %",
                             "Went below first buy %", "Went above it %", "Buys")]]
    for t in trades:
        rows.append([t.get("symbol"), t.get("entry_date"), t.get("first_fill"), t.get("entry"), t.get("shares"), t.get("averaged"),
                     t.get("pyramided"), "still held" if t.get("open") else t.get("exit_date"), t.get("exit"), t.get("exit_reason"),
                     t.get("days_held"), t.get("capital"), t.get("charges"), money(t.get("pnl")), t.get("return_pct"),
                     t.get("against_pct"), t.get("with_pct"),
                     "; ".join(f"{f['date']} {f['kind']} {f['shares']} @ {f['price']}" for f in t.get("fills") or [])])
    return rows


# --------------------------------------------------------------------------- #
# the workbook
# --------------------------------------------------------------------------- #

def _settings_rows(settings: dict[str, Any], kind: str) -> list[list[Any]]:
    rows: list[list[Any]] = [[_b("Settings")]]
    for index, lots in (settings.get("lots") or {}).items():
        if kind in ("etf", "stocks"):
            break
        if (index == "CRUDEOIL") != (kind == "crude"):
            continue
        text = (f"fixed {lots.get('fixed')}" if lots.get("mode") == "fixed" else
                "variable: " + ", ".join(f"{r.get('lot')} till {r.get('until')}" if r.get("until") else f"{r.get('lot')} after that"
                                         for r in lots.get("schedule") or []))
        rows.append([f"{index} lot size", text])
    charges = settings.get("charges") or {}
    rows += [
        ["Inbuilt slippage %", settings.get("slippage_pct")],
        ["Entries fill at the price plus the slippage (as StockMock)", bool(settings.get("trigger_slippage", True))],
        ["Overall MTM on candle close only", bool(settings.get("mtm_on_close", True))],
        ["Fill at the open when a minute opens past a level", bool(settings.get("gap_fills"))],
        ["A minute reaching both the stop-loss and the target", _inside_words(settings.get("inside_minute"))],
        ["Carried positions first checked (minutes after the open)", settings.get("next_day_check") or 0],
        ["Next expiry for STBT on expiry days", bool(settings.get("next_expiry", True))],
        ["Leave out special sessions and halts", bool(settings.get("regular_days", True))],
        ["Charges: rule-based / timed / options", " / ".join("on" if charges.get(k, True) else "off" for k in ("on", "on_timed", "on_options"))],
    ]
    return rows


def basket_workbook(payload: dict[str, Any]) -> bytes:
    """The workbook of one run (see the module notes). ``payload``: basket, kind, start, end,
    settings, strategies (as saved), results (the run's)."""
    results = payload.get("results") or {}
    ran = results.get("strategies") or []
    saved = {str(s.get("id")): s for s in payload.get("strategies") or [] if isinstance(s, dict)}
    kind = str(payload.get("kind") or "options")
    settings = payload.get("settings") or {}
    combined = results.get("combined") or {}
    numbers = {item["id"]: n for n, item in enumerate(ran, start=1)}
    # A big run (variations - up to 1,000 strategies) came lean: no trades here - its strategies'
    # figures side by side, the basket's days, and no sheet per strategy.
    lean = bool(results.get("lean")) or any((item.get("result") or {}).get("lean") for item in ran)

    front: list[list[Any]] = [
        [Cell(f"Backtest - {payload.get('basket') or 'basket'}", "title")],
        ["From date", payload.get("start"), "To date", payload.get("end"), "Sub-tab", kind],
        [], [_b("STRATEGIES")],
        [_b("#"), _b("Name"), _b("Underlying"), _b("Kind"), _b("Entry"), _b("Exit"), _b("Holding"), _b("Multiplier"), _b("Slippage %")],
    ]
    for item in ran:
        s = saved.get(str(item["id"]), {})
        r = item.get("result") or {}
        rules = r.get("style") == "rules"
        front.append([f"#S-{numbers[item['id']]}", item.get("name"), r.get("underlying"),
                      "Rule-based" if rules else (r.get("instrument") or "option").capitalize(),
                      "" if rules else s.get("entry"), "" if rules else s.get("exit"),
                      "Rules on daily prices" if rules else r.get("holding") or _holding(s),
                      s.get("multiplier") or 1, r.get("slippage_pct")])
    front += [[], *_settings_rows(settings, kind), []]
    front += [[_b("Notes")], *[[note] for note in results.get("notes") or []],
              *([[f"A run of {len(ran)} strategies: their figures are below, side by side; each one's trades are on the "
                  "Backtest page (open the strategy there)."]] if lean else []),
              *[[f"#S-{numbers[item['id']]}: {(item.get('result') or {}).get('note', '')}"] for item in ran], []]
    front += [[_b("RESULT")], [_b("Strategy"), *[_b(label) for label, _ in FRONT]]]
    for item in ran:
        front.append([f"#S-{numbers[item['id']]} {item.get('name')}", *[_figure(item.get("result") or {}, key) for _, key in FRONT]])
    if len(ran) > 1:
        front.append(["Basket", *[_figure(combined, key) for _, key in FRONT]])

    # Each day: the basket's P&L and each strategy's; the current week's DTE from an options trade that day.
    dte: dict[str, Any] = {}
    for item in ran:
        for t in (item.get("result") or {}).get("trades") or []:
            if t.get("cw_dte") is not None:
                dte.setdefault(t["date"], t["cw_dte"])
    days = list(reversed(combined.get("days") or []))[:MAX_ROWS]
    each = [] if lean else ran
    basket_rows = [[_b("Date"), _b("Day"), _b("CW DTE"), _b("Profit ₹"), *[_b(f"Profit - {item.get('name')}") for item in each]]]
    for d in days:
        by_id = {s.get("id"): s.get("pnl") for s in d.get("strategies") or []}
        basket_rows.append([d["date"], d.get("weekday"), dte.get(d["date"]), money(d.get("pnl")),
                            *[money(by_id.get(item["id"])) if item["id"] in by_id else None for item in each]])

    sheets = [Sheet("Basket Strategies", front, widths=[34, 26, 14, 12, 12, 12, 30, 11, 11] + [13] * 9),
              Sheet("Basket Result", basket_rows, widths=[11, 6, 8, 12] + [18] * len(each), freeze=1)]
    for item in each:
        n, result = numbers[item["id"]], item.get("result") or {}
        trades = result.get("trades") or []
        rows = strategy_rows(saved.get(str(item["id"]), {"name": item.get("name")}), kind)
        rows += [[], [Cell("Results", "title")], *_summary_rows(result, trades)]
        sheets.append(Sheet(f"# S-{n} - Strategy", rows, widths=[26, 18, 16, 22, 10, 12, 12, 16, 14, 14, 26, 26]))
        if result.get("style") == "rules":
            sheets.append(Sheet(f"# S-{n} - Result", _rule_rows(result), widths=[12, 11, 10, 12, 8, 9, 9, 11, 9, 30, 9, 11, 10, 11, 9, 11, 11, 60], freeze=1))
        else:
            sheets.append(Sheet(f"# S-{n} - Result", _timed_rows(result),
                                widths=[11, 5, 5, 7, 11, 9, 11, 9, 11, 8, 9, 9, 8, 6, 10, 11, 11, 22] + [7, 6, 8, 5, 11, 8, 11, 8, 14, 10] * 6,
                                freeze=1))
    return workbook(sheets)


__all__ = ["basket_workbook", "strategy_rows"]
