"""Database abstraction.

The application talks to this interface, never to ``sqlite3`` directly, so a
PostgreSQL backend can be added later without touching the repositories.

Portability rules the repositories must follow:

* Write SQL with ``?`` placeholders. :meth:`Database.translate` rewrites them
  for backends that use a different paramstyle.
* Use :meth:`Database.now` / the ``timeutils`` helpers for timestamps rather
  than SQL date functions, which differ between engines.
* Use :meth:`Database.upsert` instead of hand-writing ``ON CONFLICT`` clauses.
* Do not rely on ``lastrowid`` semantics; use the id returned by
  :meth:`Database.insert`.
"""

from __future__ import annotations

import abc
from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

#: A result row. Always a plain dict so callers never depend on a driver type.
Row = dict[str, Any]
Params = Sequence[Any] | Mapping[str, Any] | None


class DatabaseError(RuntimeError):
    """Raised for storage failures the caller is expected to handle."""


class Database(abc.ABC):
    """Minimal storage interface used by every repository."""

    #: Human-readable backend name, shown in the dashboard's system panel.
    name: str = "unknown"

    # --- lifecycle --------------------------------------------------------

    @abc.abstractmethod
    def connect(self) -> None:
        """Open the connection and apply engine settings."""

    @abc.abstractmethod
    def close(self) -> None:
        """Close the connection, flushing anything pending."""

    @property
    @abc.abstractmethod
    def is_connected(self) -> bool: ...

    # --- statement execution ---------------------------------------------

    def translate(self, sql: str) -> str:
        """Rewrite ``?`` placeholders for this backend. Default: no change."""
        return sql

    @abc.abstractmethod
    def execute(self, sql: str, params: Params = None) -> int:
        """Run a statement; return the number of affected rows."""

    @abc.abstractmethod
    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> int:
        """Run a statement once per parameter set; return affected rows."""

    @abc.abstractmethod
    def executescript(self, sql: str) -> None:
        """Run a multi-statement script (migrations only)."""

    @abc.abstractmethod
    def query(self, sql: str, params: Params = None) -> list[Row]:
        """Run a query and return every row as a dict."""

    @abc.abstractmethod
    def query_one(self, sql: str, params: Params = None) -> Row | None:
        """Run a query and return the first row, or ``None``."""

    def scalar(self, sql: str, params: Params = None) -> Any:
        """First column of the first row, or ``None``."""
        row = self.query_one(sql, params)
        if not row:
            return None
        return next(iter(row.values()))

    # --- writes -----------------------------------------------------------

    @abc.abstractmethod
    def insert(self, table: str, values: Mapping[str, Any]) -> int:
        """Insert one row; return its primary key."""

    @abc.abstractmethod
    def upsert(
        self,
        table: str,
        values: Mapping[str, Any],
        *,
        conflict_columns: Sequence[str],
        update_columns: Sequence[str] | None = None,
        preserve_columns: Sequence[str] | None = None,
    ) -> int:
        """Insert, or update the conflicting row.

        ``update_columns`` defaults to every column in ``values`` that is not
        a conflict column. ``preserve_columns`` are updated only when the
        incoming value is not NULL, so a later fetch that omits a field does
        not erase what is already known. Returns the affected row's primary
        key when the backend can report it, else ``0``.
        """

    def update(
        self,
        table: str,
        values: Mapping[str, Any],
        *,
        where: str,
        params: Sequence[Any] = (),
    ) -> int:
        """Update rows matching ``where`` (written with ``?`` placeholders)."""
        if not values:
            return 0
        assignments = ", ".join(f"{col} = ?" for col in values)
        sql = f"UPDATE {table} SET {assignments} WHERE {where}"
        return self.execute(sql, [*values.values(), *params])

    # --- transactions -----------------------------------------------------

    @abc.abstractmethod
    def transaction(self) -> AbstractContextManager["Database"]:
        """Atomic block: commits on success, rolls back on any exception.

        Implementations return a context manager (usually a
        ``@contextmanager`` generator).
        """

    # --- introspection ----------------------------------------------------

    @abc.abstractmethod
    def table_names(self) -> list[str]:
        """Names of all user tables, sorted."""

    @abc.abstractmethod
    def column_names(self, table: str) -> list[str]:
        """Column names of ``table``, in declaration order."""

    def table_exists(self, table: str) -> bool:
        return table in self.table_names()

    def count(self, table: str, *, where: str | None = None, params: Sequence[Any] = ()) -> int:
        sql = f"SELECT COUNT(*) AS n FROM {table}"
        if where:
            sql += f" WHERE {where}"
        return int(self.scalar(sql, params) or 0)


__all__ = ["Database", "DatabaseError", "Row", "Params"]
