"""Protect The Profits (StockMock's) - backend/backtest/engine.py: Protect.

What must hold:

* Lock Minimum Profit: once the strategy's P&L reaches the amount, everything exits when it falls
  back to the profit locked;
* Trail Profits: for every rise in profit by an amount, the profit kept rises by another
  (1,000 -> 500 kept, 2,000 -> 1,000 ...);
* Lock & Trail Profits: the lock first, then the trail from the profit that locked it;
* the profit kept follows the best P&L at a minute's close and is checked from the next minute;
  with the MTM checked on the minute's high / low too, the exit is where the P&L meets it;
* the overall stop-loss still works before the profit is protected - whichever is higher counts;
* what cannot work is refused; the strategy's setting reaches the engine (options, crude futures),
  the Excel export and the strategies template.
"""

from __future__ import annotations

import pytest

from backend.backtest import engine
from backend.backtest.engine import Protect, SpecError
from tests.test_backtest import flat, minute_store, priced_store, spec

# A call sold at 100 at 09:20 (ATM 25000; its price 100 + half the index's move): the profit is
# half the index's fall - 10, 20, 30 at 09:21-09:23, then 20, 14, 8 at 09:24-09:26, then nothing.
PATH = [25000.0] * 6 + [24980.0, 24960.0, 24940.0, 24960.0, 24972.0, 24984.0] + [25000.0] * 4
SELL = [{"side": "SELL", "option_type": "CE", "offset": 0}]


def run(store, **changes):
    return engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:30", lot_size=1, legs=SELL,
                                  **changes))["trades"][0]


@pytest.mark.parametrize("protect, exit_time, exit_price, reason", [
    # Reached 20 at 09:22: 8 locked; 09:26 falls to 8.
    ({"kind": "lock", "reach": 20, "lock": 8}, "09:26", 92.0, "Profit locked"),
    # Every 10 of profit keeps 5 more: 30 at 09:23 keeps 15; 09:25 falls to 14.
    ({"kind": "trail", "every": 10, "trail": 5}, "09:25", 86.0, "Profit trailed"),
    # 20 locks 4; 30 trails it to 9; 09:26 falls to 8.
    ({"kind": "lock_trail", "reach": 20, "lock": 4, "every": 10, "trail": 5}, "09:26", 92.0, "Profit trailed"),
    # 30 is not 20 + 15: still the 4 locked - out when it is gone, at 09:27.
    ({"kind": "lock_trail", "reach": 20, "lock": 4, "every": 15, "trail": 5}, "09:27", 100.0, "Profit locked"),
])
def test_the_profit_kept_exits_everything(tmp_path, protect, exit_time, exit_price, reason):
    trade = run(priced_store(tmp_path, PATH), protect=protect, overall_sl=50)
    leg = trade["legs"][0]
    assert (leg["exit_time"], leg["exit"], leg["reason"]) == (exit_time, exit_price, reason)
    assert trade["exit_reason"] == reason and trade["pnl"] == pytest.approx(100 - exit_price)


def test_without_it_the_trade_runs_to_the_exit_time(tmp_path):
    trade = run(priced_store(tmp_path, PATH))
    assert trade["exit_reason"] == "Exit time" and trade["pnl"] == 0


def test_a_minute_is_checked_against_what_the_minutes_before_it_kept(tmp_path):
    # 30 at 09:21's close, back to 0 at 09:22: 09:21 cannot exit on its own best; 09:22 exits at 0
    # (the trail's 15 kept, the close checked: the exit is at the close).
    store = priced_store(tmp_path, [25000.0] * 6 + [24940.0, 25000.0] + [25000.0] * 8)
    trade = run(store, protect={"kind": "trail", "every": 10, "trail": 5})
    assert (trade["legs"][0]["exit_time"], trade["exit_reason"], trade["pnl"]) == ("09:22", "Profit trailed", 0)


def test_on_the_minutes_high_the_exit_is_where_the_profit_kept_is_met(tmp_path):
    # The call: 100 to 09:20, 80 at 09:21 (20 profit: 8 locked), 09:22 closes at 85 but reaches 96.
    opens, highs, lows, closes = flat(16, 100.0)
    for m, price in ((6, 80.0), *((m, 85.0) for m in range(7, 16))):
        opens[m] = highs[m] = lows[m] = closes[m] = price
    highs[7] = 96.0
    store = minute_store(tmp_path, {(0, "CE"): (25000, opens, highs, lows, closes), (0, "PE"): (25000, *flat(16, 100.0))})
    protect = {"kind": "lock", "reach": 20, "lock": 8}
    on_close = run(store, protect=protect)
    assert on_close["exit_reason"] == "Exit time" and on_close["pnl"] == 15
    on_high_low = run(store, protect=protect, mtm_on_close=False)
    leg = on_high_low["legs"][0]
    assert (leg["exit_time"], leg["reason"]) == ("09:22", "Profit locked")
    assert leg["exit"] == pytest.approx(92.0) and on_high_low["pnl"] == pytest.approx(8.0)


def test_the_overall_stop_loss_works_before_the_profit_is_protected(tmp_path):
    # 09:21 up 30 points on the index: the sold call loses 15 - the stop-loss (10) first.
    store = priced_store(tmp_path, [25000.0] * 6 + [25030.0] + [25000.0] * 9)
    trade = run(store, protect={"kind": "lock", "reach": 20, "lock": 8}, overall_sl=10)
    assert (trade["exit_reason"], trade["pnl"]) == ("Overall stop-loss", -15)


def test_the_profit_kept():
    lock = Protect.from_dict({"kind": "lock", "reach": 1000, "lock": 0})
    assert [lock.kept(p) for p in (None, 999, 1000, 5000)] == [None, None, 0, 0]
    trail = Protect.from_dict({"kind": "trail", "every": 1000, "trail": 500})
    assert [trail.kept(p) for p in (999, 1000, 1999, 2000, 3500)] == [None, 500, 500, 1000, 1500]
    both = Protect.from_dict({"kind": "lock_trail", "reach": 1000, "lock": 0, "every": 1000, "trail": 500})
    assert [both.kept(p) for p in (999, 1000, 1999, 2000, 4000)] == [None, 0, 0, 500, 1500]
    assert (lock.every, lock.trail, trail.reach, trail.lock) == (0, 0, 0, 0)     # the parts not used


@pytest.mark.parametrize("data, words", [
    ({"kind": "maybe"}, "lock a minimum profit"),
    ({"kind": "lock", "reach": 1000, "lock": 1000}, "below it"),
    ({"kind": "lock", "reach": 0, "lock": 0}, "above 0"),
    ({"kind": "trail", "every": 1000, "trail": 1500}, "at most that increase"),
    ({"kind": "lock_trail", "reach": 1000, "lock": 0, "every": 1000, "trail": 0}, "trail is above 0"),
    ({"kind": "trail", "every": "lots", "trail": 5}, "numbers"),
])
def test_what_cannot_work_is_refused(data, words):
    with pytest.raises(SpecError, match=words):
        Protect.from_dict(data)


def test_off_is_none():
    assert Protect.from_dict(None) is None and Protect.from_dict({"kind": ""}) is None
    assert Protect.from_dict({"kind": "off", "reach": 1000}) is None
    assert spec().protect is None


def test_the_setting_reaches_the_engine_the_excel_and_the_template():
    from backend.backtest import baskets, excel, template

    protect = {"kind": "lock_trail", "reach": 1000, "lock": 0, "every": 1000, "trail": 500}
    settings = baskets.default_settings({"NIFTY": 65, "SENSEX": 20, "CRUDEOIL": 100})
    options = baskets.strategy_spec({**baskets.default_strategy(), "protect": protect}, settings,
                                    start="2025-09-01", end="2025-09-30")
    assert engine.Spec.from_dict(options).protect == Protect(kind="lock_trail", reach=1000, lock=0, every=1000, trail=500)
    futures = {**baskets.default_strategy(kind="crude"), "series": "FUT", "protect": protect,
               "legs": [{"side": "BUY", "option_type": "CE", "lots": 1}]}
    assert baskets.strategy_spec(futures, settings, start="2025-09-01", end="2025-09-30", kind="crude")["protect"] == protect

    assert excel._protect(protect) == ("Lock & trail profits: if profit reaches ₹1000, lock minimum profit at ₹0, "
                                       "then for every increase in profit by ₹1000, trail minimum profit by ₹500")
    assert excel._protect(None) == "off"

    assert template.protect("LOCK 1,000 AT 0, TRAIL 1000 BY 500") == protect
    assert template.protect("trail 1000 by 500") == {"kind": "trail", "reach": 1000, "lock": 0, "every": 1000, "trail": 500}
    assert template.protect("NONE") is None
    assert template.protect_text(protect) == "LOCK 1000 AT 0 TRAIL 1000 BY 500"
    with pytest.raises(template.TemplateError, match="write NONE, LOCK"):
        template.protect("KEEP SOME")
    with pytest.raises(template.TemplateError, match="below it"):
        template.protect("LOCK 1000 AT 1000")
