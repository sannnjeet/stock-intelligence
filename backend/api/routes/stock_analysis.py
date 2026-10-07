"""The Stock Analysis tab (``/api/stock-analysis``).

``GET /stock-analysis/{symbol}`` - one stock's summary: prices (its daily
candles fetched the first time - from Dhan, else Upstox - then kept fresh), returns, range,
trend, the last week's news, filings, corporate actions and brokers' calls.
``GET /stock-analysis/{symbol}/ai`` - the AI outlook on that summary
(Gemini, one per stock per day unless the news changed; a plain reading
without a key). See :mod:`backend.analysis.stock` and
:mod:`backend.analysis.stock_ai`.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

import httpx

from backend.analysis import company, stock, stock_ai
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.config.settings import get_settings
from backend.market_data import live
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_instruments import instruments
from backend.market_data.equity_history import equity_key, fetch_daily
from backend.market_data.history_store import history_store
from backend.utils.timeutils import now_ist

router = APIRouter()

#: When each stock's daily candles were last fetched, and what was said: at most once every
#: FETCH_EVERY seconds - the search bar's stock view asks every 10 seconds, and on a Monday or
#: after a holiday the stored candles stay "behind" however often they are fetched.
_FETCHED: dict[str, tuple[float, str | None]] = {}
FETCH_EVERY = 30 * 60


async def fresh_prices(symbol: str) -> str | None:
    """Fetch the stock's daily candles when none are stored or they are behind - from Dhan, or
    Upstox when Dhan is not set up or refuses its token - and say why not if not."""
    store = history_store()
    key = symbol.strip().upper()
    _, last = await asyncio.to_thread(store.candle_range, equity_key(key), "1d")
    if last and last >= (now_ist().date() - timedelta(days=1)).isoformat():
        return None
    seen = _FETCHED.get(key)
    if seen is not None and time.monotonic() - seen[0] < FETCH_EVERY:
        return seen[1]
    note = await _fetch_prices(store, key)
    _FETCHED[key] = (time.monotonic(), note)
    return note


async def _fetch_prices(store, key: str) -> str | None:
    if not live.configured():
        return "No Dhan or Upstox token: the prices are what is already stored."
    if (await instruments()).equity_id(key) is None:
        return f"{key} is not in the list of NSE stocks, so its prices are what is already stored."
    try:
        got = await fetch_daily(store, key)
    except DhanError as exc:
        return f"Dhan did not give the prices ({exc}); showing what is stored."
    if got.errors and not got.rows and not got.pieces:
        return f"The prices could not be fetched ({'; '.join(got.errors)}); showing what is stored."
    return None


@router.get("/stock-analysis/search", summary="Stocks matching a symbol or name, close spellings too")
def stock_search(q: str = Query("", max_length=60), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    return {"results": stock.search(get_state().db, q)}


@router.get("/stock-analysis/{symbol}/company", summary="The company: profile, ratios, shareholding, statements")
async def stock_company(symbol: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    db = get_state().db
    try:
        found = stock.find(db, symbol)
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    key_symbol = found["nse_symbol"].upper()
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        about = company.cached(db, key_symbol, "profile")
        if about is None:
            try:
                about = await company.profile(found["isin"], client=client) or {"missing": True}
                company.keep(db, key_symbol, "profile", about)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                about = company.cached(db, key_symbol, "profile", stale_ok=True) or {
                    "error": f"Wikipedia / Wikidata could not be read ({type(exc).__name__})"}
        key = company.bharatstock_key()
        figures = await company.fundamentals(db, key_symbol, key=key, client=client) if key else None
    return {"symbol": key_symbol, "profile": about, "fundamentals": figures, "needs_key": key is None,
            "credit": company.CREDIT if figures else None}


@router.get("/stock-analysis/{symbol}", summary="One stock's summary: prices, news, filings, actions, brokers' calls")
async def stock_analysis(symbol: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if not symbol.strip() or len(symbol) > 25:
        raise HTTPException(400, "give an NSE symbol")
    note = await fresh_prices(symbol)
    try:
        result = await asyncio.to_thread(stock.analyse, get_state().db, history_store(), symbol, now=now_ist())
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    result["prices_note"] = note
    return result


@router.get("/stock-analysis/{symbol}/ai", summary="The AI outlook on a stock's last week (not advice)")
async def stock_analysis_ai(symbol: str, refresh: bool = Query(False),
                            user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from backend.api.routes.assistant import _api_key, _post

    db = get_state().db
    now = now_ist()
    try:
        analysis = await asyncio.to_thread(stock.analyse, db, history_store(), symbol, now=now)
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    key_symbol = analysis["stock"]["symbol"]
    # What is kept of the company's fundamentals (never fetched here) adds to what the AI reads.
    detail = company.cached(db, key_symbol, "detail", stale_ok=True)
    if detail and detail.get("metrics"):
        analysis["fundamentals"] = {k: detail["metrics"].get(k) for k in (
            "market_cap", "pe_ratio", "pb_ratio", "roe", "roce", "debt_to_equity", "revenue_growth_yoy",
            "profit_growth_yoy", "net_margin", "promoter_holding", "promoter_holding_change_qoq", "fii_holding",
            "fii_holding_change_qoq", "dii_holding")}
        analysis["fundamentals"]["market_cap_unit"] = "Rs crore"
    day = now.date().isoformat()
    print_ = stock_ai.fingerprint(stock_ai.context(analysis))
    if not refresh:
        kept = await asyncio.to_thread(stock_ai.cached, db, key_symbol, day, print_)
        if kept:
            return {**kept, "cached": True}
    config = get_settings().assistant
    key = _api_key() if config.enabled else None
    view = await stock_ai.ask(analysis, key=key, config=config, post=_post)
    if view.get("by") != "ai":
        return {**view, "cached": False}
    view["sent"] = ("the stock's name, sector, price figures and the headlines of its last week's news, filings "
                    "and brokers' calls - public market information only")
    await asyncio.to_thread(stock_ai.keep, db, key_symbol, day, print_, view)
    return {**view, "cached": False}


__all__ = ["router"]
