"""The Market tab's live views: the index strip, Top Gainers and the watchlist.

Live numbers come from Dhan when a token is in ``.env``; without one each view
falls back to NSE's last closing prices and says so (``live: false``). The
watchlist is the signed-in person's own Hot Stocks list - nobody else's.
"""

from __future__ import annotations

import asyncio

from typing import Any

from fastapi import APIRouter, Depends, Query

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.database.repositories.watchlist import WatchlistRepository
from backend.market_data import live
from backend.market_data.dhan_instruments import instruments

router = APIRouter()

UNIVERSES = {
    "nifty50": ("NIFTY 50 stocks", "NIFTY50"),
    "nifty500": ("NIFTY 500 stocks", "NIFTY500"),
    "fno": ("F&O stocks", None),
    "all": ("all NSE stocks with a price", None),
}


def _members(db, universe: str) -> list[dict[str, Any]]:
    label, index = UNIVERSES.get(universe, UNIVERSES["nifty500"])
    where = "s.nse_symbol IS NOT NULL AND s.active = 1"
    params: list[Any] = []
    if index:
        where += " AND s.index_membership_json LIKE ?"
        params.append(f'%"{index}"%')
    elif universe == "fno":
        where += " AND s.in_fno = 1"
    return db.query(
        f"""
        SELECT s.id, s.nse_symbol, s.company_name, s.isin,
               COALESCE(sec.display_name, sec.sector) AS sector
        FROM securities s LEFT JOIN sectors sec ON sec.id = s.sector_id
        WHERE {where}
        """,
        params,
    )


def _last_closes(db, security_ids: list[int]) -> dict[int, dict[str, Any]]:
    """The latest stored NSE close for each stock (the no-Dhan fallback)."""
    if not security_ids:
        return {}
    latest = db.scalar("SELECT MAX(trading_date) FROM daily_quotes")
    if not latest:
        return {}
    holes = ", ".join("?" for _ in security_ids)
    rows = db.query(
        f"SELECT security_id, close, prev_close, open, high, low, volume FROM daily_quotes "
        f"WHERE trading_date = ? AND security_id IN ({holes})",
        [latest, *security_ids],
    )
    out = {}
    for row in rows:
        close, prev = row["close"], row["prev_close"]
        out[int(row["security_id"])] = {
            "last": close, "prev_close": prev, "open": row["open"], "high": row["high"], "low": row["low"],
            "change": round(close - prev, 2) if close is not None and prev else None,
            "change_pct": round((close - prev) / prev * 100, 2) if close is not None and prev else None,
            "volume": row["volume"], "source": f"NSE close {latest}",
        }
    return out


async def _prices(db, members: list[dict[str, Any]]) -> tuple[dict[int, dict[str, Any]], bool]:
    """Live prices by our security id when Dhan or Upstox is set up, else last closes."""
    ids = [int(m["id"]) for m in members]
    if live.configured():
        mapping = await instruments()
        dhan_ids = {}
        for member in members:
            dhan_id = mapping.equity_id(member["nse_symbol"], member["isin"])
            if dhan_id:
                dhan_ids[dhan_id] = int(member["id"])
        quotes = await live.quotes("NSE_EQ", list(dhan_ids), full=True)
        if quotes:
            return {dhan_ids[d]: live.quote_view(q) for d, q in quotes.items() if d in dhan_ids}, True
    return await asyncio.to_thread(_last_closes, db, ids), False


def _live_note(prices: dict[int, dict[str, Any]], is_live: bool, then: str) -> str:
    """Where the prices came from: the source(s) that answered, or NSE's file."""
    if not is_live:
        return "Closing prices from NSE's end-of-day file - live prices need a Dhan or Upstox token."
    names = sorted({p.get("source") or "Dhan" for p in prices.values()})
    return f"Live from {' and '.join(names)}{then}"


@router.get("/market/strip", summary="GIFT Nifty, NIFTY 50, SENSEX, BANK NIFTY, India VIX")
async def market_strip() -> dict[str, Any]:
    return await live.strip()


@router.get("/market/global", summary="Other countries' big indices, the rupee and crude oil (from Upstox)")
async def market_global() -> dict[str, Any]:
    from backend.market_data import global_indices

    return await global_indices.snapshot()


@router.get("/market/movers", summary="Top gainers and losers, live when Dhan is set up")
async def market_movers(
    universe: str = Query("nifty500", description="nifty50 | nifty500 | fno | all"),
    min_move: float = Query(0, ge=0, le=50, description="Only moves of at least this % either way"),
    limit: int = Query(50, ge=5, le=300),
) -> dict[str, Any]:
    db = get_state().db
    members = await asyncio.to_thread(_members, db, universe)
    prices, is_live = await _prices(db, members)
    rows = []
    for member in members:
        price = prices.get(int(member["id"]))
        if not price or price.get("change_pct") is None:
            continue
        if abs(price["change_pct"]) < min_move:
            continue
        rows.append({
            "security_id": member["id"], "symbol": member["nse_symbol"], "company_name": member["company_name"],
            "sector": member["sector"], **price,
        })
    gainers = sorted((r for r in rows if r["change_pct"] > 0), key=lambda r: -r["change_pct"])
    losers = sorted((r for r in rows if r["change_pct"] < 0), key=lambda r: r["change_pct"])
    return {
        "live": is_live,
        "universe": UNIVERSES.get(universe, UNIVERSES["nifty500"])[0],
        "priced": len(rows),
        "advancing": sum(1 for r in rows if r["change_pct"] > 0),
        "declining": sum(1 for r in rows if r["change_pct"] < 0),
        "gainers": gainers[:limit],
        "losers": losers[:limit],
        "note": _live_note(prices, is_live, ", refreshed every few seconds."),
    }


@router.get("/market/watchlist", summary="Your Hot Stocks with prices and their latest news")
async def market_watchlist(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    db = get_state().db
    entries = await asyncio.to_thread(WatchlistRepository(db, user_id=user.id).active)
    members = [
        {"id": e["security_id"], "nse_symbol": e["nse_symbol"], "company_name": e["company_name"],
         "isin": e["isin"], "sector": e["sector_display"] or e["sector_name"]}
        for e in entries
    ]
    prices, is_live = await _prices(db, members)
    news = await asyncio.to_thread(_watch_news, db, members)
    return {
        "live": is_live,
        "note": _live_note(prices, is_live, "."),
        "stocks": [
            {"security_id": m["id"], "symbol": m["nse_symbol"], "company_name": m["company_name"],
             "sector": m["sector"], "price": prices.get(int(m["id"])), "news": news.get(int(m["id"]))}
            for m in members
        ],
    }


def _watch_news(db: Any, members: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Each Hot Stock's news count this week and its latest headline."""
    news: dict[int, dict[str, Any]] = {}
    if members:
        holes = ", ".join("?" for _ in members)
        for row in db.query(
            f"""
            SELECT primary_security_id AS sid, COUNT(*) AS n, MAX(first_seen_at) AS latest_at
            FROM events
            WHERE primary_security_id IN ({holes})
              AND first_seen_at >= datetime('now', '-7 days')
            GROUP BY primary_security_id
            """,
            [m["id"] for m in members],
        ):
            news[int(row["sid"])] = {"count": int(row["n"]), "latest_at": row["latest_at"]}
        for row in db.query(
            f"""
            SELECT e.primary_security_id AS sid, e.canonical_headline, e.confirmation_status, e.first_seen_at
            FROM events e
            JOIN (SELECT primary_security_id, MAX(first_seen_at) AS m FROM events
                  WHERE primary_security_id IN ({holes}) GROUP BY primary_security_id) last
              ON last.primary_security_id = e.primary_security_id AND last.m = e.first_seen_at
            """,
            [m["id"] for m in members],
        ):
            news.setdefault(int(row["sid"]), {"count": 0}).update(
                {"headline": row["canonical_headline"], "status": row["confirmation_status"],
                 "headline_at": row["first_seen_at"]}
            )
    return news


__all__ = ["router"]
