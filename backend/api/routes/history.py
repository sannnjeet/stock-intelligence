"""History routes (Phase 9): previous events, what followed them, and
event-study backtests.

Every response that carries a statistic carries its sample size, and the
summary route states the price history everything rests on - so a figure
drawn from three weeks of data cannot be mistaken for one drawn from three
years.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.history.analytics import ALLOWED_HORIZONS, HistoryAnalytics
from backend.history.backtest import BASES, STANDING_CAVEATS, TIMINGS, BacktestRule, run_backtest
from backend.history.reactions import MEASURED_STATUSES, STATUS_TEXT
from backend.models.enums import ConfirmationStatus, Sentiment
from backend.ranking.importance import event_type_display

router = APIRouter()


def _analytics() -> HistoryAnalytics:
    state = get_state()
    return HistoryAnalytics(state.db, state.settings, state.calendar)


def _horizon(value: int) -> int:
    if value not in ALLOWED_HORIZONS:
        raise HTTPException(400, f"horizon must be one of {list(ALLOWED_HORIZONS)}")
    return value


def _day(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, f"{name} must be in YYYY-MM-DD form") from None


@router.get("/history/summary", summary="How much history there is, and the rules")
def summary() -> dict[str, Any]:
    return _analytics().coverage()


@router.get("/history/options", summary="Values the History filters accept")
def options() -> dict[str, Any]:
    state = get_state()
    types = [
        {
            "event_type": row["event_type"],
            "display": event_type_display(row["event_type"]),
            "measured": row["n"],
        }
        for row in state.db.query(
            f"""
            SELECT event_type, COUNT(*) AS n FROM event_reactions
            WHERE event_type IS NOT NULL
              AND status IN ({','.join('?' for _ in MEASURED_STATUSES)})
            GROUP BY event_type ORDER BY n DESC
            """,
            list(MEASURED_STATUSES),
        )
    ]
    return {
        "event_types": types,
        "confirmation_statuses": [s.value for s in ConfirmationStatus],
        "sentiments": [s.value for s in Sentiment],
        "timings": list(TIMINGS),
        "horizons": list(ALLOWED_HORIZONS),
        "bases": list(BASES),
        "reaction_statuses": STATUS_TEXT,
    }


@router.get("/history/search", summary="Search previous events and what followed")
def search(
    q: str | None = Query(None, description="Words in the headline"),
    symbol: str | None = Query(None, description="NSE symbol, ISIN or BSE code"),
    event_type: str | None = None,
    status: str | None = Query(None, description="Confirmation status"),
    date_from: str | None = None,
    date_to: str | None = None,
    measured_only: bool = False,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    rows = _analytics().search(
        text=q,
        symbol=symbol,
        event_type=event_type,
        confirmation_status=status,
        date_from=_day(date_from, "date_from"),
        date_to=_day(date_to, "date_to"),
        measured_only=measured_only,
        limit=limit,
    )
    return {"count": len(rows), "results": rows}


@router.get("/history/event-types", summary="What followed each kind of event")
def event_types(horizon: int = 0) -> dict[str, Any]:
    return _analytics().by_event_type(horizon=_horizon(horizon))


@router.get("/history/events/{event_id}", summary="One event, its reaction and similar events")
def event_detail(event_id: int, horizon: int = 0) -> dict[str, Any]:
    detail = _analytics().event_detail(event_id, horizon=_horizon(horizon))
    if detail is None:
        raise HTTPException(404, f"no event with id {event_id}")
    return detail


@router.get("/history/securities/{security_id}", summary="One stock's own history")
def security_history(security_id: int, horizon: int = 0) -> dict[str, Any]:
    detail = _analytics().stock(security_id, horizon=_horizon(horizon))
    if detail is None:
        raise HTTPException(404, f"no security with id {security_id}")
    return detail


@router.get("/history/questions", summary="The spec's five research questions, answered")
def questions() -> dict[str, Any]:
    analytics = _analytics()
    return {"coverage": analytics.coverage(), "questions": analytics.questions()}


@router.get("/history/calibration", summary="Did the ranking line up with what followed?")
def calibration(horizon: int = 0) -> dict[str, Any]:
    return _analytics().calibration(horizon=_horizon(horizon))


@router.get("/history/watchlist", summary="How Hot Stocks moved after being added")
def watchlist_history(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    return _analytics().watchlist_after_added(user_id=user.id)


class BacktestRequest(BaseModel):
    event_types: list[str] = Field(default_factory=list)
    confirmation_statuses: list[str] = Field(default_factory=list)
    sentiments: list[str] = Field(default_factory=list)
    timings: list[str] = Field(default_factory=list)
    min_importance: float | None = Field(default=None, ge=0, le=100)
    watched_only: bool = False
    exclude_confounded: bool = False
    date_from: str | None = None
    date_to: str | None = None
    horizon: int = 1
    basis: str = "ref_close"


@router.post("/history/backtest", summary="Event-study backtest over stored reactions")
def backtest(request: BacktestRequest) -> dict[str, Any]:
    rule = BacktestRule(
        event_types=request.event_types,
        confirmation_statuses=request.confirmation_statuses,
        sentiments=request.sentiments,
        timings=request.timings,
        min_importance=request.min_importance,
        watched_only=request.watched_only,
        exclude_confounded=request.exclude_confounded,
        date_from=_day(request.date_from, "date_from"),
        date_to=_day(request.date_to, "date_to"),
        horizon=request.horizon,
        basis=request.basis,
    )
    try:
        return run_backtest(_analytics(), rule)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/history/backtest/caveats", summary="What every backtest result carries")
def backtest_caveats() -> dict[str, Any]:
    return {"caveats": list(STANDING_CAVEATS)}


@router.post("/history/recompute", summary="Rebuild event reactions now")
async def recompute() -> dict[str, Any]:
    from backend.history.service import rebuild_reactions

    state = get_state()
    # About a second of CPU and SQLite work: kept off the event loop.
    report = await asyncio.to_thread(
        rebuild_reactions, state.db, state.settings, state.calendar
    )
    return report.to_dict()


__all__ = ["router"]
