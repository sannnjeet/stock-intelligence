"""Brokerage, taxes and fees on each order of a backtest.

A :class:`Charges` is one segment's rates - equity delivery or intraday,
index options, MCX crude futures or options - as the account's Settings set
them (``backend.backtest.baskets`` maps a strategy to its segment):

* brokerage - a % of each order, capped at ``brokerage_max`` rupees when set
  (0.03% or ₹20, whichever is lower), or a flat ``brokerage_flat`` an order
  (₹20 an options order);
* STT / CTT on buys and on sales (options: on the premium sold);
* stamp duty on buys;
* the exchange's transaction charge and SEBI's fee on every order;
* GST on brokerage + transaction charge + SEBI fee (+ DP);
* the DP charge of a delivery sale (once a scrip a day).

Rates are in % of an order's value; ``brokerage_max``, ``brokerage_flat`` and
``dp`` in rupees. Today's rates are applied to every past day.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: (field, what it is, the most it can be)
CHARGE_FIELDS = (("brokerage_pct", "brokerage %", 5), ("brokerage_max", "the brokerage cap (₹)", 1000),
                 ("brokerage_flat", "brokerage per order (₹)", 1000),
                 ("stt_buy_pct", "STT on buys %", 1), ("stt_sell_pct", "STT on sales %", 1),
                 ("exchange_pct", "the transaction charge %", 1), ("sebi_pct", "the SEBI fee %", 1),
                 ("stamp_pct", "stamp duty %", 1), ("gst_pct", "GST %", 50), ("dp", "the DP charge (₹)", 100))


class ChargeError(ValueError):
    """Charges that cannot be used as given."""


@dataclass(frozen=True, slots=True)
class Charges:
    """One segment's charges (see the module notes)."""

    brokerage_pct: float = 0.0
    brokerage_max: float = 0.0
    brokerage_flat: float = 0.0
    stt_buy_pct: float = 0.0
    stt_sell_pct: float = 0.0
    exchange_pct: float = 0.0
    sebi_pct: float = 0.0
    stamp_pct: float = 0.0
    gst_pct: float = 0.0
    dp: float = 0.0

    @classmethod
    def from_dict(cls, data: Any) -> "Charges | None":
        """None unless ``data`` is given and on."""
        if not isinstance(data, dict) or not data.get("on"):
            return None
        values = {}
        for key, what, most in CHARGE_FIELDS:
            try:
                value = float(data.get(key) or 0)
            except (TypeError, ValueError):
                raise ChargeError(f"charges: {what} is a number") from None
            if not 0 <= value <= most:
                raise ChargeError(f"charges: {what} must be 0 to {most:g}")
            values[key] = value
        return cls(**values)

    def _brokerage(self, value: float, orders: int) -> float:
        if self.brokerage_flat:
            return self.brokerage_flat * orders
        each = value / orders * self.brokerage_pct / 100
        return (min(each, self.brokerage_max) if self.brokerage_max else each) * orders

    def buy(self, value: float, orders: int = 1) -> float:
        """The charges of buying ``value`` in ``orders`` orders of equal size."""
        brokerage, fees = self._brokerage(value, orders), value * (self.exchange_pct + self.sebi_pct) / 100
        return (brokerage + fees + value * (self.stt_buy_pct + self.stamp_pct) / 100
                + (brokerage + fees) * self.gst_pct / 100)

    def sell(self, value: float, orders: int = 1) -> float:
        """The charges of selling ``value`` (one DP charge: one scrip, one day)."""
        brokerage, fees = self._brokerage(value, orders), value * (self.exchange_pct + self.sebi_pct) / 100
        return (brokerage + fees + value * self.stt_sell_pct / 100 + self.dp
                + (brokerage + fees + self.dp) * self.gst_pct / 100)

    def sale_for(self, net: float) -> float:
        """The sale value (one order) that leaves ``net`` once its charges are paid."""
        gst = self.gst_pct / 100
        rate = (self.stt_sell_pct + (self.exchange_pct + self.sebi_pct) * (1 + gst)) / 100
        fixed = self.dp * (1 + gst)
        if self.brokerage_flat:
            return (net + fixed + self.brokerage_flat * (1 + gst)) / (1 - rate)
        value = (net + fixed) / (1 - rate - self.brokerage_pct / 100 * (1 + gst))
        if self.brokerage_max and value * self.brokerage_pct / 100 > self.brokerage_max:
            value = (net + fixed + self.brokerage_max * (1 + gst)) / (1 - rate)
        return value

    def text(self) -> str:
        brokerage = (f"brokerage ₹{self.brokerage_flat:g} an order" if self.brokerage_flat
                     else f"brokerage {self.brokerage_pct:g}%" + (f" (at most ₹{self.brokerage_max:g} an order)"
                                                                 if self.brokerage_max else "")
                     if self.brokerage_pct else "no brokerage")
        stt = (f"STT {self.stt_buy_pct:g}% on buys and {self.stt_sell_pct:g}% on sales" if self.stt_buy_pct
               else f"STT {self.stt_sell_pct:g}% on sales")
        dp = f" and a DP charge of ₹{self.dp:g} + GST a sale" if self.dp else ""
        return (f"{brokerage}, {stt}, stamp duty {self.stamp_pct:g}% on buys, transaction charge "
                f"{self.exchange_pct:g}%, SEBI {self.sebi_pct:g}%, GST {self.gst_pct:g}%{dp}")


__all__ = ["CHARGE_FIELDS", "ChargeError", "Charges"]
