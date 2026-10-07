"""Stored investigations.

An investigation is kept whole - its timeline, its findings and the list of
sources it consulted, including the ones that returned nothing. That last part
is what makes a stored investigation readable later: "we searched NSE, BSE,
news and the regulators and found nothing" is a different statement from "we
did not look", and only the recorded source list distinguishes them.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.models.enums import InvestigationStatus
from backend.utils.timeutils import to_db


class InvestigationRepository(BaseRepository):
    """The ``investigations`` table and its linked events."""

    table = "investigations"

    def store(self, investigation) -> int:
        """Write one investigation and its event links."""
        now = self.ts()
        investigation_id = self.insert(
            {
                "security_id": investigation.security_id,
                "movement_alert_id": investigation.movement_alert_id,
                "started_at": to_db(investigation.started_at),
                "completed_at": (
                    to_db(investigation.completed_at)
                    if investigation.completed_at
                    else None
                ),
                "status": investigation.status,
                "movement_start_at": (
                    to_db(investigation.movement_start_at)
                    if investigation.movement_start_at
                    else None
                ),
                "movement_trigger_at": (
                    to_db(investigation.movement_trigger_at)
                    if investigation.movement_trigger_at
                    else None
                ),
                "change_pct": investigation.change_pct,
                "volume_ratio": investigation.volume_ratio,
                "confirmed_count": investigation.confirmed_count,
                "reported_count": investigation.reported_count,
                "unconfirmed_count": investigation.unconfirmed_count,
                "rumour_count": investigation.rumour_count,
                "timing_relation": investigation.timing_relation,
                "lead_lag_seconds": investigation.lead_lag_seconds,
                "conclusion": investigation.conclusion,
                "conclusion_code": investigation.conclusion_code,
                # Recorded even when every count is zero.
                "sources_checked_json": self.dump_json(investigation.sources_checked),
                "findings_json": self.dump_json(investigation.to_dict()),
                "created_at": now,
                "updated_at": now,
            }
        )

        for finding in investigation.findings:
            self.db.upsert(
                "investigation_events",
                {
                    "investigation_id": investigation_id,
                    "event_id": finding.event_id,
                    "relation": finding.relation,
                    "timing_relation": finding.timing_relation,
                    "delta_seconds": finding.delta_seconds,
                    "created_at": now,
                },
                conflict_columns=["investigation_id", "event_id"],
                update_columns=["relation", "timing_relation", "delta_seconds"],
            )

        investigation.investigation_id = investigation_id
        return investigation_id

    # --- reads --------------------------------------------------------------

    def with_security(self, investigation_id: int) -> Row | None:
        return self.db.query_one(
            """
            SELECT i.*, s.nse_symbol, s.bse_code, s.company_name,
                   sec.sector AS sector_name, sec.display_name AS sector_display
            FROM investigations i
            JOIN securities s ON s.id = i.security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            WHERE i.id = ?
            """,
            [investigation_id],
        )

    def recent(self, *, limit: int = 50, security_id: int | None = None, q: str | None = None) -> list[Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if security_id is not None:
            clauses.append("i.security_id = ?")
            params.append(security_id)
        if q and q.strip():
            clauses.append("(s.nse_symbol LIKE ? OR s.company_name LIKE ?)")
            params.extend([f"%{q.strip()}%"] * 2)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return self.db.query(
            f"""
            SELECT i.*, s.nse_symbol, s.company_name,
                   sec.display_name AS sector_display
            FROM investigations i
            JOIN securities s ON s.id = i.security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            {where}
            ORDER BY i.started_at DESC
            LIMIT ?
            """,
            params,
        )

    def for_alert(self, movement_alert_id: int) -> Row | None:
        return self.find_one("movement_alert_id = ?", [movement_alert_id])

    def events(self, investigation_id: int) -> list[Row]:
        return self.db.query(
            """
            SELECT ie.*, e.canonical_headline, e.confirmation_status,
                   e.event_type, e.sentiment, e.event_at
            FROM investigation_events ie
            JOIN events e ON e.id = ie.event_id
            WHERE ie.investigation_id = ?
            ORDER BY ie.delta_seconds
            """,
            [investigation_id],
        )

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(DISTINCT security_id) AS securities,
                   SUM(CASE WHEN status = 'complete' THEN 1 ELSE 0 END) AS complete,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM investigations
            """
        )
        stats = {key: int(value or 0) for key, value in (row or {}).items()}
        by_code = self.db.query(
            "SELECT conclusion_code, COUNT(*) AS n FROM investigations "
            "GROUP BY conclusion_code ORDER BY n DESC"
        )
        stats["by_conclusion"] = {
            row["conclusion_code"]: int(row["n"]) for row in by_code
        }
        return stats


__all__ = ["InvestigationRepository"]
