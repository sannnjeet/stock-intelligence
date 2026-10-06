"""Article, event, coverage and review-queue routes (Phase 2).

Shaped so the dashboard can be honest: every article carries its source, its
status, its timestamp *and* how precisely that timestamp is known; every event
carries the list of sources behind it and its status history; and coverage gaps
are first-class fields rather than something the UI has to infer.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.api.state import get_state
from backend.collection.coverage import compute_window_coverage
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.events import EventRepository
from backend.entities import nifty500 as n500
from backend.market_calendar.trading_calendar import CalendarError
from backend.market_calendar.windows import get_premarket_window
from backend.models.enums import GLOBAL_SOURCE_GROUP, Category, ConfirmationStatus
from backend.utils.timeutils import TimeWindow, format_precision, from_db

router = APIRouter()


def _article_view(row: dict[str, Any]) -> dict[str, Any]:
    """One article, shaped for display."""
    best = row.get("best_at") or (
        row.get("exchange_disseminated_at")
        or row.get("announcement_at")
        or row.get("published_at")
        or row.get("source_updated_at")
    )
    moment = from_db(best)
    precision = row.get("published_precision") or "unknown"
    return {
        "id": row["id"],
        "source": row.get("source_name"),
        "source_tier": row.get("source_tier"),
        # The original headline is what was published; the display headline is
        # only a tidied version of it.
        "headline": row.get("display_headline") or row.get("original_headline"),
        "original_headline": row.get("original_headline"),
        "url": row.get("url"),
        "summary": row.get("summary"),
        "at": best,
        # Rendered according to how precisely the time is actually known, so a
        # date-only item never shows a fabricated clock time.
        "at_display": format_precision(moment, precision),
        "precision": precision,
        "status": row.get("status"),
        "sentiment": row.get("sentiment"),
        "category": row.get("category"),
        "event_type": row.get("event_type"),
        "is_relevant": bool(row.get("is_relevant")) if row.get("is_relevant") is not None else None,
        "filtered_reason": row.get("filtered_reason"),
        "detected_at": row.get("detected_at"),
    }


@router.get("/articles", summary="Collected articles")
def articles(
    limit: int = Query(50, ge=1, le=500),
    relevant_only: bool = Query(True),
    status: str | None = Query(None, description="Filter by confirmation status"),
) -> dict[str, Any]:
    """The Indian pipeline's articles. World-news items are in ``/api/global``."""
    state = get_state()
    repo = ArticleRepository(state.db)

    if status:
        parsed = ConfirmationStatus.parse(status)
        if parsed is None:
            raise HTTPException(
                status_code=400,
                detail=f"unknown status {status!r}; expected one of "
                f"{', '.join(ConfirmationStatus.values())}",
            )
        rows = state.db.query(
            """
            SELECT a.*, s.name AS source_name, s.tier AS source_tier
            FROM articles a JOIN sources s ON s.id = a.source_id
            WHERE a.status = ? AND s.source_group != ?
            ORDER BY a.detected_at DESC LIMIT ?
            """,
            [parsed.value, GLOBAL_SOURCE_GROUP, limit],
        )
    else:
        rows = repo.recent(
            limit=limit, relevant_only=relevant_only, exclude_group=GLOBAL_SOURCE_GROUP
        )

    return {
        "stats": repo.stats(exclude_group=GLOBAL_SOURCE_GROUP),
        "count": len(rows),
        "articles": [_article_view(row) for row in rows],
    }


@router.get("/articles/undated", summary="Articles with no usable published time")
def undated_articles(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
    """Items kept but excluded from every window, because their time is unknown.

    Surfaced rather than dated by detection time - a fabricated timestamp would
    place the item in the wrong overnight window.
    """
    state = get_state()
    rows = state.db.query(
        """
        SELECT a.*, s.name AS source_name, s.tier AS source_tier
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE COALESCE(a.exchange_disseminated_at, a.announcement_at,
                       a.published_at, a.source_updated_at) IS NULL
          AND s.source_group != ?
        ORDER BY a.detected_at DESC LIMIT ?
        """,
        [GLOBAL_SOURCE_GROUP, limit],
    )
    return {
        "count": len(rows),
        "note": (
            "These items have no publication time that could be parsed, so they "
            "are excluded from window-based reports rather than given a guessed "
            "timestamp."
        ),
        "articles": [_article_view(row) for row in rows],
    }


@router.get("/events", summary="Deduplicated events")
def events(
    limit: int = Query(50, ge=1, le=500),
    status: str | None = Query(None),
    category: str | None = Query(None, description="corporate_action | business_event | ..."),
    event_type: str | None = Query(None),
    security_id: int | None = Query(None, description="Only events about this security"),
    identified_only: bool = Query(False, description="Only events whose subject is known"),
    multi_source_only: bool = Query(False),
    q: str | None = Query(
        None, description="Words in the headline, or the stock's symbol or company name"
    ),
    event_types: str | None = Query(
        None, description="Comma-separated event types, e.g. dividend,bonus_issue"
    ),
    sentiment: str | None = Query(None, description="Positive | Negative | Neutral | Mixed"),
    nifty500: bool = Query(False, description="Only events about a Nifty 500 stock"),
) -> dict[str, Any]:
    state = get_state()
    repo = EventRepository(state.db)

    clauses: list[str] = []
    params: list[Any] = []
    if q and q.strip():
        like = f"%{q.strip()}%"
        clauses.append(
            "(e.canonical_headline LIKE ? OR s.nse_symbol LIKE ? OR s.company_name LIKE ?)"
        )
        params.extend([like, like, like])
    wanted_types = [t.strip() for t in (event_types or "").split(",") if t.strip()]
    if wanted_types:
        clauses.append(f"e.event_type IN ({', '.join('?' for _ in wanted_types)})")
        params.extend(wanted_types)
    if sentiment:
        clauses.append("LOWER(e.sentiment) = LOWER(?)")
        params.append(sentiment.strip())
    if status:
        parsed = ConfirmationStatus.parse(status)
        if parsed is None:
            raise HTTPException(status_code=400, detail=f"unknown status {status!r}")
        clauses.append("e.confirmation_status = ?")
        params.append(parsed.value)
    if category:
        parsed_category = Category.parse(category)
        if parsed_category is None:
            raise HTTPException(status_code=400, detail=f"unknown category {category!r}")
        clauses.append("e.category = ?")
        params.append(parsed_category.value)
    if event_type:
        clauses.append("e.event_type = ?")
        params.append(event_type)
    if security_id is not None:
        clauses.append("e.primary_security_id = ?")
        params.append(security_id)
    if identified_only:
        clauses.append("e.primary_security_id IS NOT NULL")
    if multi_source_only:
        clauses.append("e.source_count > 1")
    if nifty500:
        # The stock the event was linked to is in NSE's Nifty 500 list.
        clauses.append("s.index_membership_json LIKE ?")
        params.append(n500.LIKE)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    # The security is joined rather than looked up per row: an event with no
    # identified subject still comes back, with its security fields null, so
    # "not identified" stays visible instead of the row disappearing.
    rows = state.db.query(
        f"""
        SELECT e.*, s.nse_symbol, s.bse_code, s.isin, s.company_name, s.index_membership_json,
               sec.sector AS sector_name, sec.display_name AS sector_display
        FROM events e
        LEFT JOIN securities s ON s.id = e.primary_security_id
        LEFT JOIN sectors sec ON sec.id = s.sector_id
        {where}
        ORDER BY COALESCE(e.event_at, e.first_seen_at) DESC LIMIT ?
        """,
        params,
    )

    from backend.local_ai.service import ai_annotations

    ai_by_event = ai_annotations(state.db, [int(row["id"]) for row in rows])
    return {
        "stats": repo.stats(),
        # The Nifty 500 view's own counts, asked for only by that view.
        "nifty500_stats": _nifty500_stats(state) if nifty500 else None,
        "count": len(rows),
        "events": [
            {
                "id": row["id"],
                "headline": row["canonical_headline"],
                "event_type": row["event_type"],
                "category": row["category"],
                "status": row["confirmation_status"],
                "sentiment": row["sentiment"],
                "at": row["event_at"],
                "at_display": format_precision(
                    from_db(row["event_at"]), row.get("event_at_precision") or "unknown"
                ),
                "first_seen_at": row["first_seen_at"],
                "last_seen_at": row["last_seen_at"],
                "source_count": row["source_count"],
                "official_source_count": row["official_source_count"],
                "financial_value": row["financial_value"],
                "financial_value_text": row["financial_value_text"],
                "importance_score": row["importance_score"],
                "denied": bool(row["denied"]),
                # Null when the entity layer could not identify one subject.
                # Reported as such rather than omitted.
                "security_id": row["primary_security_id"],
                "nse_symbol": row["nse_symbol"],
                "bse_code": row["bse_code"],
                "isin": row["isin"],
                "company_name": row["company_name"],
                # The stock is in NSE's Nifty 500 list.
                "nifty500": n500.in_index(row["index_membership_json"]),
                "sector": row["sector_display"] or row["sector_name"],
                # What the optional local model added, labelled; null if nothing.
                "ai": ai_by_event.get(int(row["id"])),
            }
            for row in rows
        ],
    }


def _nifty500_stats(state) -> dict[str, int]:
    """Events about Nifty 500 stocks, by status, and how many stocks they cover."""
    row = state.db.query_one(
        """
        SELECT COUNT(*) AS total,
               COUNT(DISTINCT e.primary_security_id) AS stocks,
               SUM(CASE WHEN e.source_count > 1 THEN 1 ELSE 0 END) AS multi_source,
               SUM(CASE WHEN e.confirmation_status = 'CONFIRMED' THEN 1 ELSE 0 END) AS confirmed,
               SUM(CASE WHEN e.confirmation_status = 'REPORTED' THEN 1 ELSE 0 END) AS reported,
               SUM(CASE WHEN e.confirmation_status = 'UNCONFIRMED' THEN 1 ELSE 0 END) AS unconfirmed,
               SUM(CASE WHEN e.confirmation_status = 'RUMOUR' THEN 1 ELSE 0 END) AS rumour,
               SUM(CASE WHEN e.confirmation_status = 'DENIED' THEN 1 ELSE 0 END) AS denied
        FROM events e
        JOIN securities s ON s.id = e.primary_security_id
        WHERE s.index_membership_json LIKE ?
        """,
        [n500.LIKE],
    )
    out = {key: int(value or 0) for key, value in (row or {}).items()}
    out["members"] = len(n500.members(state.db))
    return out


@router.get("/events/{event_id}", summary="One event with every source behind it")
def event_detail(event_id: int) -> dict[str, Any]:
    state = get_state()
    payload = EventRepository(state.db).with_sources(event_id)
    if payload is None:
        raise HTTPException(status_code=404, detail=f"no event with id {event_id}")
    return payload


@router.get("/coverage", summary="Per-source window coverage")
def coverage(day: str | None = Query(None, alias="date")) -> dict[str, Any]:
    """Coverage of the pre-market window for ``date``.

    Recomputed from the fetch log rather than read back from a cache, so it
    always reflects what has actually been collected.
    """
    state = get_state()
    target: date | None = None
    if day:
        try:
            target = date.fromisoformat(day)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"date must be YYYY-MM-DD, got {day!r}"
            ) from exc

    try:
        window = get_premarket_window(target, calendar=state.calendar)
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    result = compute_window_coverage(
        state.db,
        window.window,
        trading_date=window.trading_date,
        registry=state.registry,
        persist=False,
    )
    return {"window": window.to_dict(), **result.to_dict()}


@router.get("/review-queue", summary="Items the pipeline could not decide")
def review_queue(
    limit: int = Query(50, ge=1, le=500),
    kind: str | None = Query(None),
    state_filter: str = Query("open", alias="state"),
) -> dict[str, Any]:
    """Ambiguities surfaced instead of guessed at.

    ``missing_timestamp`` - no publication time could be parsed.
    ``possible_duplicate`` - scored just below the clustering threshold.
    ``ambiguous_category`` - two event types scored within 15% of each other.
    """
    app_state = get_state()
    clauses = ["state = ?"]
    params: list[Any] = [state_filter]
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    params.append(limit)

    rows = app_state.db.query(
        f"SELECT * FROM review_queue WHERE {' AND '.join(clauses)} "
        "ORDER BY created_at DESC LIMIT ?",
        params,
    )
    counts = app_state.db.query(
        "SELECT kind, COUNT(*) AS n FROM review_queue WHERE state = ? GROUP BY kind",
        [state_filter],
    )
    return {
        "counts": {row["kind"]: row["n"] for row in counts},
        "count": len(rows),
        "items": rows,
    }


@router.get("/premarket/window-items", summary="Items inside the pre-market window")
def window_items(
    day: str | None = Query(None, alias="date"),
    limit: int = Query(200, ge=1, le=1000),
) -> dict[str, Any]:
    """Everything collected for one overnight window, with its coverage.

    Phase 5 turns this into the SECTOR -> STOCK -> NEWS -> TIMESTAMP report;
    until then it is the raw window contents, with the coverage attached so the
    incompleteness is never hidden.
    """
    state = get_state()
    target: date | None = None
    if day:
        try:
            target = date.fromisoformat(day)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"bad date {day!r}") from exc

    try:
        window = get_premarket_window(target, calendar=state.calendar)
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    time_window: TimeWindow = window.window
    repo = ArticleRepository(state.db)
    rows = state.db.query(
        """
        SELECT a.*, s.name AS source_name, s.tier AS source_tier,
               COALESCE(a.exchange_disseminated_at, a.announcement_at,
                        a.published_at, a.source_updated_at) AS best_at
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE COALESCE(a.exchange_disseminated_at, a.announcement_at,
                       a.published_at, a.source_updated_at) >= ?
          AND COALESCE(a.exchange_disseminated_at, a.announcement_at,
                       a.published_at, a.source_updated_at) < ?
          AND (a.is_relevant IS NULL OR a.is_relevant = 1)
          AND s.source_group != ?
        ORDER BY best_at DESC LIMIT ?
        """,
        [
            window.window.to_dict()["start"],
            window.window.to_dict()["end"],
            GLOBAL_SOURCE_GROUP,
            limit,
        ],
    )

    coverage_result = compute_window_coverage(
        state.db,
        time_window,
        trading_date=window.trading_date,
        registry=state.registry,
        persist=False,
    )

    events_in_window = EventRepository(state.db).in_window(time_window, limit=limit)

    return {
        "window": window.to_dict(),
        "block": window.describe(),
        "coverage": coverage_result.to_dict(),
        "complete": coverage_result.complete,
        "warning": (
            None
            if coverage_result.complete
            else (
                f"{len(coverage_result.gaps)} of {len(coverage_result.sources)} sources "
                "have gaps in this window - it is not complete."
            )
        ),
        "article_count": len(rows),
        "event_count": len(events_in_window),
        "total_in_window": repo.count_in_window(time_window),
        "articles": [_article_view(row) for row in rows],
    }


__all__ = ["router"]
