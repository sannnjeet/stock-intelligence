"""Market -> Backtest: replay an options strategy over many past days (``/api/backtest``).

A run over years reads thousands of days of minute prices - a minute or
more - which is longer than the public link lets one request take. So a run
is a job: ``POST /backtest/start`` begins it in the background and answers at
once; ``GET /backtest/job/{id}`` reports how many days are done and, at the
end, the result; ``POST /backtest/job/{id}/stop`` stops it. One run at a time.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from backend.api.state import get_state
from backend.backtest import engine
from backend.market_data.dhan_instruments import instruments
from backend.market_data.history_store import history_store

router = APIRouter()

#: job id -> {status, done, total, result, error, stop, started}
JOBS: dict[str, dict[str, Any]] = {}
KEEP_JOBS = 10
_LOCK = threading.Lock()


@router.get("/backtest/range", summary="Which days a backtest can cover, and today's lot size")
async def backtest_range(underlying: str = Query("NIFTY"), series: str = Query("WEEK")) -> dict[str, Any]:
    key = underlying.strip().upper()
    if key not in engine.UNDERLYINGS or series not in engine.SERIES:
        raise HTTPException(400, f"the backtest covers {', '.join(engine.UNDERLYINGS)}, WEEK or MONTH")
    days = await asyncio.to_thread(history_store().option_days_available, key, series)
    return {"underlying": key, "series": series, "days": len(days),
            "first": days[0] if days else None, "last": days[-1] if days else None,
            "lot_size": (await instruments()).lot_size(key)}


def _work(job: dict[str, Any], spec: engine.Spec, calendar) -> None:
    def progress(done: int, total: int) -> bool:
        job["done"], job["total"] = done, total
        return job["stop"]

    try:
        job["result"] = engine.run(history_store(), spec, calendar, progress=progress)
        job["status"] = "done"
    except engine.Cancelled:
        job["status"] = "stopped"
    except Exception as exc:  # noqa: BLE001 - reported to the page, not swallowed
        job["status"], job["error"] = "error", f"{type(exc).__name__}: {exc}"
    job["finished"] = time.time()


@router.post("/backtest/start", summary="Start a backtest; answers at once with a job id")
async def backtest_start(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        spec = engine.Spec.from_dict(payload)
    except engine.SpecError as exc:
        raise HTTPException(400, str(exc)) from None
    with _LOCK:
        if any(job["status"] == "running" for job in JOBS.values()):
            raise HTTPException(409, "a backtest is already running - wait for it to finish, or stop it")
        for old in sorted(JOBS, key=lambda k: JOBS[k]["started"])[:-KEEP_JOBS + 1 or None]:
            if JOBS[old]["status"] != "running":
                JOBS.pop(old)
        job_id = secrets.token_hex(6)
        job = JOBS[job_id] = {"status": "running", "done": 0, "total": None, "result": None, "error": None,
                              "stop": False, "started": time.time(), "finished": None}
    calendar = getattr(get_state(), "calendar", None)
    threading.Thread(target=_work, args=(job, spec, calendar), name=f"backtest-{job_id}", daemon=True).start()
    return {"job": job_id}


@router.get("/backtest/job/{job_id}", summary="A backtest's progress, and its result when done")
def backtest_job(job_id: str) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such backtest (the dashboard may have restarted) - run it again")
    return {key: job[key] for key in ("status", "done", "total", "error", "result")} | {
        "seconds": round((job["finished"] or time.time()) - job["started"], 1)}


@router.post("/backtest/job/{job_id}/stop", summary="Stop a running backtest")
def backtest_stop(job_id: str) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such backtest")
    job["stop"] = True
    return {"status": job["status"]}
