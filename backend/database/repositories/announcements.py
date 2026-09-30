"""Announcement and corporate-action repositories.

An official filing is stored twice, on purpose:

* as an **article**, so it flows through the same classify/filter/cluster
  pipeline as everything else and can be grouped with the news reports about
  it;
* as an **announcement**, which is the official record - the exchange, the
  filing's own identifier, its subject, its attachment, and both the receipt
  and dissemination times (spec section 2).

Corporate actions get a third row, because a dated schedule is not a news
item: the ex-date, record date and book-closure window are what matter and
they are queried by date, not by publication time.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.normalization.text import primary_company_name
from backend.utils.timeutils import TimeWindow, from_db, to_db


class AnnouncementRepository(BaseRepository):
    """The ``announcements`` table."""

    table = "announcements"

    def store(
        self,
        *,
        source_id: int,
        exchange: str,
        subject: str,
        article_id: int | None = None,
        event_id: int | None = None,
        security_id: int | None = None,
        external_id: str | None = None,
        body: str | None = None,
        category: str | None = None,
        sub_category: str | None = None,
        attachment_url: str | None = None,
        attachment_size: int | None = None,
        exchange_received_at: datetime | None = None,
        exchange_disseminated_at: datetime | None = None,
        announcement_at: datetime | None = None,
        detected_at: datetime | None = None,
        is_clarification: bool = False,
        clarification_for_event_id: int | None = None,
        mirror_source_ids: Sequence[int] | None = None,
        raw_metadata: dict[str, Any] | None = None,
    ) -> int:
        """Insert or refresh one official filing.

        Identity is ``(exchange, external_id)``. When a source gives no
        identifier, one is derived from the subject and the filing time so a
        re-fetch still updates in place instead of duplicating.

        ``mirror_source_ids`` are the other sources that publish the same
        filings as this one - NSE serves its announcements as a JSON API and
        as an RSS file, with a different identifier in each. The filing is
        matched against those sources' rows by content and merged into the one
        it repeats, instead of being stored again under its own identifier.
        The whole group is passed rather than just "the source I mirror" so
        the result does not depend on which feed happens to be fetched first;
        fetching is concurrent. When it matches nothing it is stored normally,
        because the RSS file is more current than the API's paged window and
        genuinely carries filings the API has not returned yet.
        """
        identifier = external_id or _derive_id(
            exchange, subject, exchange_disseminated_at or announcement_at
        )
        now = self.ts()
        content_key = _content_key(
            exchange,
            (raw_metadata or {}).get("company_name"),
            subject,
            exchange_disseminated_at or announcement_at,
        )

        if mirror_source_ids:
            holes = ", ".join("?" for _ in mirror_source_ids)
            twin = self.db.query_one(
                f"""
                SELECT id FROM announcements
                WHERE content_key = ? AND source_id IN ({holes})
                ORDER BY
                  -- Prefer the row that carries both exchange timestamps:
                  -- that one is the primary record rather than the mirror.
                  CASE WHEN exchange_received_at IS NOT NULL
                        AND exchange_disseminated_at IS NOT NULL
                       THEN 0 ELSE 1 END,
                  id
                LIMIT 1
                """,
                [content_key, *[int(value) for value in mirror_source_ids]],
            )
            if twin is not None:
                # The stored row stands; this feed can only add what was
                # missing from it, and never overwrites its identifier.
                self._fill_gaps(
                    int(twin["id"]),
                    {
                        "body": body,
                        "category": category,
                        "sub_category": sub_category,
                        "attachment_url": attachment_url,
                        "exchange_received_at": to_db(exchange_received_at),
                        "exchange_disseminated_at": to_db(exchange_disseminated_at),
                        "announcement_at": to_db(announcement_at),
                        "article_id": article_id,
                    },
                )
                return int(twin["id"])

        values: dict[str, Any] = {
            "source_id": source_id,
            "security_id": security_id,
            "exchange": exchange,
            "external_id": identifier,
            "subject": subject[:1000],
            "body": body,
            "category": category,
            "sub_category": sub_category,
            "attachment_url": attachment_url,
            "attachment_size": attachment_size,
            "exchange_received_at": to_db(exchange_received_at),
            "exchange_disseminated_at": to_db(exchange_disseminated_at),
            "announcement_at": to_db(announcement_at),
            "detected_at": self.ts(detected_at),
            "article_id": article_id,
            "event_id": event_id,
            "content_key": content_key,
            "is_clarification": self.from_bool(is_clarification),
            "clarification_for_event_id": clarification_for_event_id,
            "raw_metadata_json": self.dump_json(raw_metadata),
            "created_at": now,
        }

        return self.db.upsert(
            self.table,
            values,
            conflict_columns=["exchange", "external_id"],
            update_columns=[
                "security_id", "subject", "body", "category", "sub_category",
                "attachment_url", "attachment_size", "exchange_received_at",
                "exchange_disseminated_at", "announcement_at", "article_id",
                "event_id", "is_clarification", "clarification_for_event_id",
                "content_key", "raw_metadata_json",
            ],
            # A later fetch that no longer states a time must not erase it.
            # NSE's RSS feed carries only one timestamp where its API carries
            # two, so whichever arrives second has to leave the other alone.
            preserve_columns=[
                "exchange_received_at", "exchange_disseminated_at",
                "announcement_at", "attachment_url", "category",
                "sub_category", "body", "security_id", "article_id", "event_id",
            ],
        )

    def _fill_gaps(self, announcement_id: int, values: dict[str, Any]) -> None:
        """Write only the fields the stored row does not have yet.

        Used when a mirror feed matches a filing the primary source already
        holds: the primary record stands, and the mirror can only add what was
        missing from it. Nothing already known is overwritten, so a feed with
        less detail cannot degrade the official record.
        """
        existing = self.get(announcement_id)
        if existing is None:
            return
        updates = {
            column: value
            for column, value in values.items()
            if value not in (None, "") and not existing.get(column)
        }
        if not updates:
            return
        # `announcements` has created_at but no updated_at: the filing's own
        # timestamps are what matter, and they come from the exchange.
        self.update_by_id(announcement_id, updates)

    # --- queries ----------------------------------------------------------

    def in_window(
        self,
        window: TimeWindow,
        *,
        exchanges: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        """Filings disseminated inside ``window``.

        Ordered and filtered on the dissemination time, falling back to the
        announcement time - that is when the filing entered the public record.
        """
        best = "COALESCE(a.exchange_disseminated_at, a.announcement_at)"
        clauses = [f"{best} IS NOT NULL", f"{best} >= ?", f"{best} < ?"]
        params: list[Any] = [to_db(window.start), to_db(window.end)]

        if exchanges:
            placeholders = ", ".join("?" for _ in exchanges)
            clauses.append(f"a.exchange IN ({placeholders})")
            params.extend(exchanges)

        sql = (
            f"SELECT a.*, s.name AS source_name, {best} AS filed_at "
            "FROM announcements a JOIN sources s ON s.id = a.source_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY filed_at DESC"
        )
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return self.db.query(sql, params)

    def recent(
        self, limit: int = 50, *, exchange: str | None = None, q: str | None = None
    ) -> list[Row]:
        """Most recent filings; ``q`` matches the subject, category, the company
        or symbol the exchange stated, or the linked security."""
        best = "COALESCE(a.exchange_disseminated_at, a.announcement_at, a.detected_at)"
        clauses = ["1 = 1"]
        params: list[Any] = []
        if exchange:
            clauses.append("a.exchange = ?")
            params.append(exchange)
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append(
                "(a.subject LIKE ? OR a.category LIKE ? OR a.raw_metadata_json LIKE ? "
                "OR sec.nse_symbol LIKE ? OR sec.company_name LIKE ?)"
            )
            params.extend([like] * 5)
        params.append(limit)
        return self.db.query(
            f"SELECT a.*, s.name AS source_name, {best} AS filed_at "
            "FROM announcements a JOIN sources s ON s.id = a.source_id "
            "LEFT JOIN securities sec ON sec.id = a.security_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY filed_at DESC LIMIT ?",
            params,
        )

    def clarifications(self, limit: int = 50) -> list[Row]:
        """Clarification filings, with the report each one answers.

        This is how a REPORTED item gets resolved, so it is worth being able
        to see the pair side by side.
        """
        return self.db.query(
            """
            SELECT a.*, s.name AS source_name,
                   e.canonical_headline AS parent_headline,
                   e.confirmation_status AS parent_status,
                   e.id AS parent_event_id
            FROM announcements a
            JOIN sources s ON s.id = a.source_id
            LEFT JOIN events e ON e.id = a.clarification_for_event_id
            WHERE a.is_clarification = 1
            ORDER BY COALESCE(a.exchange_disseminated_at, a.announcement_at,
                              a.detected_at) DESC
            LIMIT ?
            """,
            [limit],
        )

    def by_external_id(self, exchange: str, external_id: str) -> Row | None:
        return self.find_one(
            "exchange = ? AND external_id = ?", [exchange, external_id]
        )

    def dissemination_lag(self, limit: int = 200) -> list[dict[str, Any]]:
        """Filings where receipt and dissemination times differ.

        A price move that began between the two is worth flagging (spec
        section 9), so the gap is surfaced rather than averaged away.
        """
        rows = self.db.query(
            """
            SELECT subject, exchange, exchange_received_at, exchange_disseminated_at
            FROM announcements
            WHERE exchange_received_at IS NOT NULL
              AND exchange_disseminated_at IS NOT NULL
            ORDER BY exchange_disseminated_at DESC
            LIMIT ?
            """,
            [limit],
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            received = from_db(row["exchange_received_at"])
            published = from_db(row["exchange_disseminated_at"])
            if not received or not published:
                continue
            seconds = int((published - received).total_seconds())
            if seconds <= 0:
                continue
            out.append(
                {
                    "subject": row["subject"],
                    "exchange": row["exchange"],
                    "received_at": row["exchange_received_at"],
                    "disseminated_at": row["exchange_disseminated_at"],
                    "lag_seconds": seconds,
                }
            )
        return out

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN exchange = 'NSE' THEN 1 ELSE 0 END) AS nse,
                   SUM(CASE WHEN exchange = 'BSE' THEN 1 ELSE 0 END) AS bse,
                   SUM(CASE WHEN exchange = 'SEBI' THEN 1 ELSE 0 END) AS sebi,
                   SUM(CASE WHEN exchange = 'RBI' THEN 1 ELSE 0 END) AS rbi,
                   SUM(CASE WHEN is_clarification = 1 THEN 1 ELSE 0 END) AS clarifications,
                   SUM(CASE WHEN exchange_received_at IS NOT NULL
                             AND exchange_disseminated_at IS NOT NULL
                        THEN 1 ELSE 0 END) AS with_both_times,
                   SUM(CASE WHEN attachment_url IS NOT NULL THEN 1 ELSE 0 END) AS with_attachment
            FROM announcements
            """
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


class CorporateActionRepository(BaseRepository):
    """The ``corporate_actions`` table: dated schedules, not news items."""

    table = "corporate_actions"

    def store(
        self,
        *,
        security_id: int | None,
        action_type: str,
        source_id: int | None = None,
        event_id: int | None = None,
        announcement_id: int | None = None,
        purpose: str | None = None,
        announced_at: datetime | None = None,
        record_date: date | str | None = None,
        ex_date: date | str | None = None,
        payment_date: date | str | None = None,
        book_closure_start: date | str | None = None,
        book_closure_end: date | str | None = None,
        ratio: str | None = None,
        amount_per_share: float | None = None,
        currency: str | None = None,
        face_value_before: float | None = None,
        face_value_after: float | None = None,
        total_value: float | None = None,
        status: str | None = None,
        company_name: str | None = None,
        symbol: str | None = None,
        isin: str | None = None,
        raw_metadata: dict[str, Any] | None = None,
    ) -> int:
        """Insert or refresh one corporate action.

        ``security_id`` is nullable until Phase 4 resolves securities, so the
        identifying key is built from the security's identity plus the action
        and its ex-date - which is what makes an action unique in practice.

        Identity comes from the **normalised company name**, because that is
        the one field every corporate-action feed actually states. NSE's API
        gives an ISIN and a symbol, its RSS feed gives neither, so keying on
        the ISIN would store the same dividend twice - once per feed. The
        company name normalises to the same value from both ("Arfin India
        Limited" and "Arfin India Ltd" alike), which merges them and lets the
        RSS row contribute the broadcast time the API leaves null.

        The ISIN and symbol are stored rather than used as the key, so Phase
        4 can resolve the action to a security. A name collision would also
        have to match the action type, both dates, the ratio and the amount
        before it merged anything.
        """
        dedupe_key = _action_key(
            primary_company_name(company_name) or isin or symbol,
            action_type,
            ex_date,
            record_date,
            ratio,
            amount_per_share,
        )
        now = self.ts()

        values: dict[str, Any] = {
            "security_id": security_id,
            "event_id": event_id,
            "announcement_id": announcement_id,
            "source_id": source_id,
            "action_type": action_type,
            "purpose": purpose,
            "announced_at": to_db(announced_at),
            "record_date": _as_date_text(record_date),
            "ex_date": _as_date_text(ex_date),
            "payment_date": _as_date_text(payment_date),
            "book_closure_start": _as_date_text(book_closure_start),
            "book_closure_end": _as_date_text(book_closure_end),
            "ratio": ratio,
            "amount_per_share": amount_per_share,
            "currency": currency,
            "face_value_before": face_value_before,
            "face_value_after": face_value_after,
            "total_value": total_value,
            "status": status,
            "symbol": (symbol or "").strip().upper() or None,
            "company_name": (company_name or "").strip() or None,
            "isin": (isin or "").strip().upper() or None,
            "dedupe_key": dedupe_key,
            "raw_metadata_json": self.dump_json(raw_metadata),
            "created_at": now,
            "updated_at": now,
        }

        return self.db.upsert(
            self.table,
            values,
            conflict_columns=["dedupe_key"],
            update_columns=[
                "security_id", "event_id", "announcement_id", "purpose",
                "announced_at", "record_date", "ex_date", "payment_date",
                "book_closure_start", "book_closure_end", "ratio",
                "amount_per_share", "currency", "face_value_before",
                "face_value_after", "total_value", "status",
                "symbol", "company_name", "isin",
                "raw_metadata_json", "updated_at",
            ],
            # NSE's corporate-actions API returns caBroadcastDate as null
            # while its RSS feed states it for the same action, and the API
            # states an ISIN and symbol the RSS feed omits. Whichever arrives
            # second must not blank what the other established.
            preserve_columns=[
                "announced_at", "isin", "symbol", "company_name",
                "record_date", "ex_date", "payment_date",
                "book_closure_start", "book_closure_end",
                "ratio", "amount_per_share", "face_value_before",
            ],
        )

    def upcoming(self, *, from_date: date | None = None, limit: int = 100) -> list[Row]:
        """Actions whose ex-date is today or later, soonest first."""
        start = (from_date or date.today()).isoformat()
        return self.db.query(
            """
            SELECT * FROM corporate_actions
            WHERE ex_date IS NOT NULL AND ex_date >= ?
            ORDER BY ex_date, action_type LIMIT ?
            """,
            [start, limit],
        )

    def by_type(self, action_type: str, limit: int = 100) -> list[Row]:
        return self.find(
            "action_type = ?", [action_type], order_by="ex_date DESC", limit=limit
        )

    def stats(self) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT action_type, COUNT(*) AS n FROM corporate_actions "
            "GROUP BY action_type ORDER BY n DESC"
        )
        return {
            "total": self.count(),
            "with_ex_date": self.count("ex_date IS NOT NULL"),
            "by_type": {row["action_type"]: row["n"] for row in rows},
        }


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _derive_id(exchange: str, subject: str, moment: datetime | None) -> str:
    """A stable identifier for a filing the source did not identify."""
    parts = [exchange, (subject or "").strip().lower()[:200], to_db(moment) or ""]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"derived:{digest}"


def _content_key(
    exchange: str,
    company_name: str | None,
    subject: str,
    moment: Any,
) -> str:
    """A filing's identity by content, for matching mirrored feeds.

    Company plus subject plus the minute it was filed. **Not unique**: NSE's
    API carries two separate Prime Focus Regulation 30 filings 39 seconds
    apart with the same subject, and BSE files one trading-window intimation
    against every listed series of the same issuer. It is only ever used to
    look for a candidate row within one declared primary source, never to
    reject an insert or to merge two rows of the same feed.
    """
    company = primary_company_name(company_name or "") or (company_name or "")
    minute = ""
    if moment is not None:
        text = to_db(moment) if not isinstance(moment, str) else moment
        minute = (text or "")[:16]
    parts = [
        (exchange or "").strip().upper(),
        company.strip().upper(),
        " ".join((subject or "").split()).lower()[:300],
        minute,
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"ann:{digest}"


def _action_key(
    key: str | None,
    action_type: str,
    ex_date: Any,
    record_date: Any,
    ratio: str | None,
    amount: float | None,
) -> str:
    """Identify a corporate action by what actually distinguishes one.

    ``key`` is the security identity - normally the normalised company name,
    which is the only identifier every feed states. The purpose text is
    deliberately not part of the key: NSE's API and its RSS feed state the same purpose in
    different case ("Interim Dividend - Re 0.12 Per Share" against "INTERIM
    DIVIDEND - RE 0.12 PER SHARE"), and including it would split one action
    into two.
    """
    parts = [
        (key or "?").strip().upper(),
        action_type,
        _as_date_text(ex_date) or "",
        _as_date_text(record_date) or "",
        ratio or "",
        f"{amount:.4f}" if amount is not None else "",
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"ca:{digest}"


def _as_date_text(value: date | str | None) -> str | None:
    """Store a schedule date as a plain ``YYYY-MM-DD`` string."""
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text or text in {"-", "NA", "N/A"}:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        from backend.normalization.timestamps import parse_timestamp
        from backend.utils.timeutils import to_ist

        parsed = parse_timestamp(text, allow_future=True)
        return to_ist(parsed.value).date().isoformat() if parsed.known else None


__all__ = ["AnnouncementRepository", "CorporateActionRepository"]
