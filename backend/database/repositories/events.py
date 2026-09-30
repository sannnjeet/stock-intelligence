"""Event repository.

An event is one real-world happening, with every article that reported it
attached. Duplicates are grouped, never deleted (spec section 12):

    event_id / event_key
    canonical_event
    sources[]
    first_seen / last_seen
    confirmation_status

:meth:`EventRepository.recompute` derives the event's aggregate state from its
linked articles, so the confirmation status always reflects the actual evidence
and never drifts from it. Every status change is appended to
``status_history`` - earlier statuses are never overwritten.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.models.enums import (
    STATUS_STRENGTH,
    ConfirmationStatus,
    Sentiment,
    SourceTier,
)
from backend.utils.timeutils import TimeWindow, from_db, now_utc, to_db

#: Tiers whose reporting makes an event officially confirmed.
_OFFICIAL_TIERS = {
    SourceTier.OFFICIAL_EXCHANGE.value,
    SourceTier.OFFICIAL_COMPANY.value,
    SourceTier.OFFICIAL_REGULATOR.value,
}

#: The "best known time" expression, matching RawItem.best_time ordering.
BEST_TIME_SQL = (
    "COALESCE(a.exchange_disseminated_at, a.announcement_at, a.published_at, a.source_updated_at)"
)


def make_event_key(*parts: Any) -> str:
    """Stable identifier for an event cluster.

    Derived from the seed article's identity rather than a counter, so
    re-running deduplication does not renumber existing events.
    """
    joined = "|".join(str(part or "") for part in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:32]


class StatusHistoryRepository(BaseRepository):
    """The ``status_history`` table: append-only status transitions."""

    table = "status_history"

    def record(
        self,
        *,
        to_status: ConfirmationStatus | str,
        from_status: ConfirmationStatus | str | None = None,
        event_id: int | None = None,
        article_id: int | None = None,
        source_id: int | None = None,
        changed_at: datetime | None = None,
        reason: str | None = None,
        evidence_url: str | None = None,
    ) -> int:
        """Append one transition. Nothing is ever updated in place."""
        now = self.ts()
        return self.insert(
            {
                "event_id": event_id,
                "article_id": article_id,
                "from_status": str(from_status) if from_status else None,
                "to_status": str(to_status),
                "changed_at": self.ts(changed_at),
                "detected_at": now,
                "source_id": source_id,
                "reason": reason,
                "evidence_url": evidence_url,
                "created_at": now,
            }
        )

    def for_event(self, event_id: int) -> list[Row]:
        return self.find("event_id = ?", [event_id], order_by="changed_at, id")

    def transitions(self, event_id: int) -> list[str]:
        """``["RUMOUR -> REPORTED", "REPORTED -> CONFIRMED"]`` for display."""
        return [
            f"{row['from_status'] or 'new'} -> {row['to_status']}"
            for row in self.for_event(event_id)
        ]


class EventRepository(BaseRepository):
    """The ``events`` table plus its article links."""

    table = "events"

    def __init__(self, db) -> None:
        super().__init__(db)
        self.history = StatusHistoryRepository(db)

    # --- creation and linking --------------------------------------------

    def create(
        self,
        *,
        event_key: str,
        canonical_headline: str,
        confirmation_status: ConfirmationStatus | str,
        event_at: datetime | None = None,
        event_at_precision: str | None = None,
        event_type: str | None = None,
        category: str | None = None,
        sentiment: Sentiment | str | None = None,
        canonical_summary: str | None = None,
        financial_value: float | None = None,
        financial_value_currency: str | None = None,
        financial_value_text: str | None = None,
        importance_score: float = 0.0,
        first_seen_at: datetime | None = None,
        source_id: int | None = None,
    ) -> int:
        """Create an event and seed its status history."""
        now = self.ts()
        seen = self.ts(first_seen_at)
        event_id = self.insert(
            {
                "event_key": event_key,
                "event_type": event_type,
                "category": category,
                "canonical_headline": canonical_headline,
                "canonical_summary": canonical_summary,
                "first_seen_at": seen,
                "last_seen_at": seen,
                "event_at": to_db(event_at),
                "event_at_precision": event_at_precision,
                "confirmation_status": str(confirmation_status),
                "sentiment": str(sentiment) if sentiment else None,
                "importance_score": importance_score,
                "financial_value": financial_value,
                "financial_value_currency": financial_value_currency,
                "financial_value_text": financial_value_text,
                "source_count": 0,
                "official_source_count": 0,
                "independent_source_count": 0,
                "created_at": now,
                "updated_at": now,
            }
        )
        # Dated by the event's own time where known, not by when we noticed
        # it. `status_history` is read in `changed_at` order, and mixing an
        # evidence date with a detection date would shuffle the sequence.
        self.history.record(
            to_status=confirmation_status,
            event_id=event_id,
            source_id=source_id,
            changed_at=event_at or first_seen_at,
            reason="event created",
        )
        return event_id

    def by_key(self, event_key: str) -> Row | None:
        return self.find_one("event_key = ?", [event_key])

    def link_article(
        self,
        article_id: int,
        event_id: int,
        *,
        role: str = "corroborating",
        similarity: float | None = None,
    ) -> None:
        """Attach an article to an event, keeping the article intact."""
        self.db.upsert(
            "article_events",
            {
                "article_id": article_id,
                "event_id": event_id,
                "role": role,
                "similarity": similarity,
                "added_at": self.ts(),
            },
            conflict_columns=["article_id", "event_id"],
            update_columns=["role", "similarity"],
        )

    def articles(self, event_id: int) -> list[Row]:
        """Every article behind an event, with its source, oldest first."""
        return self.db.query(
            f"""
            SELECT a.*, s.name AS source_name, s.tier AS source_tier,
                   ae.role AS link_role, ae.similarity AS link_similarity,
                   {BEST_TIME_SQL} AS best_at
            FROM article_events ae
            JOIN articles a ON a.id = ae.article_id
            JOIN sources s ON s.id = a.source_id
            WHERE ae.event_id = ?
            ORDER BY best_at, a.detected_at
            """,
            [event_id],
        )

    def event_for_article(self, article_id: int) -> Row | None:
        return self.db.query_one(
            "SELECT e.* FROM article_events ae JOIN events e ON e.id = ae.event_id "
            "WHERE ae.article_id = ? LIMIT 1",
            [article_id],
        )

    # --- clustering support ----------------------------------------------

    def candidates_near(
        self,
        moment: datetime | None,
        *,
        hours: int = 36,
        event_type: str | None = None,
        limit: int = 400,
    ) -> list[Row]:
        """Events close enough in time to be the same happening.

        Time proximity is the cheap filter that keeps clustering from being
        quadratic over the whole table (spec section 12).
        """
        if moment is None:
            return []
        low = to_db(moment - timedelta(hours=hours))
        high = to_db(moment + timedelta(hours=hours))
        clauses = [
            "(COALESCE(event_at, first_seen_at) >= ? AND COALESCE(event_at, first_seen_at) <= ?)"
        ]
        params: list[Any] = [low, high]
        if event_type:
            # An event of a different type is rarely the same happening, but a
            # NULL type must still be considered.
            clauses.append("(event_type = ? OR event_type IS NULL)")
            params.append(event_type)
        params.append(limit)
        return self.db.query(
            f"SELECT * FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY COALESCE(event_at, first_seen_at) DESC LIMIT ?",
            params,
        )

    # --- aggregate state --------------------------------------------------

    def recompute(self, event_id: int) -> Row | None:
        """Recalculate an event's aggregate state from its articles.

        Derived, never accumulated: source counts, first/last seen, the event
        time and the confirmation status all come from the linked articles, so
        the status can never claim more than the evidence supports.
        """
        articles = self.articles(event_id)
        if not articles:
            return self.get(event_id)

        current = self.get(event_id)
        if current is None:
            return None

        distinct_sources = {row["source_id"] for row in articles}
        official = {
            row["source_id"] for row in articles if row["source_tier"] in _OFFICIAL_TIERS
        }

        status = self._aggregate_status(articles)
        event_at, precision = self._aggregate_event_time(articles)
        best_times = [from_db(row["best_at"]) for row in articles if row["best_at"]]
        detected = [from_db(row["detected_at"]) for row in articles if row["detected_at"]]

        first_seen = min([t for t in (best_times + detected) if t], default=None)
        last_seen = max([t for t in (best_times + detected) if t], default=None)

        canonical = self._canonical_headline(articles)
        sentiment = self._aggregate_sentiment(articles)

        values: dict[str, Any] = {
            "source_count": len(distinct_sources),
            "official_source_count": len(official),
            "independent_source_count": len(distinct_sources),
            "confirmation_status": status.value,
            "denied": 1 if status is ConfirmationStatus.DENIED else 0,
            "updated_at": self.ts(),
        }
        if canonical:
            values["canonical_headline"] = canonical
        if event_at is not None:
            values["event_at"] = to_db(event_at)
            values["event_at_precision"] = precision
        if first_seen is not None:
            values["first_seen_at"] = to_db(first_seen)
        if last_seen is not None:
            values["last_seen_at"] = to_db(last_seen)
        if sentiment is not None:
            values["sentiment"] = sentiment.value
        if not current.get("event_type"):
            event_type = next((row["event_type"] for row in articles if row["event_type"]), None)
            if event_type:
                values["event_type"] = event_type
                values["category"] = next(
                    (row["category"] for row in articles if row["category"]), None
                )

        previous_status = current["confirmation_status"]
        self.update_by_id(event_id, values)

        if previous_status != status.value:
            # The article that justifies the new status is the evidence.
            trigger = next(
                (row for row in articles if row["status"] == status.value), articles[-1]
            )
            self.history.record(
                to_status=status,
                from_status=previous_status,
                event_id=event_id,
                article_id=int(trigger["id"]),
                source_id=int(trigger["source_id"]),
                changed_at=from_db(trigger["best_at"]) or from_db(trigger["detected_at"]),
                reason=f"evidence from {trigger['source_name']}",
                evidence_url=trigger.get("url"),
            )
        return self.get(event_id)

    @staticmethod
    def _aggregate_status(articles: Sequence[Row]) -> ConfirmationStatus:
        """The event's status, from the strongest evidence attached to it.

        A denial resolves the event regardless of what else is attached: the
        original report stays linked, but the event is DENIED.
        """
        statuses = [
            ConfirmationStatus.parse(row["status"], ConfirmationStatus.UNCONFIRMED)
            for row in articles
        ]
        if ConfirmationStatus.DENIED in statuses:
            return ConfirmationStatus.DENIED
        if not statuses:
            return ConfirmationStatus.UNCONFIRMED
        # More credible outlets raise importance, never confirmation - so this
        # takes the strongest single status, not a count-based promotion.
        return max(statuses, key=lambda status: STATUS_STRENGTH.get(status, 0))

    @staticmethod
    def _aggregate_event_time(
        articles: Sequence[Row],
    ) -> tuple[datetime | None, str | None]:
        """The event's own time: the earliest authoritative timestamp.

        An official filing time wins over any news timestamp, because that is
        when the event is on the record.
        """
        official = [
            row for row in articles
            if row["source_tier"] in _OFFICIAL_TIERS
            and (row["exchange_disseminated_at"] or row["announcement_at"])
        ]
        pool = official or list(articles)
        candidates = [
            (from_db(row["best_at"]), row.get("published_precision"))
            for row in pool
            if row["best_at"]
        ]
        if not candidates:
            return None, None
        return min(candidates, key=lambda pair: pair[0])

    @staticmethod
    def _canonical_headline(articles: Sequence[Row]) -> str | None:
        """Pick the headline that represents the event.

        Preference: an official source's subject line, else the earliest
        credible report. The other headlines remain on their own articles.
        """
        official = [row for row in articles if row["source_tier"] in _OFFICIAL_TIERS]
        pool = official or list(articles)
        pool = sorted(pool, key=lambda row: (row["best_at"] or row["detected_at"] or ""))
        for row in pool:
            headline = row.get("display_headline") or row.get("original_headline")
            if headline:
                return headline
        return None

    @staticmethod
    def _aggregate_sentiment(articles: Sequence[Row]) -> Sentiment | None:
        """Event sentiment, preferring an official source's reading.

        Deterministic: the majority of non-neutral readings wins, and a genuine
        tie stays Neutral rather than picking a side.
        """
        official = [
            Sentiment.parse(row["sentiment"])
            for row in articles
            if row["source_tier"] in _OFFICIAL_TIERS and row["sentiment"]
        ]
        pool = [s for s in official if s] or [
            s for s in (Sentiment.parse(row["sentiment"]) for row in articles) if s
        ]
        if not pool:
            return None
        positive = sum(1 for s in pool if s is Sentiment.POSITIVE)
        negative = sum(1 for s in pool if s is Sentiment.NEGATIVE)
        if positive > negative:
            return Sentiment.POSITIVE
        if negative > positive:
            return Sentiment.NEGATIVE
        return Sentiment.NEUTRAL

    # --- queries ----------------------------------------------------------

    def in_window(
        self,
        window: TimeWindow,
        *,
        statuses: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        """Events whose own time falls inside ``window``."""
        clauses = [
            "COALESCE(event_at, first_seen_at) >= ?",
            "COALESCE(event_at, first_seen_at) < ?",
        ]
        params: list[Any] = [to_db(window.start), to_db(window.end)]
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"confirmation_status IN ({placeholders})")
            params.extend(statuses)
        sql = (
            f"SELECT * FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY importance_score DESC, COALESCE(event_at, first_seen_at) DESC"
        )
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return self.db.query(sql, params)

    def with_sources(self, event_id: int) -> dict[str, Any] | None:
        """An event plus every source that carried it, for display."""
        event = self.get(event_id)
        if event is None:
            return None
        articles = self.articles(event_id)
        return {
            **event,
            "status_history": self.history.transitions(event_id),
            "sources": [
                {
                    "source": row["source_name"],
                    "tier": row["source_tier"],
                    "status": row["status"],
                    "headline": row["original_headline"],
                    "summary": row["summary"],
                    "url": row["url"],
                    "at": row["best_at"],
                    "precision": row["published_precision"],
                    "role": row["link_role"],
                }
                for row in articles
            ],
        }

    def recent(self, limit: int = 50) -> list[Row]:
        return self.all(order_by="COALESCE(event_at, first_seen_at) DESC", limit=limit)

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN source_count > 1 THEN 1 ELSE 0 END) AS multi_source,
                   SUM(CASE WHEN confirmation_status = 'CONFIRMED' THEN 1 ELSE 0 END) AS confirmed,
                   SUM(CASE WHEN confirmation_status = 'REPORTED' THEN 1 ELSE 0 END) AS reported,
                   SUM(CASE WHEN confirmation_status = 'UNCONFIRMED' THEN 1 ELSE 0 END) AS unconfirmed,
                   SUM(CASE WHEN confirmation_status = 'RUMOUR' THEN 1 ELSE 0 END) AS rumour,
                   SUM(CASE WHEN confirmation_status = 'DENIED' THEN 1 ELSE 0 END) AS denied
            FROM events
            """
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


__all__ = ["EventRepository", "StatusHistoryRepository", "make_event_key", "BEST_TIME_SQL"]
