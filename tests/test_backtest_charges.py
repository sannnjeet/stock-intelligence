"""Charges in timed and options backtests (backend/backtest/charges.py, engine.play_day).

What must hold:

* each strategy takes its own segment's charges: NIFTY options NSE's, SENSEX
  BSE's, crude options and futures MCX's, an ETF or stock intraday the
  intraday rates, held overnight the delivery rates (with the DP charge);
* a short straddle pays, per leg, a sale's charges (STT on the premium sold,
  ₹20 brokerage, ...) when it opens and a buy's (stamp duty) when it closes,
  and the trade's P&L is the points' rupees less them;
* each pyramid add is an order of its own;
* the three ticks turn each kind off, and settings with bad rates are refused.
"""

from __future__ import annotations

from datetime import date

import pytest

from backend.backtest import engine
from backend.backtest.baskets import (BasketError, check_settings, default_settings, default_strategy, segment_charges,
                                      segment_of, strategy_spec)
from backend.backtest.charges import Charges
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, spot_path

CALM = date(2025, 9, 9)
SETTINGS = default_settings({"NIFTY": 65, "SENSEX": 20, "CRUDEOIL": 100})


def test_each_strategy_takes_its_segments_charges():
    def charges(strategy, kind):
        return Charges.from_dict(strategy_spec(strategy, SETTINGS, start="2025-09-01", end="2025-09-30", kind=kind)["charges"])

    nifty = charges(default_strategy(), "options")
    sensex = charges({**default_strategy(), "underlying": "SENSEX"}, "options")
    assert (nifty.brokerage_flat, nifty.stt_sell_pct, nifty.stamp_pct, nifty.exchange_pct) == (20, 0.15, 0.003, 0.03553)
    assert sensex.exchange_pct == 0.0325 and nifty.dp == 0
    crude_options = charges(default_strategy(kind="crude"), "crude")
    crude_futures = charges({**default_strategy(kind="crude"), "series": "FUT"}, "crude")
    assert (crude_options.stt_sell_pct, crude_options.exchange_pct, crude_options.brokerage_flat) == (0.05, 0.0418, 20)
    assert (crude_futures.stt_sell_pct, crude_futures.exchange_pct, crude_futures.brokerage_pct,
            crude_futures.brokerage_max, crude_futures.stamp_pct) == (0.01, 0.0021, 0.03, 20, 0.002)
    timed = {**default_strategy(kind="etf"), "style": "timed"}
    intraday = charges(timed, "etf")
    assert (intraday.stt_sell_pct, intraday.stamp_pct, intraday.brokerage_pct, intraday.brokerage_max, intraday.dp) == (
        0.025, 0.003, 0.03, 20, 0)
    held = charges({**timed, "trade_type": "positional", "hold": 3}, "stocks")
    assert (held.stt_buy_pct, held.stt_sell_pct, held.stamp_pct, held.dp) == (0.1, 0.1, 0.015, 12.5)
    assert segment_of({**timed, "trade_type": "overnight"}, "etf") == "delivery_etf"


def test_a_short_straddle_pays_each_legs_charges(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", CALM, CALM, spot_path(25000, 25010), offsets=range(-3, 4))
    strategy = {**default_strategy(), "legs": [{**leg, "sl": ""} for leg in default_strategy()["legs"]]}
    data = strategy_spec(strategy, SETTINGS, start="2025-09-09", end="2025-09-09", kind="options")
    gross = engine.run(store, engine.Spec.from_dict({**data, "charges": None}))["trades"][0]
    trade = engine.run(store, engine.Spec.from_dict(data))["trades"][0]
    charges = Charges.from_dict(data["charges"])
    lot = 65
    expected = sum(charges.sell(leg["entry"] * lot) + charges.buy(leg["exit"] * lot) for leg in trade["legs"])
    assert trade["charges"] == pytest.approx(expected, abs=0.01)
    # Per leg at least the two ₹20 orders and 18% GST on them; STT 0.15% of the premium sold.
    assert trade["charges"] > 4 * 20 * 1.18 + sum(leg["entry"] * lot * 0.0015 for leg in trade["legs"])
    assert trade["pnl"] == pytest.approx(gross["pnl"] - trade["charges"], abs=0.02)
    assert trade["points"] == gross["points"]
    result = engine.run(store, engine.Spec.from_dict(data))
    assert result["charges_paid"] == pytest.approx(trade["charges"], abs=0.01)
    assert "brokerage ₹20 an order, STT 0.15% on sales" in result["note"]


def test_each_add_is_an_order():
    charges = Charges(brokerage_flat=20, gst_pct=18)
    state = engine.LegState(spec=engine.LegSpec(side="BUY", option_type="CE", offset=0))
    state.entry_market, state.exit_market, state.averaged = 100.0, 110.0, 2
    state.added_lots = 2
    # Three buys (the first and two adds) and one sale: four ₹20 orders, with GST.
    assert engine.position_charges(charges, state, lot=1) == pytest.approx(4 * 20 * 1.18)


def test_the_ticks_turn_each_kind_off_and_bad_rates_are_refused():
    off = {**SETTINGS, "charges": {**SETTINGS["charges"], "on_options": False}}
    assert segment_charges(off, "nse_options")["on"] is False and segment_charges(off, "intraday")["on"] is True
    assert Charges.from_dict(segment_charges(off, "mcx_options")) is None
    assert Charges.from_dict(segment_charges(off, "mcx_futures")) is not None
    saved = check_settings({**SETTINGS, "charges": {**SETTINGS["charges"], "options": {**SETTINGS["charges"]["options"],
                                                                                        "brokerage_flat": "15"}}})
    assert saved["charges"]["options"]["brokerage_flat"] == 15 and saved["charges"]["on_timed"] is True
    with pytest.raises(BasketError, match="options STT % must be 0 to 1"):
        check_settings({**SETTINGS, "charges": {**SETTINGS["charges"], "options": {"stt_sell_pct": 5}}})
    # Settings saved before the segments existed: their defaults.
    older = {key: value for key, value in SETTINGS["charges"].items() if key in ("on", "dp", "gst_pct")}
    assert check_settings({**SETTINGS, "charges": older})["charges"]["mcx_options"]["exchange_pct"] == 0.0418
