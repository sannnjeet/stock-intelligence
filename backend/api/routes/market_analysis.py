"""The Market tab's Analysis view: indices, VIX regime, expiry days, sectors.

Everything comes from stored data - the Dhan history file and NSE's
end-of-day file - so it works without a Dhan plan. Results are computed once
per change of the stored data (an expiry study reads a few hundred days of
minute prices: seconds, not milliseconds) and kept until the data changes.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query

from backend.analysis import expiry, indices, sectors
from backend.api.state import get_state
from backend.market_data.history_store import history_store

router = APIRouter()

_CACHE: dict[str, tuple[tuple[Any, ...], Any]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


async def _cached(name: str, marker: tuple[Any, ...], build: Callable[[], Any]) -> Any:
    """``build()`` in a thread, once per ``marker`` (what the result depends on)."""
    hit = _CACHE.get(name)
    if hit and hit[0] == marker:
        return hit[1]
    lock = _LOCKS.setdefault(name, asyncio.Lock())
    async with lock:
        hit = _CACHE.get(name)
        if hit and hit[0] == marker:
            return hit[1]
        result = await asyncio.to_thread(build)
        _CACHE[name] = (marker, result)
        return result


def _daily_marker(store) -> tuple[Any, ...]:
    row = store.query("SELECT MAX(ts) AS last, COUNT(*) AS n FROM candles WHERE interval = '1d'")[0]
    return (str(store.path), row["last"], row["n"])


@router.get("/analysis/indices", summary="Index trend, momentum, VIX regime and seasonality")
async def analysis_indices() -> dict[str, Any]:
    store = history_store()
    return await _cached("indices", _daily_marker(store), lambda: indices.overview(store))


@router.get("/analysis/chart", summary="An index's closes with its 50- and 200-session averages")
async def analysis_chart(
    symbol: str = Query("NIFTY"), period: str = Query("1Y", description="6M, 1Y, 3Y, 5Y or ALL"),
) -> dict[str, Any]:
    key = symbol.strip().upper()
    if key not in indices.INDICES:
        raise HTTPException(400, f"symbol is one of {', '.join(indices.INDICES)}")
    if period.strip().upper() not in indices.CHART_PERIODS:
        raise HTTPException(400, f"period is one of {', '.join(indices.CHART_PERIODS)}")
    store = history_store()

    def build() -> dict[str, Any]:
        series = indices.load_daily(store, key)
        return {"symbol": key, "name": indices.NAMES[key], **indices.chart(series, period)}

    return await _cached(f"chart:{key}:{period.upper()}", _daily_marker(store), build)


@router.get("/analysis/expiry", summary="How weekly expiry days behaved, from stored option prices")
async def analysis_expiry(underlying: str = Query("NIFTY")) -> dict[str, Any]:
    key = underlying.strip().upper()
    if key not in expiry.UNDERLYINGS:
        raise HTTPException(400, f"underlying is one of {', '.join(expiry.UNDERLYINGS)}")
    store = history_store()
    row = store.query(
        "SELECT MAX(day) AS last, COUNT(*) AS n FROM option_days WHERE underlying = ? AND expiry_flag = 'WEEK' "
        "AND offset = 0 AND option_type = 'CE'",
        [key],
    )[0]
    calendar = getattr(get_state(), "calendar", None)
    today = date.today()  # this week's expiry joins once its day has come
    return await _cached(
        f"expiry:{key}", (str(store.path), row["last"], row["n"], *_daily_marker(store)[1:], today),
        lambda: expiry.analyse(store, key, calendar, today),
    )


@router.get("/analysis/sectors", summary="Sector performance over 1, 5 and 20 sessions")
async def analysis_sectors() -> dict[str, Any]:
    db = get_state().db
    row = db.query_one("SELECT MAX(trading_date) AS latest, COUNT(*) AS n FROM daily_quotes")
    marker = (id(db), row["latest"] if row else None, row["n"] if row else 0)
    return await _cached("sectors", marker, lambda: sectors.sector_performance(db))
