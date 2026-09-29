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

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import PlainTextResponse

from backend.api.state import get_state
from backend.database.repositories.investigations import InvestigationRepository
from backend.database.repositories.securities import SecurityRepository
from backend.investigation import InvestigationService, render_investigation
from backend.models.enums import CONCLUSION_TEXT, ConclusionCode
from backend.utils.timeutils import from_db

router = APIRouter()


def _service(state) -> InvestigationService:
    return InvestigationService(state.db)


@router.get("/investigations", summary="Recent investigations")
def investigations(
    security_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    state = get_state()
    repo = InvestigationRepository(state.db)
    rows = repo.recent(limit=limit, security_id=security_id)

    return {
        "count": len(rows),
        "stats": repo.stats(),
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
            }
            for row in rows
        ],
    }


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
