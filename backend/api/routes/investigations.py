"""Investigation routes (Phase 7).

``/api/investigations/{id}`` returns one investigation; ``?format=text`` gives
the spec's own layout (section 8). ``POST /api/investigations`` runs a new one
for a security or a movement alert.

Every payload carries ``conclusion_code`` alongside ``conclusion``, so a client
can branch on the outcome without parsing English - and the English it does
carry is drawn from a closed set of evidence-based phrasings that never claim
causation.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import PlainTextResponse

from backend.analysis import stock
from backend.api.state import get_state
from backend.database.repositories.market import DailyQuoteRepository
from backend.database.repositories.investigations import InvestigationRepository
from backend.database.repositories.securities import SecurityRepository
from backend.investigation import InvestigationService, render_investigation
from backend.market_data import live, live_session, upstox_client
from backend.models.enums import CONCLUSION_TEXT, ConclusionCode
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, from_db, now_utc, to_ist

logger = get_logger(__name__)

router = APIRouter()


def _service(state) -> InvestigationService:
    return InvestigationService(state.db)


async def _now_moves(db: Any, security_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Each stock's move now, live (Dhan, else Upstox), by security id; {} without a live source."""
    if not security_ids or not live.configured():
        return {}
    holes = ", ".join("?" for _ in security_ids)
    members = [dict(row) for row in await asyncio.to_thread(
        db.query, f"SELECT id, nse_symbol AS symbol, isin FROM securities WHERE id IN ({holes})", security_ids)]
    try:
        quotes = await live_session.equity_quotes(members)
    except Exception as exc:  # noqa: BLE001 - the list stands without its live column
        logger.warning("investigations: no live prices (%s)", type(exc).__name__)
        return {}
    return {sid: {"last": q.get("last"), "change_pct": q.get("change_pct"), "source": q.get("source")}
            for sid, q in quotes.items() if q.get("last") is not None}


@router.get("/investigations", summary="Recent investigations, with each stock's move now")
async def investigations(
    security_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    q: str | None = Query(None, description="Symbol or company name"),
) -> dict[str, Any]:
    state = get_state()
    repo = InvestigationRepository(state.db)
    rows = await asyncio.to_thread(repo.recent, limit=limit, security_id=security_id, q=q)
    stats = await asyncio.to_thread(repo.stats)
    now_moves = await _now_moves(state.db, sorted({int(row["security_id"]) for row in rows}))

    return {
        "count": len(rows),
        "q": q,
        # When the "Now" column was read: a row's own move is from when its alert fired.
        "live_as_of": live_session.as_of() if now_moves else None,
        "stats": stats,
        # The closed set of conclusions, so a client knows what it may receive.
        "conclusion_codes": {code.value: CONCLUSION_TEXT[code.value] for code in ConclusionCode},
        "note": (
            "every conclusion describes evidence, not cause. Timing shows what "
            "happened first; it does not establish why."
        ),
        "investigations": [
            {
                "id": row["id"],
                "security_id": row["security_id"],
                "symbol": row["nse_symbol"],
                "company_name": row["company_name"],
                "sector": row["sector_display"],
                "movement_alert_id": row["movement_alert_id"],
                "status": row["status"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
                "movement_start_at": row["movement_start_at"],
                "movement_trigger_at": row["movement_trigger_at"],
                "change_pct": row["change_pct"],
                "volume_ratio": row["volume_ratio"],
                "confirmed_count": row["confirmed_count"],
                "reported_count": row["reported_count"],
                "unconfirmed_count": row["unconfirmed_count"],
                "rumour_count": row["rumour_count"],
                "timing_relation": row["timing_relation"],
                "lead_lag_seconds": row["lead_lag_seconds"],
                "conclusion_code": row["conclusion_code"],
                "conclusion": row["conclusion"],
                # The stock's move from the previous close now (live), beside its move then.
                "now": now_moves.get(int(row["security_id"])),
            }
            for row in rows
        ],
    }


async def _move_start(isin: str | None, up: bool, today_open: datetime) -> tuple[datetime, str]:
    """When today's move began: the minute of the day's low (high, for a fall) from today's 1-minute
    prices (Upstox) - or the open, when they cannot be had."""
    if isin and upstox_client.configured():
        from backend.market_data import upstox_history
        from backend.market_data.upstox_client import UpstoxClient, UpstoxError

        today = to_ist(now_utc()).date()
        try:
            async with UpstoxClient() as upstox:
                series = await upstox_history.candles(upstox, f"NSE_EQ|{isin}", "minutes", 1, today, today, today)
        except UpstoxError as exc:
            logger.warning("investigate now: no minute prices (%s)", exc)
            series = None
        prices = (series["low"] if up else series["high"]) if series else None
        if series and series["timestamp"] and prices and any(p is not None for p in prices):
            stamps = series["timestamp"]
            pick = min if up else max
            i = pick((k for k in range(len(stamps)) if prices[k] is not None), key=lambda k: prices[k])
            return datetime.fromtimestamp(stamps[i], tz=IST), "the day's low" if up else "the day's high"
    return today_open, "the open (no minute prices to date it more closely)"


@router.post("/investigations/now", summary="Investigate a stock's move today, from live prices")
async def investigate_now(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """The stock's move today from its previous close, live, dated from the minute it began
    (today's low, or high for a fall), and the news, filings and peers checked against it."""
    state = get_state()
    symbol = str(payload.get("symbol") or "").strip()
    if not symbol or len(symbol) > 25:
        raise HTTPException(400, "give an NSE symbol, like PVRINOX")
    try:
        found = await asyncio.to_thread(stock.find, state.db, symbol)
    except stock.StockNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    if not live.configured():
        raise HTTPException(409, "investigating now needs live prices: a Dhan token or an Upstox analytics token in .env")
    quotes = await live_session.equity_quotes([{"id": found["id"], "symbol": found["nse_symbol"], "isin": found["isin"]}])
    quote = quotes.get(int(found["id"]))
    if not quote or quote.get("last") is None:
        raise HTTPException(409, f"no live price for {found['nse_symbol']} right now")
    change = quote.get("change_pct")
    moment = to_ist(now_utc())
    today_open = datetime.combine(moment.date(), time(9, 15), tzinfo=IST)
    start, began = await _move_start(found["isin"], (change or 0) >= 0, today_open)
    baseline, _ = await asyncio.to_thread(DailyQuoteRepository(state.db).average_volume, int(found["id"]))
    volume = quote.get("volume")
    investigation = await asyncio.to_thread(
        _service(state).investigate_security, int(found["id"]),
        movement_start_at=start, movement_trigger_at=moment, change_pct=change,
        change_from_prev_close_pct=change,
        volume_ratio=volume / baseline if volume and baseline else None,
    )
    return {**investigation.to_dict(),
            "live": {"last": quote.get("last"), "change_pct": change, "source": quote.get("source"),
                     "as_of": moment.strftime("%H:%M"), "move_began": began}}


@router.get("/investigations/{investigation_id}", summary="One investigation in full")
def investigation_detail(
    investigation_id: int,
    format: str = Query("json", pattern="^(json|text)$"),
) -> Any:
    state = get_state()
    loaded = _service(state).load(investigation_id)
    if loaded is None:
        raise HTTPException(404, f"no investigation with id {investigation_id}")

    payload = loaded.to_dict()
    if format == "text":
        return PlainTextResponse(render_investigation(payload))
    return payload


@router.post("/investigations", summary="Investigate a movement now")
def investigate(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Run an investigation for a movement alert, or for a security directly.

    With ``movement_alert_id`` the movement's own timestamps are used. With
    ``security_id`` alone the caller must supply ``movement_start_at``, because
    an investigation with no movement to correlate against would have nothing
    to say - and guessing a start time would invent the very thing being
    measured.
    """
    state = get_state()
    service = _service(state)

    alert_id = payload.get("movement_alert_id")
    if alert_id is not None:
        investigation = service.investigate_alert(
            int(alert_id), reuse=bool(payload.get("reuse", True))
        )
        if investigation is None:
            raise HTTPException(404, f"no movement alert with id {alert_id}")
        return investigation.to_dict()

    security_id = payload.get("security_id")
    if security_id is None:
        raise HTTPException(400, "supply either movement_alert_id or security_id")
    if SecurityRepository(state.db).get(int(security_id)) is None:
        raise HTTPException(404, f"no security with id {security_id}")

    start = _parse_time(payload.get("movement_start_at"))
    if start is None:
        raise HTTPException(
            400,
            "movement_start_at is required when investigating a security "
            "directly: without a movement to correlate against there is "
            "nothing to measure, and a guessed start time would invent it",
        )

    investigation = service.investigate_security(
        int(security_id),
        movement_start_at=start,
        movement_trigger_at=_parse_time(payload.get("movement_trigger_at")),
        change_pct=payload.get("change_pct"),
        change_from_prev_close_pct=payload.get("change_from_prev_close_pct"),
        volume_ratio=payload.get("volume_ratio"),
    )
    return investigation.to_dict()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = from_db(str(value))
    if parsed is None:
        raise HTTPException(400, f"could not read a timestamp from {value!r}")
    return parsed


__all__ = ["router"]
