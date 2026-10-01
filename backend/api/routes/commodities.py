"""The Commodities tab: live MCX prices and commodity news (``/api/commodities``)."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.api.state import get_state
from backend.commodities import market
from backend.commodities.news import FAMILY_IDS, FAMILY_TITLES, classify
from backend.market_data.dhan_instruments import instruments
from backend.models.enums import GLOBAL_SOURCE_GROUP
from backend.utils.timeutils import format_precision, from_db, now_utc, to_db

router = APIRouter()

#: Newest articles read per request (news and world feeds together).
POOL_LIMIT = 6000
NEWS_GROUPS = ("news", GLOBAL_SOURCE_GROUP)
_NORMALISE = re.compile(r"[^a-z0-9]+")

NOTE = (
    "Commodity stories from every news and world feed the system reads, plus dedicated commodity feeds "
    "(Economic Times, BusinessLine, OilPrice.com). Grouped by what they are about; a story about two "
    "commodities is in both lists."
)


@router.get("/commodities/market", summary="Live MCX commodity futures prices (needs Dhan)")
async def commodities_market() -> dict[str, Any]:
    return await market.prices(await instruments())


@router.get("/commodities/news", summary="Commodity news, grouped")
def commodities_news(
    family: str = Query("all", description="all | precious | energy | base | agri | other"),
    q: str | None = Query(None, description="Words in the headline or summary, or a source"),
    days: int = Query(3, ge=1, le=14),
    limit: int = Query(150, ge=1, le=500),
) -> dict[str, Any]:
    if family != "all" and family not in FAMILY_IDS:
        raise HTTPException(400, f"family is all or one of {', '.join(FAMILY_IDS)}")
    db = get_state().db
    params: list[Any] = [*NEWS_GROUPS, to_db(now_utc() - timedelta(days=days))]
    search = ""
    text = (q or "").strip()
    if text:
        search = " AND (a.original_headline LIKE ? OR a.summary LIKE ? OR s.name LIKE ?)"
        params.extend([f"%{text}%"] * 3)
    rows = db.query(
        f"""
        SELECT a.id, a.original_headline, a.display_headline, a.summary, a.url, a.status,
               a.published_at, a.published_precision, a.source_updated_at, a.detected_at,
               s.name AS source_name,
               COALESCE(a.published_at, a.source_updated_at, a.detected_at) AS sort_at
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE s.source_group IN (?, ?) AND a.is_relevant = 1
          AND COALESCE(a.published_at, a.source_updated_at, a.detected_at) >= ?{search}
        ORDER BY sort_at DESC LIMIT ?
        """,
        [*params, POOL_LIMIT],
    )
    stories: dict[str, dict[str, Any]] = {}
    for row in rows:
        headline = row.get("original_headline") or ""
        families = classify(headline, row.get("summary"), row.get("source_name"))
        key = _NORMALISE.sub(" ", headline.lower()).strip()
        if not families or not key:
            continue
        if key in stories:
            story = stories[key]
            if row.get("source_name") != story["source"] and all(o["source"] != row.get("source_name") for o in story["also_in"]):
                story["also_in"].append({"source": row.get("source_name"), "url": row.get("url")})
            continue
        published = row.get("published_at") or row.get("source_updated_at")
        stories[key] = {
            "id": row["id"],
            "headline": row.get("display_headline") or headline,
            "summary": row.get("summary"),
            "url": row.get("url"),
            "source": row.get("source_name"),
            "status": row.get("status"),
            "at": published,
            "at_display": format_precision(from_db(published), row.get("published_precision") or "unknown")
            if published else "time not published",
            "detected_at": row.get("detected_at"),
            "families": families,
            "also_in": [],
        }
    items = list(stories.values())
    counts = {family_id: sum(1 for item in items if family_id in item["families"]) for family_id in FAMILY_IDS}
    chosen = items if family == "all" else [item for item in items if family in item["families"]]
    return {
        "family": family,
        "families": [{"id": "all", "title": "All", "count": len(items)}]
        + [{"id": family_id, "title": FAMILY_TITLES[family_id], "count": counts[family_id]} for family_id in FAMILY_IDS],
        "days": days,
        "q": text,
        "total": len(chosen),
        "count": min(len(chosen), limit),
        "items": chosen[:limit],
        "note": NOTE,
    }
