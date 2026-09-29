"""Stored pre-market reports.

A report is kept as generated - JSON, Markdown and Daybook text together with
the coverage that applied at the time. That last part matters: a report read
back a week later must still show the gaps it was built with, otherwise a
thin report from a broken feed becomes indistinguishable from a quiet night.

Reports are append-only. Regenerating for the same trading date adds a new
row rather than overwriting, so it stays possible to ask what the 08:25 report
said before the 08:29 filing arrived.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.utils.timeutils import to_db


class PreMarketReportRepository(BaseRepository):
    """The ``pre_market_reports`` table."""

    table = "pre_market_reports"

    def store(
        self,
        *,
        trading_date: date | str,
        window_start: datetime,
        window_end: datetime,
        generated_at: datetime,
        report_json: dict[str, Any],
        report_markdown: str | None = None,
        report_html: str | None = None,
        daybook_text: str | None = None,
        coverage_json: dict[str, Any] | None = None,
        market_context: str | None = None,
        event_count: int = 0,
        stock_count: int = 0,
        sector_count: int = 0,
        complete: bool = False,
    ) -> int:
        day = trading_date.isoformat() if isinstance(trading_date, date) else str(trading_date)
        return self.insert(
            {
                "trading_date": day,
                "window_start": to_db(window_start),
                "window_end": to_db(window_end),
                "generated_at": to_db(generated_at),
                "market_context": market_context,
                "report_json": self.dump_json(report_json),
                "report_html": report_html,
                "report_markdown": report_markdown,
                "daybook_text": daybook_text,
                "coverage_json": self.dump_json(coverage_json) if coverage_json else None,
                "event_count": event_count,
                "stock_count": stock_count,
                "sector_count": sector_count,
                "complete": self.from_bool(complete),
                "created_at": self.ts(),
            }
        )

    def latest(self, trading_date: date | str | None = None) -> Row | None:
        """The most recent report, for a given trading date or overall."""
        if trading_date is None:
            return self.db.query_one(
                "SELECT * FROM pre_market_reports "
                "ORDER BY trading_date DESC, generated_at DESC LIMIT 1"
            )
        day = trading_date.isoformat() if isinstance(trading_date, date) else str(trading_date)
        return self.db.query_one(
            "SELECT * FROM pre_market_reports WHERE trading_date = ? "
            "ORDER BY generated_at DESC LIMIT 1",
            [day],
        )

    def history(self, limit: int = 30) -> list[Row]:
        """Every stored report, newest first, without the heavy payloads."""
        return self.db.query(
            """
            SELECT id, trading_date, window_start, window_end, generated_at,
                   event_count, stock_count, sector_count, complete
            FROM pre_market_reports
            ORDER BY trading_date DESC, generated_at DESC
            LIMIT ?
            """,
            [limit],
        )

    def for_date(self, trading_date: date | str) -> list[Row]:
        """Every generation for one trading date, oldest first.

        Useful precisely because a later report can differ from an earlier
        one: an 08:29 filing changes what the 08:25 report could have said.
        """
        day = trading_date.isoformat() if isinstance(trading_date, date) else str(trading_date)
        return self.db.query(
            "SELECT * FROM pre_market_reports WHERE trading_date = ? "
            "ORDER BY generated_at",
            [day],
        )

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN complete = 1 THEN 1 ELSE 0 END) AS complete,
                   COUNT(DISTINCT trading_date) AS trading_dates
            FROM pre_market_reports
            """
        )
        stats = {key: int(value or 0) for key, value in (row or {}).items()}
        stats["incomplete"] = stats.get("total", 0) - stats.get("complete", 0)
        return stats


__all__ = ["PreMarketReportRepository"]
