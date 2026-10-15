"""Market -> Backtest: baskets of strategies replayed over past days (``/api/backtest``).

* ``/backtest/baskets`` and ``/backtest/settings`` - the account's own saved
  baskets (strategies, notes) and settings (lot sizes fixed or by date,
  default slippage, how the overall MTM is checked). Private to each account.
* ``/backtest/run-basket`` - runs the chosen strategies over one date range
  (and India VIX range), each with the account's settings, and adds them up.
  ``/backtest/start`` runs one strategy given in full.
* ``/backtest/excel`` - a run's results (sent back by the page) as an Excel
  workbook laid out like StockMock's export (:mod:`backend.backtest.excel`).
* ``/backtest/template`` (with examples), ``/backtest/template/import`` (an
  Excel or CSV file of strategies, each checked as the backtest reads it) and
  ``/backtest/template/export`` (a basket's strategies) - many strategies at
  once, in the template of :mod:`backend.backtest.template`.
* ``/backtest/sip`` and ``/backtest/returns`` - an ETF's or stock's SIP
  replayed, and its % change in each month and year, from its daily candles
  (:mod:`backend.backtest.investing`).

A run over years reads thousands of days of minute prices - a minute or
more - which is longer than the public link lets one request take. So a run
is a job that answers at once; ``GET /backtest/job/{id}`` reports how many
days are done and, at the end, the result; ``POST /backtest/job/{id}/stop``
stops it. One run at a time.

A run of more than :data:`LEAN_OVER` strategies (a basket of variations - up to
1,000) sends each strategy lean - its figures, months, years and weekdays, not
its trades or curve (a year of one strategy's trades is ~300 KB; a thousand
would not fit a page) - and keeps each one's full result in
``data/tmp/backtest-runs/<job>/`` for ``GET /backtest/job/{id}/strategy/{n}``,
when the page opens it.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import re
import secrets
import shutil
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.backtest import engine, excel, investing, pool, rules, template
from backend.backtest.baskets import (CRUDE_BARRELS, EQUITY_KINDS, MAX_BASKETS, MAX_STRATEGIES, BasketError, BasketRepository,
                                      rules_spec, strategy_spec)
from backend.config import paths
from backend.config.settings import get_settings
from backend.market_data import live
from backend.market_data.dhan_client import DhanError
from backend.market_data import next_expiry
from backend.market_data.dhan_history import probe_answer
from backend.market_data.equity_history import equity_key, fetch_daily, fetch_minutes
from backend.market_data.dhan_instruments import instruments
from backend.market_data.history_store import IST, history_store

router = APIRouter()

#: job id -> {status, stage, done, total, result, error, stop, started, user}
JOBS: dict[str, dict[str, Any]] = {}
KEEP_JOBS = 10
_LOCK = threading.Lock()
#: A run of more strategies than this is lean: each one's trades stay on the server until opened.
LEAN_OVER = 30
#: The lean runs whose full results are kept on disk (the latest ones).
KEEP_LEAN_RUNS = 2


def runs_dir() -> Path:
    return paths.DATA_DIR / "tmp" / "backtest-runs"


def _keep_full(job_id: str, index: int, item: dict[str, Any]) -> None:
    folder = runs_dir() / job_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{index}.json.gz").write_bytes(gzip.compress(json.dumps(item, separators=(",", ":")).encode("utf-8"), 6))


def _tidy_runs() -> None:
    """Only the latest :data:`KEEP_LEAN_RUNS` lean runs' full results stay on disk (and none of a run
    the dashboard no longer knows - after a restart)."""
    folder = runs_dir()
    if not folder.exists():
        return
    lean = sorted((job for job in JOBS.values() if job.get("lean")), key=lambda job: job["started"])
    keep = {job["id"] for job in lean[-KEEP_LEAN_RUNS:]} | {job["id"] for job in lean if job["status"] == "running"}
    for path in folder.iterdir():
        if path.name not in keep:
            shutil.rmtree(path, ignore_errors=True)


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


#: Chart timeframes: minutes per candle (0 = daily), and how many days of them one chart may show.
CHART_INTERVALS = {"1m": (1, 5), "5m": (5, 20), "15m": (15, 60), "1h": (60, 120), "1d": (0, 3660)}


def _bucket(rows: list[Any], minutes: int) -> list[dict[str, Any]]:
    """1-minute candles into N-minute ones, aligned to each session's 09:15."""
    out: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for row in rows:
        moment = datetime.fromtimestamp(int(row["ts"]), tz=IST)
        opened = moment.replace(hour=9, minute=15, second=0, microsecond=0)
        start = (moment.replace(hour=0, minute=0, second=0, microsecond=0) if minutes >= 24 * 60
                 else opened + timedelta(minutes=((moment - opened).total_seconds() // 60 // minutes) * minutes))
        if current is None or current["ts"] != int(start.timestamp()):
            current = {"ts": int(start.timestamp()), "open": row["open"], "high": row["high"], "low": row["low"],
                       "close": row["close"], "volume": row["volume"] or 0}
            out.append(current)
        else:
            current["high"] = max(current["high"], row["high"])
            current["low"] = min(current["low"], row["low"])
            current["close"] = row["close"]
            current["volume"] += row["volume"] or 0
    return out


@router.get("/backtest/candles", summary="An ETF's or stock's candles for its chart (1m to daily)")
async def backtest_candles(symbol: str = Query(..., max_length=25), interval: str = Query("5m"),
                           day: str | None = Query(None, description="intraday: the last day shown (YYYY-MM-DD)"),
                           days: int = Query(1, ge=1, le=3660)) -> dict[str, Any]:
    key = symbol.strip().upper()
    if interval not in CHART_INTERVALS:
        raise HTTPException(400, f"interval is one of {', '.join(CHART_INTERVALS)}")
    minutes, most = CHART_INTERVALS[interval]
    days = min(days, most)
    store = history_store()
    stored_key = equity_key(key)
    note = None
    try:
        last_day = date.fromisoformat(day) if day else None
    except ValueError:
        raise HTTPException(400, "day is YYYY-MM-DD") from None
    if minutes == 0:
        _, last = await asyncio.to_thread(store.candle_range, stored_key, "1d")
        if (not last or last < (date.today() - timedelta(days=1)).isoformat()) and live.configured():
            if (await instruments()).equity_id(key) is not None:
                try:
                    got = await fetch_daily(store, key)
                except DhanError as exc:
                    note = f"Dhan did not give the prices ({exc})"
                else:
                    if got.errors and not got.rows:
                        note = f"the prices could not be fetched ({'; '.join(got.errors)})"
        end = last_day or date.today()
        rows = await asyncio.to_thread(store.candles, stored_key, "1d", _midnight(end - timedelta(days=days)),
                                       _midnight(end + timedelta(days=1)))
        bars = [{"ts": int(r["ts"]), "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"],
                 "volume": r["volume"] or 0} for r in rows if r["close"] is not None]
        if not bars:
            # No daily candles stored (a stock fetched by a backtest has minutes only): days from its minutes.
            minutes_rows = await asyncio.to_thread(store.candles, stored_key, "1m", _midnight(end - timedelta(days=days)),
                                                   _midnight(end + timedelta(days=1)))
            bars = _bucket([r for r in minutes_rows if r["close"] is not None], 24 * 60)
            note = note or ("days built from the stored minutes" if bars else note)
    else:
        stored_days = await asyncio.to_thread(store.candle_days, stored_key)
        if not stored_days and live.configured():
            if (await instruments()).equity_id(key) is not None:
                try:
                    got = await fetch_minutes(store, key, date.today() - timedelta(days=365), date.today())
                except DhanError as exc:
                    note = f"Dhan did not give the prices ({exc})"
                else:
                    if got.errors and not got.rows:
                        note = f"the prices could not be fetched ({'; '.join(got.errors)})"
                stored_days = await asyncio.to_thread(store.candle_days, stored_key)
        upto = [d for d in stored_days if not last_day or d <= last_day.isoformat()]
        shown = upto[-days:]
        if not shown:
            return {"symbol": key, "interval": interval, "bars": [], "note": note or f"no {key} minutes stored"}
        rows = await asyncio.to_thread(store.candles, stored_key, "1m", _midnight(date.fromisoformat(shown[0])),
                                       _midnight(date.fromisoformat(shown[-1]) + timedelta(days=1)))
        rows = [r for r in rows if r["close"] is not None]
        bars = _bucket(rows, minutes) if minutes > 1 else [
            {"ts": int(r["ts"]), "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"],
             "volume": r["volume"] or 0} for r in rows]
    for bar in bars:
        moment = datetime.fromtimestamp(bar["ts"], tz=IST)
        bar["date"], bar["time"] = moment.strftime("%Y-%m-%d"), moment.strftime("%H:%M")
    return {"symbol": key, "interval": interval, "bars": bars[-3000:], "note": note}


def _midnight(day: date) -> int:
    return int(datetime.combine(day, datetime.min.time(), tzinfo=IST).timestamp())


@router.get("/backtest/coverage", summary="Stored history per underlying, for the page's notes")
async def backtest_coverage() -> dict[str, Any]:
    store = history_store()
    out = {}
    calendar = getattr(get_state(), "calendar", None)
    for index in engine.UNDERLYINGS:
        series = engine.ONLY_SERIES.get(index, "WEEK")
        days = await asyncio.to_thread(store.option_days_available, index, series)
        out[index] = {"first": days[0] if days else None, "last": days[-1] if days else None, "days": len(days),
                      "dhan_said": await asyncio.to_thread(probe_answer, store, index),
                      # The expiry days' next-expiry prices (STBT on an expiry day).
                      "next_expiry": await asyncio.to_thread(next_expiry.coverage, store, index, series, calendar)
                      if days else None}
    futures = {}
    for underlying, key in engine.FUTURES.items():
        first, last = await asyncio.to_thread(store.candle_range, key)
        option_days = out.get(underlying) or {}
        # Without futures minutes the options' underlying price stands in.
        futures[underlying] = ({"first": first, "last": last, "from_options": False} if first else
                               {"first": option_days.get("first"), "last": option_days.get("last"), "from_options": True})
    # The tick recorder's days (tick-by-tick backtests, the Simulator's second-by-second replay).
    from backend.backtest import tick_bars

    ticks = tick_bars.tick_store(store)
    recorded = {}
    for underlying in tick_bars.TICK_UNDERLYINGS:
        days = await asyncio.to_thread(tick_bars.recorded_days, ticks, underlying)
        recorded[underlying] = {"days": len(days), "first": days[0] if days else None, "last": days[-1] if days else None}
    return {"indices": out, "futures": futures, "today_lots": await _today_lots(), "ticks": recorded}


# --------------------------------------------------------------------------- #
# baskets and settings
# --------------------------------------------------------------------------- #

@router.get("/backtest/baskets", summary="Your saved baskets of strategies (options or crude)")
def baskets_list(kind: str = Query("options"), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    try:
        return {"baskets": _repo(user).list(kind), "max_strategies": MAX_STRATEGIES.get(kind), "max_baskets": MAX_BASKETS}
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

def _start_job(user_id: int, work: Callable[..., Any], **fields: Any) -> dict[str, Any]:
    """Run ``work(progress, stage)`` in a thread: ``progress(done, total)`` counts
    days (True back means stop), ``stage(text)`` says what it is doing first. With
    ``fields`` (kept on the job) it is ``work(progress, stage, job)``, to keep more there."""
    with _LOCK:
        # A background fetch (1-second prices) runs beside backtests; two of a kind do not.
        background = bool(fields.get("background"))
        if any(job["status"] == "running" and bool(job.get("background")) == background for job in JOBS.values()):
            raise HTTPException(409, "1-second prices are being fetched already - wait for that" if background
                                else "a backtest is already running - wait for it to finish, or stop it")
        for old in sorted(JOBS, key=lambda k: JOBS[k]["started"])[:-KEEP_JOBS + 1 or None]:
            if JOBS[old]["status"] != "running":
                JOBS.pop(old)
        job_id = secrets.token_hex(6)
        job = JOBS[job_id] = {"status": "running", "stage": None, "done": 0, "total": None, "result": None,
                              "error": None, "stop": False, "started": time.time(), "finished": None, "user": user_id,
                              "id": job_id, **fields}
        _tidy_runs()

    def progress(done: int, total: int) -> bool:
        job["done"], job["total"] = done, total
        return job["stop"]

    def stage(text: str | None) -> None:
        job["stage"] = text

    def body() -> None:
        try:
            job["result"] = work(progress, stage, job) if fields else work(progress, stage)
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
            if kind in EQUITY_KINDS and item.get("style") == "rules":
                spec = rules.RuleSpec.from_dict(rules_spec(item, settings, start=str(payload.get("start", "")),
                                                           end=str(payload.get("end", "")), kind=kind,
                                                           vix_min=payload.get("vix_min"), vix_max=payload.get("vix_max")))
            else:
                spec = engine.Spec.from_dict(strategy_spec(item, settings, start=str(payload.get("start", "")),
                                                           end=str(payload.get("end", "")), kind=kind,
                                                           vix_min=payload.get("vix_min"), vix_max=payload.get("vix_max"),
                                                           prices=str(payload.get("prices") or "minutes")))
        except engine.SpecError as exc:
            raise HTTPException(400, f"{name}: {exc}") from None
        specs.append((str(item.get("id")), name, spec))
    calendar = getattr(get_state(), "calendar", None)
    # A stock or ETF's minutes are fetched the first time (Dhan keeps 5 years; Upstox,
    # when Dhan is not there, from 2022) - in the dashboard's own event loop, so each
    # source's rate limits are shared.
    symbols: dict[str, int] = {}
    #: symbol -> what it needs: "1m" minutes (intraday, days held), "1d" daily candles (months, years)
    needs: dict[str, set[str]] = {}
    if kind in EQUITY_KINDS:
        found = await instruments()
        for _, name, spec in specs:
            # A rule-based strategy reads daily candles of each of its symbols.
            for symbol in (spec.symbols if isinstance(spec, rules.RuleSpec) else [spec.underlying]):
                security_id = found.equity_id(symbol)
                if security_id is None:
                    raise HTTPException(400, f"{name}: {symbol} is not an NSE stock or ETF in Dhan's list")
                symbols[symbol] = security_id
                needs.setdefault(symbol, set()).add(
                    "1d" if isinstance(spec, rules.RuleSpec) or spec.by_day else "1m")
    loop = asyncio.get_running_loop()
    workers = pool.workers_for(len(specs), get_settings().backtest.workers)
    lean = len(specs) > LEAN_OVER
    combiner = engine.Combiner([spec for _, _, spec in specs], per_strategy=not lean)

    def work(progress: Callable[[int, int], bool], stage: Callable[[str | None], None], job: dict[str, Any]) -> Any:
        notes = []
        if symbols and live.configured():
            start = min(spec.start for _, _, spec in specs)
            end = max(spec.end for _, _, spec in specs)
            for symbol in symbols:
                if "1d" in needs[symbol]:
                    stage(f"Fetching {symbol}'s daily prices")
                    try:
                        daily = asyncio.run_coroutine_threadsafe(fetch_daily(history_store(), symbol), loop).result()
                    except DhanError as exc:
                        notes.append(f"{symbol}: daily prices could not be fetched - {exc}")
                    else:
                        notes.extend(f"{symbol}: {error}" for error in daily.errors)
                if "1m" not in needs[symbol]:
                    continue
                stage(f"Fetching {symbol}'s minute prices")
                try:
                    fetched = asyncio.run_coroutine_threadsafe(
                        fetch_minutes(history_store(), symbol, start, end,
                                      progress=lambda done, total, symbol=symbol: stage(
                                          f"Fetching {symbol}'s minute prices ({done} of {total})")),
                        loop).result()
                except DhanError as exc:
                    notes.append(f"{symbol}: prices could not be fetched - {exc}")
                    continue
                if fetched.older_than_dhan_keeps:
                    notes.append(f"{symbol}: Dhan keeps minute prices from about {fetched.older_than_dhan_keeps}")
                if fetched.source == "Upstox" and start < date(2022, 1, 1):
                    notes.append(f"{symbol}: minute prices from Upstox start in January 2022")
                notes.extend(f"{symbol}: {error}" for error in fetched.errors)
        elif symbols:
            notes.append("No Dhan or Upstox token: only prices already stored are used.")
        stage(None)

        def on_start(index: int) -> None:
            job["running"] = sorted({*job["running"], index})

        def on_result(index: int, item: dict[str, Any]) -> None:
            # Each strategy's result is the page's to show at once (a big run's lean, its full one
            # kept on disk); the basket's total so far (the combiner already has this one) is
            # taken again at most every 2 seconds, and for the last one.
            job["running"] = [i for i in job["running"] if i != index]
            if lean:
                _keep_full(job["id"], index, item)
                item = {**item, "result": engine.slim(item["result"])}
            job["partial"].append({"index": index, **item})
            if time.time() - job["combined_at"] >= 2 or len(job["partial"]) == len(specs):
                job["combined"] = combiner.result()
                job["combined_n"], job["combined_at"] = len(job["partial"]), time.time()

        result = engine.run_basket(history_store(), specs, calendar, progress=progress, on_start=on_start,
                                   on_result=on_result, workers=workers, lean=lean, combiner=combiner)
        result["notes"] = notes
        return result

    return _start_job(user.id, work, partial=[], running=[], combined=None, combined_n=0, combined_at=0.0,
                      strategies_total=len(specs), workers=workers, lean=lean)


@router.post("/backtest/excel", summary="A run's results as an Excel workbook, laid out like StockMock's export")
async def backtest_excel(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> Response:
    if not isinstance(payload.get("results"), dict) or not payload["results"].get("strategies"):
        raise HTTPException(400, "run a backtest first - its results make the workbook")
    try:
        data = await asyncio.to_thread(excel.basket_workbook, payload)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(400, f"could not make the workbook: {type(exc).__name__}: {exc}") from None
    part = lambda value: re.sub(r"[^\w-]+", "_", str(value or ""))[:40]  # noqa: E731
    name = f"backtest-{part(payload.get('basket')) or 'basket'}-{part(payload.get('start'))}-{part(payload.get('end'))}.xlsx"
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------- #
# investing: a SIP, and the months' and years' returns
# --------------------------------------------------------------------------- #

async def _daily_prices(symbol: str) -> tuple[str, list[investing.Day], str, str | None]:
    """An ETF's or stock's days, fetched from Dhan first when they are missing or old."""
    key = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9&_.-]{0,24}", key):
        raise HTTPException(400, "give the stock or ETF's NSE symbol, like NIFTYBEES")
    store = history_store()
    note = None
    _, last = await asyncio.to_thread(store.candle_range, equity_key(key), "1d")
    if (not last or last < (date.today() - timedelta(days=1)).isoformat()) and live.configured():
        if (await instruments()).equity_id(key) is None:
            raise HTTPException(400, f"{key} is not an NSE stock or ETF in Dhan's list")
        try:
            got = await fetch_daily(store, key)
        except DhanError as exc:
            note = f"Dhan did not give the prices ({exc}) - only those already stored are used"
        else:
            if got.errors and not got.rows:
                note = f"the prices could not be fetched ({'; '.join(got.errors)}) - only those already stored are used"
    days, source = await asyncio.to_thread(investing.daily_candles, store, key)
    if not days:
        raise HTTPException(404, f"no {key} prices stored" + (
            "" if live.configured() else " - fetching them needs a Dhan or Upstox token (COMMANDS.txt, N1 / N6)"))
    return key, days, source, note


@router.get("/backtest/returns", summary="An ETF's or stock's % change in each month and year")
async def backtest_returns(symbol: str = Query(..., max_length=25)) -> dict[str, Any]:
    key, days, source, note = await _daily_prices(symbol)
    try:
        result = await asyncio.to_thread(investing.period_returns, days)
    except investing.InvestingError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"symbol": key, "name": (await instruments()).names.get(key, key), "source": source, "note": note, **result}


@router.post("/backtest/sip", summary="A SIP in an ETF or stock, replayed on its daily prices")
async def backtest_sip(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        amount = float(payload.get("amount") or 0)
        day_of_month = int(payload.get("day") or 1)
        step_up = float(payload.get("step_up_pct") or 0)
        start, end = date.fromisoformat(str(payload.get("start"))), date.fromisoformat(str(payload.get("end")))
    except (TypeError, ValueError):
        raise HTTPException(400, "amount, date of the month and step-up are numbers; start and end are YYYY-MM-DD") from None
    key, days, source, note = await _daily_prices(str(payload.get("symbol") or ""))
    try:
        result = await asyncio.to_thread(
            investing.sip, days, amount=amount, frequency=str(payload.get("frequency") or "month"),
            day_of_month=day_of_month, start=start, end=end, step_up_pct=step_up)
    except investing.InvestingError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"symbol": key, "name": (await instruments()).names.get(key, key), "source": source, "note": note, **result}


#: The largest strategies file taken.
TEMPLATE_MAX_BYTES = 5 * 1024 * 1024
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _template_kind(kind: str) -> str:
    if kind not in ("options", "crude"):
        raise HTTPException(400, "the template is for the Options and Crude tabs")
    return kind


def _download(data: bytes, name: str) -> Response:
    safe = re.sub(r"[^\w-]+", "_", name)[:60] or "strategies"
    return Response(content=data, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{safe}.xlsx"'})


@router.get("/backtest/template", summary="The strategies template (Excel), with an example of each feature")
async def backtest_template(kind: str = Query("options"),
                            guide: bool = Query(False, description="A .zip of the template and its guide (BACKTEST_TEMPLATE.md)"),
                            user: CurrentUser = Depends(current_user)) -> Response:
    kind = _template_kind(kind)
    data = await asyncio.to_thread(template.template_workbook, template.examples(kind), kind,
                                   "Crude Backtest strategies - template" if kind == "crude" else "Options Backtest strategies - template")
    if guide:
        packed = await asyncio.to_thread(template.bundle, data, kind)
        return Response(content=packed, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="backtest-template-{kind}.zip"'})
    return _download(data, f"backtest-template-{kind}")


@router.post("/backtest/template/import", summary="Strategies from an Excel or CSV template; each checked as the backtest reads it")
async def backtest_template_import(request: Request, kind: str = Query("options"),
                                   user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """The body is the file itself. Answers with the strategies (as the page saves them) and,
    per row, what was read, what was left out, or why the row could not be used."""
    kind = _template_kind(kind)
    data = await request.body()
    if not data:
        raise HTTPException(400, "choose the strategies file (Excel .xlsx or .csv)")
    if len(data) > TEMPLATE_MAX_BYTES:
        raise HTTPException(413, "that file is too large for a strategies template")
    try:
        found = await asyncio.to_thread(template.import_strategies, data, kind)
    except (template.TemplateError, ValueError, KeyError, IndexError) as exc:
        raise HTTPException(400, f"could not read the file: {exc}") from None
    # Each strategy as the backtest would read it: a row it would refuse is reported, not imported.
    settings = _repo(user).settings(await _today_lots())
    strategies, report = [], {(item["row"], item["name"]): item for item in found["report"]}
    rows = [item for item in found["report"] if "error" not in item]
    for item, strategy in zip(rows, found["strategies"]):
        try:
            engine.Spec.from_dict(strategy_spec(strategy, settings, start="2025-01-01", end="2025-01-31", kind=kind))
        except engine.SpecError as exc:
            report[(item["row"], item["name"])] = {"row": item["row"], "name": item["name"], "error": str(exc)}
            continue
        strategies.append(strategy)
    return {"strategies": strategies, "report": sorted(report.values(), key=lambda r: r["row"])}


@router.post("/backtest/template/export", summary="A basket's strategies in the template (Excel)")
async def backtest_template_export(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> Response:
    kind = _template_kind(str(payload.get("kind") or "options"))
    strategies = [s for s in payload.get("strategies") or [] if isinstance(s, dict)]
    if not strategies:
        raise HTTPException(400, "no strategies to export")
    name = str(payload.get("basket") or "basket")
    try:
        data = await asyncio.to_thread(template.template_workbook, strategies, kind, f"{name} - strategies")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"could not write the template: {type(exc).__name__}: {exc}") from None
    return _download(data, f"strategies-{name}")


#: The largest StockMock export taken (a 5-year basket is about 4 MB).
STOCKMOCK_MAX_BYTES = 25 * 1024 * 1024


@router.post("/backtest/stockmock-check", summary="Replay a StockMock export's legs against the stored minutes")
async def stockmock_check(request: Request, strategy: int = Query(1, ge=1, le=50),
                          user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """The body is StockMock's Excel export itself. Answers at once with a job id
    (the replay takes a minute or two); the job's result says, for each reading of
    the rules, how often it agrees with StockMock (backend/backtest/stockmock_check.py)."""
    from backend.backtest import stockmock_check as smc

    if int(request.headers.get("content-length") or 0) > STOCKMOCK_MAX_BYTES:
        raise HTTPException(413, "that file is too large for a StockMock export")
    data = await request.body()
    if not data:
        raise HTTPException(400, "choose StockMock's Excel export (Basket -> Export -> Excel)")
    if len(data) > STOCKMOCK_MAX_BYTES:
        raise HTTPException(413, "that file is too large for a StockMock export")
    try:
        export = await asyncio.to_thread(smc.parse_export, io.BytesIO(data), strategy)
    except smc.NotAnExport as exc:
        raise HTTPException(400, str(exc)) from None
    except (ValueError, IndexError, KeyError) as exc:
        raise HTTPException(400, f"could not read it as a StockMock export ({type(exc).__name__})") from None
    if not export.legs:
        raise HTTPException(400, f"no trades for #S-{strategy} in this file")
    summary = {
        "strategy": strategy, "underlying": export.underlying, "series": export.flag, "legs": len(export.legs),
        "days": len({leg.day for leg in export.legs}), "entry": export.entry_time.strftime("%H:%M"),
        "exit": export.exit_time.strftime("%H:%M"), "sl_pct": export.sl_pct, "wait_pct": export.wait_pct,
        "slippage_pct": export.slippage_pct,
    }

    def work(progress: Callable[[int, int], bool], stage: Callable[[str | None], None]) -> Any:
        stage(f"Replaying StockMock's {len(export.legs):,} legs against the stored minutes")
        return {"kind": "stockmock-check", "summary": summary, **smc.check(history_store(), export)}

    return _start_job(user.id, work)


@router.post("/backtest/settle-seconds", summary="Fetch 1-second prices (ICICI Breeze) of the minutes a run could not settle")
async def settle_seconds(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """The minutes that reached both a stop-loss and a target and had no 1-second prices kept: each one's
    1-second candles from Breeze (one request a minute, within its limits), kept for every later run."""
    from backend.backtest import seconds
    from backend.market_data import breeze_client

    raw = payload.get("minutes")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(400, "no minutes to fetch")
    if len(raw) > 5000:
        raise HTTPException(400, "at most 5,000 minutes at a time")
    minutes = []
    for item in raw:
        try:
            minutes.append({"underlying": str(item["underlying"]).upper(), "expiry": date.fromisoformat(str(item["expiry"])).isoformat(),
                            "strike": float(item["strike"]), "type": str(item["type"]).upper(), "minute": int(item["minute"])})
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "each minute needs underlying, expiry, strike, type and minute") from None
    if any(m["type"] not in ("CE", "PE") for m in minutes):
        raise HTTPException(400, "type is CE or PE")
    api_key, session = breeze_client.keys()
    if not api_key or not session:
        raise HTTPException(409, "ICICI Breeze is not set up: ICICI_BREEZE_API_KEY and today's ICICI_BREEZE_SESSION in "
                                 ".env on the server (run.py --breeze-check says how)")
    todo = await asyncio.to_thread(seconds.missing, history_store(), minutes)
    if not todo:
        return {"job": None, "note": "every one of these minutes is kept already (or is of an underlying Breeze does not have)"}

    def work(progress: Callable[[int, int], bool], stage: Callable[[str | None], None], job: dict[str, Any]) -> Any:
        stage(f"Fetching 1-second prices of {len(todo):,} minutes from Breeze "
              f"(about {max(1, round(len(todo) / seconds.PER_MINUTE))} minutes)")
        report = asyncio.run(seconds.fetch(history_store(), todo, progress=progress))
        stage(None)
        return {"kind": "seconds", "minutes": len(todo), **report}

    return _start_job(user.id, work, background=True)


@router.get("/backtest/job/{job_id}", summary="A backtest's progress, and its result when done")
def backtest_job(job_id: str, since: int | None = Query(None, ge=0, description="Strategies already received"),
                 combined: int | None = Query(None, ge=0, description="Strategies in the basket total already received"),
                 user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """With ``since`` (a basket run): the strategies finished since then, each once, and the
    basket's total so far when it has changed - so a page shows each result as it ends while
    the rest wait; the final result then leaves out the strategies already sent."""
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id:
        raise HTTPException(404, "no such backtest (the dashboard may have restarted) - run it again")
    out = {key: job[key] for key in ("status", "stage", "done", "total", "error")} | {
        "seconds": round((job["finished"] or time.time()) - job["started"], 1)}
    result = job["result"]
    if since is not None and "partial" in job:
        finished = list(job["partial"])
        out |= {"strategies": finished[since:], "finished": len(finished), "strategies_total": job["strategies_total"],
                "running": list(job["running"]), "workers": job["workers"]}
        kept = job["combined"]
        if kept is not None and job["status"] == "running" and job["combined_n"] != combined:
            # The latest 400 days are all the page lists while the run goes on.
            out["combined"] = {**kept, "days": kept["days"][:400], "days_total": len(kept["days"])}
            out["combined_n"] = job["combined_n"]
        if isinstance(result, dict):
            result = {key: value for key, value in result.items() if key != "strategies"}
    return out | {"result": result}


@router.get("/backtest/job/{job_id}/strategy/{index}", summary="One strategy's full result from a big (lean) run")
def backtest_job_strategy(job_id: str, index: int, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """Its trades and curve as well - what a lean run left out (:data:`LEAN_OVER`)."""
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id or not re.fullmatch(r"[0-9a-f]{12}", job_id):
        raise HTTPException(404, "no such backtest (the dashboard may have restarted) - run it again")
    file = runs_dir() / job_id / f"{int(index)}.json.gz"
    if not file.exists():
        raise HTTPException(404, "this strategy's trades are no longer kept (only the latest big runs' are) - run it again")
    return json.loads(gzip.decompress(file.read_bytes()))


@router.post("/backtest/job/{job_id}/stop", summary="Stop a running backtest")
def backtest_stop(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None or job["user"] != user.id:
        raise HTTPException(404, "no such backtest")
    job["stop"] = True
    return {"status": job["status"]}
