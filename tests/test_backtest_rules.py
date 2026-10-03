"""Rule-based ETF / stock backtests on daily candles (backend/backtest/rules.py).

What must hold:

* the indicators: simple and exponential averages, rolling highs and lows,
  Wilder's RSI;
* a dip below the 20-day average buys at the close, and a target from the
  average buy sells at its level during a later day;
* averaging down buys each step below the lowest buy, the target follows
  the average, and the drawdown is the daily value's (open losses count);
* a moving-average cross fills at the next day's open, both ways;
* a breakout buys, a trailing stop from the highest price since sells;
* RSI below / above a level buys and sells on those days;
* a list buys the strongest signal first, within the most held at once;
* weekend sessions are left out, a position open at the end is valued at
  the last close, and the basket runner runs a rule-based strategy;
* bad rules and strategies with no way out are refused.
"""

from __future__ import annotations

from datetime import date

import pytest

from backend.backtest import engine, rules
from backend.backtest.baskets import default_settings, default_strategy, rules_spec
from backend.backtest.engine import SpecError
from backend.backtest.rules import RuleSpec
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_daily, weekdays

START = date(2024, 1, 1)


def put(store, symbol, closes, start=START):
    """Daily candles, each opening at the previous close (the day's high and low are its open and close)."""
    days = weekdays(start, len(closes))
    opens = [closes[0]] + closes[:-1]
    add_daily(store, f"NSE:{symbol}", days, closes, opens)
    return days


def spec(days, **changes):
    data = {"symbols": ["NIFTYBEES"], "start": days[0].isoformat(), "end": days[-1].isoformat(),
            "entry": [{"kind": "price", "ref": "ma", "days": 20, "side": "below", "pct": 3}],
            "target_pct": 6, "size_kind": "amount", "size": 10000, **changes}
    return RuleSpec.from_dict(data)


@pytest.fixture()
def store(tmp_path):
    return HistoryStore(tmp_path / "history.db")


def test_indicators():
    assert rules._sma([1, 2, 3, 4, 5], 3) == [None, None, 2, 3, 4]
    assert rules._rolling([3, 1, 4, 1, 5, 9, 2], 3, True) == [None, None, 4, 4, 5, 9, 9]
    assert rules._rolling([3, 1, 4, 1, 5, 9, 2], 3, False) == [None, None, 1, 1, 1, 1, 2]
    ema = rules._ema([1, 2, 3, 4, 5, 6], 3)
    assert ema[:2] == [None, None] and ema[2] == 2 and ema[3] == pytest.approx(3.0) and ema[5] == pytest.approx(5.0)
    assert rules._rsi([float(i) for i in range(20)], 14)[14:] == [100.0] * 6           # only gains
    assert rules._rsi([float(20 - i) for i in range(20)], 14)[14] == 0.0               # only losses
    assert rules._rsi([1.0, 2.0] * 10, 14)[14] == pytest.approx(50.0, abs=4)           # as much up as down


def test_a_dip_below_the_average_buys_at_the_close_and_the_target_sells(store):
    days = put(store, "NIFTYBEES", [100.0] * 30 + [96.0, 99.0, 102.0, 103.0])
    result = rules.run(store, spec(days))
    (trade,) = result["trades"]
    # 96 is 3.8% below the 20-day average (99.8): bought at that close, 104 shares for ₹10,000.
    assert (trade["entry_date"], trade["entry"], trade["shares"]) == (days[30].isoformat(), 96.0, 104)
    # Out at 6% above the average buy (101.76) on the day that went from 99 to 102.
    assert (trade["exit_date"], trade["exit"], trade["exit_reason"]) == (days[32].isoformat(), 101.76, "Target")
    assert trade["pnl"] == pytest.approx(104 * 5.76) and trade["days_held"] == 2
    assert result["capital"] == pytest.approx(104 * 96, abs=1) and result["total_pnl"] == pytest.approx(599.04)
    assert result["time_in_market_pct"] == pytest.approx(2 / 34 * 100, abs=0.1)
    assert result["buy_hold"]["pnl"] > 0 and result["style"] == "rules"


def test_averaging_down_follows_the_average_and_the_drawdown_counts_open_losses(store):
    days = put(store, "NIFTYBEES", [100.0] * 30 + [96.0, 93.0, 90.0, 95.0, 100.0, 103.0])
    ladder = {"on": True, "step": 3, "max_adds": 3, "size": 1}
    result = rules.run(store, spec(days, size_kind="qty", size=10, reverse_pyramid=ladder))
    (trade,) = result["trades"]
    fills = [96.0, 96 * 0.97, 96 * 0.97 * 0.97]           # each 3% below the lowest buy
    average = sum(fills) / 3
    assert [f["kind"] for f in trade["fills"]] == ["buy", "average", "average"]
    assert [f["price"] for f in trade["fills"]] == [round(p, 2) for p in fills]
    assert (trade["averaged"], trade["shares"], trade["exit_reason"]) == (2, 30, "Target")
    assert trade["exit"] == pytest.approx(average * 1.06, abs=0.01)
    assert trade["pnl"] == pytest.approx(30 * average * 0.06, abs=0.05)
    assert (trade["steps_against"], trade["against_pct"]) == (2, 6.25)   # 96 -> 90: two 3% steps
    ladders = result["ladders"]["averaged"]
    assert (ladders["adds"], ladders["shares"], ladders["trades_with_adds"]) == (2, 20, 1)
    # A winning trade, yet the account was 30 x 90 below its cost at one close.
    assert result["max_drawdown"] == pytest.approx(sum(fills) * 10 - 30 * 90, abs=0.01)
    assert result["capital"] == pytest.approx(sum(fills) * 10, abs=1)


def test_a_moving_average_cross_fills_at_the_next_open(store):
    closes = [100.0] * 10 + [101.0, 102.0, 103.0, 104.0, 105.0, 104.0, 102.0, 100.0, 98.0]
    days = put(store, "NIFTYBEES", closes)
    cross = {"kind": "ma_cross", "fast": 1, "slow": 5}
    result = rules.run(store, spec(days, entry=[{**cross, "side": "above"}], exit=[{**cross, "side": "below"}],
                                   target_pct="", fill="next_open", size_kind="qty", size=10))
    (trade,) = result["trades"]
    # Above the 5-day average on day 10, bought at day 11's open (101); below it on day 16, sold at day 17's open.
    assert (trade["entry_date"], trade["entry"]) == (days[11].isoformat(), 101.0)
    assert (trade["exit_date"], trade["exit"]) == (days[17].isoformat(), 102.0)
    assert trade["exit_reason"] == "Exit rule: the price crosses below the 5-day average" and trade["pnl"] == 10


def test_a_breakout_buys_and_a_trailing_stop_sells(store):
    days = put(store, "NIFTYBEES", [100.0] * 10 + [103.0, 106.0, 110.0, 108.0, 104.0, 100.0])
    result = rules.run(store, spec(days, entry=[{"kind": "breakout", "days": 5, "side": "above"}],
                                   target_pct="", trail_pct=5, size_kind="qty", size=1))
    (trade,) = result["trades"]
    assert (trade["entry_date"], trade["entry"]) == (days[10].isoformat(), 103.0)
    # 5% below the highest price since (110): 104.50, on the day that fell from 108 to 104.
    assert (trade["exit_date"], trade["exit"], trade["exit_reason"]) == (days[14].isoformat(), 104.5, "Trailing stop")


def test_rsi_buys_below_and_sells_above_its_levels(store):
    closes = [100.0 - i for i in range(20)] + [81.0 + 2 * i for i in range(20)]
    days = put(store, "NIFTYBEES", closes)
    rsi = rules._rsi(closes, 14)
    result = rules.run(store, spec(days, entry=[{"kind": "rsi", "days": 14, "side": "below", "level": 30}],
                                   exit=[{"kind": "rsi", "days": 14, "side": "above", "level": 70}], target_pct=""))
    first = result["trades"][-1]
    out_day = next(k for k in range(15, len(closes)) if rsi[k] is not None and rsi[k] > 70)
    assert first["entry_date"] == days[14].isoformat() and first["exit_date"] == days[out_day].isoformat()
    assert first["exit_reason"] == "Exit rule: RSI(14) above 70"


def test_a_list_buys_the_deepest_dip_within_the_most_held(store):
    for symbol, dip in (("AAA", 97.0), ("BBB", 95.0), ("CCC", 99.0)):
        days = put(store, symbol, [100.0] * 30 + [dip, 100.0])
    result = rules.run(store, spec(days, symbols=["AAA", "BBB", "CCC"], max_positions=1, target_pct=3,
                                   entry=[{"kind": "price", "ref": "ma", "days": 20, "side": "below", "pct": 2}]))
    (trade,) = result["trades"]
    assert (trade["symbol"], trade["entry"], trade["exit_reason"]) == ("BBB", 95.0, "Target")   # deepest; CCC too shallow
    assert result["not_traded"] == {"signals with no slot free (most held at once)": 1}            # AAA
    assert result["rotation"] and [g["key"] for g in result["by_symbol"]] == ["BBB"]


def test_weekend_sessions_left_out_open_positions_valued_and_the_basket_runs(store):
    days = put(store, "NIFTYBEES", [100.0] * 30 + [96.0, 97.0, 98.0])
    add_daily(store, "NSE:NIFTYBEES", [date(2024, 1, 20)], [50.0])     # the Saturday session of 20 Jan 2024
    strategy = spec(days, target_pct=10)
    result = engine.run_basket(store, [("s1", "Dip", strategy)])["strategies"][0]["result"]
    assert [d["date"] for d in result["left_out_days"]] == ["2024-01-20"]
    assert result["left_out_days"][0]["why"].startswith("Saturday session")
    (trade,) = result["trades"]
    assert trade["open"] and trade["exit_reason"] == "Still held" and trade["exit"] == 98.0
    assert trade["entry_date"] == days[30].isoformat() and result["still_held"] == 1
    assert result["open_pnl"] == pytest.approx(104 * 2.0) and result["xirr_pct"] is not None


def test_saved_strategies_become_rule_specs():
    settings = default_settings({})
    saved = default_strategy(kind="etf")
    assert saved["style"] == "rules"
    one = RuleSpec.from_dict(rules_spec(saved, settings, start="2024-01-01", end="2024-12-31"))
    assert one.symbols == ["NIFTYBEES"] and one.target_pct == 6 and one.slippage_pct == 0.05
    listed = {**saved, "rules": {**saved["rules"], "pick": "list", "symbols": ["goldbees", "BANKBEES", "GOLDBEES"]}}
    many = RuleSpec.from_dict(rules_spec(listed, settings, start="2024-01-01", end="2024-12-31"))
    assert many.symbols == ["GOLDBEES", "BANKBEES"] and many.rotation and many.max_positions == 2


@pytest.mark.parametrize(("change", "words"), [
    ({"target_pct": ""}, "a way out"),
    ({"entry": []}, "entry rule"),
    ({"entry": [{"kind": "price", "ref": "high", "side": "above"}]}, "cannot be above its own"),
    ({"entry": [{"kind": "ma_cross", "fast": 50, "slow": 20}]}, "shorter than the long one"),
    ({"entry": [{"kind": "rsi", "level": 120}]}, "1 to 99"),
    ({"entry": [{"kind": "volume"}]}, "one of"),
    ({"symbols": ["NOT A SYMBOL"]}, "not an NSE symbol"),
    ({"size": 50}, "₹100"),
    ({"fill": "noon"}, "close or the next day's open"),
])
def test_bad_strategies_are_refused(change, words):
    days = weekdays(START, 40)
    with pytest.raises(SpecError, match=words):
        spec(days, **change)
