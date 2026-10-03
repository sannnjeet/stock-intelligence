"""The Excel export, laid out like StockMock's (backend/backtest/excel.py, xlsx.py).

What must hold:

* the workbook opens as an .xlsx (read back here with the StockMock reader);
* it has StockMock's sheets: Basket Strategies, Basket Result, and per strategy
  "# S-n - Strategy" and "# S-n - Result";
* Basket Result has each day with its current week's DTE and each strategy's P&L;
* the Result sheet has every trade with each leg's side, strike, times, prices,
  why it exited and its P&L; the Strategy sheet the legs' settings and figures;
* a rule-based strategy's Result sheet lists each holding's buys and sale;
* text with &, <, > and odd sheet names are written safely.
"""

from __future__ import annotations

import io
from datetime import date

from backend.backtest import engine, excel, rules
from backend.backtest.baskets import default_strategy
from backend.backtest.stockmock_check import read_xlsx
from backend.backtest.xlsx import Cell, Sheet, sheet_names, workbook
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_daily, add_option_day, spot_path, weekdays


def test_the_writer_escapes_text_and_names_sheets():
    data = workbook([Sheet("P&L <by day>", [["a & b", 1.5, None, True, Cell("bold", "head")]], widths=[10], freeze=1),
                     Sheet("P&L <by day>", [[2]])])
    sheets = read_xlsx(io.BytesIO(data))
    assert list(sheets) == ["P&L <by day>", "P&L <by day> (2)"]
    assert sheets["P&L <by day>"][0][:2] == ["a & b", "1.5"]
    assert sheet_names(["a/b:c", "x" * 40]) == ["a-b-c", "x" * 31]


def test_an_options_basket_is_laid_out_like_stockmocks(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    for day in (date(2025, 9, 10), date(2025, 9, 11)):
        add_option_day(store, "NIFTY", day, date(2025, 9, 16), spot_path(25000, 25080), offsets=range(-3, 4))
    saved = {**default_strategy(), "legs": [{**leg, "sl": 30} for leg in default_strategy()["legs"]]}
    spec = engine.Spec.from_dict({"underlying": "NIFTY", "series": "WEEK", "start": "2025-09-10", "end": "2025-09-11",
                                  "entry": "09:20", "exit": "15:15", "lot_size": 65, "slippage_pct": 0.5, "legs": saved["legs"]})
    results = engine.run_basket(store, [(saved["id"], saved["name"], spec)])
    data = excel.basket_workbook({"basket": "My strategies", "kind": "options", "start": "2025-09-10", "end": "2025-09-11",
                                  "settings": {"slippage_pct": 0.5, "lots": {"NIFTY": {"mode": "fixed", "fixed": 65}}},
                                  "strategies": [saved], "results": results})
    sheets = read_xlsx(io.BytesIO(data))
    assert list(sheets) == ["Basket Strategies", "Basket Result", "# S-1 - Strategy", "# S-1 - Result"]
    basket = sheets["Basket Result"]
    assert basket[0][:4] == ["Date", "Day", "CW DTE", "Profit ₹"] and basket[0][4] == f"Profit - {saved['name']}"
    assert [row[:3] for row in basket[1:]] == [["2025-09-10", "Wed", "4"], ["2025-09-11", "Thu", "3"]]
    trades = sheets["# S-1 - Result"]
    head = trades[0]
    assert head[:5] == ["Date", "Day", "DTE", "CW DTE", "Expiry"] and "Leg 1" in head and "Leg 2" in head
    first = list(reversed(results["strategies"][0]["result"]["trades"]))[0]
    row = trades[1]
    leg = head.index("Leg 1")
    assert row[0] == first["date"] and row[leg:leg + 4] == ["L1", "SELL", str(int(first["legs"][0]["strike"])), "CE"]
    assert float(row[head.index("Profit ₹")]) == first["pnl"]
    strategy = sheets["# S-1 - Strategy"]
    legs = next(i for i, r in enumerate(strategy) if r and r[0] == "Leg")
    assert strategy[legs + 1][:6] == ["L1", "1", "SELL", "ATM", "CE", "30%"]
    assert any(r[:1] == ["By DTE (current week)"] for r in strategy)
    front = sheets["Basket Strategies"]
    assert front[0][0] == "Backtest - My strategies" and any(r[:2] == ["NIFTY lot size", "fixed 65"] for r in front)


def test_a_rule_based_strategy_lists_its_buys(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    closes = [100.0] * 30 + [96.0, 99.0, 102.0, 103.0]
    days = weekdays(date(2024, 1, 1), len(closes))
    add_daily(store, "NSE:NIFTYBEES", days, closes, [closes[0]] + closes[:-1])
    saved = default_strategy(kind="etf")
    spec = rules.RuleSpec.from_dict({**saved["rules"], "symbols": ["NIFTYBEES"], "start": days[0].isoformat(),
                                     "end": days[-1].isoformat()})
    results = engine.run_basket(store, [(saved["id"], saved["name"], spec)])
    sheets = read_xlsx(io.BytesIO(excel.basket_workbook({"basket": "ETFs", "kind": "etf", "start": days[0].isoformat(),
                                                         "end": days[-1].isoformat(), "settings": {},
                                                         "strategies": [saved], "results": results})))
    trades = sheets["# S-1 - Result"]
    assert trades[0][:4] == ["Symbol", "Bought", "First buy", "Average price"]
    assert trades[1][0] == "NIFTYBEES" and trades[1][trades[0].index("Reason")] == "Target"
    assert "buy 104 @ 96.0" in trades[1][trades[0].index("Buys")]
    assert any(r[:2] == ["Buy when (all at a close)", "close 3% below its 20-day average"] for r in sheets["# S-1 - Strategy"])
