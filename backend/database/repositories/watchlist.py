"""The Hot Stocks watchlist (spec section 17).

Two rules shape this table:

* **Removing a stock never deletes the row.** ``removed_at`` is set instead,
  so later research can ask how watched stocks behaved after being added -
  which is the whole point of recording when they were added. Re-adding a
  removed stock revives the same row, keeping its original ``added_at``.
* **Membership changes display and alerting only.** The spec is explicit
  (section 14): "Watchlist membership affects display priority and alerting
  only; it must not change the stored importance score." Nothing here writes
  to an importance score.

An entry is keyed on ``security_id``, which means a stock added by symbol, by
BSE code or by name is the same entry - the entity layer resolved all three to
one ISIN before it got here.

**Each account has its own list.** ``WatchlistRepository(db, user_id=...)``
reads and writes only that person's entries. Without a ``user_id`` it reads
everyone's - which is what the system itself needs: the movement scanner and
the stored Pre-Market report cover every watched stock, and each person is
then shown only their own (``backend.premarket.personal``).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.utils.timeutils import now_utc, to_db


class WatchlistRepository(BaseRepository):
    """The ``watchlist`` table."""

    table = "watchlist"

    def __init__(self, db, *, user_id: int | None = None) -> None:
        super().__init__(db)
        #: The account whose list this is; None reads every account's.
        self.user_id = user_id

    def _mine(self, column: str = "user_id") -> tuple[str, list[Any]]:
        """The clause that keeps a query to this account's rows."""
        if self.user_id is None:
            return "", []
        return f" AND {column} = ?", [self.user_id]

    # --- reads -------------------------------------------------------------

    def active(self, *, order_by: str = "pinned DESC, added_at DESC") -> list[Row]:
        """Every stock currently watched, with its security."""
        mine, params = self._mine("w.user_id")
        return self.db.query(
            f"""
            SELECT w.*, s.isin, s.nse_symbol, s.bse_code, s.company_name,
                   s.in_fno, s.price_band_pct, s.index_membership_json,
                   sec.sector AS sector_name, sec.display_name AS sector_display
            FROM watchlist w
            JOIN securities s ON s.id = w.security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            WHERE w.removed_at IS NULL{mine}
            ORDER BY w.{order_by}
            """,
            params,
        )

    def entry_for(self, security_id: int, *, include_removed: bool = False) -> Row | None:
        """This account's entry for a stock (an unowned one with no account)."""
        where = "security_id = ?"
        params: list[Any] = [security_id]
        if self.user_id is None:
            where += " AND user_id IS NULL"
        else:
            where += " AND user_id = ?"
            params.append(self.user_id)
        if not include_removed:
            where += " AND removed_at IS NULL"
        return self.find_one(where, params)

    def is_watched(self, security_id: int | None) -> bool:
        if security_id is None:
            return False
        mine, params = self._mine()
        return self.exists(
            f"security_id = ? AND removed_at IS NULL{mine}", [int(security_id), *params]
        )

    def watched_security_ids(self) -> set[int]:
        """Used by the scanner: these are always monitored, whatever the cap."""
        mine, params = self._mine()
        rows = self.db.query(
            f"SELECT DISTINCT security_id FROM watchlist WHERE removed_at IS NULL{mine}",
            params,
        )
        return {int(row["security_id"]) for row in rows}

    def history(self, limit: int = 100) -> list[Row]:
        """Every entry ever, including removed ones."""
        mine, params = self._mine("w.user_id")
        return self.db.query(
            f"""
            SELECT w.*, s.nse_symbol, s.company_name
            FROM watchlist w
            JOIN securities s ON s.id = w.security_id
            WHERE 1 = 1{mine}
            ORDER BY w.added_at DESC
            LIMIT ?
            """,
            [*params, limit],
        )

    # --- writes ------------------------------------------------------------

    def add(
        self,
        *,
        security_id: int,
        note: str | None = None,
        tags: Sequence[str] | None = None,
        pinned: bool = False,
        expires_at: datetime | None = None,
        alert_settings: dict[str, Any] | None = None,
    ) -> tuple[int, bool]:
        """Add a stock, or revive it if it was removed.

        Returns ``(watchlist_id, created)``. ``created`` is false when the
        stock was already watched or is being revived, so the caller can tell
        the user which happened instead of silently doing nothing.
        """
        now = self.ts()
        existing = self.entry_for(security_id, include_removed=True)

        values: dict[str, Any] = {
            "note": note,
            "tags_json": self.dump_json(list(tags)) if tags else None,
            "pinned": self.from_bool(pinned),
            "expires_at": to_db(expires_at),
            "alert_settings_json": self.dump_json(alert_settings) if alert_settings else None,
            "updated_at": now,
        }

        if existing is not None:
            entry_id = int(existing["id"])
            was_removed = existing["removed_at"] is not None
            if was_removed:
                # Revive rather than insert: the original added_at is part of
                # the record, and a second row would double-count the stock.
                values["removed_at"] = None
            # Keep whatever the caller did not supply.
            values = {
                key: value
                for key, value in values.items()
                if value is not None or key in {"removed_at"}
            }
            self.update_by_id(entry_id, values)
            return entry_id, False

        values.update(
            {
                "security_id": security_id,
                "user_id": self.user_id,
                "added_at": now,
                "removed_at": None,
                "created_at": now,
            }
        )
        return self.insert(values), True

    def update_entry(
        self,
        security_id: int,
        *,
        note: str | None = None,
        tags: Sequence[str] | None = None,
        pinned: bool | None = None,
        expires_at: datetime | None = None,
        alert_settings: dict[str, Any] | None = None,
    ) -> bool:
        """Edit a watched stock. Only supplied fields change."""
        entry = self.entry_for(security_id)
        if entry is None:
            return False

        values: dict[str, Any] = {"updated_at": self.ts()}
        if note is not None:
            values["note"] = note
        if tags is not None:
            values["tags_json"] = self.dump_json(list(tags))
        if pinned is not None:
            values["pinned"] = self.from_bool(pinned)
        if expires_at is not None:
            values["expires_at"] = to_db(expires_at)
        if alert_settings is not None:
            values["alert_settings_json"] = self.dump_json(alert_settings)

        self.update_by_id(int(entry["id"]), values)
        return True

    def remove(self, security_id: int) -> bool:
        """Stop watching. The row stays, with ``removed_at`` set."""
        entry = self.entry_for(security_id)
        if entry is None:
            return False
        self.update_by_id(
            int(entry["id"]), {"removed_at": self.ts(), "updated_at": self.ts()}
        )
        return True

    def expire_due(self, *, at: datetime | None = None) -> int:
        """Remove entries past their expiry. Pinned ones never expire."""
        moment = to_db(at or now_utc())
        rows = self.db.query(
            """
            SELECT id FROM watchlist
            WHERE removed_at IS NULL AND pinned = 0
              AND expires_at IS NOT NULL AND expires_at <= ?
            """,
            [moment],
        )
        for row in rows:
            self.update_by_id(
                int(row["id"]), {"removed_at": moment, "updated_at": self.ts()}
            )
        return len(rows)

    def default_expiry(self, *, days: int, at: datetime | None = None) -> datetime:
        return (at or now_utc()) + timedelta(days=days)

    # --- reporting ---------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        mine, params = self._mine()
        row = self.db.query_one(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN removed_at IS NULL THEN 1 ELSE 0 END) AS active,
                   SUM(CASE WHEN removed_at IS NULL AND pinned = 1 THEN 1 ELSE 0 END) AS pinned,
                   SUM(CASE WHEN removed_at IS NOT NULL THEN 1 ELSE 0 END) AS removed,
                   SUM(CASE WHEN removed_at IS NULL AND expires_at IS NOT NULL
                        THEN 1 ELSE 0 END) AS expiring
            FROM watchlist
            WHERE 1 = 1{mine}
            """,
            params,
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


__all__ = ["WatchlistRepository"]
