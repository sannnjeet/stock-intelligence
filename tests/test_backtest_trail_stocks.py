"""A stock's trailing stop, for the ETF and Stocks backtests (and crude futures).

What must hold:

* timed legs ("peak"): the stop follows X (% or rupees) below the highest price
  since the entry - above the lowest for a sell - never moving back, and exits as
  "Trailing SL"; it needs no stop-loss of its own, with one the tighter holds; a
  start ("after") keeps it off until the price has gone that far the leg's way;
* rule-based strategies: the trailing stop in % or rupees below the highest price
  since buying, with the same start, measured from the average buy;
* the template reads and writes it (PEAK 1 PERCENT AFTER 2 PERCENT), and the Excel
  export describes it.
"""

from __future__ import annotations

import pytest

from backend.backtest import engine, excel, rules, template
from backend.backtest.engine import SpecError
from tests.test_backtest_rules import put, spec as rule_spec, store  # noqa: F401 - fixture
from tests.test_pyramid import etf_store, spec

# 09:15-09:20 at 100, up a rupee a minute to 110, down a rupee a minute to 95, flat after.
RISE_AND_FALL = [100.0] * 6 + [100.0 + k for k in range(1, 11)] + [110.0 - k for k in range(1, 16)] + [95.0] * 20
# The mirror: down to 90, back up to 105.
FALL_AND_RISE = [100.0] * 6 + [100.0 - k for k in range(1, 11)] + [90.0 + k for k in range(1, 16)] + [105.0] * 20


def leg_of(tmp_path, closes, leg, side="BUY"):
    result = engine.run(etf_store(tmp_path, closes), spec({**leg, "side": side}))
    return result["trades"][0]["legs"][0]


def peak(by, by_kind="pct", after=0, after_kind="pct"):
    return {"kind": "peak", "x": by, "x_kind": by_kind, "y": after, "y_kind": after_kind}


def test_the_stop_follows_the_high_without_a_stop_loss(tmp_path):
    leg = leg_of(tmp_path, RISE_AND_FALL, {"trail": peak(5)})
    # High 110: the stop at 104.50; the fall reaches it.
    assert leg["reason"] == "Trailing SL" and leg["exit"] == pytest.approx(104.5, abs=0.01)


def test_in_rupees(tmp_path):
    leg = leg_of(tmp_path, RISE_AND_FALL, {"trail": peak(3, "points")})
    assert leg["reason"] == "Trailing SL" and leg["exit"] == pytest.approx(107.0, abs=0.01)


def test_a_start_keeps_it_off_until_the_price_has_gone_that_far(tmp_path):
    # 10% up never happens (110 is +10% exactly: started), 12% does not: no trailing exit.
    off = leg_of(tmp_path, RISE_AND_FALL, {"trail": peak(2, after=12)})
    assert off["reason"] != "Trailing SL"
    on = leg_of(tmp_path, RISE_AND_FALL, {"trail": peak(2, after=10)})
    assert on["reason"] == "Trailing SL" and on["exit"] == pytest.approx(107.8, abs=0.01)
    rupees = leg_of(tmp_path, RISE_AND_FALL, {"trail": peak(2, after=8, after_kind="points")})
    assert rupees["reason"] == "Trailing SL"


def test_with_a_stop_loss_the_tighter_holds(tmp_path):
    leg = leg_of(tmp_path, RISE_AND_FALL, {"sl": 3, "sl_kind": "pct", "trail": peak(5)})
    assert leg["reason"] == "Trailing SL" and leg["exit"] == pytest.approx(104.5, abs=0.01)
    # Falling straight away: the stop-loss (97) holds - the trail is not below it.
    fall = [100.0] * 6 + [100.0 - k for k in range(1, 20)] + [81.0] * 10
    first = leg_of(tmp_path / "b", fall, {"sl": 3, "sl_kind": "pct", "trail": peak(5)})
    assert first["exit"] == pytest.approx(97.0, abs=0.01)


def test_a_sell_trails_above_the_low(tmp_path):
    leg = leg_of(tmp_path, FALL_AND_RISE, {"trail": peak(5)}, side="SELL")
    # Low 90: the stop at 94.50 above it.
    assert leg["reason"] == "Trailing SL" and leg["exit"] == pytest.approx(94.5, abs=0.01)


def test_bad_trails_are_refused():
    with pytest.raises(SpecError, match="distance"):
        spec({"trail": peak(0)})
    with pytest.raises(SpecError, match="distance"):
        spec({"trail": peak(100)})
    with pytest.raises(SpecError, match="set one"):           # the options kinds still need a stop-loss
        spec({"trail": {"kind": "xy", "x": 10, "x_kind": "pct", "y": 5, "y_kind": "pct"}})


# --------------------------------------------------------------------------- #
# rule-based
# --------------------------------------------------------------------------- #

BREAKOUT = [{"kind": "breakout", "days": 5, "side": "above"}]
UP_THEN_DOWN = [100.0] * 10 + [103.0, 106.0, 110.0, 108.0, 104.0, 100.0]


def test_rule_based_in_rupees(store):  # noqa: F811
    days = put(store, "NIFTYBEES", UP_THEN_DOWN)
    result = rules.run(store, rule_spec(days, entry=BREAKOUT, target_pct="", trail_pct=5, trail_kind="points",
                                        size_kind="qty", size=1))
    (trade,) = result["trades"]
    # ₹5 below the highest price since buying (110): 105, on the day that fell from 108 to 104.
    assert (trade["exit"], trade["exit_reason"]) == (105.0, "Trailing stop")


def test_rule_based_start(store):  # noqa: F811
    days = put(store, "NIFTYBEES", UP_THEN_DOWN)
    later = rules.run(store, rule_spec(days, entry=BREAKOUT, target_pct="", trail_pct=5, trail_after=10,
                                       size_kind="qty", size=1))
    # Bought at 103: 10% above is 113.30 - never reached, so the trailing stop never starts.
    assert all(t["exit_reason"] != "Trailing stop" for t in later["trades"])
    sooner = rules.run(store, rule_spec(days, entry=BREAKOUT, target_pct="", trail_pct=5, trail_after=5,
                                        size_kind="qty", size=1))
    (trade,) = sooner["trades"]
    assert (trade["exit"], trade["exit_reason"]) == (104.5, "Trailing stop")


def test_rule_based_text_and_checks():
    days = [__import__("datetime").date(2024, 1, 1), __import__("datetime").date(2024, 6, 1)]
    text = rule_spec(days, trail_pct=5, trail_kind="points", trail_after=2).exit_text()
    assert "trailing stop Rs 5 below the highest price since buying, once it is 2% above the average buy" in text
    with pytest.raises(SpecError, match="% or rupees"):
        rule_spec(days, trail_pct=5, trail_kind="lots")


# --------------------------------------------------------------------------- #
# template and export
# --------------------------------------------------------------------------- #

def test_the_template_reads_and_writes_it():
    parsed, note = template.trail("PEAK 1 PERCENT AFTER 2 PERCENT", "L1 TrailSL")
    assert parsed == {"kind": "peak", "x": 1, "x_kind": "pct", "y": 2, "y_kind": "pct"} and note is None
    assert template.trail_text(parsed) == "PEAK 1 PERCENT AFTER 2 PERCENT"
    assert template.trail("peak 20 rs", "x")[0] == {"kind": "peak", "x": 20, "x_kind": "points", "y": 0, "y_kind": "pct"}
    # A crude futures leg keeps it with no stop-loss of its own.
    csv_file = ("Strategy Name,Index,Instrument,L_1_Side,L_1_Target,L_1_TrailSL\n"
                "Fut,CRUDEOIL,FUTURES,BUY,2 PERCENT,PEAK 1 PERCENT AFTER 1 PERCENT\n").encode()
    found = template.import_strategies(csv_file, "crude")
    assert found["strategies"][0]["legs"][0]["trail"]["kind"] == "peak" and found["report"][0]["notes"] == []


def test_the_export_describes_it():
    assert excel._trail(peak(5, after=2)) == "5% below the best price, once 2% in profit"
    assert excel._trail(peak(3, "points")) == "3 pts below the best price"
