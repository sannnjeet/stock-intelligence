"""Local-AI routes (Phase 10): status, decisions, a manual run, revert.

Everything the model did is visible here, including what the guards
rejected, and every applied change can be undone.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.api.state import get_state
from backend.local_ai.service import LocalAiService
from backend.local_ai.tasks import TASKS_BY_NAME

router = APIRouter()


def _service() -> LocalAiService:
    state = get_state()
    return LocalAiService(state.db, state.settings)


@router.get("/ai/status", summary="Is the optional local model on, reachable and pulled?")
async def status() -> dict[str, Any]:
    # Probing the server is network I/O: kept off the event loop.
    return await asyncio.to_thread(_service().status)


@router.get("/ai/decisions", summary="What the local model answered, and what came of it")
def decisions(
    task: str | None = None,
    outcome: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    if task and task not in TASKS_BY_NAME:
        raise HTTPException(400, f"unknown task; expected one of {sorted(TASKS_BY_NAME)}")
    rows = _service().decisions(task=task, outcome=outcome, limit=limit)
    return {"count": len(rows), "decisions": rows}


@router.post("/ai/run", summary="Run the enabled local-AI tasks now")
async def run(task: str | None = None) -> dict[str, Any]:
    if task and task not in TASKS_BY_NAME:
        raise HTTPException(400, f"unknown task; expected one of {sorted(TASKS_BY_NAME)}")
    service = _service()
    report = await asyncio.to_thread(service.run, tasks=[task] if task else None)
    return report.to_dict() | {"summary": report.summary()}


@router.post("/ai/decisions/{decision_id}/revert", summary="Undo one applied decision")
def revert(decision_id: int) -> dict[str, Any]:
    try:
        return _service().revert(decision_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


__all__ = ["router"]
