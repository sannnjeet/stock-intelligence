"""Which stocks are in the Nifty 500, for the news lists.

Membership is NSE's own constituent list (``ind_nifty500list.csv``), stored by
the reference collector in ``securities.index_membership_json``. A news item
is "about a Nifty 500 stock" when the security it was linked to is a member -
by its security id, or, for a filing or schedule that carries only what the
exchange stated, by its NSE symbol or ISIN. Nothing is guessed from a
headline: an item with no identified security is never marked.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from backend.database.base import Database

#: The index name the reference collector records.
INDEX = "NIFTY500"

#: ``securities.index_membership_json LIKE ?`` matches a member.
LIKE = f'%"{INDEX}"%'


def in_index(membership_json: str | None) -> bool:
    """True when a stored index list names the Nifty 500."""
    return f'"{INDEX}"' in (membership_json or "")


@dataclass(frozen=True, slots=True)
class Members:
    """The Nifty 500 by security id, NSE symbol and ISIN."""

    ids: frozenset[int]
    symbols: frozenset[str]
    isins: frozenset[str]

    def __len__(self) -> int:
        return len(self.ids)

    def has(self, security_id: Any = None, symbol: Any = None, isin: Any = None) -> bool:
        try:
            if security_id is not None and int(security_id) in self.ids:
                return True
        except (TypeError, ValueError):
            pass
        if symbol and str(symbol).strip().upper() in self.symbols:
            return True
        return bool(isin) and str(isin).strip().upper() in self.isins

    def marks(self, row: dict[str, Any]) -> bool:
        """``has`` for a dict carrying security_id / symbol or nse_symbol / isin."""
        return self.has(
            row.get("security_id"), row.get("nse_symbol") or row.get("symbol"), row.get("isin")
        )


def members(db: Database) -> Members:
    """The current Nifty 500, one query."""
    rows = db.query(
        "SELECT id, nse_symbol, isin FROM securities WHERE index_membership_json LIKE ?", [LIKE]
    )
    return Members(
        ids=frozenset(int(row["id"]) for row in rows),
        symbols=frozenset(str(row["nse_symbol"]).upper() for row in rows if row["nse_symbol"]),
        isins=frozenset(str(row["isin"]).upper() for row in rows if row["isin"]),
    )


def mark(views: Iterable[dict[str, Any]], found: Members) -> list[dict[str, Any]]:
    """Set ``nifty500`` on each view, in place; returns them as a list."""
    out = list(views)
    for view in out:
        view["nifty500"] = found.marks(view)
    return out


def mark_report(payload: dict[str, Any], found: Members) -> dict[str, Any]:
    """Nifty 500 marks on a pre-market report, and its Nifty 500 list.

    Done when a report is read rather than when it is built, so a report stored
    before this existed is marked too. ``nifty500_stocks`` is every member with
    news in the report's sector listing, a stock listed under two sectors once,
    most important first. Changes ``payload`` in place and returns it.
    """
    merged: dict[int, dict[str, Any]] = {}
    for sector in payload.get("sectors") or []:
        for stock in sector.get("stocks") or []:
            member = found.marks(stock)
            stock["nifty500"] = member
            for item in stock.get("items") or []:
                item["nifty500"] = member
            if not member or stock.get("security_id") is None:
                continue
            held = merged.get(int(stock["security_id"]))
            if held is None:
                merged[int(stock["security_id"])] = {**stock, "items": list(stock.get("items") or [])}
            else:
                held["items"].extend(stock.get("items") or [])
    for stock in payload.get("hot_stocks") or []:
        stock["nifty500"] = found.marks(stock)
    for key in ("unofficial", "market_context", "global_factors", "key_risks"):
        for item in payload.get(key) or []:
            item["nifty500"] = found.marks(item)

    for stock in merged.values():
        stock["items"].sort(key=lambda item: -(item.get("importance") or 0))
        stock["top_importance"] = max((item.get("importance") or 0 for item in stock["items"]), default=0)
    payload["nifty500_stocks"] = sorted(
        merged.values(), key=lambda s: (-(s.get("top_importance") or 0), s.get("company_name") or "")
    )
    payload["nifty500_members"] = len(found)
    return payload


__all__ = ["INDEX", "LIKE", "Members", "in_index", "mark", "mark_report", "members"]
