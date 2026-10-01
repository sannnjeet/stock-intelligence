"""Option strategy maths, checked against textbook strategies.

Every figure is in rupees for the given lots (lot size 65 = NIFTY), before
costs. Unlimited sides must say "unlimited", never a large number.
"""

from __future__ import annotations

import pytest

from backend.options.strategy import Leg, analyse, black_scholes, payoff_at_expiry

LOT = 65


def legs(*specs):
    return [Leg(side, kind, strike, premium, lots) for side, kind, strike, premium, lots in specs]


def test_buying_a_call():
    result = analyse(legs(("BUY", "CE", 22000, 100, 1)), spot=22000, lot_size=LOT, days_to_expiry=5, iv_pct=14)
    assert result["max_loss"] == -6500
    assert result["unlimited_profit"] and result["max_profit"] is None
    assert result["breakevens"] == [22100]
    assert result["net_premium"] == 6500 and result["premium_kind"] == "paid"
    # An at-the-money bought call needs the market to rise past the premium.
    assert 0 < result["probability_of_profit"] < 50


def test_bull_call_spread():
    result = analyse(legs(("BUY", "CE", 22000, 150, 1), ("SELL", "CE", 22200, 60, 1)),
                     spot=22050, lot_size=LOT, days_to_expiry=3, iv_pct=13)
    assert result["max_loss"] == -90 * LOT
    assert result["max_profit"] == (200 - 90) * LOT
    assert result["breakevens"] == [22090]
    assert result["reward_to_risk"] == round(110 / 90, 2)
    assert not result["unlimited_loss"] and not result["unlimited_profit"]


def test_short_straddle_has_unlimited_loss_and_two_breakevens():
    result = analyse(legs(("SELL", "CE", 22000, 120, 1), ("SELL", "PE", 22000, 110, 1)),
                     spot=22000, lot_size=LOT, days_to_expiry=2, iv_pct=12)
    assert result["max_profit"] == 230 * LOT
    assert result["unlimited_loss"] and result["max_loss"] is None
    assert result["breakevens"] == [21770, 22230]
    assert result["premium_kind"] == "received"


def test_iron_condor_is_bounded_both_ways():
    result = analyse(
        legs(("BUY", "PE", 21700, 20, 1), ("SELL", "PE", 21800, 40, 1),
             ("SELL", "CE", 22200, 45, 1), ("BUY", "CE", 22300, 25, 1)),
        spot=22000, lot_size=LOT, days_to_expiry=4, iv_pct=13,
    )
    credit = 40 + 45 - 20 - 25
    assert result["max_profit"] == credit * LOT
    assert result["max_loss"] == -(100 - credit) * LOT
    assert result["breakevens"] == [21760, 22240]
    # Most of the distribution sits between the short strikes.
    assert result["probability_of_profit"] > 50


def test_a_bought_put_is_bounded_by_the_strike():
    result = analyse(legs(("BUY", "PE", 22000, 80, 2)), spot=22000, lot_size=LOT)
    assert result["max_profit"] == pytest.approx((22000 - 80) * LOT * 2, abs=1)
    assert result["max_loss"] == -80 * LOT * 2


def test_payoff_and_black_scholes_basics():
    leg = [Leg("BUY", "CE", 100, 5, 1)]
    assert payoff_at_expiry(leg, 120, 1) == 15
    assert payoff_at_expiry(leg, 90, 1) == -5
    call = black_scholes("CE", 100, 100, 0.25, 20)
    put = black_scholes("PE", 100, 100, 0.25, 20)
    # Put-call parity with a 6.5% rate.
    import math
    assert call - put == pytest.approx(100 - 100 * math.exp(-0.065 * 0.25), abs=1e-6)


def test_bad_legs_are_refused():
    with pytest.raises(ValueError):
        Leg.from_dict({"side": "HOLD", "option_type": "CE", "strike": 1, "premium": 1})
    with pytest.raises(ValueError):
        Leg.from_dict({"side": "BUY", "option_type": "CE", "strike": 22000, "premium": 10, "lots": 0})
    with pytest.raises(ValueError):
        analyse([], spot=22000, lot_size=LOT)
