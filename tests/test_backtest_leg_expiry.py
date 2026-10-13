"""A leg's own expiry (StockMock's per-leg Weekly / Next Weekly / Monthly) - backend/backtest/engine.py.

What must hold:

* a leg in the next weekly or the monthly expiry is priced from that expiry's stored
  minutes (series and expiry code), the strategy's other legs from its own;
* a day without that expiry's prices is not traded, saying which and how to fetch them;
* an expiry the history does not store for the index is refused (SENSEX's monthly),
  the strategy's own expiry chosen for a leg is the same as none, and a leg in another
  expiry is for intraday strategies (a carried position's next days are the strategy's).
"""

from __future__ import annotations

from datetime import date, time

import pytest

from backend.backtest import engine
from backend.backtest.engine import Spec, SpecError
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, option_price

DAY = date(2025, 9, 9)             # a Tuesday
WEEKLY, NEXT_WEEKLY, MONTHLY = date(2025, 9, 9), date(2025, 9, 16), date(2025, 9, 30)
SPOTS = [25000.0] * 30


def store_with(tmp_path, *, next_week: bool = True) -> HistoryStore:
    store = HistoryStore(tmp_path / "expiries.db")
    add_option_day(store, "NIFTY", DAY, WEEKLY, SPOTS, flag="WEEK", code=1)
    if next_week:
        add_option_day(store, "NIFTY", DAY, NEXT_WEEKLY, SPOTS, flag="WEEK", code=2)
    add_option_day(store, "NIFTY", DAY, MONTHLY, SPOTS, flag="MONTH", code=1)
    return store


def spec(legs, **changes):
    return Spec.from_dict({"underlying": "NIFTY", "series": "WEEK", "start": DAY.isoformat(), "end": DAY.isoformat(),
                           "entry": "09:20", "exit": "09:40", "lot_size": 1, "legs": legs, **changes})


def test_each_leg_is_priced_from_its_own_expiry(tmp_path):
    store = store_with(tmp_path)
    legs = [{"side": "SELL", "option_type": "CE", "offset": 0},
            {"side": "SELL", "option_type": "CE", "offset": 0, "expiry": "NEXT_WEEK"},
            {"side": "BUY", "option_type": "PE", "offset": 0, "expiry": "MONTH"}]
    trade = engine.run(store, spec(legs))["trades"][0]
    weekly, next_weekly, monthly = trade["legs"]
    at = time(9, 20)
    assert weekly["entry"] == pytest.approx(option_price("CE", 25000, 25000, DAY, at, WEEKLY), abs=0.01)
    assert next_weekly["entry"] == pytest.approx(option_price("CE", 25000, 25000, DAY, at, NEXT_WEEKLY), abs=0.01)
    assert monthly["entry"] == pytest.approx(option_price("PE", 25000, 25000, DAY, at, MONTHLY), abs=0.01)
    assert next_weekly["entry"] > weekly["entry"] and (next_weekly["expiry"], monthly["expiry"]) == ("Next Weekly", "Monthly")
    assert "expiry" not in weekly                                   # the strategy's own


def test_a_day_without_that_expirys_prices_is_not_traded(tmp_path):
    store = store_with(tmp_path, next_week=False)
    result = engine.run(store, spec([{"side": "SELL", "option_type": "CE", "offset": 0, "expiry": "NEXT_WEEK"}]))
    assert result["trades"] == []
    assert any("no next weekly prices stored for the day" in why and "--next-week-history" in why
               for why in result["not_traded"])


def test_what_cannot_be_priced_is_refused():
    leg = {"side": "SELL", "option_type": "CE", "offset": 0}
    assert spec([{**leg, "expiry": "WEEK"}]).legs[0].expiry == ""          # the strategy's own expiry
    assert spec([{**leg, "expiry": "MONTH"}]).legs[0].book == "CE@MONTH"
    with pytest.raises(SpecError, match="SENSEX monthly prices are not stored"):
        Spec.from_dict({"underlying": "SENSEX", "series": "WEEK", "start": "2025-09-01", "end": "2025-09-30",
                        "lot_size": 20, "legs": [{**leg, "expiry": "MONTH"}]})
    with pytest.raises(SpecError, match="for intraday strategies"):
        spec([{**leg, "expiry": "NEXT_WEEK"}], trade_type="overnight")
    with pytest.raises(SpecError, match="weekly, next weekly or monthly"):
        spec([{**leg, "expiry": "QUARTER"}])
    # A hedge goes with its leg's expiry.
    hedged = spec([{**leg, "expiry": "NEXT_WEEK", "hedge": {"strike_mode": "offset", "offset": 3}}]).legs[0]
    assert hedged.hedge.expiry == "NEXT_WEEK"
