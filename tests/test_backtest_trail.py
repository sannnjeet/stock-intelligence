"""Trailing stop-loss (StockMock's two kinds) - backend/backtest/engine.py: Trail.

What must hold:

* move by X & Y: each X the price moves in the leg's favour (from the entry) moves
  the stop-loss Y the same way; hit, the exit is the trailed level, marked;
* revise on close: each minute closing better than the entry / last such close
  sets the stop-loss at the SL % from that close - StockMock's example: sell @100,
  SL 25% -> 125; close 90 -> 112.5; close 98 -> stays 112.5;
* it never loosens; a trail needs a stop-loss.
"""

from __future__ import annotations

import pytest

from backend.backtest import engine
from backend.backtest.engine import Spec, SpecError
from tests.test_pyramid import etf_store


def spec(leg, **changes):
    return Spec.from_dict({"instrument": "equity", "underlying": "NIFTYBEES", "start": "2025-09-01", "end": "2025-09-30",
                           "entry": "09:20", "exit": "15:00", "lot_size": 1, "legs": [{"option_type": "CE", **leg}], **changes})


UP_THEN_DOWN = [100.0] * 6 + [100.0 + k for k in range(1, 11)] + [110.0 - k for k in range(1, 16)] + [95.0] * 10


def test_move_by_x_and_y(tmp_path):
    store = etf_store(tmp_path, UP_THEN_DOWN)
    trail = {"kind": "xy", "x": 2, "x_kind": "pct", "y": 1, "y_kind": "pct"}
    leg = engine.run(store, spec({"side": "BUY", "sl": 5, "trail": trail}))["trades"][0]["legs"][0]
    # 100 -> 110 is five 2% moves: the stop-loss rises five times 1%, from 95 to 100.
    assert (leg["reason"], leg["exit"]) == ("Trailing SL", 100.0)
    plain = engine.run(store, spec({"side": "BUY", "sl": 5}))["trades"][0]["legs"][0]
    assert (plain["reason"], plain["exit"]) == ("Stop-loss", 95.0)


def test_revise_on_close(tmp_path):
    store = etf_store(tmp_path, UP_THEN_DOWN)
    leg = engine.run(store, spec({"side": "BUY", "sl": 5, "trail": {"kind": "close"}}))["trades"][0]["legs"][0]
    assert (leg["reason"], leg["exit"]) == ("Trailing SL", pytest.approx(110 * 0.95))   # from the best close, 110


def test_stockmocks_sell_example(tmp_path):
    # Sell @100, SL 25% (125); a close at 90 -> 112.5; a close at 98 -> stays 112.5; then up to 113.
    store = etf_store(tmp_path, [100.0] * 6 + [90.0, 98.0, 113.0] + [113.0] * 10)
    leg = engine.run(store, spec({"side": "SELL", "sl": 25, "trail": {"kind": "close"}}))["trades"][0]["legs"][0]
    assert (leg["reason"], leg["exit"], leg["exit_time"]) == ("Trailing SL", 112.5, "09:23")


def test_a_trail_needs_a_stop_loss():
    with pytest.raises(SpecError, match="trailing stop-loss moves the stop-loss"):
        spec({"side": "BUY", "trail": {"kind": "close"}})
    with pytest.raises(SpecError, match="X and Y must be above 0"):
        spec({"side": "BUY", "sl": 5, "trail": {"kind": "xy", "x": 0, "y": 1}})
    assert spec({"side": "BUY", "sl": 5, "trail": {"kind": "off"}}).legs[0].trail is None
