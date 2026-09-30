"""Hot Stocks watchlist API (spec section 17).

``GET``, ``POST`` and ``DELETE`` on ``/api/watchlist``, plus CSV import and
export. Every route reads and changes only the signed-in person's own list;
nobody - the master account included - can see another person's.

Two behaviours are deliberate and worth stating:

* **Adding by an ambiguous name returns 409, not a guess.** The response
  carries the candidates so the caller can choose. "If the input is ambiguous,
  show the matching candidates and let the user choose; never silently guess."
* **Removing sets ``removed_at``; it never deletes the row.** The record of
  when a stock was watched is what later research needs in order to ask how
  watched stocks behaved after being added.
"""

from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.entities.resolver import EntityResolver
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import from_db, now_utc

logger = get_logger(__name__)

router = APIRouter()


def _entry_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "security_id": row["security_id"],
        "isin": row.get("isin"),
        "nse_symbol": row.get("nse_symbol"),
        "bse_code": row.get("bse_code"),
        "company_name": row.get("company_name"),
        "sector": row.get("sector_display") or row.get("sector_name"),
        "in_fno": bool(row.get("in_fno")),
        "indices": BaseRepository.load_json(row.get("index_membership_json"), []) or [],
        "added_at": row.get("added_at"),
        "removed_at": row.get("removed_at"),
        "note": row.get("note"),
        "tags": BaseRepository.load_json(row.get("tags_json"), []) or [],
        "pinned": bool(row.get("pinned")),
        "expires_at": row.get("expires_at"),
        "alert_settings": BaseRepository.load_json(row.get("alert_settings_json"), None),
        # Prices arrive in Phase 6. Saying so beats an empty field that looks
        # like a stock with no price.
        "price": None,
        "price_status": "not collected yet - live market data is Phase 6",
    }


def _resolve_or_conflict(db, query: str) -> int:
    """Resolve one input to a security id, or raise with the candidates."""
    resolution = EntityResolver(db).resolve(query)
    if resolution.resolved:
        return int(resolution.security_id)

    if resolution.ambiguous:
        raise HTTPException(
            409,
            detail={
                "error": "ambiguous",
                "message": (
                    f"{len(resolution.candidates)} securities match {query!r}; "
                    "choose one and add it by ISIN or symbol"
                ),
                "candidates": [c.to_dict() for c in resolution.candidates],
            },
        )
    raise HTTPException(
        404,
        detail={
            "error": "not_found",
            "message": f"no security matches {query!r}",
            "reason": resolution.reason,
        },
    )


@router.get("/watchlist", summary="The Hot Stocks watchlist")
def watchlist(
    include_removed: bool = Query(False, description="Include stocks no longer watched"),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    state = get_state()
    repo = WatchlistRepository(state.db, user_id=user.id)
    rows = repo.history() if include_removed else repo.active()
    return {
        "count": len(rows),
        "stats": repo.stats(),
        "always_monitored": state.settings.hot_stocks.always_monitor,
        "alert_on_every_item": state.settings.hot_stocks.alert_on_every_item,
        "entries": [_entry_view(dict(row)) for row in rows],
    }


@router.post("/watchlist", summary="Add a stock to the watchlist")
def add_to_watchlist(
    payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)
) -> dict[str, Any]:
    """Add by ISIN, NSE symbol, BSE code or company name.

    The input is resolved through the entity layer, so all four forms land on
    the same security. An ambiguous name is a 409 with the candidates.
    """
    state = get_state()
    query = str(payload.get("query") or payload.get("symbol") or payload.get("isin") or "").strip()
    if not query and payload.get("security_id") is None:
        raise HTTPException(400, "supply a query (symbol, ISIN, code or name) or a security_id")

    if payload.get("security_id") is not None:
        security_id = int(payload["security_id"])
        if SecurityRepository(state.db).get(security_id) is None:
            raise HTTPException(404, f"no security with id {security_id}")
    else:
        security_id = _resolve_or_conflict(state.db, query)

    repo = WatchlistRepository(state.db, user_id=user.id)
    expires_at = None
    expiry = state.settings.hot_stocks.expiry
    if expiry.enabled and not payload.get("pinned"):
        expires_at = repo.default_expiry(days=expiry.days)

    entry_id, created = repo.add(
        security_id=security_id,
        note=payload.get("note"),
        tags=payload.get("tags"),
        pinned=bool(payload.get("pinned", False)),
        expires_at=expires_at,
        alert_settings=payload.get("alert_settings"),
    )
    entry = state.db.query_one(
        """
        SELECT w.*, s.isin, s.nse_symbol, s.bse_code, s.company_name, s.in_fno,
               s.index_membership_json,
               sec.sector AS sector_name, sec.display_name AS sector_display
        FROM watchlist w
        JOIN securities s ON s.id = w.security_id
        LEFT JOIN sectors sec ON sec.id = s.sector_id
        WHERE w.id = ?
        """,
        [entry_id],
    )
    return {
        "created": created,
        "already_watched": not created,
        "entry": _entry_view(dict(entry)) if entry else None,
    }


@router.patch("/watchlist/{security_id}", summary="Edit a watched stock")
def edit_entry(
    security_id: int,
    payload: dict[str, Any] = Body(...),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    state = get_state()
    repo = WatchlistRepository(state.db, user_id=user.id)
    updated = repo.update_entry(
        security_id,
        note=payload.get("note"),
        tags=payload.get("tags"),
        pinned=payload.get("pinned"),
        alert_settings=payload.get("alert_settings"),
    )
    if not updated:
        raise HTTPException(404, f"security {security_id} is not on the watchlist")
    return {"updated": True, "security_id": security_id}


@router.delete("/watchlist/{security_id}", summary="Stop watching a stock")
def remove_from_watchlist(
    security_id: int, user: CurrentUser = Depends(current_user)
) -> dict[str, Any]:
    """The row is kept with ``removed_at`` set, never deleted."""
    state = get_state()
    if not WatchlistRepository(state.db, user_id=user.id).remove(security_id):
        raise HTTPException(404, f"security {security_id} is not on the watchlist")
    return {
        "removed": True,
        "security_id": security_id,
        "note": (
            "the entry is kept with removed_at set, so later research can ask "
            "how the stock behaved after it was added"
        ),
    }


@router.get("/watchlist/export", summary="Export the watchlist as CSV")
def export_watchlist(user: CurrentUser = Depends(current_user)) -> PlainTextResponse:
    state = get_state()
    rows = WatchlistRepository(state.db, user_id=user.id).active()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["isin", "nse_symbol", "company_name", "note", "tags", "pinned", "added_at"])
    for row in rows:
        tags = BaseRepository.load_json(row["tags_json"], []) or []
        writer.writerow(
            [
                row["isin"] or "",
                row["nse_symbol"] or "",
                row["company_name"] or "",
                row["note"] or "",
                ";".join(tags),
                "yes" if row["pinned"] else "no",
                row["added_at"] or "",
            ]
        )
    return PlainTextResponse(
        buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="hot_stocks.csv"'},
    )


@router.post("/watchlist/import", summary="Bulk import from CSV")
def import_watchlist(
    payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)
) -> dict[str, Any]:
    """Import rows from CSV text.

    Every row is reported individually. A row whose name is ambiguous is
    **skipped and listed with its candidates** rather than resolved to a
    best guess - a bulk import is exactly where a silent wrong match would go
    unnoticed.
    """
    state = get_state()
    text = str(payload.get("csv") or "").strip()
    if not text:
        raise HTTPException(400, "supply CSV text in the 'csv' field")

    repo = WatchlistRepository(state.db, user_id=user.id)
    resolver = EntityResolver(state.db)

    added: list[dict[str, Any]] = []
    already: list[str] = []
    skipped: list[dict[str, Any]] = []

    for number, row in enumerate(csv.DictReader(io.StringIO(text)), start=2):
        lookup = (
            (row.get("isin") or "").strip()
            or (row.get("nse_symbol") or "").strip()
            or (row.get("symbol") or "").strip()
            or (row.get("company_name") or "").strip()
        )
        if not lookup:
            skipped.append({"row": number, "reason": "no isin, symbol or company_name"})
            continue

        resolution = resolver.resolve(lookup)
        if not resolution.resolved:
            skipped.append(
                {
                    "row": number,
                    "query": lookup,
                    "reason": (
                        "ambiguous" if resolution.ambiguous else (resolution.reason or "not found")
                    ),
                    "candidates": [c.to_dict() for c in resolution.candidates],
                }
            )
            continue

        tags = [t for t in (row.get("tags") or "").split(";") if t.strip()]
        _, created = repo.add(
            security_id=int(resolution.security_id),
            note=(row.get("note") or "").strip() or None,
            tags=tags or None,
            pinned=(row.get("pinned") or "").strip().lower() in {"yes", "true", "1"},
        )
        label = resolution.candidates[0].nse_symbol or resolution.candidates[0].company_name
        if created:
            added.append({"row": number, "security": label})
        else:
            already.append(label)

    return {
        "added": len(added),
        "already_watched": len(already),
        "skipped": len(skipped),
        "details": {"added": added, "already_watched": already, "skipped": skipped},
    }


__all__ = ["router"]
