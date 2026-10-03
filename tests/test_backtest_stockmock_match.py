"""Three readings found comparing a 5-year STBT straddle with StockMock's export
(1,412 days): what must hold.

* a held strike the stored ATM±N no longer reaches by the exit (the index moved
  far) is priced from the index and its last implied volatility, and marked -
  not left at its last, stale price;
* a position carried overnight skips a special session left out (it is next
  checked on the next regular day, as StockMock's data has no such day);
* each options trade says its days to expiry: its own expiry's and the current
  week's (StockMock's DTE and CW DTE).
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from backend.backtest import engine
from backend.backtest.engine import Spec
from backend.market_data.history_store import IST, HistoryStore
from backend.options.strategy import black_scholes
from tests.history_fixtures import add_option_day, spot_path

DAY = date(2025, 9, 10)        # a Wednesday; the weekly expiry is the next Tuesday
EXPIRY = date(2025, 9, 16)


def spec(**changes):
    base = {"underlying": "NIFTY", "series": "WEEK", "start": DAY.isoformat(), "end": DAY.isoformat(),
            "entry": "09:20", "exit": "15:15", "lot_size": 65,
            "legs": [{"side": "SELL", "option_type": "CE", "offset": 0}], **changes}
    return Spec.from_dict(base)


def test_a_strike_left_behind_is_estimated_not_stale(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    # The index falls 600 points; only ATM±3 is stored, so the 09:20 strike drops out of the window.
    add_option_day(store, "NIFTY", DAY, EXPIRY, spot_path(25000, 24400), offsets=range(-3, 4))
    trade = engine.run(store, spec())["trades"][0]
    leg = trade["legs"][0]
    assert leg["estimated"] and trade["estimated"] == 1
    exit_at = datetime.combine(DAY, time(15, 15), tzinfo=IST).timestamp()
    years = (datetime.combine(EXPIRY, time(15, 30), tzinfo=IST).timestamp() - exit_at) / (365 * 86400)
    # Far out of the money by then: the estimate is near nothing, not the strike's last stored price.
    spot = spot_path(25000, 24400)[(15 - 9) * 60]
    assert leg["exit"] == pytest.approx(max(0.05, black_scholes("CE", spot, leg["strike"], years, 13.0)), abs=1.0)
    # Not the stale price it had when it left the window (the index then 150 points lower, ATM-3).
    stale = next(black_scholes("CE", s, leg["strike"], years, 13.0) for s in spot_path(25000, 24400) if leg["strike"] - s > 175)
    assert leg["exit"] < stale / 2
    # With every strike stored, nothing is estimated.
    wide = HistoryStore(tmp_path / "wide.db")
    add_option_day(wide, "NIFTY", DAY, EXPIRY, spot_path(25000, 24400), offsets=range(-20, 21))
    assert not engine.run(wide, spec())["trades"][0].get("estimated")


def test_a_carried_position_skips_a_special_session(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    friday, saturday, tuesday = date(2024, 1, 19), date(2024, 1, 20), date(2024, 1, 23)   # 22 Jan: a holiday
    for day in (friday, saturday, tuesday):
        add_option_day(store, "NIFTY", day, date(2024, 1, 25), spot_path(21500, 21500, wiggle=5), offsets=range(-3, 4))
    stbt = spec(start=friday.isoformat(), end=tuesday.isoformat(), trade_type="overnight", exit="09:19",
                weekdays=[4], legs=[{"side": "SELL", "option_type": "CE", "offset": 0}])
    trade = engine.run(store, stbt)["trades"][0]
    assert trade["date"] == friday.isoformat() and trade["exit_date"] == tuesday.isoformat()
    included = engine.run(store, Spec.from_dict({**{f: getattr(stbt, f) for f in ()}, "underlying": "NIFTY", "series": "WEEK",
                                                 "start": friday.isoformat(), "end": tuesday.isoformat(), "entry": "09:20",
                                                 "exit": "09:19", "lot_size": 65, "trade_type": "overnight", "weekdays": [4],
                                                 "regular_days": False,
                                                 "legs": [{"side": "SELL", "option_type": "CE", "offset": 0}]}))
    assert included["trades"][0]["exit_date"] == saturday.isoformat()     # Settings can count it


def test_each_trade_says_its_days_to_expiry(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    monday = date(2025, 9, 15)
    add_option_day(store, "NIFTY", monday, EXPIRY, spot_path(25000, 25010), offsets=range(-3, 4))
    trade = engine.run(store, spec(start=monday.isoformat(), end=monday.isoformat()))["trades"][0]
    assert (trade["dte"], trade["cw_dte"]) == (1, 1)
