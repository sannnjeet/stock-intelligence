"""Source registry, fetch log and window-coverage repositories.

Together these answer the two questions the spec insists must always be
answerable honestly:

* **Source status** - is each source available, and if not, since when?
* **Window coverage** - how much of the pre-market window did each source
  genuinely cover, and where are the gaps?
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.models.enums import BackfillCapability, SourceHealth, SourceTier
from backend.utils.timeutils import TimeWindow, from_db, now_utc, to_db


class SourceRepository(BaseRepository):
    """The ``sources`` table: one row per configured adapter."""

    table = "sources"

    def register(
        self,
        *,
        name: str,
        adapter: str,
        source_group: str,
        tier: SourceTier | str,
        backfill_capability: BackfillCapability | str,
        url: str | None = None,
        enabled: bool = True,
        verified: bool = False,
        rate_limit_seconds: float | None = None,
        config: dict[str, Any] | None = None,
    ) -> int:
        """Insert or refresh a source from config.

        Health counters are deliberately *not* reset on re-registration, so a
        restart does not erase the fact that a source has been failing.
        """
        stamp = self.ts()
        return self.db.upsert(
            self.table,
            {
                "name": name,
                "adapter": adapter,
                "source_group": source_group,
                "tier": str(tier),
                "backfill_capability": str(backfill_capability),
                "url": url,
                "enabled": self.from_bool(enabled),
                "verified": self.from_bool(verified),
                "rate_limit_seconds": rate_limit_seconds,
                "health": (
                    SourceHealth.DISABLED.value if not enabled else SourceHealth.UNKNOWN.value
                ),
                "config_json": self.dump_json(config),
                "created_at": stamp,
                "updated_at": stamp,
            },
            conflict_columns=["name"],
            update_columns=[
                "adapter",
                "source_group",
                "tier",
                "backfill_capability",
                "url",
                "enabled",
                "verified",
                "rate_limit_seconds",
                "config_json",
                "updated_at",
            ],
        )

    def by_name(self, name: str) -> Row | None:
        return self.find_one("name = ?", [name])

    def id_for(self, name: str) -> int | None:
        row = self.db.query_one("SELECT id FROM sources WHERE name = ?", [name])
        return int(row["id"]) if row else None

    def enabled_sources(self, *, source_group: str | None = None) -> list[Row]:
        where = "enabled = 1"
        params: list[Any] = []
        if source_group:
            where += " AND source_group = ?"
            params.append(source_group)
        return self.find(where, params, order_by="tier, name")

    def set_enabled(self, name: str, enabled: bool) -> int:
        return self.db.update(
            self.table,
            {
                "enabled": self.from_bool(enabled),
                "health": (
                    SourceHealth.DISABLED.value if not enabled else SourceHealth.UNKNOWN.value
                ),
                "updated_at": self.ts(),
            },
            where="name = ?",
            params=[name],
        )

    def set_verified(self, name: str, verified: bool) -> int:
        return self.db.update(
            self.table,
            {"verified": self.from_bool(verified), "updated_at": self.ts()},
            where="name = ?",
            params=[name],
        )

    def record_success(
        self,
        source_id: int,
        *,
        at: datetime | None = None,
    ) -> None:
        stamp = self.ts(at)
        self.db.update(
            self.table,
            {
                "health": SourceHealth.AVAILABLE.value,
                "consecutive_failures": 0,
                "last_fetch_at": stamp,
                "last_success_at": stamp,
                "last_error": None,
                "updated_at": stamp,
            },
            where="id = ?",
            params=[source_id],
        )

    def record_failure(
        self,
        source_id: int,
        *,
        error: str,
        failure_threshold: int = 3,
        at: datetime | None = None,
    ) -> str:
        """Increment the failure counter and return the resulting health."""
        stamp = self.ts(at)
        row = self.get(source_id)
        failures = int((row or {}).get("consecutive_failures") or 0) + 1
        health = (
            SourceHealth.UNAVAILABLE.value
            if failures >= failure_threshold
            else SourceHealth.DEGRADED.value
        )
        self.db.update(
            self.table,
            {
                "health": health,
                "consecutive_failures": failures,
                "last_fetch_at": stamp,
                "last_error": error[:2000],
                "updated_at": stamp,
            },
            where="id = ?",
            params=[source_id],
        )
        return health

    def status_report(self, *, unavailable_after_minutes: int = 45) -> list[dict[str, Any]]:
        """Per-source status for the dashboard's SOURCE STATUS panel.

        A source with no recent success is reported unavailable even if its
        last fetch happened to return HTTP 200 - the honest question is "when
        did this source last actually give us data".
        """
        cutoff = now_utc() - timedelta(minutes=unavailable_after_minutes)
        report: list[dict[str, Any]] = []
        for row in self.all(order_by="source_group, tier, name"):
            last_success = from_db(row.get("last_success_at"))
            health = row.get("health") or SourceHealth.UNKNOWN.value
            if not row.get("enabled"):
                health = SourceHealth.DISABLED.value
            elif last_success is None:
                # Never succeeded, so certainly not "available". But if it has
                # already failed, say so: "unknown" would hide a failure we do
                # know about. Unknown means "never tried".
                if health not in (
                    SourceHealth.DEGRADED.value,
                    SourceHealth.UNAVAILABLE.value,
                ):
                    health = SourceHealth.UNKNOWN.value
            elif last_success < cutoff:
                health = SourceHealth.UNAVAILABLE.value

            report.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "group": row["source_group"],
                    "tier": row["tier"],
                    "backfill_capability": row["backfill_capability"],
                    "enabled": self.to_bool(row.get("enabled")),
                    "verified": self.to_bool(row.get("verified")),
                    "health": health,
                    "consecutive_failures": row.get("consecutive_failures") or 0,
                    "last_fetch_at": row.get("last_fetch_at"),
                    "last_success_at": row.get("last_success_at"),
                    "last_error": row.get("last_error"),
                }
            )
        return report


class FetchLogRepository(BaseRepository):
    """The ``source_fetch_log`` table: every fetch attempt, kept as audit."""

    table = "source_fetch_log"

    def start(
        self,
        source_id: int,
        *,
        window: TimeWindow | None = None,
        at: datetime | None = None,
    ) -> int:
        return self.insert(
            {
                "source_id": source_id,
                "fetch_started_at": self.ts(at),
                "window_start": to_db(window.start) if window else None,
                "window_end": to_db(window.end) if window else None,
            }
        )

    def finish(
        self,
        log_id: int,
        *,
        http_status: int | None = None,
        parse_ok: bool | None = None,
        item_count: int = 0,
        new_item_count: int = 0,
        earliest_item_at: datetime | None = None,
        latest_item_at: datetime | None = None,
        error: str | None = None,
        raw_path: str | None = None,
        at: datetime | None = None,
    ) -> None:
        finished = at or now_utc()
        row = self.get(log_id)
        started = from_db((row or {}).get("fetch_started_at"))
        duration_ms = (
            int((finished - started).total_seconds() * 1000) if started else None
        )
        self.update_by_id(
            log_id,
            {
                "fetch_finished_at": to_db(finished),
                "http_status": http_status,
                "parse_ok": self.from_bool(parse_ok),
                "item_count": item_count,
                "new_item_count": new_item_count,
                "earliest_item_at": to_db(earliest_item_at) if earliest_item_at else None,
                "latest_item_at": to_db(latest_item_at) if latest_item_at else None,
                "duration_ms": duration_ms,
                "error": error[:2000] if error else None,
                "raw_path": raw_path,
            },
        )

    def recent(self, source_id: int | None = None, limit: int = 50) -> list[Row]:
        if source_id is None:
            return self.all(order_by="fetch_started_at DESC", limit=limit)
        return self.find(
            "source_id = ?", [source_id], order_by="fetch_started_at DESC", limit=limit
        )

    def last_success(self, source_id: int) -> Row | None:
        return self.find_one(
            "source_id = ? AND parse_ok = 1 ORDER BY fetch_started_at DESC", [source_id]
        )


def _tail_grace():
    """The shared end-of-window grace period (see collection/coverage.py)."""
    from backend.collection.coverage import TAIL_GRACE

    return TAIL_GRACE


class CoverageRepository(BaseRepository):
    """The ``source_coverage`` table.

    A coverage row states what a source genuinely delivered for a window. The
    pre-market report renders these rows directly, so a gap can never be
    quietly dropped from the output.
    """

    table = "source_coverage"

    def record(
        self,
        *,
        source_id: int,
        window: TimeWindow,
        backfill_capability: BackfillCapability | str,
        covered_from: datetime | None,
        covered_to: datetime | None,
        item_count: int = 0,
        trading_date: date | str | None = None,
        gap_reason: str | None = None,
    ) -> int:
        """Store coverage for one source/window.

        ``complete`` is derived, not supplied: a source is complete only when
        it actually covers the whole window from its start.
        """
        # Same tail grace as backend/collection/coverage.py, so a row stored
        # here can never disagree with the computed coverage.
        from backend.collection.coverage import TAIL_GRACE

        complete = (
            covered_from is not None
            and covered_to is not None
            and covered_from <= window.start
            and covered_to >= window.end - TAIL_GRACE
        )
        if not complete and gap_reason is None:
            gap_reason = self.describe_gap(window, covered_from, covered_to)

        return self.db.upsert(
            self.table,
            {
                "source_id": source_id,
                "trading_date": str(trading_date) if trading_date else None,
                "window_start": to_db(window.start),
                "window_end": to_db(window.end),
                "covered_from": to_db(covered_from) if covered_from else None,
                "covered_to": to_db(covered_to) if covered_to else None,
                "complete": self.from_bool(complete),
                "gap_reason": gap_reason,
                "backfill_capability": str(backfill_capability),
                "item_count": item_count,
                "recorded_at": self.ts(),
            },
            conflict_columns=["source_id", "trading_date", "window_start", "window_end"],
            update_columns=[
                "covered_from",
                "covered_to",
                "complete",
                "gap_reason",
                "backfill_capability",
                "item_count",
                "recorded_at",
            ],
        )

    @staticmethod
    def describe_gap(
        window: TimeWindow,
        covered_from: datetime | None,
        covered_to: datetime | None,
    ) -> str:
        """Plain description of what is missing, for the coverage panel."""
        from backend.utils.timeutils import to_ist

        if covered_from is None or covered_to is None:
            return "no items collected for this window"
        parts: list[str] = []
        if covered_from > window.start:
            a, b = to_ist(window.start), to_ist(covered_from)
            parts.append(
                f"GAP: {a.strftime('%a %H:%M')} -> {b.strftime('%a %H:%M')}"
            )
        if covered_to < window.end - _tail_grace():
            a, b = to_ist(covered_to), to_ist(window.end)
            parts.append(
                f"GAP: {a.strftime('%a %H:%M')} -> {b.strftime('%a %H:%M')}"
            )
        return "; ".join(parts) if parts else "complete"

    def for_window(self, window: TimeWindow, trading_date: date | str | None = None) -> list[Row]:
        where = "window_start = ? AND window_end = ?"
        params: list[Any] = [to_db(window.start), to_db(window.end)]
        if trading_date is not None:
            where += " AND trading_date = ?"
            params.append(str(trading_date))
        return self.find(where, params, order_by="source_id")

    def report(self, window: TimeWindow, trading_date: date | str | None = None) -> list[dict[str, Any]]:
        """Joined coverage rows ready for the WINDOW COVERAGE block."""
        where = "sc.window_start = ? AND sc.window_end = ?"
        params: list[Any] = [to_db(window.start), to_db(window.end)]
        if trading_date is not None:
            where += " AND sc.trading_date = ?"
            params.append(str(trading_date))
        rows = self.db.query(
            f"""
            SELECT s.name        AS source_name,
                   s.source_group AS source_group,
                   s.tier         AS tier,
                   sc.*
            FROM source_coverage sc
            JOIN sources s ON s.id = sc.source_id
            WHERE {where}
            ORDER BY s.source_group, s.name
            """,
            params,
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "source": row["source_name"],
                    "group": row["source_group"],
                    "tier": row["tier"],
                    "backfill_capability": row["backfill_capability"],
                    "covered_from": row["covered_from"],
                    "covered_to": row["covered_to"],
                    "complete": self.to_bool(row["complete"]),
                    "gap_reason": row["gap_reason"],
                    "item_count": row["item_count"],
                }
            )
        return out

    def window_is_complete(self, window: TimeWindow, trading_date: date | str | None = None) -> bool:
        """True only when every recorded source covered the whole window."""
        rows = self.for_window(window, trading_date)
        if not rows:
            return False
        return all(self.to_bool(row["complete"]) for row in rows)


__all__ = ["SourceRepository", "FetchLogRepository", "CoverageRepository"]
