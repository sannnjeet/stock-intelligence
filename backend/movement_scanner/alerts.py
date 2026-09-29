"""Stored movement alerts.

Every alert records all three change measures - from the reference point, from
the previous close and from the day's open - because a stock that gapped up 5%
and drifted to +7% is a different event from one that climbed 7% off an
intraday low, and an alert that cannot tell them apart is not much use later.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.utils.timeutils import to_db


class MovementAlertRepository(BaseRepository):
    """The ``movement_alerts`` table."""

    table = "movement_alerts"

    def store(self, trigger) -> int:
        return self.insert(
            {
                "security_id": trigger.security_id,
                "trigger_type": trigger.trigger_type,
                "direction": trigger.direction,
                "reference_type": trigger.reference_type,
                "window_minutes": trigger.window_minutes,
                "threshold_pct": trigger.threshold_pct,
                "start_time": to_db(trigger.start_time),
                "trigger_time": to_db(trigger.trigger_time),
                "price_start": trigger.price_start,
                "price_trigger": trigger.price_trigger,
                "change_pct": trigger.change_pct,
                "change_from_prev_close_pct": trigger.change_from_prev_close_pct,
                "change_from_open_pct": trigger.change_from_open_pct,
                "volume_ratio": trigger.volume_ratio,
                "volume": trigger.volume,
                "price_band_pct": trigger.price_band_pct,
                "distance_to_circuit_pct": trigger.distance_to_circuit_pct,
                "on_watchlist": self.from_bool(trigger.on_watchlist),
                "created_at": self.ts(),
            }
        )

    def mark_notified(self, alert_id: int, *, at: datetime | None = None) -> None:
        self.update_by_id(alert_id, {"notified_at": self.ts(at)})

    def link_investigation(self, alert_id: int, investigation_id: int) -> None:
        self.update_by_id(alert_id, {"investigation_id": investigation_id})

    def recent(
        self, *, limit: int = 100, watchlist_only: bool = False, trading_date: date | str | None = None
    ) -> list[Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if watchlist_only:
            clauses.append("m.on_watchlist = 1")
        if trading_date is not None:
            day = trading_date.isoformat() if isinstance(trading_date, date) else str(trading_date)
            clauses.append("substr(m.trigger_time, 1, 10) = ?")
            params.append(day)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return self.db.query(
            f"""
            SELECT m.*, s.nse_symbol, s.bse_code, s.company_name,
                   sec.sector AS sector_name, sec.display_name AS sector_display
            FROM movement_alerts m
            JOIN securities s ON s.id = m.security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            {where}
            ORDER BY m.trigger_time DESC
            LIMIT ?
            """,
            params,
        )

    def for_security(self, security_id: int, *, limit: int = 50) -> list[Row]:
        return self.find(
            "security_id = ?", [security_id], order_by="trigger_time DESC", limit=limit
        )

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN direction = 'up' THEN 1 ELSE 0 END) AS up,
                   SUM(CASE WHEN direction = 'down' THEN 1 ELSE 0 END) AS down,
                   SUM(CASE WHEN on_watchlist = 1 THEN 1 ELSE 0 END) AS on_watchlist,
                   SUM(CASE WHEN notified_at IS NOT NULL THEN 1 ELSE 0 END) AS notified,
                   COUNT(DISTINCT security_id) AS securities
            FROM movement_alerts
            """
        )
        stats = {key: int(value or 0) for key, value in (row or {}).items()}
        by_type = self.db.query(
            "SELECT trigger_type, COUNT(*) AS n FROM movement_alerts GROUP BY trigger_type"
        )
        stats["by_trigger_type"] = {row["trigger_type"]: int(row["n"]) for row in by_type}
        return stats


__all__ = ["MovementAlertRepository"]
