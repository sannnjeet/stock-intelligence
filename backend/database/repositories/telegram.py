"""Personal Telegram alerts: links, one-time link codes, and what was sent.

A person connects their own Telegram by opening a one-time link from their
account menu (``t.me/<bot>?start=<code>``). The code is random, single-use
and expires, so a link that leaks later connects nobody.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any, Iterable

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.jobs import SettingsRepository
from backend.utils.timeutils import now_utc, to_db

#: What each preference covers. DENIED is the company's official word, so it
#: travels with the official filings.
PREFERENCE_FOR_STATUS = {
    "CONFIRMED": "send_confirmed",
    "DENIED": "send_confirmed",
    "REPORTED": "send_reported",
    "UNCONFIRMED": "send_unconfirmed",
    "RUMOUR": "send_unconfirmed",
}
PREFERENCES = ("send_confirmed", "send_reported", "send_unconfirmed")

OFFSET_KEY = "telegram.update_offset"
BOT_NAME_KEY = "telegram.bot_username"
LAST_POLL_KEY = "telegram.last_poll_at"
LAST_ERROR_KEY = "telegram.last_error"


class TelegramRepository(BaseRepository):
    """``telegram_links``, ``telegram_link_codes`` and ``personal_alerts_sent``."""

    table = "telegram_links"

    def __init__(self, db) -> None:
        super().__init__(db)
        self.settings = SettingsRepository(db)

    # --- link codes --------------------------------------------------------

    def new_code(self, user_id: int, *, minutes: int, at: datetime | None = None) -> tuple[str, datetime]:
        """A fresh single-use code for this person; older ones stop working."""
        now = at or now_utc()
        expires = now + timedelta(minutes=minutes)
        self.db.execute("DELETE FROM telegram_link_codes WHERE user_id = ? OR expires_at < ?", [user_id, to_db(now)])
        code = secrets.token_urlsafe(12)
        self.db.insert(
            "telegram_link_codes",
            {"code": code, "user_id": user_id, "created_at": to_db(now), "expires_at": to_db(expires)},
        )
        return code, expires

    def redeem_code(self, code: str, *, at: datetime | None = None) -> int | None:
        """The account a code belongs to, if it is still valid. Used up either way."""
        row = self.db.query_one("SELECT * FROM telegram_link_codes WHERE code = ?", [code])
        if row is None:
            return None
        self.db.execute("DELETE FROM telegram_link_codes WHERE code = ?", [code])
        if row["expires_at"] < to_db(at or now_utc()):
            return None
        return int(row["user_id"])

    # --- links -------------------------------------------------------------

    def link_for(self, user_id: int) -> Row | None:
        return self.find_one("user_id = ?", [user_id])

    def link(self, user_id: int, *, chat_id: str, chat_name: str | None) -> None:
        """Connect (or reconnect) a person's chat. Their preferences are kept."""
        stamp = self.ts()
        self.db.upsert(
            self.table,
            {
                "user_id": user_id,
                "chat_id": str(chat_id),
                "chat_name": chat_name,
                "linked_at": stamp,
                "paused": 0,
                "last_error": None,
                "updated_at": stamp,
            },
            conflict_columns=["user_id"],
            update_columns=["chat_id", "chat_name", "linked_at", "paused", "last_error", "updated_at"],
        )

    def unlink(self, user_id: int) -> bool:
        return self.db.execute("DELETE FROM telegram_links WHERE user_id = ?", [user_id]) > 0

    def accounts_for_chat(self, chat_id: str) -> list[Row]:
        return self.db.query(
            """
            SELECT l.*, u.username, u.blocked
            FROM telegram_links l JOIN users u ON u.id = l.user_id
            WHERE l.chat_id = ?
            """,
            [str(chat_id)],
        )

    def active_links(self) -> list[Row]:
        """Everyone who should get alerts now: linked, not paused, not blocked."""
        return self.db.query(
            """
            SELECT l.*, u.username
            FROM telegram_links l JOIN users u ON u.id = l.user_id
            WHERE l.paused = 0 AND u.blocked = 0
            ORDER BY l.user_id
            """
        )

    def set_preferences(self, user_id: int, **values: bool) -> None:
        update = {key: self.from_bool(bool(value)) for key, value in values.items() if key in PREFERENCES or key == "paused"}
        if not update:
            return
        update["updated_at"] = self.ts()
        self.db.update(self.table, update, where="user_id = ?", params=[user_id])

    def pause_chat(self, chat_id: str, *, reason: str | None = None) -> int:
        return self.db.update(
            self.table,
            {"paused": 1, "last_error": reason, "updated_at": self.ts()},
            where="chat_id = ?",
            params=[str(chat_id)],
        )

    def record_delivery(self, user_id: int, *, error: str | None) -> None:
        values: dict[str, Any] = {"last_error": error, "updated_at": self.ts()}
        if error is None:
            values["last_sent_at"] = self.ts()
        self.db.update(self.table, values, where="user_id = ?", params=[user_id])

    # --- what was sent -----------------------------------------------------

    def sent_statuses(self, user_id: int, event_ids: Iterable[int]) -> dict[int, str]:
        ids = [int(i) for i in event_ids]
        if not ids:
            return {}
        holes = ", ".join("?" for _ in ids)
        rows = self.db.query(
            f"SELECT event_id, status_sent FROM personal_alerts_sent WHERE user_id = ? AND event_id IN ({holes})",
            [user_id, *ids],
        )
        return {int(row["event_id"]): row["status_sent"] for row in rows}

    def record_sent(self, user_id: int, event_id: int, status: str) -> None:
        self.db.upsert(
            "personal_alerts_sent",
            {"user_id": user_id, "event_id": event_id, "status_sent": status, "sent_at": self.ts()},
            conflict_columns=["user_id", "event_id"],
            update_columns=["status_sent", "sent_at"],
        )

    def sent_count(self, user_id: int) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM personal_alerts_sent WHERE user_id = ?", [user_id]) or 0)

    # --- the bot's own state -------------------------------------------------

    def offset(self) -> int | None:
        value = self.settings.get_value(OFFSET_KEY)
        return int(value) if value is not None else None

    def set_offset(self, offset: int) -> None:
        self.settings.set(OFFSET_KEY, int(offset))

    def bot_username(self) -> str | None:
        return self.settings.get_value(BOT_NAME_KEY)

    def set_bot_username(self, name: str) -> None:
        self.settings.set(BOT_NAME_KEY, name)

    def mark_polled(self, *, error: str | None = None) -> None:
        self.settings.set(LAST_POLL_KEY, now_utc())
        self.settings.set(LAST_ERROR_KEY, error)

    def service_state(self) -> dict[str, Any]:
        return {
            "last_poll_at": self.settings.get_value(LAST_POLL_KEY),
            "last_error": self.settings.get_value(LAST_ERROR_KEY),
        }

    @staticmethod
    def view(row: Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "chat_name": row["chat_name"],
            "linked_at": row["linked_at"],
            "paused": bool(row["paused"]),
            "send_confirmed": bool(row["send_confirmed"]),
            "send_reported": bool(row["send_reported"]),
            "send_unconfirmed": bool(row["send_unconfirmed"]),
            "last_sent_at": row["last_sent_at"],
            "last_error": row["last_error"],
        }


__all__ = [
    "PREFERENCES",
    "PREFERENCE_FOR_STATUS",
    "TelegramRepository",
]
