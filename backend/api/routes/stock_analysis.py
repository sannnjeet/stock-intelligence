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
import base64
import binascii
import json
import secrets
import time
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query

import httpx

from backend.ai import llm, workers
from backend.analysis import company, research, research_team, stock, stock_ai
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.config.settings import get_settings
from backend.market_data import live, live_session, upstox_client, upstox_history
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_instruments import instruments
from backend.market_data.equity_history import equity_key, fetch_daily
from backend.market_data.history_store import history_store
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_ist

router = APIRouter()
logger = get_logger(__name__)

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
    from backend.api.routes.assistant import _post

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
    settings = get_settings()
    view = await stock_ai.ask(analysis, config=settings.assistant, ai_config=settings.ai, post=_post)
    if view.get("by") != "ai":
        return {**view, "cached": False}
    view["sent_to"] = "Anthropic" if view.get("ai") == "claude" else "Google"
    view["sent"] = ("the stock's name, sector, price figures and the headlines of its last week's news, filings "
                    "and brokers' calls - public market information only")
    await asyncio.to_thread(stock_ai.keep, db, key_symbol, day, print_, view)
    return {**view, "cached": False}


# --------------------------------------------------------------------------- #
# the analyst report (Claude, else Gemini) - written in the background
# --------------------------------------------------------------------------- #

#: Reports being written: job id -> its progress and, when done, the report. A report takes a
#: minute or more - longer than the public link waits for one answer - so the page asks again.
RESEARCH_JOBS: dict[str, dict[str, Any]] = {}
_TASKS: set[asyncio.Task] = set()
KEEP_JOBS = 20


def _documents(payload: dict[str, Any]) -> tuple[list[llm.Document], list[dict[str, Any]]]:
    """The attached files: PDFs or plain text, within ai.max_documents / ai.max_document_mb."""
    config = get_settings().ai
    items = payload.get("documents") or []
    if not isinstance(items, list):
        raise HTTPException(400, "documents is a list")
    if len(items) > config.max_documents:
        raise HTTPException(400, f"at most {config.max_documents} documents a report (ai.max_documents)")
    documents, total = [], 0
    for item in items:
        name = str((item or {}).get("name") or "document")[:120]
        try:
            data = base64.b64decode(str(item.get("data") or ""), validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(400, f"{name} could not be read") from None
        if data[:5] == b"%PDF-":
            kind = "application/pdf"
        elif name.lower().endswith((".txt", ".md")):
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise HTTPException(400, f"{name} is not plain UTF-8 text") from None
            kind = "text/plain"
        else:
            raise HTTPException(400, f"{name}: only PDF or plain-text (.txt) files")
        total += len(data)
        documents.append(llm.Document(name=name, media_type=kind, data=data))
    if total > config.max_document_mb * 1024 * 1024:
        raise HTTPException(400, f"the documents are {total / 1048576:.1f} MB together - at most "
                                 f"{config.max_document_mb:g} MB (ai.max_document_mb)")
    return documents, [{"name": d.name, "type": d.media_type, "bytes": d.size} for d in documents]


async def _peers(db: Any, symbols: list[str], key: str | None, client: httpx.AsyncClient, fetch: int) -> list[dict[str, Any]]:
    """Sector peers' ratios: kept ones first, at most ``fetch`` asked of BharatStock."""
    rows: list[dict[str, Any]] = []
    for symbol in symbols:
        detail = await asyncio.to_thread(company.cached, db, symbol, "detail", stale_ok=True)
        if detail is None and key and fetch > 0:
            fetch -= 1
            try:
                detail = await company._bharatstock(client, key, f"/stocks/{symbol}")
                await asyncio.to_thread(company.keep, db, symbol, "detail", detail)
            except company.FundamentalsError as exc:
                if "limit" in str(exc):
                    fetch = 0
                continue
        row = research.peer_row(symbol, detail)
        if row:
            rows.append(row)
        if len(rows) >= 6:
            break
    return rows


async def _live_today(security_id: int, symbol: str, isin: str | None,
                      bars: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Today, live: the quote and today's 1-minute prices (the brief's ``live_today``), and the
    daily candles with today's so far - once the market has opened on a trading day."""
    if not live.configured():
        return None, bars
    now = now_ist()
    today = now.date()
    calendar = getattr(get_state(), "calendar", None)
    trading = calendar.is_trading_day(today) if calendar is not None else today.weekday() < 5
    market_open = bool(calendar is not None and calendar.is_market_open_at(now))
    started = trading and now.hour * 60 + now.minute >= 9 * 60 + 15
    volumes = [b["volume"] for b in bars[-20:] if b.get("volume")]
    average = sum(volumes) / len(volumes) if volumes else None
    try:
        quote = (await live_session.equity_quotes([{"id": security_id, "symbol": symbol, "isin": isin}])).get(security_id)
    except Exception as exc:  # noqa: BLE001 - the report goes on without it
        logger.info("analyst report: no live quote for %s (%s)", symbol, exc)
        quote = None
    minutes = None
    if started and isin and upstox_client.configured():
        from backend.market_data.upstox_client import UpstoxClient, UpstoxError

        try:
            async with UpstoxClient() as upstox:
                series = await upstox_history.candles(upstox, f"NSE_EQ|{isin}", "minutes", 1, today, today, today)
            minutes = research.intraday(series, avg_volume=average)
        except UpstoxError as exc:
            logger.info("analyst report: no minute prices for %s (%s)", symbol, exc)
    view = research.live_today(quote, minutes, at=now, market_open=market_open, avg_volume=average)
    return view, research.with_today(bars, quote, today) if started else bars


async def _write_report(job: dict[str, Any], symbol: str, documents: list[llm.Document],
                        listed: list[dict[str, Any]], user_id: int) -> None:
    from backend.api.routes.assistant import _post

    settings = get_settings()
    config, db = settings.ai, get_state().db
    try:
        job["stage"] = "Reading the prices"
        await fresh_prices(symbol)
        job["stage"] = "Reading the filings, news and price history"
        parts = await asyncio.to_thread(research.gather, db, history_store(), symbol, now=now_ist())
        job["stage"] = "Reading today's live price and minutes"
        stock_row = parts["analysis"]["stock"]
        live_view, bars = await _live_today(parts["security_id"], symbol, stock_row.get("isin"), parts["bars"])
        fundamentals, peers = None, []
        key = company.bharatstock_key()
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            if key:
                job["stage"] = "Reading the results, balance sheets and shareholding (BharatStock)"
                fundamentals = await company.fundamentals(db, symbol, key=key, client=client)
            job["stage"] = "Reading the sector peers' ratios"
            peers = await _peers(db, parts["peers"], key, client, config.peers_to_fetch)
        brief = research.brief(parts["analysis"], bars=bars, delivery=parts["delivery"], fundamentals=fundamentals,
                               peers=peers, filings=parts["filings"], news=parts["news"],
                               documents=[d["name"] for d in listed], live=live_view)
        if research_team.wanted(config, workers.available(config), documents):
            answer = await research_team.write(brief, documents, config=config, gemini_post=_post,
                                               progress=lambda text: job.__setitem__("stage", text))
            report = answer.data
        else:
            writer = llm.writer(config.provider, config.gemini_report_models, config.claude_model) or "The AI"
            job["stage"] = (f"{writer} is writing the report{' and reading the documents' if documents else ''} - "
                            "this takes a minute or two")
            answer = await llm.ask_json(
                system=research.SYSTEM, text=json.dumps(brief, default=str), schema=research.SCHEMA, documents=documents,
                provider=config.provider, claude_model=config.claude_model, effort=config.report_effort,
                max_tokens=config.report_max_tokens, timeout=config.timeout_seconds,
                gemini_models=config.gemini_report_models, gemini_max_tokens=config.gemini_report_max_tokens,
                gemini_timeout=config.timeout_seconds, post=_post, gemini_retries=config.gemini_retries)
            report = research.normalise(answer.data)
        row_id = await asyncio.to_thread(
            research.keep, db, symbol=symbol, user_id=user_id, by=answer.by, model=answer.model, report=report,
            documents=listed, usage=answer.usage, cost_usd=answer.cost_usd, note=answer.note,
            brief_print=research.fingerprint(brief))
        row = await asyncio.to_thread(db.query_one, "SELECT * FROM stock_research WHERE id = ?", [row_id])
        job["result"], job["status"] = research.view(row), "done"
    except llm.AIError as exc:
        job["status"], job["error"] = "error", f"The AI could not write it: {exc}"
    except Exception as exc:  # noqa: BLE001 - reported to the page, and logged
        logger.exception("analyst report for %s failed", symbol)
        job["status"], job["error"] = "error", f"{type(exc).__name__}: {exc}"
    finally:
        job["stage"], job["finished"] = None, time.time()


@router.post("/stock-analysis/{symbol}/research", summary="Write an analyst report (Claude, else Gemini); answers a job id")
async def research_start(symbol: str, payload: dict[str, Any] = Body(default_factory=dict),
                         user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    config, db = get_settings().ai, get_state().db
    try:
        found = await asyncio.to_thread(stock.find, db, symbol)
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    key = found["nse_symbol"].upper()
    if not workers.available(config):
        raise HTTPException(409, "No AI key: put GEMINI_API_KEY in .env on the server (free at aistudio.google.com/app/apikey)")
    if any(job["status"] == "running" and job["symbol"] == key for job in RESEARCH_JOBS.values()):
        raise HTTPException(409, f"a report on {key} is being written - wait for it")
    written = await asyncio.to_thread(research.reports_today, db, now=now_ist())
    if written >= config.reports_per_day:
        raise HTTPException(429, f"{written} reports written today already - the limit is {config.reports_per_day} "
                                 "(ai.reports_per_day in config.yaml)")
    documents, listed = _documents(payload)
    for old in sorted(RESEARCH_JOBS, key=lambda k: RESEARCH_JOBS[k]["started"])[:-KEEP_JOBS]:
        if RESEARCH_JOBS[old]["status"] != "running":
            RESEARCH_JOBS.pop(old)
    job_id = secrets.token_hex(6)
    job = RESEARCH_JOBS[job_id] = {"status": "running", "stage": "Starting", "symbol": key, "user": user.id,
                                   "started": time.time(), "finished": None, "result": None, "error": None}
    task = asyncio.create_task(_write_report(job, key, documents, listed, user.id))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {"job": job_id}


@router.get("/stock-analysis/research-jobs/{job_id}", summary="An analyst report's progress, and the report when done")
def research_job(job_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    job = RESEARCH_JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such report job (the dashboard may have restarted) - write it again")
    return {"status": job["status"], "stage": job["stage"], "error": job["error"], "result": job["result"],
            "seconds": round((job["finished"] or time.time()) - job["started"])}


@router.get("/stock-analysis/{symbol}/research", summary="The latest analyst report on a stock, and what writing one needs")
async def research_latest(symbol: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    config, db = get_settings().ai, get_state().db
    try:
        found = await asyncio.to_thread(stock.find, db, symbol)
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    key = found["nse_symbol"].upper()
    report = await asyncio.to_thread(research.latest, db, key)
    running = next((job_id for job_id, job in RESEARCH_JOBS.items() if job["status"] == "running" and job["symbol"] == key),
                   None)
    available = workers.available(config)
    team = research_team.wanted(config, available, [])
    writer = (f"a team - {', '.join(dict.fromkeys(w.label for w in available))}" if team
              else llm.writer(config.provider, config.gemini_report_models, config.claude_model)
              or (available[0].label if available else None))
    return {"report": report, "running_job": running, "ai": llm.configured(), "provider": config.provider,
            "writer": writer, "team_plan": research_team.plan(config) if team else None,
            # Which AIs could write, whether each has its key - the .env names, never a key.
            "workers": [{"name": w.name, "label": w.label, "set": w in available, "key_env": w.key_env,
                         "signup": w.signup} for w in workers.every(config)],
            "reports_today": await asyncio.to_thread(research.reports_today, db, now=now_ist()),
            "reports_per_day": config.reports_per_day, "max_documents": config.max_documents,
            "max_document_mb": config.max_document_mb}


__all__ = ["router"]
