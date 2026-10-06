"""Move SL to cost (StockMock's tick, "trail to cost"), and the MTM % with each lot size.

What must hold:

* with the tick, when one leg's stop-loss is hit, every other open leg's stop-loss
  moves to its own entry price: a short straddle whose call stops out on a rally
  keeps its put until the market comes back to the put's cost - out there, marked
  "SL at cost";
* without it the put keeps its own stop-loss;
* the MTM % is of the legs' entry premiums x the lot size: 65 for NIFTY, 100 for
  crude oil - (CE + PE) x MTM % x lot.
"""

from __future__ import annotations

from datetime import date

import pytest

from backend.backtest import engine
from backend.backtest.engine import Spec
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, spot_path

DAY, EXPIRY = date(2025, 9, 10), date(2025, 9, 16)
# 25000 to 09:20, up 5 a minute to 25400, then down 6 a minute to 24800, flat after.
RALLY_AND_BACK = [25000.0] * 6 + [25000.0 + 5 * k for k in range(1, 81)] + [25400.0 - 6 * k for k in range(1, 101)] + [24800.0] * 200


def spec(**changes):
    return Spec.from_dict({"underlying": "NIFTY", "series": "WEEK", "start": DAY.isoformat(), "end": DAY.isoformat(),
                           "entry": "09:20", "exit": "15:15", "lot_size": 65,
                           "legs": [{"side": "SELL", "option_type": "CE", "offset": 0, "sl": 30},
                                    {"side": "SELL", "option_type": "PE", "offset": 0, "sl": 30}], **changes})


def test_move_sl_to_cost(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", DAY, EXPIRY, RALLY_AND_BACK, offsets=range(-10, 11))
    call, put = engine.run(store, spec(move_sl_to_cost=True))["trades"][0]["legs"]
    assert call["reason"] == "Stop-loss"
    assert put["reason"] == "SL at cost" and put["exit"] == pytest.approx(put["entry"], abs=0.01)
    assert put["exit_time"] > call["exit_time"]
    _, plain_put = engine.run(store, spec())["trades"][0]["legs"]
    assert plain_put["reason"] != "SL at cost" and plain_put["exit"] != pytest.approx(plain_put["entry"], abs=0.01)


@pytest.mark.parametrize("lot", [65, 100])
def test_mtm_percent_counts_the_lot_size(tmp_path, lot):
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", DAY, EXPIRY, spot_path(25000, 25010), offsets=range(-3, 4))
    trade = engine.run(store, spec(lot_size=lot, legs=[{"side": "SELL", "option_type": "CE", "offset": 0},
                                                       {"side": "SELL", "option_type": "PE", "offset": 0}],
                                   overall_target=2, overall_target_kind="pct"))["trades"][0]
    level = sum(leg["entry"] for leg in trade["legs"]) * 0.02 * lot      # (CE + PE) x MTM % x lot
    assert trade["exit_reason"] == "Overall target" and level <= trade["pnl"] < level + lot * 5


def test_a_leg_already_past_its_cost_goes_at_the_next_open(tmp_path):
    # Two short calls on a rally: the 10% stop goes first, the other call is in loss by then - its
    # stop at cost is behind the price, so it is out at the next minute's open, above its cost.
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", DAY, EXPIRY, RALLY_AND_BACK, offsets=range(-10, 11))
    legs = [{"side": "SELL", "option_type": "CE", "offset": 0, "sl": 10}, {"side": "SELL", "option_type": "CE", "offset": 2, "sl": 80}]
    near, far = engine.run(store, spec(legs=legs, move_sl_to_cost=True))["trades"][0]["legs"]
    assert near["reason"] == "Stop-loss" and far["reason"] == "SL at cost"
    hit = int(near["exit_time"][:2]) * 60 + int(near["exit_time"][3:])
    assert int(far["exit_time"][:2]) * 60 + int(far["exit_time"][3:]) == hit + 1     # the next minute
    assert far["exit"] > far["entry"]                                                  # where it opened, not its cost
