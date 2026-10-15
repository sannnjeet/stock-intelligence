"""Options: the live chain, the strategy calculator and the historical simulator.

The live chain needs a Dhan or Upstox token; the calculator needs nothing;
the simulator needs only the history downloaded into ``market_history.db``.
Nothing here places, or can place, an order.
"""

from __future__ import annotations

import asyncio
from datetime import date, time
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from backend.api.state import get_state
from backend.market_data import live
from backend.market_data.dhan_client import DhanError
from backend.market_data.upstox_client import UpstoxError
from backend.market_data.dhan_instruments import INDICES, instruments
from backend.market_data.history_store import history_store
from backend.options import chain as chains
from backend.options import simulator, tick_simulator
from backend.options.strategy import Leg, analyse

router = APIRouter()

SIM_UNDERLYINGS = ("NIFTY", "SENSEX", "CRUDEOIL")
#: Crude oil's lot is 100 barrels: the P&L per point of one lot.
CRUDE_LOT = 100


def _underlying(value: str, *, simulator: bool = False) -> str:
    """A live-chain index - or, for the simulator and the calculator, crude oil too."""
    key = (value or "").upper()
    allowed = (*chains.UNDERLYINGS, "CRUDEOIL") if simulator else chains.UNDERLYINGS
    if key not in allowed:
        raise HTTPException(400, f"unknown underlying {value!r}; one of {', '.join(allowed)}")
    return key


async def _lot(key: str) -> int:
    return CRUDE_LOT if key == "CRUDEOIL" else (await instruments()).lot_size(key)


def _source_error(exc: DhanError | UpstoxError) -> HTTPException:
    return HTTPException(502 if not exc.token_problem else 503, str(exc))


NO_SOURCE = "the live option chain needs a Dhan token or an Upstox analytics token in .env"


@router.get("/options/underlyings", summary="What can be traded on paper here")
async def underlyings() -> dict[str, Any]:
    lots = await instruments()
    return {
        "live": live.configured(),
        "underlyings": [
            {"key": key, "name": INDICES[key]["name"], "lot_size": lots.lot_size(key),
             "simulator": key in SIM_UNDERLYINGS}
            for key in chains.UNDERLYINGS
        ],
    }


@router.get("/options/expiries", summary="Live expiries for an index")
async def option_expiries(underlying: str = Query("NIFTY")) -> dict[str, Any]:
    key = _underlying(underlying)
    if not live.configured():
        raise HTTPException(409, NO_SOURCE)
    try:
        return {"underlying": key, "expiries": await chains.expiries(key)}
    except (DhanError, UpstoxError) as exc:
        raise _source_error(exc) from None


@router.get("/options/chain", summary="The live option chain with OI analysis")
async def option_chain(underlying: str = Query("NIFTY"), expiry: str = Query(...)) -> dict[str, Any]:
    key = _underlying(underlying)
    if not live.configured():
        raise HTTPException(409, NO_SOURCE)
    try:
        date.fromisoformat(expiry)
    except ValueError:
        raise HTTPException(400, "expiry must be YYYY-MM-DD") from None
    try:
        return await chains.live_chain(key, expiry)
    except (DhanError, UpstoxError) as exc:
        raise _source_error(exc) from None


@router.post("/options/analyse", summary="Payoff, max profit/loss, break-evens, probability")
async def option_analyse(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    key = _underlying(str(payload.get("underlying") or "NIFTY"), simulator=True)
    try:
        legs = [Leg.from_dict(leg) for leg in payload.get("legs") or []]
        spot = float(payload["spot"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"bad strategy: {exc}") from None
    if len(legs) > 12:
        raise HTTPException(400, "at most 12 legs")
    lot = int(payload.get("lot_size") or await _lot(key))
    try:
        return await asyncio.to_thread(
            analyse, legs, spot=spot, lot_size=lot,
            days_to_expiry=float(payload.get("days_to_expiry") or 0),
            iv_pct=float(payload["iv"]) if payload.get("iv") else None,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _ticks():
    from backend.backtest.tick_bars import tick_store

    return tick_store(history_store())


@router.get("/simulator/days", summary="Days with stored option prices (or recorded ticks)")
def simulator_days(underlying: str = Query("NIFTY"), series: str = Query("WEEK"),
                   source: str = Query("minutes", description="minutes (stored history) or ticks (the tick recorder)")) -> dict[str, Any]:
    key = _underlying(underlying, simulator=True)
    if source == "ticks":
        return tick_simulator.days(_ticks(), key)
    if key not in SIM_UNDERLYINGS or series not in simulator.SERIES:
        raise HTTPException(400, f"the simulator covers {', '.join(SIM_UNDERLYINGS)}, WEEK or MONTH")
    if key == "CRUDEOIL" and series != "MONTH":
        raise HTTPException(400, "crude oil options are monthly")
    return simulator.available(history_store(), key, series)


def _when(day: str, at: str) -> tuple[date, time]:
    try:
        return date.fromisoformat(day), time.fromisoformat(at)
    except ValueError:
        raise HTTPException(400, "day is YYYY-MM-DD and time is HH:MM (HH:MM:SS for the recorded ticks)") from None


@router.get("/simulator/chain", summary="The option chain at a past minute (or second, from the recorded ticks)")
async def simulator_chain(
    underlying: str = Query("NIFTY"), series: str = Query("WEEK"), day: str = Query(...), time_: str = Query("09:30", alias="time"),
    source: str = Query("minutes"), expiry: str | None = Query(None),
) -> dict[str, Any]:
    key = _underlying(underlying, simulator=True)
    on, at = _when(day, time_)
    if source == "ticks":
        try:
            result = await asyncio.to_thread(tick_simulator.chain_at, _ticks(), underlying=key, day=on, at=at, expiry=expiry)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        result["lot_size"] = await _lot(key)
        return result
    try:
        result = await asyncio.to_thread(
            simulator.chain_at, history_store(), underlying=key, series=series, day=on, at=at,
            calendar=get_state().calendar,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    result["lot_size"] = await _lot(key)
    return result


@router.post("/simulator/replay", summary="A strategy's P&L through the rest of a past day")
async def simulator_replay(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    key = _underlying(str(payload.get("underlying") or "NIFTY"), simulator=True)
    on, at = _when(str(payload.get("day") or ""), str(payload.get("time") or "09:30"))
    try:
        legs = [Leg.from_dict(leg) for leg in payload.get("legs") or []]
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"bad strategy: {exc}") from None
    if not legs:
        raise HTTPException(400, "add at least one leg")
    lot = await _lot(key)
    try:
        if payload.get("source") == "ticks":
            return await asyncio.to_thread(tick_simulator.replay, _ticks(), underlying=key, day=on, at=at, legs=legs,
                                           lot_size=lot, expiry=payload.get("expiry"))
        return await asyncio.to_thread(
            simulator.replay, history_store(), underlying=key, series=str(payload.get("series") or "WEEK"),
            day=on, at=at, legs=legs, lot_size=lot,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None


__all__ = ["router"]
