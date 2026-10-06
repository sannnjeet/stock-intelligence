"""Live MCX commodity futures prices, from Dhan or Upstox.

Each commodity is shown through one futures contract: the nearest month with
more than :data:`ROLL_DAYS` days left (MCX contracts go into their tender /
delivery period in the last days, when prices stop being representative).
The contract is named on every row, so it is always clear which one it is.

Prices need a Dhan token (segment ``MCX_COMM``) or an Upstox analytics token
(``MCX_FO|<id>`` - Dhan's ids are MCX's own tokens); without either every row
says so rather than showing a stale number. Dhan is asked first, Upstox for
the rest, and each price says which one it came from.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from backend.market_data import live
from backend.market_data.dhan_instruments import Instruments

SEGMENT = "MCX_COMM"
ROLL_DAYS = 3

#: (MCX symbol, name, group, price unit) in display order.
CONTRACTS: tuple[tuple[str, str, str, str], ...] = (
    ("GOLD", "Gold", "Precious metals", "₹ / 10 g"),
    ("GOLDM", "Gold Mini", "Precious metals", "₹ / 10 g"),
    ("SILVER", "Silver", "Precious metals", "₹ / kg"),
    ("SILVERM", "Silver Mini", "Precious metals", "₹ / kg"),
    ("CRUDEOIL", "Crude Oil", "Energy", "₹ / barrel"),
    ("CRUDEOILM", "Crude Oil Mini", "Energy", "₹ / barrel"),
    ("NATURALGAS", "Natural Gas", "Energy", "₹ / mmBtu"),
    ("COPPER", "Copper", "Base metals", "₹ / kg"),
    ("ALUMINIUM", "Aluminium", "Base metals", "₹ / kg"),
    ("ZINC", "Zinc", "Base metals", "₹ / kg"),
    ("LEAD", "Lead", "Base metals", "₹ / kg"),
    ("NICKEL", "Nickel", "Base metals", "₹ / kg"),
    ("MENTHAOIL", "Mentha Oil", "Agri", "₹ / kg"),
    ("COTTON", "Cotton", "Agri", "₹ / bale"),
    ("CARDAMOM", "Cardamom", "Agri", "₹ / kg"),
)
GROUPS = ("Precious metals", "Energy", "Base metals", "Agri")


def pick_contract(contracts: list[dict[str, Any]], today: date) -> dict[str, Any] | None:
    """The nearest contract with more than ROLL_DAYS days to expiry."""
    cutoff = (today + timedelta(days=ROLL_DAYS)).isoformat()
    for contract in sorted(contracts, key=lambda c: c["expiry"]):
        if contract["expiry"] > cutoff:
            return contract
    return None


async def prices(instruments: Instruments, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    chosen: list[tuple[tuple[str, str, str, str], dict[str, Any] | None]] = [
        (spec, pick_contract(instruments.commodities.get(spec[0]) or [], today)) for spec in CONTRACTS
    ]
    configured = live.configured()
    quotes = await live.quotes(SEGMENT, [c["id"] for _, c in chosen if c], full=True) if configured else {}
    items = []
    for (symbol, name, group, unit), contract in chosen:
        item: dict[str, Any] = {"symbol": symbol, "name": name, "group": group, "unit": unit,
                                "contract": contract["name"] if contract else None,
                                "expiry": contract["expiry"] if contract else None}
        quote = quotes.get(contract["id"]) if contract else None
        if quote:
            item.update(live.quote_view(quote))
        items.append(item)
    priced = sum(1 for item in items if item.get("last") is not None)
    if not configured:
        note = ("Live MCX prices need a Dhan token or an Upstox analytics token in .env (see COMMANDS.txt, N1 and "
                "N6). The contracts are listed below.")
    elif not priced:
        problems = live.problems()
        note = ("No live MCX prices came back - " + problems if problems else
                "No live MCX prices came back - the Dhan plan may not include MCX, or a token has expired.")
    else:
        names = sorted({str(item.get("source")) for item in items if item.get("last") is not None})
        note = f"Live from {' and '.join(names)} (MCX futures, nearest contract with more than 3 days to expiry)."
    return {"live": bool(priced), "priced": priced, "items": items, "groups": list(GROUPS), "note": note}


__all__ = ["CONTRACTS", "GROUPS", "ROLL_DAYS", "SEGMENT", "pick_contract", "prices"]
