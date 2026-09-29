"""Job-run and key/value settings repositories."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.models.enums import JobStatus
from backend.utils.timeutils import from_db, now_utc, to_db


class JobRepository(BaseRepository):
    """The ``jobs`` table: one row per scheduler job run.

    Kept so the dashboard can show when the pre-market chain last ran and
    whether it succeeded - a report generated after a failed collection run
    must not look the same as a clean one.
    """

    table = "jobs"

    def start(self, name: str, handler: str | None = None, *, at: datetime | None = None) -> int:
        stamp = self.ts(at)
        return self.insert(
            {
                "name": name,
                "handler": handler,
                "started_at": stamp,
                "status": JobStatus.RUNNING.value,
                "created_at": stamp,
            }
        )

    def finish(
        self,
        job_id: int,
        *,
        status: JobStatus | str = JobStatus.SUCCESS,
        items: int | None = None,
        new_items: int | None = None,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> int:
        finished = at or now_utc()
        row = self.get(job_id)
        started = from_db((row or {}).get("started_at"))
        duration_ms = int((finished - started).total_seconds() * 1000) if started else None
        self.update_by_id(
            job_id,
            {
                "finished_at": to_db(finished),
                "status": str(status),
                "duration_ms": duration_ms,
                "items": items,
                "new_items": new_items,
                "error": error[:4000] if error else None,
                "detail_json": self.dump_json(detail),
            },
        )
        return duration_ms or 0

    def record_skipped(self, name: str, reason: str, *, handler: str | None = None) -> int:
        """Log a job that was gated off (not a trading day, market closed).

        Skips are recorded rather than silent, so "no pre-market report today"
        always has a visible reason.
        """
        stamp = self.ts()
        return self.insert(
            {
                "name": name,
                "handler": handler,
                "started_at": stamp,
                "finished_at": stamp,
                "status": JobStatus.SKIPPED.value,
                "duration_ms": 0,
                "error": None,
                "detail_json": self.dump_json({"reason": reason}),
                "created_at": stamp,
            }
        )

    def last_run(self, name: str) -> Row | None:
        return self.find_one("name = ? ORDER BY started_at DESC", [name])

    def last_success(self, name: str) -> Row | None:
        return self.find_one(
            "name = ? AND status = ? ORDER BY started_at DESC",
            [name, JobStatus.SUCCESS.value],
        )

    def recent(self, limit: int = 50, *, name: str | None = None) -> list[Row]:
        if name:
            return self.find("name = ?", [name], order_by="started_at DESC", limit=limit)
        return self.all(order_by="started_at DESC", limit=limit)

    def summary(self) -> list[dict[str, Any]]:
        """Latest outcome per job name, for the dashboard system panel."""
        rows = self.db.query(
            """
            SELECT j.name,
                   j.handler,
                   j.status,
                   j.started_at,
                   j.finished_at,
                   j.duration_ms,
                   j.items,
                   j.error
            FROM jobs j
            JOIN (
                SELECT name, MAX(started_at) AS latest
                FROM jobs GROUP BY name
            ) last ON last.name = j.name AND last.latest = j.started_at
            ORDER BY j.name
            """
        )
        return [dict(row) for row in rows]

    def stuck_running(self, older_than_minutes: int = 120) -> list[Row]:
        """Runs still marked running long after they started - i.e. the
        process died mid-job. Surfaced rather than left looking healthy."""
        cutoff = to_db(now_utc())
        rows = self.find(
            "status = ? AND started_at < ?",
            [JobStatus.RUNNING.value, cutoff],
            order_by="started_at DESC",
        )
        threshold = older_than_minutes * 60
        out: list[Row] = []
        for row in rows:
            started = from_db(row["started_at"])
            if started and (now_utc() - started).total_seconds() > threshold:
                out.append(row)
        return out


class SettingsRepository(BaseRepository):
    """The ``settings`` table: small runtime key/value state.

    This is for internal markers (collector cursors, last-run stamps), not for
    user configuration - that lives in ``config/*.yaml`` where the user can see
    and edit it.
    """

    table = "settings"

    def set(self, key: str, value: Any) -> None:
        if isinstance(value, bool):
            value_type, text = "bool", "1" if value else "0"
        elif isinstance(value, int):
            value_type, text = "int", str(value)
        elif isinstance(value, float):
            value_type, text = "float", repr(value)
        elif isinstance(value, datetime):
            value_type, text = "datetime", to_db(value)
        elif isinstance(value, (dict, list)):
            value_type, text = "json", json.dumps(value, ensure_ascii=False, default=str)
        elif value is None:
            value_type, text = "none", None
        else:
            value_type, text = "str", str(value)

        self.db.upsert(
            self.table,
            {
                "key": key,
                "value": text,
                "value_type": value_type,
                "updated_at": self.ts(),
            },
            conflict_columns=["key"],
            update_columns=["value", "value_type", "updated_at"],
        )

    def get_value(self, key: str, default: Any = None) -> Any:
        row = self.db.query_one(
            "SELECT value, value_type FROM settings WHERE key = ?", [key]
        )
        if row is None:
            return default
        text, value_type = row["value"], row["value_type"]
        if value_type == "none" or text is None:
            return None
        try:
            if value_type == "bool":
                return text == "1"
            if value_type == "int":
                return int(text)
            if value_type == "float":
                return float(text)
            if value_type == "datetime":
                return from_db(text)
            if value_type == "json":
                return json.loads(text)
        except (TypeError, ValueError):
            return default
        return text

    def delete(self, key: str) -> int:
        return self.db.execute("DELETE FROM settings WHERE key = ?", [key])

    def keys(self, prefix: str | None = None) -> list[str]:
        if prefix:
            rows = self.db.query(
                "SELECT key FROM settings WHERE key LIKE ? ORDER BY key", [f"{prefix}%"]
            )
        else:
            rows = self.db.query("SELECT key FROM settings ORDER BY key")
        return [row["key"] for row in rows]


__all__ = ["JobRepository", "SettingsRepository"]
