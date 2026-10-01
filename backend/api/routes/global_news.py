"""Global News: world markets, government action and Trump (``/api/global``).

Read from the articles the ``global`` source group collected. They never
become events, so this is the only place they appear. Each item is placed in
its sub-tab when read (:mod:`backend.global_news.topics`), and a speculative
item is shown only under Rumours, never beside the reported news.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.api.state import get_state
from backend.global_news.topics import SECTION_IDS, SECTIONS, classify
from backend.models.enums import GLOBAL_SOURCE_GROUP, ConfirmationStatus
from backend.utils.timeutils import format_precision, from_db, now_utc, to_db

router = APIRouter()

UNCONFIRMED_STATUSES = {ConfirmationStatus.UNCONFIRMED.value, ConfirmationStatus.RUMOUR.value}

#: Most items read per request. The feeds add a few hundred a day, so this
#: covers the longest window offered with room to spare.
POOL_LIMIT = 3000

NOTES = {
    "news": (
        "World indexes, big global stocks, bonds, oil, gold and currencies, and "
        "the economic data that moves them - what happens overnight before the "
        "Indian market opens."
    ),
    "gov": (
        "Government and central-bank action, foreign and Indian, that can move "
        "Indian markets or the economy: tariffs, sanctions, trade deals, rate "
        "decisions, budgets and taxes."
    ),
    "trump": (
        "Trump's statements, speeches and actions, at home and abroad, including "
        "everything the White House publishes. His own posts on X and Truth "
        "Social cannot be collected directly - X needs a login or a paid API and "
        "Truth Social blocks automated readers, which this system does not work "
        "around - so they appear here when a news outlet reports them."
    ),
    "rumours": (
        "Unconfirmed: reports citing unnamed sources, talks, plans being weighed. "
        "Leads, not facts - nothing here is shown in the other three lists."
    ),
}

_NORMALISE = re.compile(r"[^a-z0-9]+")


def _story_key(headline: str) -> str:
    """Two outlets carrying the same wire headline are one story."""
    return _NORMALISE.sub(" ", headline.lower()).strip()


def _item_view(row: dict[str, Any]) -> dict[str, Any]:
    published = row.get("published_at") or row.get("source_updated_at")
    precision = row.get("published_precision") or "unknown"
    placement = classify(
        headline=row.get("original_headline"),
        summary=row.get("summary"),
        source=row.get("source_name"),
        status=row.get("status"),
        event_type=row.get("event_type"),
    )
    status = row.get("status")
    if placement.speculative and status not in UNCONFIRMED_STATUSES:
        # A credible outlet reporting what unnamed sources say has reported a
        # claim nobody has confirmed: the claim is UNCONFIRMED, whatever the
        # outlet's own standing (kept as source_status).
        status = ConfirmationStatus.UNCONFIRMED.value
    return {
        "id": row["id"],
        "headline": row.get("display_headline") or row.get("original_headline"),
        "original_headline": row.get("original_headline"),
        "summary": row.get("summary"),
        "url": row.get("url"),
        "source": row.get("source_name"),
        "source_tier": row.get("source_tier"),
        "status": status,
        "source_status": row.get("status"),
        "sentiment": row.get("sentiment"),
        "event_type": row.get("event_type"),
        "at": published,
        "at_display": (
            format_precision(from_db(published), precision)
            if published
            else "time not published"
        ),
        "detected_at": row.get("detected_at"),
        **placement.to_dict(),
        "also_in": [],
    }


@router.get("/global", summary="Global News: world markets, government action, Trump, rumours")
def global_news(
    section: str = Query("news", description="news | gov | trump | rumours"),
    q: str | None = Query(None, description="Words in the headline or summary, or a source"),
    days: int = Query(3, ge=1, le=14, description="How far back to look"),
    india: bool = Query(False, description="Only items that name India directly"),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    if section not in SECTION_IDS:
        raise HTTPException(
            status_code=400,
            detail=f"unknown section {section!r}; expected one of {', '.join(SECTION_IDS)}",
        )
    state = get_state()
    since = to_db(now_utc() - timedelta(days=days))

    clauses = [
        "s.source_group = ?",
        # The commodity feeds sit in the world group but have their own tab.
        "substr(s.name, 1, 10) != 'commodity_'",
        "a.is_relevant = 1",
        "COALESCE(a.published_at, a.source_updated_at, a.detected_at) >= ?",
    ]
    params: list[Any] = [GLOBAL_SOURCE_GROUP, since]
    text = (q or "").strip()
    if text:
        like = f"%{text}%"
        clauses.append("(a.original_headline LIKE ? OR a.summary LIKE ? OR s.name LIKE ?)")
        params.extend([like, like, like])

    rows = state.db.query(
        f"""
        SELECT a.id, a.original_headline, a.display_headline, a.summary, a.url,
               a.status, a.sentiment, a.event_type, a.published_at,
               a.published_precision, a.source_updated_at, a.detected_at,
               s.name AS source_name, s.tier AS source_tier,
               COALESCE(a.published_at, a.source_updated_at, a.detected_at) AS sort_at
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE {' AND '.join(clauses)}
        ORDER BY sort_at DESC LIMIT ?
        """,
        [*params, POOL_LIMIT],
    )

    # Newest first, so the story's first row is its latest telling; the
    # outlets that repeated it are kept as links, not as more rows.
    stories: dict[str, dict[str, Any]] = {}
    for row in rows:
        headline = row.get("original_headline") or ""
        key = _story_key(headline)
        if not key:
            continue
        if key in stories:
            story = stories[key]
            if row.get("source_name") != story["source"] and all(
                other["source"] != row.get("source_name") for other in story["also_in"]
            ):
                story["also_in"].append({"source": row.get("source_name"), "url": row.get("url")})
            continue
        stories[key] = _item_view(row)

    items = list(stories.values())
    if india:
        items = [item for item in items if item["india_angle"]]

    counts = {section_id: 0 for section_id in SECTION_IDS}
    for item in items:
        for section_id in item["sections"]:
            counts[section_id] += 1
    chosen = [item for item in items if section in item["sections"]]

    sources = state.db.query(
        "SELECT name, enabled, health, last_success_at, last_error FROM sources "
        "WHERE source_group = ? AND substr(name, 1, 10) != 'commodity_' ORDER BY name",
        [GLOBAL_SOURCE_GROUP],
    )
    enabled = [row for row in sources if row.get("enabled")]

    return {
        "section": section,
        "sections": [
            {"id": section_id, "title": title, "count": counts[section_id]}
            for section_id, title in SECTIONS
        ],
        "note": NOTES[section],
        "q": text,
        "days": days,
        "india": india,
        "count": min(len(chosen), limit),
        "total": len(chosen),
        "items": chosen[:limit],
        "sources": {
            "total": len(sources),
            "enabled": len(enabled),
            "collecting": sum(1 for row in enabled if row.get("last_success_at")),
            "unavailable": [
                {"name": row["name"], "error": row.get("last_error")}
                for row in enabled
                if row.get("health") == "unavailable"
            ],
            "not_collected": [
                {"name": row["name"]} for row in sources if not row.get("enabled")
            ],
        },
    }


__all__ = ["router", "NOTES", "POOL_LIMIT"]
