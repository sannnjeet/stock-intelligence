"""Market -> Backtest: baskets of strategies replayed over past days (``/api/backtest``).

* ``/backtest/baskets`` and ``/backtest/settings`` - the account's own saved
  baskets (strategies, notes) and settings (lot sizes fixed or by date,
  default slippage, how the overall MTM is checked). Private to each account.
* ``/backtest/run-basket`` - runs the chosen strategies over one date range
  (and India VIX range), each with the account's settings, and adds them up.
  ``/backtest/start`` runs one strategy given in full.

A run over years reads thousands of days of minute prices - a minute or
more - which is longer than the public link lets one request take. So a run
is a job that answers at once; ``GET /backtest/job/{id}`` reports how many
days are done and, at the end, the result; ``POST /backtest/job/{id}/stop``
stops it. One run at a time.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.backtest import engine
from backend.backtest.baskets import CRUDE_BARRELS, BasketError, BasketRepository, strategy_spec
from backend.market_data.dhan_history import probe_answer
from backend.market_data.dhan_instruments import instruments
from backend.market_data.history_store import history_store

router = APIRouter()

#: job id -> {status, done, total, result, error, stop, started, user}
JOBS: dict[str, dict[str, Any]] = {}
KEEP_JOBS = 10
_LOCK = threading.Lock()


def _repo(user: CurrentUser) -> BasketRepository:
    return BasketRepository(get_state().db, user.id)


async def _today_lots() -> dict[str, int]:
    found = await instruments()
    return {"NIFTY": found.lot_size("NIFTY"), "SENSEX": found.lot_size("SENSEX"), "CRUDEOIL": CRUDE_BARRELS}


@router.get("/backtest/range", summary="Which days a backtest can cover, and today's lot size")
async def backtest_range(underlying: str = Query("NIFTY"), series: str = Query("WEEK")) -> dict[str, Any]:
    key = underlying.strip().upper()
    if key not in engine.UNDERLYINGS or series not in engine.SERIES:
        raise HTTPException(400, f"the backtest covers {', '.join(engine.UNDERLYINGS)}, WEEK or MONTH")
    days = await asyncio.to_thread(history_store().option_days_available, key, series)
    return {"underlying": key, "series": series, "days": len(days),
            "first": days[0] if days else None, "last": days[-1] if days else None,
            "lot_size": (await instruments()).lot_size(key)}


@router.get("/backtest/coverage", summary="Stored history per underlying, for the page's notes")
async def backtest_coverage() -> dict[str, Any]:
    store = history_store()
    out = {}
    for index in engine.UNDERLYINGS:
        series = engine.ONLY_SERIES.get(index, "WEEK")
        days = await asyncio.to_thread(store.option_days_available, index, series)
        out[index] = {"first": days[0] if days else None, "last": days[-1] if days else None, "days": len(days),
                      "dhan_said": await asyncio.to_thread(probe_answer, store, index)}
    return {"indices": out, "today_lots": await _today_lots()}


# --------------------------------------------------------------------------- #
# baskets and settings
# --------------------------------------------------------------------------- #

@router.get("/backtest/baskets", summary="Your saved baskets of strategies (options or crude)")
def baskets_list(kind: str = Query("options"), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    try:
        return {"baskets": _repo(user).list(kind)}
    except BasketError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/backtest/baskets", summary="A new basket")
def baskets_create(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    try:
        return _repo(user).create(str(payload.get("name", "")), payload.get("strategies") or [],
                                  kind=str(payload.get("kind") or "options"))
    except BasketError as exc:
        raise HTTPException(400, str(exc)) from None


@router.put("/backtest/baskets/{basket_id}", summary="Rename a basket, change its notes or strategies")
def baskets_update(basket_id: int, payload: dict[str, Any] = Body(...),
                   user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    try:
        updated = _repo(user).update(basket_id, name=payload.get("name"), notes=payload.get("notes"),
                                     strategies=payload.get("strategies"))
    except BasketError as exc:
        raise HTTPException(400, str(exc)) from None
    if updated is None:
        raise HTTPException(404, "no such basket")
    return updated


@router.delete("/backtest/baskets/{basket_id}", summary="Remove a basket")
def baskets_delete(basket_id: int, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if not _repo(user).delete(basket_id):
        raise HTTPException(404, "no such basket")
    return {"deleted": basket_id}


@router.get("/backtest/settings", summary="Your backtest settings")
async def settings_get(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    return _repo(user).settings(await _today_lots())


@router.put("/backtest/settings", summary="Save your backtest settings")
def settings_put(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    try:
        return _repo(user).save_settings(payload)
    except BasketError as exc:
        raise HTTPException(400, str(exc)) from None


# --------------------------------------------------------------------------- #
# running
# --------------------------------------------------------------------------- #

def _start_job(user_id: int, work: Callable[[Callable[[int, int], bool]], Any]) -> dict[str, Any]:
    with _LOCK:
        if any(job["status"] == "running" for job in JOBS.values()):
            raise HTTPException(409, "a backtest is already running - wait for it to finish, or stop it")
        for old in sorted(JOBS, key=lambda k: JOBS[k]["started"])[:-KEEP_JOBS + 1 or None]:
            if JOBS[old]["status"] != "running":
                JOBS.pop(old)
        job_id = secrets.token_hex(6)
        job = JOBS[job_id] = {"status": "running", "done": 0, "total": None, "result": None, "error": None,
                              "stop": False, "started": time.time(), "finished": None, "user": user_id}

    def progress(done: int, total: int) -> bool:
        job["done"], job["total"] = done, total
        return job["stop"]

    def body() -> None:
        try:
            job["result"] = work(progress)
            job["status"] = "done"
        except engine.Cancelled:
            job["status"] = "stopped"
        except Exception as exc:  # noqa: BLE001 - reported to the page, not swallowed
            job["status"], job["error"] = "error", f"{type(exc).__name__}: {exc}"
        job["finished"] = time.time()

    threading.Thread(target=body, name=f"backtest-{job_id}", daemon=True).start()
    return {"job": job_id}


@router.post("/backtest/start", summary="Run one strategy given in full; answers at once with a job id")
async def backtest_start(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    try:
        spec = engine.Spec.from_dict(payload)
    except engine.SpecError as exc:
        raise HTTPException(400, str(exc)) from None
    calendar = getattr(get_state(), "calendar", None)
    return _start_job(user.id, lambda progress: engine.run(history_store(), spec, calendar, progress=progress))


@router.post("/backtest/run-basket", summary="Run the chosen strategies over one date range, added up")
async def backtest_run_basket(payload: dict[str, Any] = Body(...),
                              user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    strategies = payload.get("strategies") or []
    if not isinstance(strategies, list) or not strategies:
        raise HTTPException(400, "choose at least one strategy to run")
    settings = _repo(user).settings(await _today_lots())
    specs = []
    for item in strategies:
        name = str(item.get("name") or item.get("id") or "strategy")
        try:
            spec = engine.Spec.from_dict(strategy_spec(item, settings, start=str(payload.get("start", "")),
                                                       end=str(payload.get("end", "")),
                                                       vix_min=payload.get("vix_min"), vix_max=payload.get("vix_max")))
        except engine.SpecError as exc:
            raise HTTPException(400, f"{name}: {exc}") from None
        specs.append((str(item.get("id")), name, spec))
    calendar = getattr(get_state(), "calendar", None)
    return _start_job(user.id, lambda progress: engine.run_basket(history_store(), specs, calendar, progress=progress))


@router.get("/backtest/job/{job_id}", summary="A backtest's progress, and its result when done")
def backtest_job(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id:
        raise HTTPException(404, "no such backtest (the dashboard may have restarted) - run it again")
    return {key: job[key] for key in ("status", "done", "total", "error", "result")} | {
        "seconds": round((job["finished"] or time.time()) - job["started"], 1)}


@router.post("/backtest/job/{job_id}/stop", summary="Stop a running backtest")
def backtest_stop(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id:
        raise HTTPException(404, "no such backtest")
    job["stop"] = True
    return {"status": job["status"]}
