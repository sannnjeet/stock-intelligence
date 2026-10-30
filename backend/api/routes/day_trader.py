"""Stock Analysis -> Day Trader (``/api/day-trader``): the Day Trader skill's rules on NSE prices.

``GET /day-trader/scan/daily`` - the setups on NSE's daily closes (no request);
``POST /day-trader/scan/orb`` - the opening-range breakouts so far (a background job,
``GET /day-trader/jobs/{id}``); ``GET /day-trader/stock/{symbol}`` - one stock's entry
timer, exit plan, size and risk check; ``GET /day-trader/stock/{symbol}/time-machine`` -
its plan replayed 10,000 times. Nothing here places an order. See
:mod:`backend.analysis.day_trader`.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from backend.analysis import day_trader as dt
from backend.analysis import day_trader_service as service
from backend.analysis import stock
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.utils.logging_setup import get_logger

router = APIRouter()
logger = get_logger(__name__)

JOBS: dict[str, dict[str, Any]] = {}
_TASKS: set[asyncio.Task] = set()
KEEP_JOBS = 10
#: The trade's own settings, read from the query (the limits are dt.DEFAULTS' names).
TRADE_KEYS = ("day", "stop", "stop_value", "target", "target_price", "entry", "entry_time", "or_minutes",
              "min_volume_x", "trades_today", "risk_today", "replays", "seed")


def _params(request: Request) -> dict[str, Any]:
    query = dict(request.query_params)
    params = {k: query[k] for k in TRADE_KEYS if query.get(k) not in (None, "")}
    params["limits"] = {k: query[k] for k in dt.DEFAULTS if query.get(k) not in (None, "")}
    try:
        dt.limits_of(params["limits"])
        for clock_key in ("no_entries_before", "no_entries_after", "flat_by", "entry_time"):
            value = params["limits"].get(clock_key) or params.get(clock_key)
            if value:
                dt.minutes_of(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "a limit or a time is not a number / not HH:MM") from None
    return params


def _stock(symbol: str) -> dict[str, Any]:
    try:
        return stock.find(get_state().db, symbol)
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None


@router.get("/day-trader/scan/daily", summary="Setups on NSE's daily closes: breakouts, flags, oversold")
async def scan_daily(universe: str = Query("nifty50"), min_price: float = Query(20.0, ge=0),
                     min_volume: float = Query(100000.0, ge=0),
                     user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if universe not in service.UNIVERSES:
        raise HTTPException(400, f"universe: one of {', '.join(service.UNIVERSES)}")
    return await asyncio.to_thread(service.daily_scan, get_state().db, universe, min_price=min_price,
                                   min_volume=min_volume)


@router.post("/day-trader/scan/orb", summary="Opening-range breakouts so far (a background job)")
async def scan_orb(universe: str = Query("nifty50"), day: str | None = Query(None),
                   user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if universe not in service.ORB_UNIVERSES:
        raise HTTPException(400, f"universe: one of {', '.join(service.ORB_UNIVERSES)}")
    running = next((k for k, j in JOBS.items() if j["status"] == "running" and j["universe"] == universe), None)
    if running:
        return {"job": running}
    try:
        service.session_day(day)
    except (dt.PlanError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from None
    for old in sorted(JOBS, key=lambda k: JOBS[k]["started"])[:-KEEP_JOBS]:
        if JOBS[old]["status"] != "running":
            JOBS.pop(old)
    job_id = secrets.token_hex(6)
    job = JOBS[job_id] = {"universe": universe, "status": "running", "stage": "Starting", "started": time.time(),
                          "finished": None, "result": None, "error": None}

    async def work() -> None:
        def progress(i: int, total: int, symbol: str) -> None:
            job["stage"] = f"{i} of {total} charts read - now {symbol}"

        try:
            job["result"] = await service.orb_scan(get_state().db, universe, day=day, progress=progress)
            job["status"] = "done"
        except dt.PlanError as exc:
            job["status"], job["error"] = "error", str(exc)
        except Exception as exc:  # noqa: BLE001 - reported to the page, and logged
            logger.exception("day trader: the opening-range scan failed")
            job["status"], job["error"] = "error", f"{type(exc).__name__}: {exc}"
        finally:
            job["finished"] = time.time()

    task = asyncio.create_task(work())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {"job": job_id}


@router.get("/day-trader/jobs/{job_id}", summary="An opening-range scan's progress, and its result when done")
def scan_job(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such scan (the dashboard may have restarted)")
    return {k: job[k] for k in ("universe", "status", "stage", "result", "error")} | {
        "seconds": round((job["finished"] or time.time()) - job["started"])}


@router.get("/day-trader/stock/{symbol}", summary="One stock: entry timer, exit plan, size and risk check")
async def stock_trade(symbol: str, request: Request, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    found = _stock(symbol)
    params = _params(request)
    try:
        out = await service.trade(found["nse_symbol"], params)
    except dt.PlanError as exc:
        raise HTTPException(400, str(exc)) from None
    out["name"] = found["company_name"]
    return out


@router.get("/day-trader/stock/{symbol}/time-machine", summary="The plan replayed 10,000 times, and its history")
async def stock_time_machine(symbol: str, request: Request,
                             user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    found = _stock(symbol)
    try:
        return await service.time_machine(found["nse_symbol"], _params(request))
    except dt.PlanError as exc:
        raise HTTPException(400, str(exc)) from None
