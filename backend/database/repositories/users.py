"""Personal accounts (the ``users`` table).

A username is letters and numbers only and is unique regardless of case. The
password is stored only as a salted PBKDF2 hash (``backend.api.auth``); the
master account has no hash here, because its password is the one in
``data/.dashboard_auth.json``.

Nothing about a person's Hot Stocks is readable through this repository
except how many they have: the master account's list of accounts shows a
count, never the stocks.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.utils.timeutils import now_utc, to_db

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9]{3,20}$")

#: Names nobody can register: they would look like the owner or the system.
RESERVED_NAMES = frozenset({"admin", "administrator", "master", "owner", "root", "system", "support"})


def username_key(username: str) -> str:
    return (username or "").strip().lower()


def valid_username(username: str) -> bool:
    return bool(USERNAME_PATTERN.match(username or ""))


class UserRepository(BaseRepository):
    """The ``users`` table."""

    table = "users"

    # --- reads -------------------------------------------------------------

    def by_username(self, username: str) -> Row | None:
        return self.find_one("username_key = ?", [username_key(username)])

    def master(self) -> Row | None:
        return self.find_one("is_admin = 1")

    def total(self, *, include_master: bool = False) -> int:
        return self.count(None if include_master else "is_admin = 0")

    def accounts(self) -> list[Row]:
        """Every account with how many stocks it watches - never which."""
        return self.db.query(
            """
            SELECT u.id, u.username, u.is_admin, u.blocked, u.created_at, u.last_login_at,
                   (SELECT COUNT(*) FROM watchlist w
                     WHERE w.user_id = u.id AND w.removed_at IS NULL) AS hot_stocks
            FROM users u
            ORDER BY u.is_admin DESC, u.created_at DESC
            """
        )

    def summary(self, *, at: datetime | None = None) -> dict[str, int]:
        now = at or now_utc()
        week_ago = to_db(now - timedelta(days=7))
        day_ago = to_db(now - timedelta(days=1))
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS new_7d,
                   SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS new_24h,
                   SUM(CASE WHEN last_login_at >= ? THEN 1 ELSE 0 END) AS active_7d,
                   SUM(CASE WHEN blocked = 1 THEN 1 ELSE 0 END) AS blocked
            FROM users WHERE is_admin = 0
            """,
            [week_ago, day_ago, week_ago],
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}

    # --- writes ------------------------------------------------------------

    def create(self, *, username: str, password_hash: str | None, is_admin: bool = False) -> int:
        stamp = self.ts()
        return self.insert(
            {
                "username": username.strip(),
                "username_key": username_key(username),
                "password_hash": password_hash,
                "is_admin": self.from_bool(is_admin),
                "blocked": 0,
                "session_key": secrets.token_urlsafe(16),
                "created_at": stamp,
                "last_login_at": None,
                "updated_at": stamp,
            }
        )

    def ensure_master(self, username: str) -> int:
        """The master account's id, creating it on first use.

        It claims any Hot Stocks rows from before accounts existed: that list
        was the owner's. A changed ``master_username`` renames the account
        rather than creating a second master.
        """
        row = self.master()
        if row is None:
            taken = self.by_username(username)
            if taken is not None:
                # Someone registered the name before the owner had an
                # account. The owner's account takes it; theirs is renamed so
                # they can still sign in and see it in the list.
                self.update_by_id(
                    int(taken["id"]),
                    {
                        "username": f"{taken['username']}{taken['id']}",
                        "username_key": f"{taken['username_key']}{taken['id']}",
                        "updated_at": self.ts(),
                    },
                )
            master_id = self.create(username=username, password_hash=None, is_admin=True)
        else:
            master_id = int(row["id"])
            if row["username_key"] != username_key(username) and self.by_username(username) is None:
                self.update_by_id(
                    master_id,
                    {
                        "username": username,
                        "username_key": username_key(username),
                        "updated_at": self.ts(),
                    },
                )
        self.db.execute("UPDATE watchlist SET user_id = ? WHERE user_id IS NULL", [master_id])
        return master_id

    def record_login(self, user_id: int) -> None:
        self.update_by_id(user_id, {"last_login_at": self.ts(), "updated_at": self.ts()})

    def set_password(self, user_id: int, password_hash: str) -> None:
        """A new password, and a new session key: that person is signed out
        everywhere, and nobody else is."""
        self.update_by_id(
            user_id,
            {
                "password_hash": password_hash,
                "session_key": secrets.token_urlsafe(16),
                "updated_at": self.ts(),
            },
        )

    def set_blocked(self, user_id: int, blocked: bool) -> None:
        self.update_by_id(
            user_id,
            {
                "blocked": self.from_bool(blocked),
                "session_key": secrets.token_urlsafe(16),
                "updated_at": self.ts(),
            },
        )

    @staticmethod
    def view(row: Row | dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "username": row["username"],
            "is_admin": bool(row["is_admin"]),
            "blocked": bool(row["blocked"]),
            "created_at": row["created_at"],
            "last_login_at": row["last_login_at"],
            "hot_stocks": int(row["hot_stocks"]) if "hot_stocks" in row.keys() else None,
        }


__all__ = [
    "RESERVED_NAMES",
    "USERNAME_PATTERN",
    "UserRepository",
    "username_key",
    "valid_username",
]
