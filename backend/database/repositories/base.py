"""Repository base class.

Repositories are the only place that writes SQL. They depend on the
:class:`~backend.database.base.Database` interface, use ``?`` placeholders and
never call engine-specific functions, so the PostgreSQL backend can be dropped
in later without rewriting them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from backend.database.base import Database, Row
from backend.utils.timeutils import from_db, now_utc, to_db


class BaseRepository:
    """Shared helpers for a table-backed repository."""

    #: Set by subclasses.
    table: str = ""

    def __init__(self, db: Database) -> None:
        self.db = db

    # --- serialisation helpers -------------------------------------------

    @staticmethod
    def ts(value: datetime | None = None) -> str | None:
        """Serialise a timestamp for storage (UTC ISO-8601)."""
        return to_db(value if value is not None else now_utc())

    @staticmethod
    def parse_ts(value: str | None) -> datetime | None:
        """Parse a stored timestamp back to an aware UTC datetime."""
        return from_db(value)

    @staticmethod
    def dump_json(value: Any) -> str | None:
        """JSON-encode a value for a ``*_json`` column. ``None`` stays NULL."""
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=False, default=str)

    @staticmethod
    def load_json(value: str | None, default: Any = None) -> Any:
        """Decode a ``*_json`` column, returning ``default`` on bad content
        rather than raising - a corrupt metadata blob must not break a report."""
        if value is None or value == "":
            return default
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def to_bool(value: Any) -> bool:
        return bool(value)

    @staticmethod
    def from_bool(value: bool | None) -> int | None:
        return None if value is None else (1 if value else 0)

    # --- generic queries --------------------------------------------------

    def get(self, row_id: int) -> Row | None:
        return self.db.query_one(f"SELECT * FROM {self.table} WHERE id = ?", [row_id])

    def all(self, *, order_by: str = "id", limit: int | None = None) -> list[Row]:
        sql = f"SELECT * FROM {self.table} ORDER BY {order_by}"
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self.db.query(sql, params)

    def find(
        self,
        where: str,
        params: Sequence[Any] = (),
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        sql = f"SELECT * FROM {self.table} WHERE {where}"
        args = list(params)
        if order_by:
            sql += f" ORDER BY {order_by}"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return self.db.query(sql, args)

    def find_one(self, where: str, params: Sequence[Any] = ()) -> Row | None:
        return self.db.query_one(f"SELECT * FROM {self.table} WHERE {where} LIMIT 1", list(params))

    def count(self, where: str | None = None, params: Sequence[Any] = ()) -> int:
        return self.db.count(self.table, where=where, params=params)

    def exists(self, where: str, params: Sequence[Any] = ()) -> bool:
        return self.count(where, params) > 0

    def insert(self, values: Mapping[str, Any]) -> int:
        return self.db.insert(self.table, values)

    def update_by_id(self, row_id: int, values: Mapping[str, Any]) -> int:
        return self.db.update(self.table, values, where="id = ?", params=[row_id])

    def delete_by_id(self, row_id: int) -> int:
        return self.db.execute(f"DELETE FROM {self.table} WHERE id = ?", [row_id])


__all__ = ["BaseRepository"]
