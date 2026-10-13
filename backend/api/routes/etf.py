"""The ETFs tab (``/api/etf``): the screener, one ETF's analysis and its AI report.

``GET /etf/screener`` - every NSE ETF's line (price, NAV, premium / discount, returns,
momentum, distance from the 52-week high, traded value); ``POST /etf/fetch-prices`` - a
background job fetching the daily candles the screener lacks; ``GET /etf/{symbol}`` - one
ETF; ``POST /etf/{symbol}/report`` - the AI's view of it (a background job). See
:mod:`backend.analysis.etf` and :mod:`backend.analysis.etf_service`.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from backend.ai import llm, workers
from backend.analysis import etf, etf_service, research
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.config.settings import get_settings
from backend.market_data import live
from backend.market_data.history_store import history_store
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_ist, now_utc, to_db

router = APIRouter()
logger = get_logger(__name__)

#: Background jobs: fetching the ETFs' prices, writing a report. id -> progress and result.
ETF_JOBS: dict[str, dict[str, Any]] = {}
_TASKS: set[asyncio.Task] = set()
KEEP_JOBS = 20


def _start(kind: str, symbol: str | None, user_id: int, work: Any) -> str:
    for old in sorted(ETF_JOBS, key=lambda k: ETF_JOBS[k]["started"])[:-KEEP_JOBS]:
        if ETF_JOBS[old]["status"] != "running":
            ETF_JOBS.pop(old)
    job_id = secrets.token_hex(6)
    job = ETF_JOBS[job_id] = {"kind": kind, "symbol": symbol, "user": user_id, "status": "running", "stage": "Starting",
                              "started": time.time(), "finished": None, "result": None, "error": None}
    task = asyncio.create_task(work(job))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return job_id


def _running(kind: str, symbol: str | None = None) -> str | None:
    return next((k for k, j in ETF_JOBS.items() if j["status"] == "running" and j["kind"] == kind
                 and (symbol is None or j["symbol"] == symbol)), None)


@router.get("/etf/screener", summary="Every NSE ETF: price, NAV, premium / discount, returns, momentum, liquidity")
async def etf_screener(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    data = await etf_service.screener(get_state().db, get_settings())
    data["prices_job"] = _running("prices")
    data["can_fetch"] = live.configured()
    return data


@router.post("/etf/fetch-prices", summary="Fetch the daily candles of the ETFs that have none (a background job)")
async def etf_fetch_prices(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if not live.configured():
        raise HTTPException(409, "fetching prices needs a Dhan token or an Upstox analytics token in .env")
    running = _running("prices")
    if running:
        return {"job": running}
    missing = await etf_service.missing_prices()
    if not missing:
        return {"job": None, "symbols": 0}

    async def work(job: dict[str, Any]) -> None:
        def progress(i: int, total: int, symbol: str) -> None:
            job["stage"] = f"{i} of {total} ETFs fetched - now {symbol}"

        try:
            job["result"] = await etf_service.fetch_prices(missing, progress=progress)
            job["status"] = "done"
        except Exception as exc:  # noqa: BLE001 - reported to the page, and logged
            logger.exception("ETF prices fetch failed")
            job["status"], job["error"] = "error", f"{type(exc).__name__}: {exc}"
        finally:
            job["finished"] = time.time()

    return {"job": _start("prices", None, user.id, work), "symbols": len(missing)}


@router.get("/etf/jobs/{job_id}", summary="An ETF job's progress, and its result when done")
def etf_job(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = ETF_JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job (the dashboard may have restarted)")
    return {k: job[k] for k in ("kind", "symbol", "status", "stage", "result", "error")} | {
        "seconds": round((job["finished"] or time.time()) - job["started"])}


# --------------------------------------------------------------------------- #
# reports
# --------------------------------------------------------------------------- #

def _latest_report(db: Any, symbol: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM etf_reports WHERE symbol = ? ORDER BY id DESC LIMIT 1", [symbol])
    if row is None:
        return None
    return {"id": row["id"], "symbol": row["symbol"], "created_at": row["created_at"], "by": row["by_ai"],
            "model": row["model"], "report": json.loads(row["report_json"]), "note": row["note"]}


def _reports_today(db: Any) -> int:
    since = datetime.combine(now_ist().date(), datetime.min.time(), tzinfo=now_ist().tzinfo)
    return int(db.scalar("SELECT COUNT(*) FROM etf_reports WHERE created_at >= ?", [to_db(since)]) or 0)


def _writer(config: Any) -> str | None:
    available = workers.available(config.ai)
    return available[0].label if available else None


@router.get("/etf/{symbol}", summary="One ETF: price against NAV, tracking, liquidity, returns, its kind's others")
async def etf_analysis(symbol: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from backend.api.routes.stock_analysis import fresh_prices

    if not symbol.strip() or len(symbol) > 25:
        raise HTTPException(400, "give an ETF's NSE symbol")
    settings, db = get_settings(), get_state().db
    try:
        data = await etf_service.analysis(db, settings, symbol, fresh=fresh_prices)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    key = data["etf"]["symbol"]
    data["report"] = await asyncio.to_thread(_latest_report, db, key)
    data["running_job"] = _running("report", key)
    data["writer"] = _writer(settings)
    data["reports_today"] = await asyncio.to_thread(_reports_today, db)
    data["reports_per_day"] = settings.etf.reports_per_day
    return data


def brief(data: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """What the AI reads about one ETF."""
    figures = data["figures"]
    price = figures.get("close")
    return {
        "etf": data["etf"], "as_of": figures.get("as_of"), "nav": data["nav"],
        "premium": {"at_last_close": data["premium"]["close"], "now": data["premium"]["live"],
                    "summary_of_days_kept": data["premium"]["summary"],
                    "last_20_days": [{k: h[k] for k in ("date", "close", "nav", "premium_pct")}
                                     for h in data["premium"]["history"][-20:]]},
        "tracking": data["tracking"] or data["tracking_note"],
        "liquidity": data["liquidity"],
        "figures": {k: v for k, v in figures.items() if k not in ("available",)},
        "levels": research.swing_levels(rows[-252:], price) if price and len(rows) > 20 else None,
        "daily_candles_30d": [[b["date"], b["open"], b["high"], b["low"], b["close"], int(b["volume"])] for b in rows[-30:]],
        "live_today": data["live"], "market_open": data["market_open"],
        "same_kind_most_traded": data["peers"],
    }


@router.post("/etf/{symbol}/report", summary="The AI's view of one ETF (a background job)")
async def etf_report(symbol: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from backend.api.routes.assistant import _post
    from backend.analysis import research_team

    settings, db = get_settings(), get_state().db
    key = symbol.strip().upper()
    order = workers.available(settings.ai)
    if not order:
        raise HTTPException(409, "No AI key: put GEMINI_API_KEY in .env on the server (free at aistudio.google.com/app/apikey)")
    if _running("report", key):
        raise HTTPException(409, f"a report on {key} is being written - wait for it")
    written = await asyncio.to_thread(_reports_today, db)
    if written >= settings.etf.reports_per_day:
        raise HTTPException(429, f"{written} ETF reports written today already - the limit is "
                                 f"{settings.etf.reports_per_day} (etf.reports_per_day in config.yaml)")

    async def work(job: dict[str, Any]) -> None:
        from backend.api.routes.stock_analysis import fresh_prices

        try:
            job["stage"] = "Reading its prices, NAVs and the other ETFs of its kind"
            data = await etf_service.analysis(db, settings, key, fresh=fresh_prices)
            rows = await asyncio.to_thread(etf.bars, history_store(), key)
            text = json.dumps(brief(data, rows), default=str, separators=(",", ":"))
            why_not: list[str] = []
            answer = None
            for worker in order:
                room = worker.max_input_tokens - research_team.tokens(etf.REPORT_SYSTEM) - 1500
                if research_team.tokens(text) > room:
                    why_not.append(f"{worker.label}: the brief is too large for its free tier")
                    continue
                job["stage"] = f"{worker.label} is writing it - a minute or so"
                try:
                    answer = await workers.ask(worker, system=etf.REPORT_SYSTEM, text=text, schema=etf.REPORT_SCHEMA,
                                               documents=[], config=settings.ai, gemini_post=_post)
                    break
                except llm.AIError as exc:
                    why_not.append(f"{worker.label}: {exc}")
            if answer is None:
                raise llm.AIError("; ".join(why_not))
            known = {p["symbol"] for p in data["peers"]}
            report = etf.normalise(answer.data, known)
            note = " ".join(filter(None, [f"Written by {answer.model} because {'; '.join(why_not)}." if why_not else None,
                                          answer.note]))
            label = next(w.label for w in order if w.name == answer.by) if any(w.name == answer.by for w in order) else answer.by
            await asyncio.to_thread(db.insert, "etf_reports", {
                "symbol": key, "created_at": to_db(now_utc()), "user_id": user.id, "by_ai": label, "model": answer.model,
                "report_json": json.dumps(report), "note": note or None})
            job["result"] = await asyncio.to_thread(_latest_report, db, key)
            job["status"] = "done"
        except llm.AIError as exc:
            job["status"], job["error"] = "error", f"The AI could not write it: {exc}"
        except LookupError as exc:
            job["status"], job["error"] = "error", str(exc)
        except Exception as exc:  # noqa: BLE001 - reported to the page, and logged
            logger.exception("ETF report for %s failed", key)
            job["status"], job["error"] = "error", f"{type(exc).__name__}: {exc}"
        finally:
            job["stage"], job["finished"] = None, time.time()

    return {"job": _start("report", key, user.id, work)}


__all__ = ["router", "brief"]
