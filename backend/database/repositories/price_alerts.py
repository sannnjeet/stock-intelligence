"""Price alerts: each person's own levels, and when each last fired.

Every read and write here is for one account (``user_id``), except
:meth:`PriceAlertRepository.armed`, which the alert service uses to find
every switched-on alert whose owner has a connected, unpaused Telegram chat.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository


class PriceAlertRepository(BaseRepository):
    """``price_alerts``."""

    table = "price_alerts"

    def create(
        self,
        user_id: int,
        *,
        kind: str,
        symbol: str,
        name: str | None,
        condition: str,
        value: float,
        repeat: str,
        note: str | None,
        price_at_set: float | None,
    ) -> int:
        stamp = self.ts()
        return self.db.insert(
            self.table,
            {
                "user_id": user_id, "kind": kind, "symbol": symbol, "name": name,
                "condition": condition, "value": float(value), "repeat": repeat, "note": note,
                "price_at_set": price_at_set, "active": 1, "created_at": stamp, "updated_at": stamp,
            },
        )

    def for_user(self, user_id: int) -> list[Row]:
        """Switched-on alerts first, newest first within each."""
        return self.db.query(
            "SELECT * FROM price_alerts WHERE user_id = ? ORDER BY active DESC, created_at DESC, id DESC",
            [user_id],
        )

    def get_for(self, user_id: int, alert_id: int) -> Row | None:
        return self.find_one("id = ? AND user_id = ?", [alert_id, user_id])

    def count_for(self, user_id: int, *, active_only: bool = False) -> int:
        where = "user_id = ? AND active = 1" if active_only else "user_id = ?"
        return self.count(where, [user_id])

    def set_active(self, user_id: int, alert_id: int, active: bool) -> bool:
        values: dict[str, Any] = {"active": self.from_bool(active), "updated_at": self.ts()}
        if active:
            values["last_error"] = None
        return self.db.update(self.table, values, where="id = ? AND user_id = ?", params=[alert_id, user_id]) > 0

    def delete_for(self, user_id: int, alert_id: int) -> bool:
        return self.db.execute("DELETE FROM price_alerts WHERE id = ? AND user_id = ?", [alert_id, user_id]) > 0

    # --- the alert service ---------------------------------------------------

    def armed(self) -> list[Row]:
        """Switched-on alerts of accounts with a connected, unpaused chat."""
        return self.db.query(
            """
            SELECT a.*, l.chat_id, u.username
            FROM price_alerts a
            JOIN telegram_links l ON l.user_id = a.user_id AND l.paused = 0
            JOIN users u ON u.id = a.user_id AND u.blocked = 0
            WHERE a.active = 1
            ORDER BY a.user_id, a.id
            """
        )

    def mark_triggered(self, alert_id: int, *, price: float, at: datetime, keep_active: bool) -> None:
        """Sent: a one-time alert switches itself off; a daily one waits for tomorrow."""
        stamp = self.ts(at)
        self.db.execute(
            """
            UPDATE price_alerts
            SET triggered_at = ?, triggered_price = ?, trigger_count = trigger_count + 1,
                active = ?, last_error = NULL, updated_at = ?
            WHERE id = ?
            """,
            [stamp, float(price), 1 if keep_active else 0, stamp, alert_id],
        )

    def record_error(self, alert_id: int, error: str | None) -> None:
        self.db.update(self.table, {"last_error": error, "updated_at": self.ts()}, where="id = ?", params=[alert_id])

    @staticmethod
    def view(row: Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "kind": row["kind"],
            "symbol": row["symbol"],
            "name": row["name"],
            "condition": row["condition"],
            "value": row["value"],
            "repeat": row["repeat"],
            "note": row["note"],
            "price_at_set": row["price_at_set"],
            "active": bool(row["active"]),
            "created_at": row["created_at"],
            "triggered_at": row["triggered_at"],
            "triggered_price": row["triggered_price"],
            "trigger_count": int(row["trigger_count"] or 0),
            "last_error": row["last_error"],
        }


__all__ = ["PriceAlertRepository"]
