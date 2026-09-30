"""Security master, sector and entity-resolution routes (Phase 4).

``/api/securities/resolve`` is the one that carries the spec's rule: it
returns *candidates*, and a caller must check ``resolved`` before using
``security_id``. When two securities match, both come back and neither is
picked - "never silently guess" (spec section 17).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.securities import (
    SectorRepository,
    SecurityRepository,
    SymbolHistoryRepository,
)
from backend.database.repositories.watchlist import WatchlistRepository
from backend.entities.resolver import EntityResolver

router = APIRouter()


def _security_view(row: dict[str, Any], *, watched: bool = False) -> dict[str, Any]:
    return {
        "id": row["id"],
        # The canonical key. Everything else is a label for it.
        "isin": row.get("isin"),
        "nse_symbol": row.get("nse_symbol"),
        "bse_code": row.get("bse_code"),
        "company_name": row.get("company_name"),
        "series": row.get("series"),
        "face_value": row.get("face_value"),
        "sector": row.get("sector_name"),
        "sector_display": row.get("sector_display"),
        "in_fno": bool(row.get("in_fno")),
        "indices": BaseRepository.load_json(row.get("index_membership_json"), []) or [],
        "price_band_pct": row.get("price_band_pct"),
        # listed = 0 means the security files with the exchange but is not on
        # the published equity list - delisted, suspended, or simply not
        # covered by it. Shown rather than hidden.
        "listed": bool(row.get("listed", 1)),
        "active": bool(row.get("active", 1)),
        "watched": watched,
    }


@router.get("/securities", summary="The security master")
def securities(
    q: str | None = Query(None, description="Partial name, symbol or code"),
    sector: str | None = Query(None),
    in_fno: bool | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    state = get_state()
    repo = SecurityRepository(state.db)
    watched = WatchlistRepository(state.db, user_id=user.id).watched_security_ids()

    if q:
        rows = repo.search(q, limit=limit)
    else:
        clauses = ["s.active = 1"]
        params: list[Any] = []
        if sector:
            clauses.append("sec.sector = ?")
            params.append(sector)
        if in_fno is not None:
            clauses.append("s.in_fno = ?")
            params.append(1 if in_fno else 0)
        params.append(limit)
        rows = state.db.query(
            f"""
            SELECT s.*, sec.sector AS sector_name, sec.display_name AS sector_display
            FROM securities s
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            WHERE {' AND '.join(clauses)}
            ORDER BY s.company_name
            LIMIT ?
            """,
            params,
        )

    stats = repo.stats()
    return {
        "count": len(rows),
        "stats": stats,
        # Said plainly, because 2,400 securities with no sector would
        # otherwise look like a bug rather than a limit of what NSE publishes.
        "sector_coverage_note": (
            f"{stats['with_sector']} of {stats['total']} securities have a "
            "published NSE sector; NSE states an industry only for index "
            "constituents. The rest are left unset rather than guessed - add "
            "them under `assignments` in config/sectors.yaml."
        ),
        "securities": [
            _security_view(dict(row), watched=int(row["id"]) in watched) for row in rows
        ],
    }


@router.get("/securities/resolve", summary="Resolve text to one security")
def resolve(q: str = Query(..., min_length=1, description="ISIN, symbol, code or name")) -> dict[str, Any]:
    """Resolve an identifier or company name.

    ``resolved`` is true only when exactly one security matched. When more
    than one did, every candidate is returned and none is chosen: picking the
    best-looking one is what the spec forbids.
    """
    state = get_state()
    resolution = EntityResolver(state.db).resolve(q)
    payload = resolution.to_dict()
    payload["note"] = (
        "more than one security matches; choose one rather than assuming the first"
        if resolution.ambiguous
        else None
    )
    return payload


@router.get("/securities/{security_id}", summary="One security in full")
def security_detail(
    security_id: int, user: CurrentUser = Depends(current_user)
) -> dict[str, Any]:
    state = get_state()
    repo = SecurityRepository(state.db)
    row = state.db.query_one(
        """
        SELECT s.*, sec.sector AS sector_name, sec.display_name AS sector_display
        FROM securities s
        LEFT JOIN sectors sec ON sec.id = s.sector_id
        WHERE s.id = ?
        """,
        [security_id],
    )
    if row is None:
        raise HTTPException(404, f"no security with id {security_id}")

    watched = WatchlistRepository(state.db, user_id=user.id).is_watched(security_id)
    history = SymbolHistoryRepository(state.db).for_security(security_id)
    aliases = repo.aliases.find("security_id = ?", [security_id], order_by="alias_type")

    counts = state.db.query_one(
        """
        SELECT
          (SELECT COUNT(*) FROM announcements WHERE security_id = ?)     AS filings,
          (SELECT COUNT(*) FROM corporate_actions WHERE security_id = ?) AS corporate_actions,
          (SELECT COUNT(*) FROM events WHERE primary_security_id = ?)    AS events
        """,
        [security_id, security_id, security_id],
    )

    return {
        "security": _security_view(dict(row), watched=watched),
        "counts": {key: int(value or 0) for key, value in (counts or {}).items()},
        # What it used to be called. This is what keeps a historical article
        # resolvable after a rename.
        "symbol_history": [
            {
                "change_type": entry["change_type"],
                "isin": entry["isin"],
                "nse_symbol": entry["nse_symbol"],
                "company_name": entry["company_name"],
                "valid_from": entry["valid_from"],
                "valid_to": entry["valid_to"],
                "note": entry["note"],
            }
            for entry in history
        ],
        "aliases": [
            {
                "alias": entry["alias"],
                "type": entry["alias_type"],
                "source": entry["source"],
                "confidence": entry["confidence"],
            }
            for entry in aliases
        ],
    }


@router.get("/sectors", summary="Sector taxonomy and weighting")
def sectors() -> dict[str, Any]:
    """NSE's classification, with the user's own importance weights.

    Edited in ``config/sectors.yaml``; the weights affect ranking and display
    order only, never a confirmation status, a timestamp or a price.
    """
    state = get_state()
    rows = SectorRepository(state.db).with_counts()
    unclassified = state.db.scalar(
        "SELECT COUNT(*) FROM securities WHERE sector_id IS NULL AND active = 1"
    )
    return {
        "count": len(rows),
        "unclassified_securities": int(unclassified or 0),
        "source": (
            "NSE index constituent files, which carry its top classification "
            "level only; the deeper levels are not published for download and "
            "are left empty rather than invented"
        ),
        "editable_file": "config/sectors.yaml",
        "sectors": [
            {
                "id": row["id"],
                "sector": row["sector"],
                "display_name": row["display_name"],
                "macro_sector": row["macro_sector"],
                "industry": row["industry"],
                "basic_industry": row["basic_industry"],
                "importance": row["importance"],
                "security_count": row["security_count"],
            }
            for row in rows
        ],
    }


__all__ = ["router"]
