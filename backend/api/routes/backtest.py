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
from backend.backtest.baskets import CRUDE_BARRELS, EQUITY_KINDS, BasketError, BasketRepository, strategy_spec
from backend.market_data import dhan_client
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_history import probe_answer
from backend.market_data.equity_history import ensure_minutes, equity_key
from backend.market_data.dhan_instruments import instruments
from backend.market_data.history_store import history_store

router = APIRouter()

#: job id -> {status, stage, done, total, result, error, stop, started, user}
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


@router.get("/backtest/symbols", summary="NSE ETFs or stocks to backtest, by symbol or name")
async def backtest_symbols(kind: str = Query("etf"), q: str = Query("", max_length=40)) -> dict[str, Any]:
    found = await instruments()
    if kind not in EQUITY_KINDS:
        raise HTTPException(400, "symbols are for etf or stocks")
    etfs = set(found.etfs)
    pool = found.etfs if kind == "etf" else [s for s in found.names if s not in etfs]
    text = q.strip().upper()
    hits = [s for s in pool if not text or text in s or text in found.names.get(s, "").upper()]
    hits.sort(key=lambda s: (not s.startswith(text), s))
    store = history_store()
    out = []
    for symbol in hits[:30]:
        first, last = await asyncio.to_thread(store.candle_range, equity_key(symbol))
        out.append({"symbol": symbol, "name": found.names.get(symbol, symbol), "stored_from": first, "stored_to": last})
    return {"symbols": out}


@router.get("/backtest/coverage", summary="Stored history per underlying, for the page's notes")
async def backtest_coverage() -> dict[str, Any]:
    store = history_store()
    out = {}
    for index in engine.UNDERLYINGS:
        series = engine.ONLY_SERIES.get(index, "WEEK")
        days = await asyncio.to_thread(store.option_days_available, index, series)
        out[index] = {"first": days[0] if days else None, "last": days[-1] if days else None, "days": len(days),
                      "dhan_said": await asyncio.to_thread(probe_answer, store, index)}
    futures = {}
    for underlying, key in engine.FUTURES.items():
        first, last = await asyncio.to_thread(store.candle_range, key)
        option_days = out.get(underlying) or {}
        # Without futures minutes the options' underlying price stands in.
        futures[underlying] = ({"first": first, "last": last, "from_options": False} if first else
                               {"first": option_days.get("first"), "last": option_days.get("last"), "from_options": True})
    return {"indices": out, "futures": futures, "today_lots": await _today_lots()}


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

def _start_job(user_id: int, work: Callable[..., Any]) -> dict[str, Any]:
    """Run ``work(progress, stage)`` in a thread: ``progress(done, total)`` counts
    days (True back means stop), ``stage(text)`` says what it is doing first."""
    with _LOCK:
        if any(job["status"] == "running" for job in JOBS.values()):
            raise HTTPException(409, "a backtest is already running - wait for it to finish, or stop it")
        for old in sorted(JOBS, key=lambda k: JOBS[k]["started"])[:-KEEP_JOBS + 1 or None]:
            if JOBS[old]["status"] != "running":
                JOBS.pop(old)
        job_id = secrets.token_hex(6)
        job = JOBS[job_id] = {"status": "running", "stage": None, "done": 0, "total": None, "result": None,
                              "error": None, "stop": False, "started": time.time(), "finished": None, "user": user_id}

    def progress(done: int, total: int) -> bool:
        job["done"], job["total"] = done, total
        return job["stop"]

    def stage(text: str | None) -> None:
        job["stage"] = text

    def body() -> None:
        try:
            job["result"] = work(progress, stage)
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
    return _start_job(user.id, lambda progress, stage: engine.run(history_store(), spec, calendar, progress=progress))


@router.post("/backtest/run-basket", summary="Run the chosen strategies over one date range, added up")
async def backtest_run_basket(payload: dict[str, Any] = Body(...),
                              user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    strategies = payload.get("strategies") or []
    if not isinstance(strategies, list) or not strategies:
        raise HTTPException(400, "choose at least one strategy to run")
    kind = str(payload.get("kind") or "options")
    settings = _repo(user).settings(await _today_lots())
    specs = []
    for item in strategies:
        name = str(item.get("name") or item.get("id") or "strategy")
        try:
            spec = engine.Spec.from_dict(strategy_spec(item, settings, start=str(payload.get("start", "")),
                                                       end=str(payload.get("end", "")), kind=kind,
                                                       vix_min=payload.get("vix_min"), vix_max=payload.get("vix_max")))
        except engine.SpecError as exc:
            raise HTTPException(400, f"{name}: {exc}") from None
        specs.append((str(item.get("id")), name, spec))
    calendar = getattr(get_state(), "calendar", None)
    # A stock or ETF's minutes are fetched the first time (Dhan keeps 5 years) - in
    # the dashboard's own event loop, so Dhan's rate limits are shared.
    symbols: dict[str, int] = {}
    if kind in EQUITY_KINDS:
        found = await instruments()
        for _, name, spec in specs:
            security_id = found.equity_id(spec.underlying)
            if security_id is None:
                raise HTTPException(400, f"{name}: {spec.underlying} is not an NSE stock or ETF in Dhan's list")
            symbols[spec.underlying] = security_id
    loop = asyncio.get_running_loop()

    def work(progress: Callable[[int, int], bool], stage: Callable[[str | None], None]) -> Any:
        notes = []
        if symbols and dhan_client.configured():
            start = min(spec.start for _, _, spec in specs)
            end = max(spec.end for _, _, spec in specs)
            for symbol, security_id in symbols.items():
                stage(f"Fetching {symbol}'s minute prices from Dhan")
                try:
                    fetched = asyncio.run_coroutine_threadsafe(
                        ensure_minutes(history_store(), symbol, security_id, start, end,
                                       progress=lambda done, total, symbol=symbol: stage(
                                           f"Fetching {symbol}'s minute prices from Dhan ({done} of {total})")),
                        loop).result()
                except DhanError as exc:
                    notes.append(f"{symbol}: prices could not be fetched - {exc}")
                    continue
                if fetched.older_than_dhan_keeps:
                    notes.append(f"{symbol}: Dhan keeps minute prices from about {fetched.older_than_dhan_keeps}")
                notes.extend(f"{symbol}: {error}" for error in fetched.errors)
        elif symbols:
            notes.append("No Dhan token: only prices already stored are used.")
        stage(None)
        result = engine.run_basket(history_store(), specs, calendar, progress=progress)
        result["notes"] = notes
        return result

    return _start_job(user.id, work)


@router.get("/backtest/job/{job_id}", summary="A backtest's progress, and its result when done")
def backtest_job(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id:
        raise HTTPException(404, "no such backtest (the dashboard may have restarted) - run it again")
    return {key: job[key] for key in ("status", "stage", "done", "total", "error", "result")} | {
        "seconds": round((job["finished"] or time.time()) - job["started"], 1)}


@router.post("/backtest/job/{job_id}/stop", summary="Stop a running backtest")
def backtest_stop(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id:
        raise HTTPException(404, "no such backtest")
    job["stop"] = True
    return {"status": job["status"]}
