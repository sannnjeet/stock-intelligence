"""Article repository.

One row per item from one source. Articles are never merged and never deleted:
deduplication groups them into events while every original is kept, with its
own URL, headline and timestamps (spec sections 12 and 23).

Lookups are done explicitly rather than with ``ON CONFLICT`` because an
article can be identified three different ways - the source's own id, the URL,
or a content hash - and which one applies varies by feed.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.models.enums import GLOBAL_SOURCE_GROUP, ConfirmationStatus, Sentiment
from backend.sources.base import RawItem
from backend.utils.timeutils import PRECISION_UNKNOWN, TimeWindow, from_db, to_db


class ArticleRepository(BaseRepository):
    """The ``articles`` table."""

    table = "articles"

    # --- lookups ----------------------------------------------------------

    def find_existing(self, source_id: int, item: RawItem) -> Row | None:
        """Locate a previously stored copy of ``item``.

        Tried in order of reliability: the source's own identifier, then the
        URL, then the content hash (which catches a feed that changed an item's
        guid but republished the same story).
        """
        if item.external_id:
            found = self.find_one(
                "source_id = ? AND external_id = ?", [source_id, item.external_id]
            )
            if found:
                return found

        url_hash = item.url_hash()
        if url_hash:
            found = self.find_one("source_id = ? AND url_hash = ?", [source_id, url_hash])
            if found:
                return found

        return self.find_one(
            "source_id = ? AND content_hash = ?", [source_id, item.content_hash()]
        )

    def by_url_hash(self, url_hash: str) -> list[Row]:
        """Every source's copy of one URL."""
        return self.find("url_hash = ?", [url_hash], order_by="detected_at")

    def by_content_hash(self, content_hash: str) -> list[Row]:
        return self.find("content_hash = ?", [content_hash], order_by="detected_at")

    # --- writes -----------------------------------------------------------

    def store(
        self,
        item: RawItem,
        *,
        source_id: int,
        status: ConfirmationStatus | str,
        display_headline: str | None = None,
        summary: str | None = None,
        body: str | None = None,
        category: str | None = None,
        event_type: str | None = None,
        sentiment: Sentiment | str | None = None,
        sector: str | None = None,
        is_relevant: bool | None = None,
        filtered_reason: str | None = None,
        importance_score: float | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> tuple[int, bool]:
        """Insert or refresh one article. Returns ``(article_id, is_new)``.

        The **original headline is written once and never overwritten** - a
        later fetch may refresh the display headline, the body, the
        classification or a timestamp that was previously unknown, but the
        words as first published are preserved.
        """
        existing = self.find_existing(source_id, item)
        metadata = dict(item.raw_metadata or {})
        if extra_metadata:
            metadata.update(extra_metadata)

        now = self.ts()
        values: dict[str, Any] = {
            "source_id": source_id,
            "external_id": item.external_id,
            "url": item.url,
            "url_hash": item.url_hash(),
            "content_hash": item.content_hash(),
            "display_headline": display_headline,
            "summary": summary if summary is not None else item.summary,
            "body": body if body is not None else item.body,
            "published_at": to_db(item.published_at),
            "published_precision": item.published_precision or PRECISION_UNKNOWN,
            "announcement_at": to_db(item.announcement_at),
            "source_updated_at": to_db(item.source_updated_at),
            "exchange_received_at": to_db(item.exchange_received_at),
            "exchange_disseminated_at": to_db(item.exchange_disseminated_at),
            "status": str(status),
            "sentiment": str(sentiment) if sentiment else None,
            "category": category,
            "event_type": event_type,
            "sector": sector,
            "language": item.language,
            "importance_score": importance_score,
            "raw_metadata_json": self.dump_json(metadata) if metadata else None,
            "raw_path": item.raw_path,
            "is_relevant": self.from_bool(is_relevant),
            "filtered_reason": filtered_reason,
            "updated_at": now,
        }

        if existing is not None:
            article_id = int(existing["id"])
            # Never regress a known timestamp back to NULL: a feed that drops
            # its pubDate on a later fetch must not erase what we already knew.
            for column in (
                "published_at", "announcement_at", "source_updated_at",
                "exchange_received_at", "exchange_disseminated_at",
            ):
                if values[column] is None and existing.get(column):
                    values[column] = existing[column]
            if values["published_at"] == existing.get("published_at"):
                values["published_precision"] = (
                    existing.get("published_precision") or values["published_precision"]
                )
            for column in ("summary", "body", "display_headline", "url"):
                if not values[column] and existing.get(column):
                    values[column] = existing[column]
            self.update_by_id(article_id, values)
            return article_id, False

        values["original_headline"] = item.original_headline
        values["detected_at"] = to_db(item.detected_at)
        values["created_at"] = now
        return self.insert(values), True

    def mark_filtered(self, article_id: int, *, relevant: bool, reason: str | None) -> None:
        """Record a filtering decision. The row is kept either way."""
        self.update_by_id(
            article_id,
            {
                "is_relevant": self.from_bool(relevant),
                "filtered_reason": reason,
                "updated_at": self.ts(),
            },
        )

    def set_classification(
        self,
        article_id: int,
        *,
        category: str | None,
        event_type: str | None,
        sentiment: str | None,
        sector: str | None = None,
    ) -> None:
        self.update_by_id(
            article_id,
            {
                "category": category,
                "event_type": event_type,
                "sentiment": sentiment,
                "sector": sector,
                "updated_at": self.ts(),
            },
        )

    def set_status(self, article_id: int, status: ConfirmationStatus | str) -> None:
        self.update_by_id(article_id, {"status": str(status), "updated_at": self.ts()})

    # --- window queries ---------------------------------------------------

    def in_window(
        self,
        window: TimeWindow,
        *,
        relevant_only: bool = True,
        source_ids: Sequence[int] | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        """Articles whose best-known time falls inside ``window``.

        Ordering uses ``COALESCE`` over the authoritative timestamps, matching
        :attr:`RawItem.best_time`: exchange dissemination, then announcement,
        then publication. Items with no known time are deliberately excluded -
        they cannot be placed in a window, and are surfaced separately by
        :meth:`undated_in_window`.
        """
        best = (
            "COALESCE(exchange_disseminated_at, announcement_at, published_at, source_updated_at)"
        )
        clauses = [f"{best} IS NOT NULL", f"{best} >= ?", f"{best} < ?"]
        params: list[Any] = [to_db(window.start), to_db(window.end)]

        if relevant_only:
            clauses.append("(is_relevant IS NULL OR is_relevant = 1)")
        if source_ids:
            placeholders = ", ".join("?" for _ in source_ids)
            clauses.append(f"source_id IN ({placeholders})")
            params.extend(source_ids)

        sql = (
            f"SELECT *, {best} AS best_at FROM articles "
            f"WHERE {' AND '.join(clauses)} ORDER BY best_at DESC"
        )
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return self.db.query(sql, params)

    def undated_in_window(self, *, detected_window: TimeWindow, limit: int = 200) -> list[Row]:
        """Articles with no usable timestamp, detected inside ``detected_window``.

        Kept and surfaced rather than dated by detection time, so the reports
        can say "N items had no published time" instead of silently placing
        them.
        """
        best = (
            "COALESCE(exchange_disseminated_at, announcement_at, published_at, source_updated_at)"
        )
        return self.db.query(
            f"SELECT * FROM articles WHERE {best} IS NULL "
            "AND detected_at >= ? AND detected_at < ? ORDER BY detected_at DESC LIMIT ?",
            [to_db(detected_window.start), to_db(detected_window.end), limit],
        )

    def coverage_bounds(
        self, source_id: int, window: TimeWindow
    ) -> tuple[datetime | None, datetime | None, int]:
        """``(earliest, latest, count)`` of stored items for one source.

        This is the **aggregate** coverage that a report uses. It differs from
        a single fetch's coverage: a feed polled all afternoon covers far more
        of the window than its last fetch alone could show.
        """
        best = (
            "COALESCE(exchange_disseminated_at, announcement_at, published_at, source_updated_at)"
        )
        row = self.db.query_one(
            f"SELECT MIN({best}) AS earliest, MAX({best}) AS latest, COUNT(*) AS n "
            f"FROM articles WHERE source_id = ? AND {best} >= ? AND {best} < ?",
            [source_id, to_db(window.start), to_db(window.end)],
        )
        if not row or not row["n"]:
            return None, None, 0
        return from_db(row["earliest"]), from_db(row["latest"]), int(row["n"])

    def count_in_window(self, window: TimeWindow, *, relevant_only: bool = True) -> int:
        best = (
            "COALESCE(exchange_disseminated_at, announcement_at, published_at, source_updated_at)"
        )
        where = f"{best} >= ? AND {best} < ?"
        if relevant_only:
            where += " AND (is_relevant IS NULL OR is_relevant = 1)"
        return self.db.count(
            "articles", where=where, params=[to_db(window.start), to_db(window.end)]
        )

    # --- reporting --------------------------------------------------------

    def recent(
        self,
        limit: int = 50,
        *,
        relevant_only: bool = True,
        exclude_group: str | None = None,
    ) -> list[Row]:
        where = "(is_relevant IS NULL OR is_relevant = 1)" if relevant_only else "1 = 1"
        params: list[Any] = []
        if exclude_group:
            where += " AND s.source_group != ?"
            params.append(exclude_group)
        return self.db.query(
            f"""
            SELECT a.*, s.name AS source_name, s.tier AS source_tier
            FROM articles a JOIN sources s ON s.id = a.source_id
            WHERE {where}
            ORDER BY a.detected_at DESC LIMIT ?
            """,
            [*params, limit],
        )

    def unclustered(
        self, limit: int = 500, *, exclude: Collection[int] | None = None
    ) -> list[Row]:
        """Relevant articles not yet attached to an event.

        ``exclude`` skips article ids the caller has already tried and failed
        on, so a batched drain cannot re-fetch the same poison row forever.
        World-news articles are never clustered: they belong to the Global
        News tab, not to the Indian event pipeline and its reports.
        """
        skip = [int(article_id) for article_id in exclude] if exclude else []
        holes = ", ".join("?" for _ in skip)
        clause = f" AND a.id NOT IN ({holes})" if skip else ""
        return self.db.query(
            f"""
            SELECT a.* FROM articles a
            JOIN sources s ON s.id = a.source_id
            LEFT JOIN article_events ae ON ae.article_id = a.id
            WHERE ae.article_id IS NULL AND a.is_relevant = 1
              AND s.source_group != ?{clause}
            ORDER BY a.detected_at LIMIT ?
            """,
            [GLOBAL_SOURCE_GROUP, *skip, limit],
        )

    def unclustered_count(self) -> int:
        """How many relevant articles still have no event."""
        return int(
            self.db.scalar(
                """
                SELECT COUNT(*) FROM articles a
                JOIN sources s ON s.id = a.source_id
                LEFT JOIN article_events ae ON ae.article_id = a.id
                WHERE ae.article_id IS NULL AND a.is_relevant = 1
                  AND s.source_group != ?
                """,
                [GLOBAL_SOURCE_GROUP],
            )
            or 0
        )

    def stats(self, *, exclude_group: str | None = None) -> dict[str, Any]:
        """Counts for the dashboard and the phase report.

        ``exclude_group`` leaves one source group out - the News Feed counts
        the Indian pipeline, not the Global News feeds.
        """
        best = (
            "COALESCE(a.exchange_disseminated_at, a.announcement_at, a.published_at, "
            "a.source_updated_at)"
        )
        where = "WHERE s.source_group IS NULL OR s.source_group != ?" if exclude_group else ""
        row = self.db.query_one(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN a.is_relevant = 1 THEN 1 ELSE 0 END) AS relevant,
                   SUM(CASE WHEN a.is_relevant = 0 THEN 1 ELSE 0 END) AS filtered_out,
                   SUM(CASE WHEN {best} IS NULL THEN 1 ELSE 0 END) AS undated,
                   SUM(CASE WHEN a.published_precision = 'day' THEN 1 ELSE 0 END) AS date_only
            FROM articles a LEFT JOIN sources s ON s.id = a.source_id
            {where}
            """,
            [exclude_group] if exclude_group else [],
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


__all__ = ["ArticleRepository"]
