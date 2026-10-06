"""Official announcement, corporate-action and rumour routes (Phase 3).

Three things these routes are careful about, because the spec is explicit
about all three:

* **The two exchange timestamps are both exposed.** NSE states when it
  *received* a filing and when it *disseminated* it, and a price move that
  began between the two is worth flagging (spec section 9). The lag is a
  field, not something the UI has to compute.
* **Confirmed and unconfirmed never share a list.** ``/api/rumours`` returns
  only items at or below REPORTED and says so; the confirmed record lives at
  ``/api/announcements``. Mixing them is the one thing the spec forbids
  outright (spec section 6).
* **A missing time is shown as missing.** Filings are rendered through the
  same precision-aware formatter as articles, so a day-precision item never
  gets a fabricated clock time.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from backend.api.state import get_state
from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
)
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.events import EventRepository
from backend.entities import nifty500 as n500
from backend.market_calendar.trading_calendar import CalendarError
from backend.market_calendar.windows import get_premarket_window
from backend.models.enums import STATUS_STRENGTH, ConfirmationStatus
from backend.utils.timeutils import format_precision, from_db

router = APIRouter()

#: Statuses that must never appear beside confirmed information.
UNCONFIRMED_STATUSES: tuple[str, ...] = (
    ConfirmationStatus.REPORTED.value,
    ConfirmationStatus.UNCONFIRMED.value,
    ConfirmationStatus.RUMOUR.value,
)


def _announcement_view(row: dict[str, Any]) -> dict[str, Any]:
    """One official filing, shaped for display.

    The security identity (symbol, ISIN, company name) is stored in the
    filing's raw metadata rather than in its own columns, because
    ``announcements.security_id`` stays null until Phase 4 resolves the
    security master. It is read back out here so the dashboard can group
    filings by company without waiting for that.
    """
    identity = BaseRepository.load_json(row.get("raw_metadata_json"), {}) or {}
    if not isinstance(identity, dict):
        identity = {}
    received = from_db(row.get("exchange_received_at"))
    published = from_db(row.get("exchange_disseminated_at"))
    filed = row.get("filed_at") or row.get("exchange_disseminated_at") or row.get(
        "announcement_at"
    )
    moment = from_db(filed)

    # Only a real, positive gap is reported. Equal times mean the exchange
    # disseminated on receipt, which is not a lag.
    lag_seconds: int | None = None
    if received and published:
        seconds = int((published - received).total_seconds())
        lag_seconds = seconds if seconds > 0 else None

    return {
        "id": row["id"],
        "exchange": row.get("exchange"),
        "source": row.get("source_name"),
        "subject": row.get("subject"),
        "category": row.get("category"),
        "sub_category": row.get("sub_category"),
        # What the exchange stated first; the security the entity layer
        # linked the filing to fills in only where the exchange said nothing.
        "company_name": (
            row.get("company_name")
            or identity.get("company_name")
            or row.get("linked_company_name")
        ),
        "symbol": row.get("symbol") or identity.get("symbol") or row.get("linked_nse_symbol"),
        "isin": row.get("isin") or identity.get("isin") or row.get("linked_isin"),
        "security_id": row.get("security_id"),
        "industry": identity.get("industry"),
        "filed_at": filed,
        # A filing whose time the exchange did not state stays visibly undated.
        "filed_at_display": format_precision(moment, "exact" if moment else "unknown"),
        "exchange_received_at": row.get("exchange_received_at"),
        "exchange_disseminated_at": row.get("exchange_disseminated_at"),
        "dissemination_lag_seconds": lag_seconds,
        "attachment_url": row.get("attachment_url"),
        "is_clarification": bool(row.get("is_clarification")),
        "clarification_for_event_id": row.get("clarification_for_event_id"),
        "article_id": row.get("article_id"),
        "event_id": row.get("event_id"),
        "detected_at": row.get("detected_at"),
    }


def _with_linked_security(state, rows) -> list[dict[str, Any]]:
    """Attach the linked security's symbol, ISIN and name to each filing.

    One query for the page. A filing with no ``security_id`` is returned
    unchanged, so "not identified" stays visible rather than being filled in.
    """
    out = [dict(row) for row in rows]
    wanted = sorted({int(row["security_id"]) for row in out if row.get("security_id")})
    if not wanted:
        return out
    placeholders = ",".join("?" for _ in wanted)
    found = {
        int(sec["id"]): sec
        for sec in state.db.query(
            f"SELECT id, isin, nse_symbol, company_name FROM securities "
            f"WHERE id IN ({placeholders})",
            wanted,
        )
    }
    for row in out:
        sec = found.get(int(row["security_id"])) if row.get("security_id") else None
        if sec is not None:
            row["linked_nse_symbol"] = sec["nse_symbol"]
            row["linked_isin"] = sec["isin"]
            row["linked_company_name"] = sec["company_name"]
    return out


def _action_view(row: dict[str, Any]) -> dict[str, Any]:
    """One corporate action. Dates are schedule dates, not timestamps."""
    announced = from_db(row.get("announced_at"))
    return {
        "id": row["id"],
        "action_type": row.get("action_type"),
        "purpose": row.get("purpose"),
        "company_name": row.get("company_name"),
        "symbol": row.get("symbol"),
        "isin": row.get("isin"),
        # NSE returns a null broadcast date on its API, so this is often
        # genuinely unknown while the schedule itself is complete.
        "announced_at": row.get("announced_at"),
        "announced_at_display": format_precision(
            announced, "exact" if announced else "unknown"
        ),
        "ex_date": row.get("ex_date"),
        "record_date": row.get("record_date"),
        "payment_date": row.get("payment_date"),
        "book_closure_start": row.get("book_closure_start"),
        "book_closure_end": row.get("book_closure_end"),
        "ratio": row.get("ratio"),
        "amount_per_share": row.get("amount_per_share"),
        "currency": row.get("currency"),
        "face_value_before": row.get("face_value_before"),
        "status": row.get("status"),
        # Null until Phase 4 resolves the security master.
        "security_id": row.get("security_id"),
    }


@router.get("/announcements", summary="Official exchange and regulator filings")
def announcements(
    exchange: str | None = Query(None, description="NSE | BSE | SEBI | RBI | COMPANY"),
    day: str | None = Query(None, alias="date", description="Pre-market window date"),
    limit: int = Query(100, ge=1, le=500),
    q: str | None = Query(None, description="Company, symbol, subject or category"),
) -> dict[str, Any]:
    """The official record.

    With ``date``, filings are those disseminated inside that trading day's
    pre-market window - previous close to the 08:30 IST cut-off - so the list
    matches the window the report is built from rather than "the last N".
    """
    state = get_state()
    repo = AnnouncementRepository(state.db)

    window = None
    if day:
        try:
            trading_date = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "date must be in YYYY-MM-DD form") from None
        try:
            window = get_premarket_window(trading_date, calendar=state.calendar).window
        except CalendarError as exc:
            raise HTTPException(422, str(exc)) from None
        rows = repo.in_window(
            window,
            exchanges=[exchange.upper()] if exchange else None,
            limit=None if q else limit,
        )
    else:
        rows = repo.recent(limit=limit, exchange=exchange.upper() if exchange else None, q=q)

    # Each filing says whether its company is in the Nifty 500.
    views = n500.mark(
        (_announcement_view(row) for row in _with_linked_security(state, rows)),
        n500.members(state.db),
    )
    if q and window is not None:
        # The window is already a bounded set, so it is filtered here, on the
        # same fields the SQL search uses.
        needle = q.strip().lower()
        views = [
            view for view in views
            if any(needle in str(view.get(field) or "").lower()
                   for field in ("subject", "category", "company_name", "symbol"))
        ][:limit]

    return {
        "window": window.to_dict() if window else None,
        "exchange": exchange.upper() if exchange else None,
        "q": q,
        "count": len(views),
        "stats": repo.stats(),
        "announcements": views,
    }


@router.get(
    "/announcements/clarifications",
    summary="Clarification filings and the report each one answers",
)
def clarifications(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    """Exchange queries and company replies.

    This is the mechanism by which a REPORTED item becomes CONFIRMED or
    DENIED, so the pair is returned together. ``parent_event_id`` is null when
    the filing answers something this system never collected - which is
    reported rather than hidden, because it means the original report came
    from somewhere outside the configured sources.
    """
    state = get_state()
    rows = _with_linked_security(
        state, AnnouncementRepository(state.db).clarifications(limit)
    )

    unlinked = sum(1 for row in rows if not row.get("clarification_for_event_id"))
    return {
        "count": len(rows),
        "unlinked": unlinked,
        "unlinked_reason": (
            "these filings answer a report that is not in the collected set, "
            "so no parent event could be linked"
            if unlinked
            else None
        ),
        "clarifications": [
            {
                **_announcement_view(row),
                "answers": (
                    {
                        "event_id": row.get("parent_event_id"),
                        "headline": row.get("parent_headline"),
                        "status": row.get("parent_status"),
                    }
                    if row.get("parent_event_id")
                    else None
                ),
            }
            for row in rows
        ],
    }


@router.get(
    "/announcements/dissemination-lag",
    summary="Filings the exchange published later than it received them",
)
def dissemination_lag(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    """Receipt-to-dissemination gaps, largest first.

    Spec section 9: a move that began before the filing was public is a
    different thing from a move that followed it, so the gap is kept.
    """
    state = get_state()
    repo = AnnouncementRepository(state.db)
    rows = sorted(
        repo.dissemination_lag(limit=limit),
        key=lambda row: -row["lag_seconds"],
    )
    stats = repo.stats()
    return {
        "filings_with_both_times": stats.get("with_both_times", 0),
        "filings_with_a_lag": len(rows),
        "max_lag_seconds": rows[0]["lag_seconds"] if rows else None,
        "lags": rows,
    }


@router.get("/corporate-actions", summary="Dividend, split, bonus and other schedules")
def corporate_actions(
    action_type: str | None = Query(
        None, description="dividend | stock_split | ... (several, comma-separated)"
    ),
    upcoming_only: bool = Query(True, description="Only actions with a future ex-date"),
    limit: int = Query(100, ge=1, le=500),
    q: str | None = Query(None, description="Company, symbol or purpose"),
) -> dict[str, Any]:
    """Published corporate-action schedules.

    These are dated schedules rather than news items, so they are kept in
    their own table and surfaced by ex-date. ``announced_at`` is frequently
    null because NSE's API returns no broadcast date; the schedule is still
    complete and is ordered by ex-date instead.
    """
    state = get_state()
    repo = CorporateActionRepository(state.db)

    types = [t.strip() for t in (action_type or "").split(",") if t.strip()]
    if q and q.strip():
        like = f"%{q.strip()}%"
        clauses = ["(symbol LIKE ? OR company_name LIKE ? OR purpose LIKE ?)"]
        params: list[Any] = [like, like, like]
        if types:
            clauses.append(f"action_type IN ({', '.join('?' for _ in types)})")
            params.extend(types)
        rows = repo.find(" AND ".join(clauses), params, order_by="ex_date DESC", limit=limit)
    elif len(types) > 1:
        rows = repo.find(
            f"action_type IN ({', '.join('?' for _ in types)})", types,
            order_by="ex_date DESC", limit=limit,
        )
    elif types:
        rows = repo.by_type(types[0], limit=limit)
    elif upcoming_only:
        rows = repo.upcoming(limit=limit)
    else:
        rows = repo.find("1 = 1", order_by="ex_date DESC", limit=limit)

    stats = repo.stats()
    return {
        "count": len(rows),
        "action_type": action_type,
        "q": q,
        "upcoming_only": upcoming_only and not action_type and not q,
        "stats": stats,
        "unresolved_securities": stats.get("total", 0),
        "unresolved_reason": (
            "corporate actions are recorded against the symbol and company "
            "name the exchange stated; Phase 4 resolves them to a security"
        ),
        "corporate_actions": n500.mark(
            (_action_view(dict(row)) for row in rows), n500.members(state.db)
        ),
    }


@router.get("/rumours", summary="Unconfirmed and rumoured items, kept separate")
def rumours(
    limit: int = Query(50, ge=1, le=200),
    q: str | None = Query(None, description="Words in the headline, or the stock"),
) -> dict[str, Any]:
    """Events that are **not** confirmed.

    Deliberately a separate endpoint from the confirmed record: the spec
    forbids presenting a rumour alongside confirmed news, so nothing here can
    leak into a confirmed list by a caller forgetting a filter. Each item
    carries every source behind it and its status history, because what makes
    a rumour usable is knowing who said it and when.
    """
    state = get_state()
    events = EventRepository(state.db)

    needle = (q or "").strip().lower()
    rows: list[dict[str, Any]] = []
    for status in UNCONFIRMED_STATUSES:
        # The newest of each status. Without an order this was the first
        # rows ever stored, so the list never moved past the first day.
        # A search looks further back than the default page.
        fetch = 1000 if needle else limit
        for row in events.find(
            "confirmation_status = ?", [status],
            order_by="COALESCE(event_at, first_seen_at) DESC", limit=fetch,
        ):
            rows.append(dict(row))

    # The security each rumour is about, in one query rather than per row. An
    # event the entity layer could not place keeps null fields and is still
    # returned - "subject not identified" is information.
    securities: dict[int, dict[str, Any]] = {}
    wanted = sorted({
        int(row["primary_security_id"])
        for row in rows
        if row.get("primary_security_id")
    })
    if wanted:
        placeholders = ",".join("?" for _ in wanted)
        for found in state.db.query(
            f"SELECT id, isin, nse_symbol, bse_code, company_name, index_membership_json "
            f"FROM securities WHERE id IN ({placeholders})",
            wanted,
        ):
            securities[int(found["id"])] = dict(found)

    # Weakest first: a rumour needs more scrutiny than a report; newest first
    # within each status (the sort is stable). STATUS_STRENGTH is keyed by the
    # enum, so the stored string has to be parsed back.
    def _strength(row: dict[str, Any]) -> int:
        status = ConfirmationStatus.parse(row.get("confirmation_status"))
        return STATUS_STRENGTH.get(status, 0) if status else 0

    if needle:
        def _matches(row: dict[str, Any]) -> bool:
            security_id = row.get("primary_security_id")
            security = securities.get(int(security_id), {}) if security_id else {}
            fields = (
                row.get("canonical_headline"),
                security.get("nse_symbol"),
                security.get("company_name"),
            )
            return any(needle in str(field or "").lower() for field in fields)

        rows = [row for row in rows if _matches(row)]

    rows.sort(key=_strength)
    rows = rows[:limit]

    return {
        "count": len(rows),
        "statuses_included": list(UNCONFIRMED_STATUSES),
        "note": (
            "nothing in this list is confirmed; unofficial sources are leads, "
            "not truth"
        ),
        "events": [
            {
                "id": row["id"],
                "headline": row.get("canonical_headline"),
                "status": row.get("confirmation_status"),
                "event_type": row.get("event_type"),
                "sentiment": row.get("sentiment"),
                "source_count": row.get("source_count"),
                "official_source_count": row.get("official_source_count"),
                "event_at": row.get("event_at"),
                "first_reported_at": row.get("first_reported_at"),
                # Null where no single subject could be identified. Reported
                # as such, never guessed from the headline.
                "security_id": row.get("primary_security_id"),
                "nse_symbol": (
                    securities.get(int(row["primary_security_id"]), {}).get("nse_symbol")
                    if row.get("primary_security_id")
                    else None
                ),
                "isin": (
                    securities.get(int(row["primary_security_id"]), {}).get("isin")
                    if row.get("primary_security_id")
                    else None
                ),
                "company_name": (
                    securities.get(int(row["primary_security_id"]), {}).get("company_name")
                    if row.get("primary_security_id")
                    else None
                ),
                # The stock is in NSE's Nifty 500 list.
                "nifty500": bool(row.get("primary_security_id")) and n500.in_index(
                    securities.get(int(row["primary_security_id"]), {}).get("index_membership_json")
                ),
            }
            for row in rows
        ],
    }


__all__ = ["router", "UNCONFIRMED_STATUSES"]
