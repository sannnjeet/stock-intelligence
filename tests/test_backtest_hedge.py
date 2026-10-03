"""Associated hedges (StockMock's): a protective option tied to a leg.

What must hold:

* a leg's hedge enters with it - the same instant, its own strike rule, the
  leg's type and expiry - and exits with it (at the exit time, or when the leg's
  stop-loss closes it alone: "square off one leg");
* its P&L is in the trade's, and also reported as the hedge cost; the exit
  reason stays the legs'; the margin estimate is lower with it;
* a journey's next leg can have its own hedge, entering when that leg does;
* a hedge beyond the stored strikes (a ₹5 premium) is priced from the index and
  the outermost stored strike's implied volatility, and marked;
* the strategy's tick turns hedges off; only options legs can have one.
"""

from __future__ import annotations

from datetime import date

import pytest

from backend.backtest import engine
from backend.backtest.baskets import default_settings, default_strategy, strategy_spec
from backend.backtest.engine import Spec, SpecError
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, spot_path

CALM = date(2025, 9, 10)         # Wednesday; the expiry is Tuesday 16 Sep
RALLY = date(2025, 9, 11)
EXPIRY = date(2025, 9, 16)


@pytest.fixture
def store(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", CALM, EXPIRY, spot_path(25000, 25010), offsets=range(-10, 11))
    add_option_day(store, "NIFTY", RALLY, EXPIRY, spot_path(25000, 25400), offsets=range(-10, 11))
    return store


def spec(day, legs, **changes):
    return Spec.from_dict({"underlying": "NIFTY", "series": "WEEK", "start": day.isoformat(), "end": day.isoformat(),
                           "entry": "09:20", "exit": "15:15", "lot_size": 65, "legs": legs, **changes})


SHORT = {"side": "SELL", "option_type": "CE", "offset": 0}
FAR_CALL = {"strike_mode": "offset", "offset": 6}


def test_a_hedge_enters_and_exits_with_its_leg(store):
    plain = engine.run(store, spec(CALM, [SHORT]))["trades"][0]
    hedged = engine.run(store, spec(CALM, [{**SHORT, "hedge": FAR_CALL}]))["trades"][0]
    leg, hedge = hedged["legs"]
    assert hedge["hedge"] and hedge["side"] == "BUY" and hedge["option_type"] == "CE"
    assert hedge["strike"] == leg["strike"] + 300 and hedge["label"] == "L1 Hedge"
    assert (hedge["entry_time"], hedge["exit_time"]) == (leg["entry_time"], leg["exit_time"]) == ("09:20", "15:15")
    assert hedged["exit_reason"] == "Exit time" and hedge["reason"] == "with L1"
    assert hedged["hedge_pnl"] == pytest.approx(hedge["points"] * 65, abs=0.01)
    assert hedged["pnl"] == pytest.approx(plain["pnl"] + hedged["hedge_pnl"], abs=0.02)
    assert hedged["margin"] < plain["margin"]                      # the bought call caps the risk
    result = engine.run(store, spec(CALM, [{**SHORT, "hedge": FAR_CALL}]))
    assert result["hedge_cost"] == pytest.approx(hedged["hedge_pnl"], abs=0.01)
    assert engine.run(store, spec(CALM, [SHORT]))["hedge_cost"] is None


def test_a_stop_loss_takes_the_hedge_with_it(store):
    trade = engine.run(store, spec(RALLY, [{**SHORT, "sl": 30, "hedge": FAR_CALL}]))["trades"][0]
    leg, hedge = trade["legs"]
    assert leg["reason"] == "Stop-loss" and leg["exit_time"] < "15:15"
    assert hedge["exit_time"] == leg["exit_time"] and hedge["reason"] == "with L1"


def test_a_journey_leg_has_its_own_hedge(store):
    journey = {**SHORT, "sl": 30, "hedge": FAR_CALL,
               "on_sl": {"action": "next_leg", "leg": {**SHORT, "offset": 2, "hedge": {"strike_mode": "offset", "offset": 8}}}}
    trade = engine.run(store, spec(RALLY, [journey]))["trades"][0]
    labels = {l["label"]: l for l in trade["legs"]}
    assert set(labels) == {"L1", "L1 Hedge", "L1>SL", "L1>SL Hedge"}
    assert labels["L1>SL Hedge"]["entry_time"] == labels["L1>SL"]["entry_time"] > labels["L1"]["entry_time"]


def test_a_far_hedge_is_estimated_beyond_the_stored_strikes(tmp_path):
    store = HistoryStore(tmp_path / "narrow.db")
    add_option_day(store, "NIFTY", CALM, EXPIRY, spot_path(25000, 25010), offsets=range(-3, 4))
    cheap = {"strike_mode": "premium", "strike_value": 5, "strike_match": "near"}
    trade = engine.run(store, spec(CALM, [{**SHORT, "hedge": cheap}]))["trades"][0]
    hedge = trade["legs"][1]
    assert hedge["strike"] > trade["legs"][0]["strike"] + 150     # past the stored ATM+3
    assert hedge["estimated"] and trade["hedges_estimated"] == 1
    assert 2 < hedge["entry"] < 10                                  # near the ₹5 asked for


def test_the_tick_and_the_options_only_rule():
    settings = default_settings({"NIFTY": 65, "SENSEX": 20, "CRUDEOIL": 100})
    legs = [{**leg, "hedge": FAR_CALL} for leg in default_strategy()["legs"]]
    off = strategy_spec({**default_strategy(), "legs": legs}, settings, start="2025-09-01", end="2025-09-30", kind="options")
    on = strategy_spec({**default_strategy(), "legs": legs, "hedge": True}, settings, start="2025-09-01", end="2025-09-30",
                       kind="options")
    assert all("hedge" not in leg for leg in off["legs"]) and all(leg["hedge"] for leg in on["legs"])
    assert Spec.from_dict(on).legs[0].hedge.offset == 6
    with pytest.raises(SpecError, match="associated hedge is for options"):
        Spec.from_dict({"instrument": "equity", "underlying": "NIFTYBEES", "start": "2025-09-01", "end": "2025-09-30",
                        "lot_size": 10, "legs": [{"side": "BUY", "option_type": "CE", "hedge": FAR_CALL}]})
    with pytest.raises(SpecError, match="ATM-40 to ATM\\+40"):
        Spec.from_dict({**on, "legs": [{**SHORT, "hedge": {"strike_mode": "offset", "offset": 60}}]})


def test_the_excel_export_shows_the_hedges(store):
    import io

    from backend.backtest import excel
    from backend.backtest.stockmock_check import read_xlsx

    saved = {**default_strategy(), "hedge": True, "legs": [{**SHORT, "lots": 1, "sl": 30, "hedge": {**FAR_CALL, "side": "BUY", "lots": 1}}]}
    results = engine.run_basket(store, [(saved["id"], saved["name"], spec(CALM, saved["legs"]))])
    sheets = read_xlsx(io.BytesIO(excel.basket_workbook({"basket": "B", "kind": "options", "start": CALM.isoformat(),
                                                         "end": CALM.isoformat(), "settings": {}, "strategies": [saved],
                                                         "results": results})))
    strategy = sheets["# S-1 - Strategy"]
    assert any(r[:5] == ["↳ L1 Hedge", "1", "BUY", "ATM+6", "CE"] for r in strategy)
    assert any(r[:2] == ["Associated hedge", "on"] for r in strategy)
    cost = next(r for r in strategy if r and r[0] == "Associated hedge cost ₹")
    assert float(cost[1]) == pytest.approx(results["strategies"][0]["result"]["hedge_cost"])
    trades = sheets["# S-1 - Result"]
    assert "L1 Hedge" in trades[1]


def test_a_hedges_atm_pct_is_of_its_legs_strike(store):
    # The owner's examples: CE sold at 22700, +2.5% -> 23267.5 -> 23250; PE sold at 22600, -2.5% -> 22035 -> 22050.
    assert engine._atm(22700 * 1.025, 50) == 23250 and engine._atm(22600 * 0.975, 50) == 22050
    # A CE two strikes above the ATM (25100): +2.4% of it is 25702.4 -> 25700, not 2.4% above the index (25600).
    call = {"side": "SELL", "option_type": "CE", "offset": 2, "hedge": {"strike_mode": "atm_pct", "strike_value": 2.4}}
    put = {"side": "SELL", "option_type": "PE", "offset": -2, "hedge": {"strike_mode": "atm_pct", "strike_value": -2.4}}
    legs = {l["label"]: l for l in engine.run(store, spec(CALM, [call, put]))["trades"][0]["legs"]}
    assert (legs["L1"]["strike"], legs["L1 Hedge"]["strike"]) == (25100, engine._atm(25100 * 1.024, 50)) == (25100, 25700)
    assert (legs["L2"]["strike"], legs["L2 Hedge"]["strike"]) == (24900, engine._atm(24900 * 0.976, 50)) == (24900, 24300)
