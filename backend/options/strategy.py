"""Option strategy maths: payoff, maximum profit and loss, break-evens, odds.

A strategy is a list of legs - buy or sell, call or put, strike, premium,
lots. Everything is computed per share and then multiplied by lot size and
lots, so the numbers are what the account would actually see (before costs).

* **Payoff at expiry** is exact: sum over legs of the intrinsic value minus
  (or plus) the premium.
* **Maximum profit / loss** come from the payoff at every strike and at the
  two ends, with the slope beyond the outermost strikes deciding whether a
  side is unlimited - an unlimited loss is reported as unlimited, never as a
  large number.
* **Break-evens** are where the expiry payoff crosses zero, found exactly
  between the strike corners (the payoff is a straight line between strikes).
* **Probability of profit** assumes the underlying at expiry is lognormal with
  the given implied volatility (Black-Scholes, no drift) - a model, labelled
  as one, not a forecast.
* **Value today** (for the "before expiry" line) uses Black-Scholes with each
  leg's implied volatility.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(slots=True)
class Leg:
    side: str  # "BUY" | "SELL"
    option_type: str  # "CE" | "PE"
    strike: float
    premium: float
    lots: int = 1
    iv: float | None = None  # annualised, in percent (e.g. 14.5)

    @property
    def sign(self) -> int:
        return 1 if self.side.upper() == "BUY" else -1

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Leg":
        side = str(data.get("side", "BUY")).upper()
        option_type = str(data.get("option_type", data.get("type", "CE"))).upper()
        if side not in ("BUY", "SELL") or option_type not in ("CE", "PE"):
            raise ValueError("a leg is BUY or SELL, CE or PE")
        lots = int(data.get("lots", 1))
        if lots < 1 or lots > 1000:
            raise ValueError("lots must be between 1 and 1000")
        strike = float(data["strike"])
        premium = float(data["premium"])
        if strike <= 0 or premium < 0:
            raise ValueError("strike must be positive and premium not negative")
        iv = data.get("iv")
        return cls(side, option_type, strike, premium, lots, float(iv) if iv not in (None, "") else None)


def intrinsic(option_type: str, strike: float, spot: float) -> float:
    return max(spot - strike, 0.0) if option_type == "CE" else max(strike - spot, 0.0)


def payoff_at_expiry(legs: Iterable[Leg], spot: float, lot_size: int) -> float:
    total = 0.0
    for leg in legs:
        total += leg.sign * (intrinsic(leg.option_type, leg.strike, spot) - leg.premium) * leg.lots
    return total * lot_size


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(option_type: str, spot: float, strike: float, years: float, iv_pct: float, rate: float = 0.065) -> float:
    """Price of one European option (per share)."""
    if years <= 0 or not iv_pct or iv_pct <= 0:
        return intrinsic(option_type, strike, spot)
    sigma = iv_pct / 100.0
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * years) / (sigma * math.sqrt(years))
    d2 = d1 - sigma * math.sqrt(years)
    if option_type == "CE":
        return spot * _norm_cdf(d1) - strike * math.exp(-rate * years) * _norm_cdf(d2)
    return strike * math.exp(-rate * years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def value_now(legs: list[Leg], spot: float, lot_size: int, years: float, fallback_iv: float) -> float:
    total = 0.0
    for leg in legs:
        price = black_scholes(leg.option_type, spot, leg.strike, years, leg.iv or fallback_iv)
        total += leg.sign * (price - leg.premium) * leg.lots
    return total * lot_size


def _breakevens(points: list[tuple[float, float]]) -> list[float]:
    out = []
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if y1 == 0:
            out.append(x1)
        elif (y1 < 0 < y2) or (y1 > 0 > y2):
            out.append(x1 + (x2 - x1) * (-y1) / (y2 - y1))
    if points and points[-1][1] == 0:
        out.append(points[-1][0])
    deduped: list[float] = []
    for value in out:
        if not deduped or abs(value - deduped[-1]) > 1e-6:
            deduped.append(round(value, 2))
    return deduped


def probability_of_profit(legs: list[Leg], spot: float, lot_size: int, years: float, iv_pct: float) -> float | None:
    """Chance the expiry payoff is above zero, under a lognormal model."""
    if years <= 0 or not iv_pct:
        return None
    sigma = iv_pct / 100.0 * math.sqrt(years)
    # Integrate over the lognormal distribution on a fine grid of quantiles.
    steps = 2000
    winning = 0
    for i in range(steps):
        q = (i + 0.5) / steps
        z = _inverse_norm(q)
        price = spot * math.exp(-0.5 * sigma * sigma + sigma * z)
        if payoff_at_expiry(legs, price, lot_size) > 0:
            winning += 1
    return winning / steps


def _inverse_norm(p: float) -> float:
    """Acklam's approximation of the standard normal quantile."""
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02,
         -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01,
         -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00,
         4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00]
    low = 0.02425
    if p < low:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > 1 - low:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def analyse(
    legs: list[Leg],
    *,
    spot: float,
    lot_size: int,
    days_to_expiry: float = 0,
    iv_pct: float | None = None,
    points: int = 121,
) -> dict[str, Any]:
    """Everything the payoff chart and its summary need."""
    if not legs:
        raise ValueError("add at least one leg")
    strikes = sorted({leg.strike for leg in legs})
    years = max(days_to_expiry, 0) / 365.0
    atm_iv = iv_pct or next((leg.iv for leg in legs if leg.iv), None) or 15.0

    # Chart range: wide enough to show every strike and a 2-sigma move.
    move = spot * max(atm_iv / 100.0 * math.sqrt(max(years, 1 / 365)) * 2.5, 0.04)
    low = max(1.0, min(strikes[0], spot - move) * 0.98)
    high = max(strikes[-1], spot + move) * 1.02
    grid = [low + (high - low) * i / (points - 1) for i in range(points)]

    expiry_curve = [(x, payoff_at_expiry(legs, x, lot_size)) for x in grid]
    today_curve = [(x, value_now(legs, x, lot_size, years, atm_iv)) for x in grid] if years > 0 else None

    # Exact extremes: the payoff is piecewise linear with corners at strikes.
    corners = sorted({0.0001, *strikes})
    corner_values = [payoff_at_expiry(legs, x, lot_size) for x in corners]
    # Slope beyond the highest strike: calls bought minus calls sold.
    slope_up = sum(leg.sign * leg.lots for leg in legs if leg.option_type == "CE") * lot_size
    max_profit: float | None = max(corner_values)
    max_loss: float | None = min(corner_values)
    if slope_up > 0:
        max_profit = None  # unlimited upside
    if slope_up < 0:
        max_loss = None  # unlimited downside (short calls)

    exact = sorted({*corners, *grid})
    breakevens = _breakevens([(x, payoff_at_expiry(legs, x, lot_size)) for x in exact])

    net_premium = sum(leg.sign * leg.premium * leg.lots for leg in legs) * lot_size
    pop = probability_of_profit(legs, spot, lot_size, years, atm_iv) if years > 0 else None
    risk = abs(max_loss) if max_loss is not None and max_loss < 0 else None
    return {
        "spot": spot,
        "lot_size": lot_size,
        "days_to_expiry": days_to_expiry,
        "iv_used": round(atm_iv, 2),
        "net_premium": round(net_premium, 2),
        "premium_kind": "paid" if net_premium > 0 else "received",
        "max_profit": None if max_profit is None else round(max_profit, 2),
        "max_loss": None if max_loss is None else round(max_loss, 2),
        "unlimited_profit": max_profit is None,
        "unlimited_loss": max_loss is None,
        "breakevens": breakevens,
        "probability_of_profit": None if pop is None else round(pop * 100, 1),
        "reward_to_risk": round(max_profit / risk, 2) if max_profit is not None and risk else None,
        "return_on_risk_pct": round(max_profit / risk * 100, 1) if max_profit is not None and risk else None,
        "payoff_now": round(value_now(legs, spot, lot_size, years, atm_iv), 2) if years > 0 else round(payoff_at_expiry(legs, spot, lot_size), 2),
        "curve_expiry": [{"x": round(x, 2), "y": round(y, 2)} for x, y in expiry_curve],
        "curve_today": [{"x": round(x, 2), "y": round(y, 2)} for x, y in today_curve] if today_curve else None,
        "note": (
            "Before brokerage, taxes and slippage. Probability of profit assumes a lognormal "
            "move with the implied volatility shown - a model, not a forecast."
        ),
    }


__all__ = ["Leg", "analyse", "black_scholes", "payoff_at_expiry", "probability_of_profit"]
