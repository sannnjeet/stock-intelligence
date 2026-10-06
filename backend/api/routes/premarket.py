"""Pre-market report and India Daybook routes (Phase 5).

``GET /api/premarket`` returns the stored report for a trading date, or
generates one on demand. Generating is explicit (``?refresh=true``) rather
than automatic, because a report is a record of what was known at a moment
and silently replacing it would lose that.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.reports import PreMarketReportRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.entities import nifty500 as n500
from backend.market_calendar.trading_calendar import CalendarError
from backend.premarket import PreMarketService
from backend.premarket.personal import personalise, personalise_markdown
from backend.rendering import daybook as daybook_text
from backend.rendering.markdown import with_nifty500

router = APIRouter()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "date must be in YYYY-MM-DD form") from None


def _service(state) -> PreMarketService:
    return PreMarketService(state.db, state.settings, registry=state.registry)


def _yours(state, user: CurrentUser, payload: dict[str, Any]) -> dict[str, Any]:
    """The report with the reader's own Hot Stocks block and pin marks, and its
    Nifty 500 stocks marked and listed."""
    mine = WatchlistRepository(state.db, user_id=user.id)
    payload = personalise(payload, mine.watched_security_ids(), mine.active())
    return n500.mark_report(payload, n500.members(state.db))


@router.get("/premarket", summary="The pre-market report for a trading date")
def premarket(
    day: str | None = Query(None, alias="date"),
    refresh: bool = Query(False, description="Generate a new report now"),
    store: bool = Query(True, description="Store a generated report"),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    """The report: window, hot stocks, sector -> stock -> news, coverage.

    Without ``refresh`` the most recent stored report for the date is
    returned. A stored report keeps the coverage it was built with, so a thin
    report from a broken feed still shows why it was thin. The HOT STOCKS
    block is always the reader's own list.
    """
    state = get_state()
    trading_date = _parse_date(day)
    repo = PreMarketReportRepository(state.db)

    if not refresh:
        row = repo.latest(trading_date)
        if row is not None:
            payload = BaseRepository.load_json(row["report_json"], {}) or {}
            payload["report_id"] = row["id"]
            payload["stored"] = True
            payload["generated_at"] = row["generated_at"]
            if trading_date is None:
                payload["newer_window"] = _newer_window(state, row["trading_date"])
            return _yours(state, user, payload)
        if trading_date is not None:
            # Asking for a specific past date with nothing stored is not an
            # error, but it must not silently produce a report built from
            # today's data either.
            raise HTTPException(
                404,
                f"no stored pre-market report for {trading_date.isoformat()}; "
                "pass refresh=true to generate one now",
            )

    try:
        generated = _service(state).generate(
            trading_date, calendar=state.calendar, store=store, write_files=store
        )
    except CalendarError as exc:
        raise HTTPException(422, str(exc)) from None

    payload = generated.to_dict()
    payload["stored"] = store
    return _yours(state, user, payload)


def _newer_window(state, stored_trading_date: str) -> dict[str, Any] | None:
    """The upcoming session's window, when it is newer than the stored report.

    On a weekend the latest stored report is Friday's while Monday's window
    is open and collecting. Saying so keeps an old report from being read as
    the current one.
    """
    from backend.market_calendar.windows import get_premarket_window
    from backend.utils.timeutils import now_utc, to_ist

    try:
        upcoming = get_premarket_window(None, calendar=state.calendar)
    except CalendarError:
        return None
    if upcoming.trading_date.isoformat() <= str(stored_trading_date):
        return None
    job = state.settings.scheduler.job("generate_premarket_report")
    at = f"{job.hour:02d}:{job.minute:02d} IST" if job and job.hour is not None else "its scheduled time"
    return {
        "trading_date": upcoming.trading_date.isoformat(),
        "start_display": to_ist(upcoming.start).strftime("%A %d %b, %I:%M %p"),
        "end_display": to_ist(upcoming.end).strftime("%A %d %b, %I:%M %p"),
        "in_progress": now_utc() < upcoming.end,
        "note": (
            f"This is the {stored_trading_date} report. The window for "
            f"{upcoming.trading_date:%A %d %b} is "
            + ("still open" if now_utc() < upcoming.end else "closed")
            + f"; its report is generated at {at} on that day."
        ),
    }


@router.get("/premarket/history", summary="Previously generated reports")
def premarket_history(limit: int = Query(30, ge=1, le=200)) -> dict[str, Any]:
    state = get_state()
    repo = PreMarketReportRepository(state.db)
    rows = repo.history(limit=limit)
    return {
        "count": len(rows),
        "stats": repo.stats(),
        "note": (
            "reports are append-only: regenerating for the same date adds a "
            "row rather than replacing one, so what an earlier report said "
            "stays recoverable"
        ),
        "reports": [
            {
                "id": row["id"],
                "trading_date": row["trading_date"],
                "generated_at": row["generated_at"],
                "window_start": row["window_start"],
                "window_end": row["window_end"],
                "event_count": row["event_count"],
                "stock_count": row["stock_count"],
                "sector_count": row["sector_count"],
                "complete": bool(row["complete"]),
            }
            for row in rows
        ],
    }


@router.get(
    "/premarket/markdown",
    summary="The pre-market report as Markdown",
    response_class=PlainTextResponse,
)
def premarket_markdown(
    day: str | None = Query(None, alias="date"),
    refresh: bool = Query(False),
    user: CurrentUser = Depends(current_user),
) -> PlainTextResponse:
    state = get_state()
    trading_date = _parse_date(day)

    if not refresh:
        row = PreMarketReportRepository(state.db).latest(trading_date)
        if row is not None and row["report_markdown"]:
            payload = _yours(state, user, BaseRepository.load_json(row["report_json"], {}) or {})
            return PlainTextResponse(
                _markdown(row["report_markdown"], payload), media_type="text/markdown"
            )

    try:
        generated = _service(state).generate(
            trading_date, calendar=state.calendar, store=False, write_files=False
        )
    except CalendarError as exc:
        raise HTTPException(422, str(exc)) from None
    payload = _yours(state, user, generated.to_dict())
    return PlainTextResponse(_markdown(generated.markdown, payload), media_type="text/markdown")


def _markdown(markdown: str, payload: dict[str, Any]) -> str:
    """A report's Markdown as the reader gets it: their Hot Stocks and pins, and
    the NIFTY 500 STOCKS block - added to a report stored before it existed."""
    return with_nifty500(personalise_markdown(markdown, payload), payload)


@router.get(
    "/daybook",
    summary="India Daybook - Stocks in News",
    response_class=PlainTextResponse,
)
def daybook(
    day: str | None = Query(None, alias="date"),
    refresh: bool = Query(False),
) -> PlainTextResponse:
    """The Daybook: one line per stock, Positive -> Neutral -> Negative.

    RUMOUR items are excluded by default and non-CONFIRMED lines carry their
    status, both configurable under ``reports.daybook``.
    """
    state = get_state()
    trading_date = _parse_date(day)

    if not refresh:
        row = PreMarketReportRepository(state.db).latest(trading_date)
        if row is not None and row["daybook_text"]:
            # Marked when read, so a Daybook stored before the marks has them.
            payload = BaseRepository.load_json(row["report_json"], {}) or {}
            return PlainTextResponse(
                daybook_text.with_nifty500(
                    row["daybook_text"], n500.mark_report(payload, n500.members(state.db))
                )
            )

    try:
        generated = _service(state).generate(
            trading_date, calendar=state.calendar, store=False, write_files=False
        )
    except CalendarError as exc:
        raise HTTPException(422, str(exc)) from None
    return PlainTextResponse(generated.daybook)


__all__ = ["router"]
