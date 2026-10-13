"""Smart Journey - backend/backtest/engine.py: Paths, Branch.

What must hold:

* each exit takes its own path: a stop-loss in loss "SL Loss" (or plain "SL"), a trailing
  stop-loss that exits in profit "SL Profit" when there is one, a target "TP";
* a path's leg enters after its wait: the next minute (the exit minute's close), or once its
  premium has moved X% the leg's way from its price then - a sell's falling, a buy's rising;
* a repeat enters a leg met earlier on the path again and follows that leg's paths again, at
  most its times a day; "no repeat" follows the paths set under it;
* a path stops after the strategy's moves a day;
* what cannot work is refused with the reason: a repeat to a leg not on the path, SL Profit
  without a trailing stop-loss, a path from an exit the leg does not have, a misnamed leg.
"""

from __future__ import annotations

import pytest

from backend.backtest import engine
from backend.backtest.engine import SpecError
from tests.test_backtest import priced_store, spec

# 09:15-09:20 at 25000 (the entry: ATM 25000 CE at 100); 09:21-09:22 down to 24900 (the call at 50:
# the trail moves its stop-loss to 60); 09:23 back to 25000 (100: the trailed stop-loss, in profit);
# 09:24 up to 25060 (130: the re-entry's stop-loss at 120, in loss); then 25000 to the exit.
PATH = [25000.0] * 6 + [24900.0, 24900.0, 25000.0, 25060.0] + [25000.0] * 6

SELL = {"side": "SELL", "option_type": "CE", "offset": 0, "sl": 20, "trail": {"kind": "close"}}
JOURNEY = {
    "journey_legs": [{"name": "L1-1", "side": "SELL", "option_type": "CE", "offset": 0, "sl": 20}],
    "paths": {
        "sl": {"to": "L1-1", "wait": "prem", "wait_pct": 10, "paths": {"sl": {"to": "stop"}}},
        "sl_profit": {"to": "L1", "repeat": 1, "wait": "next"},
        "tp": {"to": "stop"},
    },
}


def run(store, legs, **changes):
    return engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1, legs=legs,
                                  smart_journey=True, **changes))["trades"][0]


def test_sl_profit_repeats_then_sl_loss_waits_for_the_premium_to_fall(tmp_path):
    store = priced_store(tmp_path, PATH)
    trade = run(store, [{**SELL, **JOURNEY}])
    first, again, journey = trade["legs"]
    # The trailed stop-loss (60) exits in profit: SL Profit -> L1 again, at the close of that minute.
    assert (first["label"], first["entry"], first["exit"], first["reason"], first["exit_time"]) == (
        "L1", 100.0, 60.0, "Trailing SL", "09:23")
    assert (again["label"], again["strike"], again["entry"], again["entry_time"]) == ("L1 repeat 1", 25000, 100.0, "09:23")
    # Its stop-loss (120) in loss: SL Loss -> L1-1, the ATM then (25050 at 105), entered when it falls 10%: 94.5.
    assert (again["exit"], again["reason"]) == (120.0, "Stop-loss")
    assert (journey["label"], journey["strike"], journey["entry"], journey["entry_time"]) == ("L1-1", 25050, 94.5, "09:25")
    assert journey["reason"] == "Exit time" and trade["points"] == pytest.approx(40 - 20 + (94.5 - 75))
    assert trade["follow_ups"] == 2


def test_a_repeat_is_used_once_a_day_and_the_moves_are_capped(tmp_path):
    store = priced_store(tmp_path, PATH)
    # One move a day: the repeat is the move; its SL Loss goes nowhere.
    trade = run(store, [{**SELL, **JOURNEY}], smart_moves=1)
    assert [leg["label"] for leg in trade["legs"]] == ["L1", "L1 repeat 1"]
    # Without SL Profit, the trailed stop-loss in profit takes the plain SL path: L1-1, the ATM at
    # 09:23's close (25000 at 100), waits for 90 - never reached.
    plain = {**JOURNEY, "paths": {**JOURNEY["paths"], "sl_profit": None}}
    trade = run(store, [{**SELL, **plain}])
    assert [(leg["label"], leg["entry_time"], leg["reason"]) for leg in trade["legs"]] == [
        ("L1", "09:20", "Trailing SL"), ("L1-1", None, "journey's premium move not reached")]


def test_a_buy_legs_wait_is_for_the_premium_to_rise(tmp_path):
    # 09:21 up to 25060 (the bought call at 130: its 20% target, 120); then 25100 (the next leg rises).
    store = priced_store(tmp_path, [25000.0] * 6 + [25060.0, 25100.0] + [25100.0] * 8)
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "target": 20,
           "journey_legs": [{"name": "L1-1", "side": "BUY", "option_type": "CE", "offset": 0}],
           "paths": {"tp": {"to": "L1-1", "wait": "prem", "wait_pct": 10}}}
    first, nxt = run(store, [leg])["legs"]
    assert (first["exit"], first["reason"]) == (120.0, "Target")
    # The ATM at 09:21's close is 25050 (105): entered when it rises 10%, at 115.5.
    assert (nxt["label"], nxt["strike"], nxt["entry"], nxt["entry_time"]) == ("L1-1", 25050, 115.5, "09:22")


def test_no_repeat_follows_the_paths_set_under_it(tmp_path):
    store = priced_store(tmp_path, PATH)
    # SL (any) -> L1 again, no repeat, with its own paths: its SL -> L1-1 at the next minute.
    leg = {**SELL, "journey_legs": JOURNEY["journey_legs"],
           "paths": {"sl": {"to": "L1", "wait": "next", "paths": {"sl": {"to": "L1-1", "wait": "next"}}}}}
    trade = run(store, [leg])
    assert [(x["label"], x["entry_time"]) for x in trade["legs"]] == [("L1", "09:20"), ("L1", "09:23"), ("L1-1", "09:24")]


@pytest.mark.parametrize("leg, words", [
    ({**SELL, "paths": {"sl": {"to": "L1-1"}}}, "no leg L1-1"),
    ({**SELL, "journey_legs": [{"name": "X", "side": "SELL", "option_type": "CE"}]}, "named L1-1, L1-2"),
    ({**SELL, **JOURNEY, "paths": {"sl": {"to": "L1-1", "repeat": 1}}}, "met earlier on its path"),
    ({**SELL, "trail": None, "paths": {"sl_profit": {"to": "L1", "repeat": 1}}}, "follows a trailing stop-loss"),
    ({**SELL, "paths": {"tp": {"to": "L1", "repeat": 1}}}, "has no target"),
    ({**SELL, "paths": {"sl": {"to": "L1", "repeat": 4}}}, "repeat 1 to 3"),
    ({**SELL, "paths": {"sl": {"to": "L1", "repeat": 1, "wait": "prem", "wait_pct": 0}}}, "above 0%"),
])
def test_what_cannot_work_is_refused(leg, words):
    with pytest.raises(SpecError, match=words):
        spec(start="2025-09-09", end="2025-09-09", lot_size=1, legs=[leg], smart_journey=True)
    with pytest.raises(SpecError, match="moves a day"):
        spec(start="2025-09-09", end="2025-09-09", lot_size=1, legs=[SELL], smart_journey=True, smart_moves=11)


#: As the page saves it (frontend/static/js/backtest.js, btTidyJourneys): StockMock's L1 / L2 picture.
PAGE_LEG = {"side": "SELL", "option_type": "CE", "offset": 0, "lots": 1, "sl": 50, "sl_kind": "pct", "target": 50,
            "target_kind": "pct", "wait": "", "wait_kind": "pct", "wait_dir": "down", "on": "low", "trail": {"kind": "close"}}
PAGE_STRATEGY = {
    "id": "x", "name": "Smart Journey", "underlying": "NIFTY", "series": "WEEK", "entry": "09:20", "exit": "15:15",
    "day_mode": "day", "weekdays": [0, 1, 2, 3, 4], "breakout": None, "smart_journey": True, "smart_moves": 2, "hedge": True,
    "legs": [
        {**PAGE_LEG, "jname": "L1", "journey_legs": [{**PAGE_LEG, "name": "L1-1", "hedge": {"strike_mode": "offset", "offset": 5}}],
         "paths": {"sl": {"to": "L1-1", "wait": "prem", "wait_pct": 10, "paths": {}},
                   "sl_profit": {"to": "L1", "repeat": 1, "wait": "next"}, "tp": {"to": "stop"}}},
        {**PAGE_LEG, "option_type": "PE", "jname": "L2",
         "journey_legs": [{**PAGE_LEG, "option_type": "PE", "name": "L2-1"}, {**PAGE_LEG, "option_type": "PE", "name": "L2-2"}],
         "paths": {"sl": {"to": "L2-1", "wait": "next", "paths": {
             "sl": {"to": "L2-2", "wait": "prem", "wait_pct": 15, "paths": {}},
             "sl_profit": {"to": "L2", "repeat": 1, "wait": "prem", "wait_pct": 10},
             "tp": {"to": "L2", "wait": "next", "paths": {}}}},
             "tp": {"to": "L2", "wait": "next", "paths": {}}}},
    ],
}


def test_a_strategy_saved_by_the_page_is_read_as_set():
    from backend.backtest import baskets

    settings = baskets.default_settings({"NIFTY": 65})
    parsed = engine.Spec.from_dict(baskets.strategy_spec(PAGE_STRATEGY, settings, start="2025-09-01", end="2025-09-30"))
    assert parsed.smart_journey and parsed.smart_moves == 2
    l1, l2 = parsed.legs
    assert [j.name for j in l1.journey] == ["L1-1"] and [j.name for j in l2.journey] == ["L2-1", "L2-2"]
    assert l1.paths.sl.to is l1.journey[0] and l1.paths.sl.wait_pct == 10 and l1.paths.tp is None
    assert l1.paths.sl_profit.repeat == 1 and l1.paths.sl_profit.loop is l1.paths        # back to L1's own paths
    inner = l2.paths.sl.paths
    assert inner.sl.to is l2.journey[1] and inner.sl_profit.loop is l2.paths and inner.tp.to is l2
    assert l1.journey[0].hedge is not None                                                # the hedge tick counts for journey legs
    assert {node.name for node in l1.nodes()} >= {"L1", "L1-1"}


def test_the_excel_export_describes_the_paths():
    from backend.backtest import excel

    rows = excel._legs(PAGE_STRATEGY["legs"], False, hedged=False, smart=True)
    by_name = {row[0]: row for row in rows}
    assert list(by_name) == ["L1", "↳ L1-1", "L2", "↳ L2-1", "↳ L2-2"]
    assert by_name["L1"][9] == ("SL Loss → L1-1 (after the premium moves 10%); "
                                "SL Profit → L1 (next minute, repeat ×1)")
    assert by_name["L1"][10] == ""                                                       # TP: Stop
    assert by_name["L2"][9].startswith("SL → L2-1 (next minute) then [SL Loss → L2-2 (after the premium moves 15%)")
    assert by_name["L2"][10] == "TP → L2 (next minute)"


def test_off_the_journey_works_as_before(tmp_path):
    store = priced_store(tmp_path, PATH)
    leg = {**SELL, **JOURNEY, "on_sl": {"action": "re_execute", "count": 1}}
    trade = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1, legs=[leg]))["trades"][0]
    assert [x["label"] for x in trade["legs"]] == ["L1", "L1 re-execute 1"]
