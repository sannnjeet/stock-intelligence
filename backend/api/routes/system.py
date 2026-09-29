"""Health, system, config, sources, jobs and calendar routes.

Everything here is read-only in Phase 1. The shape of each response is chosen
so the dashboard can be honest: unavailable sources, pending job handlers,
calendar warnings and window coverage are all first-class fields rather than
things the UI has to infer.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from backend.api.routes.sections import COMPLETED_PHASES
from backend.api.state import get_state
from backend.database.migrations import current_version
from backend.database.repositories.jobs import JobRepository, SettingsRepository
from backend.database.repositories.sources import (
    CoverageRepository,
    FetchLogRepository,
    SourceRepository,
)
from backend.market_calendar.trading_calendar import CalendarError
from backend.market_calendar.windows import get_premarket_window
from backend.scheduler.jobs import registry_summary
from backend.utils.timeutils import now_ist, now_utc, to_db

router = APIRouter()


@router.get("/health", summary="Liveness and a one-glance system summary")
def health(request: Request) -> dict[str, Any]:
    state = get_state()
    db = state.db
    calendar_ok = state.calendar_validation.ok if state.calendar_validation else None
    market_state, market_reason = state.calendar.market_state(now_utc())
    return {
        "status": "ok",
        "app": state.settings.app.name,
        "now_ist": now_ist().strftime("%a %d %b %Y %H:%M:%S IST"),
        "now_utc": to_db(now_utc()),
        "uptime_seconds": state.uptime_seconds(),
        "collector_mode": state.collector_mode,
        "database": {
            "backend": db.name,
            "schema_version": current_version(db),
            "tables": len(db.table_names()),
        },
        "scheduler_running": bool(state.scheduler and state.scheduler.running),
        # Collection runs in the background at startup, so the UI can say
        # "still collecting" rather than showing an empty panel as a result.
        "startup_collection": state.startup_state,
        "market_state": market_state,
        "market_state_reason": market_reason,
        "calendar_ok": calendar_ok,
        "warnings": state.startup_warnings,
        # How this browser reached the dashboard: on this PC, or from another
        # device (signed in). The UI shows a "Log out" link for the latter.
        "access": {"local": bool(getattr(request.state, "local", True))},
        # The UI uses this to label sections that are not collecting yet,
        # instead of showing empty data as if it were a real result.
        "phase": max(COMPLETED_PHASES),
    }


@router.get("/system", summary="Detailed system state")
def system() -> dict[str, Any]:
    state = get_state()
    db = state.db
    jobs_repo = JobRepository(db)
    settings_repo = SettingsRepository(db)

    row_counts: dict[str, int] = {}
    for table in ("sources", "articles", "events", "announcements", "securities",
                  "watchlist", "movement_alerts", "pre_market_reports", "jobs"):
        try:
            row_counts[table] = db.count(table)
        except Exception:  # pragma: no cover - table always exists after migration
            row_counts[table] = -1

    return {
        "app": {
            "name": state.settings.app.name,
            "timezone": state.settings.app.timezone,
            "collector_mode": state.collector_mode,
            "uptime_seconds": state.uptime_seconds(),
            "started_at": to_db(state.started_at),
        },
        "database": {
            "backend": db.name,
            "path": str(getattr(db, "path", "")),
            "schema_version": current_version(db),
            "tables": db.table_names(),
            "size_bytes": getattr(db, "file_size_bytes", lambda: 0)(),
            "row_counts": row_counts,
        },
        "handlers": registry_summary(),
        "last_heartbeat_at": to_db(settings_repo.get_value("last_heartbeat_at")),
        "stuck_jobs": [
            {"name": row["name"], "started_at": row["started_at"]}
            for row in jobs_repo.stuck_running()
        ],
        "warnings": state.startup_warnings,
        "market_data": {
            # No provider is wired up until Phase 6. Stated plainly so the UI
            # never implies live prices exist.
            "providers_configured": [],
            "provider_priority": state.settings.market_data.provider_priority,
            "status": "not implemented until Phase 6",
            "credentials": state.settings.secrets.redacted(),
        },
    }


@router.get("/config", summary="Effective configuration (secrets redacted)")
def config() -> dict[str, Any]:
    return get_state().settings.public_dict()


# --------------------------------------------------------------------------- #
# sources
# --------------------------------------------------------------------------- #

@router.get("/sources", summary="Source status panel")
def sources() -> dict[str, Any]:
    state = get_state()
    repo = SourceRepository(state.db)
    report = repo.status_report(
        unavailable_after_minutes=state.settings.collection.unavailable_after_minutes
    )
    registry = state.registry
    pending = {spec.name: spec.adapter for spec in registry.pending_adapters()}
    for row in report:
        row["adapter_implemented"] = row["name"] not in pending
        row["pending_adapter"] = pending.get(row["name"])
    counts: dict[str, int] = {}
    for row in report:
        counts[row["health"]] = counts.get(row["health"], 0) + 1
    return {
        "sources": report,
        "counts": counts,
        "registry": registry.summary(),
    }


@router.get("/sources/{name}/fetches", summary="Recent fetch attempts for a source")
def source_fetches(name: str, limit: int = Query(25, ge=1, le=200)) -> dict[str, Any]:
    state = get_state()
    repo = SourceRepository(state.db)
    row = repo.by_name(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no source named {name!r}")
    log = FetchLogRepository(state.db)
    return {
        "source": row["name"],
        "health": row["health"],
        "last_success_at": row["last_success_at"],
        "last_error": row["last_error"],
        "fetches": log.recent(int(row["id"]), limit=limit),
    }


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #

@router.get("/jobs", summary="Scheduler state and recent runs")
def jobs(limit: int = Query(30, ge=1, le=200)) -> dict[str, Any]:
    state = get_state()
    repo = JobRepository(state.db)
    payload: dict[str, Any] = {
        "scheduler": (
            state.scheduler.status()
            if state.scheduler
            else {"running": False, "jobs": [], "note": "scheduler not started"}
        ),
        "recent_runs": repo.recent(limit=limit),
    }
    return payload


# --------------------------------------------------------------------------- #
# calendar and pre-market window
# --------------------------------------------------------------------------- #

@router.get("/calendar/validation", summary="Holiday calendar health")
def calendar_validation() -> dict[str, Any]:
    state = get_state()
    validation = state.calendar_validation or state.calendar.validate()
    return {
        **validation.to_dict(),
        "holidays_file": str(state.calendar.source_path or ""),
        "weekend_days": list(state.calendar.weekend_days),
    }


@router.get("/calendar/session", summary="Session for a date")
def calendar_session(day: str | None = Query(None, alias="date")) -> dict[str, Any]:
    state = get_state()
    target = _parse_date(day) or now_ist().date()
    try:
        session = state.calendar.session(target)
        return {
            "date": target.isoformat(),
            "type": session.session_type.value,
            "is_trading_day": session.is_trading,
            "name": session.name,
            "open": session.open_time.strftime("%H:%M") if session.open_time else None,
            "close": session.close_time.strftime("%H:%M") if session.close_time else None,
            "description": session.describe(),
        }
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/calendar/premarket-window", summary="The exact overnight window")
def premarket_window(day: str | None = Query(None, alias="date")) -> dict[str, Any]:
    """The window a pre-market report for ``date`` covers.

    Previous trading day 15:00 IST to the given trading day 08:30 IST, which
    for a Monday is Friday 15:00 to Monday 08:30.
    """
    state = get_state()
    try:
        window = get_premarket_window(_parse_date(day), calendar=state.calendar)
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    coverage_repo = CoverageRepository(state.db)
    coverage = coverage_repo.report(window.window, window.trading_date)
    return {
        **window.to_dict(),
        "block": window.describe(),
        "coverage": coverage,
        "coverage_complete": (
            all(row["complete"] for row in coverage) if coverage else False
        ),
        "coverage_note": (
            "No source has recorded coverage for this window yet."
            if not coverage
            else None
        ),
    }


def _parse_date(value: str | None) -> date | None:
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"date must be YYYY-MM-DD, got {value!r}"
        ) from exc


__all__ = ["router"]
