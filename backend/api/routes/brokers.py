"""Hot Stocks -> Upgrades & Downgrades: brokers' calls from news headlines (``/api/brokers``)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.api.state import get_state
from backend.brokers import board

router = APIRouter()
_LOCK = asyncio.Lock()


@router.get("/brokers/calls", summary="Brokers' ratings and targets, as reported in the news")
async def broker_calls(
    period: str = Query("1M", description="1W, 1M, 3M, 6M or 1Y"),
    kind: str = Query("all", description="all | buy | sell | upgrades | downgrades | initiations | upside"),
    q: str | None = Query(None, description="Stock, company or broker"),
    broker: str | None = Query(None, description="One broker's calls"),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, Any]:
    if period.upper() not in board.PERIODS:
        raise HTTPException(400, f"period is one of {', '.join(board.PERIODS)}")
    if kind not in board.KINDS:
        raise HTTPException(400, f"kind is one of {', '.join(board.KINDS)}")
    db = get_state().db
    async with _LOCK:  # one scan at a time; each reads only articles not seen yet
        await asyncio.to_thread(board.scan, db)
    return await asyncio.to_thread(board.board, db, period=period, kind=kind, q=q, broker=broker, limit=limit)
