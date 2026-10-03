"""Pyramid and reverse pyramid on a stock's or ETF's own price.

What must hold:

* a reverse pyramid buys more each time the price falls a step below the
  worst fill so far (up to its most adds), the average price and quantity
  follow, and the target is measured from that average;
* a pyramid adds as the price rises a step above the best fill, each add the
  previous one's size times the factor, in whole shares;
* a stop-loss nearer than the next add is reached first - no add;
* the run says how often each added, how many shares that bought, and how
  often and how far the price went a step from the first buy;
* options legs cannot pyramid, and a bad step, count or size is refused.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from backend.backtest import engine
from backend.backtest.engine import Spec, SpecError
from backend.market_data.history_store import IST, HistoryStore

DAY = date(2025, 9, 15)


def etf_store(tmp_path, closes):
    """One day of minutes from 09:15, each opening at the previous close."""
    store = HistoryStore(tmp_path / "etf.db")
    start = datetime.combine(DAY, time(9, 15), tzinfo=IST)
    opens = [closes[0]] + closes[:-1]
    store.put_candles("NSE:NIFTYBEES", "1m", {
        "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(len(closes))],
        "open": opens, "high": [max(o, c) for o, c in zip(opens, closes)],
        "low": [min(o, c) for o, c in zip(opens, closes)], "close": closes, "volume": [1] * len(closes)})
    return store


def spec(leg, **changes):
    return Spec.from_dict({"instrument": "equity", "underlying": "NIFTYBEES", "start": "2025-09-01",
                           "end": "2025-09-30", "entry": "09:20", "exit": "15:00", "lot_size": 100,
                           "legs": [{"side": "BUY", "option_type": "CE", **leg}], **changes})


# 09:15-09:20 at 100, down a rupee a minute to 94, back up a rupee a minute to 105, flat after.
FALL_AND_RISE = [100.0] * 6 + [99.0, 98.0, 97.0, 96.0, 95.0, 94.0, 95.0, 96.0, 97.0, 98.0, 99.0, 100.0,
                               101.0, 102.0, 103.0, 104.0, 105.0] + [105.0] * 20


def test_a_reverse_pyramid_averages_down_and_exits_from_the_average(tmp_path):
    store = etf_store(tmp_path, FALL_AND_RISE)
    leg = {"target": 1, "reverse_pyramid": {"on": True, "step": 2, "max_adds": 3, "size": 1}}
    result = engine.run(store, spec(leg))
    trade = result["trades"][0]
    position = trade["legs"][0]
    # Fills at 100, then 98, 96.04 and 94.12 (2% below the worst fill each time).
    fills = [100.0, 98.0, 98.0 * 0.98, 98.0 * 0.98 * 0.98]
    average = sum(fills) / 4
    assert (position["averaged"], position["lots"], position["first_fill"]) == (3, 4, 100.0)
    assert position["entry"] == pytest.approx(average, abs=0.01)
    # Out at 1% above the average as the price comes back.
    assert position["reason"] == "Target" and position["exit"] == pytest.approx(average * 1.01, abs=0.01)
    assert trade["pnl"] == pytest.approx(average * 0.01 * 400, abs=0.5)
    assert trade["margin"] == pytest.approx(sum(fills) * 100, abs=1)          # every add's capital
    assert trade["averaged"] == 3 and position["steps_against"] == 3 and position["against_pct"] == 6.0
    summary = result["ladders"]["averaged"]
    assert (summary["adds"], summary["trades_with_adds"], summary["shares"], summary["steps"]) == (3, 1, 300, 3)
    assert summary["by_count"] == {"3": 1} and summary["furthest_pct"] == 6.0 and summary["side"] == "BUY"
    assert result["ladders"]["most_held"] == 400 and result["ladders"]["unit"] == "shares"
    assert result["ladders"]["used"] == ["averaged"] and "pyramided" not in result["ladders"]   # only what is on


def test_a_pyramid_adds_shrinking_amounts_on_the_way_up(tmp_path):
    rising = [100.0] * 6 + [101.0, 102.0, 103.0, 104.0, 105.0] + [105.0] * 20
    store = etf_store(tmp_path, rising)
    leg = {"pyramid": {"on": True, "step": 1.5, "max_adds": 2, "size": 0.5}}
    position = engine.run(store, spec(leg))["trades"][0]["legs"][0]
    # 100 -> adds at 101.50 (50 shares) and 103.02 (25 shares).
    assert position["pyramided"] == 2 and position["lots"] == pytest.approx(1.75)
    assert position["entry"] == pytest.approx((100 * 1 + 101.5 * 0.5 + 101.5 * 1.015 * 0.25) / 1.75, abs=0.01)
    assert position["steps_with"] == 3     # 105 is three 1.5% steps above 100


def test_a_nearer_stop_loss_comes_before_an_add(tmp_path):
    store = etf_store(tmp_path, FALL_AND_RISE)
    leg = {"sl": 1, "reverse_pyramid": {"on": True, "step": 2, "max_adds": 3}}
    position = engine.run(store, spec(leg))["trades"][0]["legs"][0]
    assert (position["reason"], position["averaged"], position["exit"]) == ("Stop-loss", 0, 99.0)


def test_pyramiding_is_for_the_own_price_and_checked():
    leg = {"side": "SELL", "option_type": "CE", "offset": 0, "reverse_pyramid": {"on": True, "step": 10}}
    with pytest.raises(SpecError, match="pyramiding is for stocks"):
        Spec.from_dict({"underlying": "NIFTY", "series": "WEEK", "start": "2025-09-01", "end": "2025-09-30",
                        "lot_size": 65, "legs": [leg]})
    for ladder, words in (({"on": True, "step": 0}, "above 0"), ({"on": True, "step": 60}, "at most 50%"),
                          ({"on": True, "step": 2, "max_adds": 50}, "1 to 20"),
                          ({"on": True, "step": 2, "size": 9}, "0.1 to 5")):
        with pytest.raises(SpecError, match=words):
            spec({"reverse_pyramid": ladder})
    assert spec({"reverse_pyramid": {"on": False, "step": 0}}).legs[0].average is None    # off: not checked
