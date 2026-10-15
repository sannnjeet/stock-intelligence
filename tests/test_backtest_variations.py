"""Baskets of variations - up to 1,000 strategies (backend/backtest/engine.py, routes/backtest.py, excel.py).

What must hold:

* an Options or Crude basket holds 1,000 strategies;
* the basket's total, added as each strategy finishes (Combiner), is what adding them all up gives;
* a run of more than 30 strategies sends each one lean - its figures, months, years and weekdays, not
  its trades or curve - and keeps each one's full result for the page to open
  (GET /api/backtest/job/{id}/strategy/{n}; nobody else's), the latest big runs' only;
* the basket's days in a big run count the strategies traded instead of listing each;
* the Excel export of a big run lists the strategies' figures side by side, no sheet per strategy.
"""

from __future__ import annotations

import io
from datetime import date

import pytest

from backend.api.routes import backtest as route
from backend.backtest import engine, excel
from backend.backtest.baskets import default_strategy
from backend.backtest.stockmock_check import read_xlsx
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, spot_path
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures
from tests.test_backtest import store  # noqa: F401 - fixture
from tests.test_backtest_baskets import two_people, wait  # noqa: F401 - fixture


def specs_for(store_, n=4):
    legs = default_strategy()["legs"]
    out = []
    for k in range(n):
        spec = engine.Spec.from_dict({"underlying": "NIFTY", "series": "WEEK", "start": "2025-09-10", "end": "2025-09-11",
                                      "entry": "09:20", "exit": "15:15", "lot_size": 65,
                                      "legs": [{**legs[k % 2], "sl": 20 + 10 * k}]})
        out.append((f"s{k}", f"S{k}", spec))
    return out


@pytest.fixture
def small_store(tmp_path):
    store_ = HistoryStore(tmp_path / "history.db")
    for day in (date(2025, 9, 10), date(2025, 9, 11)):
        add_option_day(store_, "NIFTY", day, date(2025, 9, 16), spot_path(25000, 25080), offsets=range(-3, 4))
    return store_


def test_a_big_run_keeps_one_total_and_lean_strategies(small_store):
    specs = specs_for(small_store)
    whole = engine.run_basket(small_store, specs)
    seen = []
    lean = engine.run_basket(small_store, specs, lean=True, on_result=lambda i, item: seen.append(item["result"]))
    # The page's total is the same either way; each strategy's figures too.
    for key in ("total_pnl", "days_traded", "max_drawdown", "win_rate", "margin"):
        assert lean["combined"][key] == whole["combined"][key]
    assert lean["lean"] is True and whole["lean"] is False
    for slim, full in zip(lean["strategies"], whole["strategies"]):
        assert slim["result"]["lean"] and "trades" not in slim["result"] and "equity_curve" not in slim["result"]
        assert slim["result"]["total_pnl"] == full["result"]["total_pnl"] and slim["result"]["by_month"] == full["result"]["by_month"]
    assert all("trades" in r for r in seen)                          # on_result saw each one whole (kept on disk)
    # Its days count the strategies traded; a small basket's list each one, as before.
    assert "strategies" not in lean["combined"]["days"][0] and lean["combined"]["days"][0]["traded"] == 4
    assert [s["name"] for s in whole["combined"]["days"][0]["strategies"]] == ["S0", "S1", "S2", "S3"]
    assert "traded" not in whole["combined"]["days"][0]


def test_the_excel_of_a_big_run_lists_the_strategies_side_by_side(small_store):
    specs = specs_for(small_store)
    results = engine.run_basket(small_store, specs, lean=True)
    saved = [{**default_strategy(), "id": sid, "name": name} for sid, name, _ in specs]
    data = excel.basket_workbook({"basket": "Variations", "kind": "options", "start": "2025-09-10", "end": "2025-09-11",
                                  "settings": {"slippage_pct": 0.5}, "strategies": saved, "results": results})
    sheets = read_xlsx(io.BytesIO(data))
    assert list(sheets) == ["Basket Strategies", "Basket Result"]
    assert sheets["Basket Result"][0] == ["Date", "Day", "CW DTE", "Profit ₹"]
    front = sheets["Basket Strategies"]
    assert any(row and str(row[0]).startswith("A run of 4 strategies") for row in front)
    assert [row[0] for row in front if row and str(row[0]).startswith("#S-") and len(row) > 10] == [
        "#S-1 S0", "#S-2 S1", "#S-3 S2", "#S-4 S3"]


@pytest.mark.parametrize("kind", ["options", "crude"])
def test_a_basket_holds_a_thousand(two_people, kind):
    ravi, _ = two_people
    got = ravi.get("/api/backtest/baskets", params={"kind": kind}).json()
    assert got["max_strategies"] == 1000 and got["max_baskets"] == 20         # more variations: new baskets


def test_a_big_runs_strategies_come_lean_and_open_whole(two_people, monkeypatch, tmp_path):
    ravi, meena = two_people
    monkeypatch.setattr(route, "LEAN_OVER", 2)
    monkeypatch.setattr(route, "runs_dir", lambda: tmp_path / "runs")
    legs = default_strategy()["legs"]
    strategies = [{**default_strategy(n), "name": f"S{n}", "legs": [legs[n % 2]]} for n in range(1, 5)]
    body = {"strategies": strategies, "start": "2025-09-01", "end": "2025-09-30"}
    job = ravi.post("/api/backtest/run-basket", json=body).json()["job"]
    state = wait(ravi, job)
    assert state["status"] == "done", state["error"]
    result = state["result"]
    assert result["lean"] is True and all(s["result"]["lean"] and "trades" not in s["result"] for s in result["strategies"])
    # Each one opens whole - its trades and curve - for its owner only.
    opened = ravi.get(f"/api/backtest/job/{job}/strategy/2").json()
    assert opened["name"] == "S3" and opened["result"]["trades"] and opened["result"]["total_pnl"] == result["strategies"][2]["result"]["total_pnl"]
    assert meena.get(f"/api/backtest/job/{job}/strategy/2").status_code == 404
    assert ravi.get(f"/api/backtest/job/{job}/strategy/9").status_code == 404
    # The same basket run small (lean or not, the total is the same).
    monkeypatch.setattr(route, "LEAN_OVER", 30)
    small = wait(ravi, ravi.post("/api/backtest/run-basket", json=body).json()["job"])["result"]
    assert small["lean"] is False and small["combined"]["total_pnl"] == result["combined"]["total_pnl"]
    # Only the latest big runs' full results stay on disk.
    monkeypatch.setattr(route, "LEAN_OVER", 2)
    for _ in range(2):
        assert wait(ravi, ravi.post("/api/backtest/run-basket", json=body).json()["job"])["status"] == "done"
    ravi.post("/api/backtest/run-basket", json={**body, "strategies": strategies[:1]})    # starting a run tidies them
    assert len(list((tmp_path / "runs").iterdir())) == route.KEEP_LEAN_RUNS
    assert ravi.get(f"/api/backtest/job/{job}/strategy/2").status_code == 404           # the oldest: gone, said so
