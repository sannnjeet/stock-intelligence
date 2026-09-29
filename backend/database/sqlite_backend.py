"""SQLite implementation of :class:`~backend.database.base.Database`.

Engine settings that matter here:

* **WAL** so the collector can write while the dashboard reads.
* **foreign_keys=ON** - SQLite defaults it off, which would silently allow
  orphaned rows.
* **busy_timeout** so a concurrent writer waits instead of raising.
* ``check_same_thread=False`` plus a re-entrant lock, because the scheduler,
  the API and the collector all touch the same connection.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from backend.database.base import Database, DatabaseError, Params, Row
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> Row:
    return {col[0]: row[index] for index, col in enumerate(cursor.description)}


class SQLiteDatabase(Database):
    """Thread-safe SQLite wrapper with one shared connection."""

    name = "sqlite"

    def __init__(
        self,
        path: str | Path,
        *,
        journal_mode: str = "WAL",
        synchronous: str = "NORMAL",
        busy_timeout_ms: int = 10_000,
        echo_sql: bool = False,
    ) -> None:
        self.path = Path(path)
        self.journal_mode = journal_mode
        self.synchronous = synchronous
        self.busy_timeout_ms = busy_timeout_ms
        self.echo_sql = echo_sql
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._depth = 0

    # --- lifecycle --------------------------------------------------------

    def connect(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path,
                check_same_thread=False,
                timeout=self.busy_timeout_ms / 1000,
                isolation_level=None,  # explicit transaction control
            )
            conn.row_factory = _dict_factory
            cur = conn.cursor()
            # An in-memory database cannot use WAL.
            if str(self.path) != ":memory:":
                cur.execute(f"PRAGMA journal_mode = {self.journal_mode}")
            cur.execute(f"PRAGMA synchronous = {self.synchronous}")
            cur.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            cur.execute("PRAGMA foreign_keys = ON")
            cur.close()
            self._conn = conn
            logger.debug("sqlite connected: %s", self.path)

    def close(self) -> None:
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.commit()
            except sqlite3.Error:  # pragma: no cover - best effort on shutdown
                pass
            self._conn.close()
            self._conn = None
            logger.debug("sqlite closed: %s", self.path)

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self.connect()
        assert self._conn is not None
        return self._conn

    # --- execution --------------------------------------------------------

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cursor = self.connection.cursor()
            try:
                yield cursor
            finally:
                cursor.close()

    def _run(self, cursor: sqlite3.Cursor, sql: str, params: Params) -> sqlite3.Cursor:
        if self.echo_sql:
            logger.debug("SQL: %s | params=%r", " ".join(sql.split()), params)
        try:
            if params is None:
                return cursor.execute(sql)
            return cursor.execute(sql, params)
        except sqlite3.Error as exc:
            raise DatabaseError(f"{exc} | sql={' '.join(sql.split())}") from exc

    def execute(self, sql: str, params: Params = None) -> int:
        with self._cursor() as cursor:
            self._run(cursor, sql, params)
            if self._depth == 0:
                self.connection.commit()
            return cursor.rowcount if cursor.rowcount != -1 else 0

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> int:
        rows = list(seq_of_params)
        if not rows:
            return 0
        with self._cursor() as cursor:
            try:
                cursor.executemany(sql, rows)
            except sqlite3.Error as exc:
                raise DatabaseError(f"{exc} | sql={' '.join(sql.split())}") from exc
            if self._depth == 0:
                self.connection.commit()
            return cursor.rowcount if cursor.rowcount != -1 else len(rows)

    def executescript(self, sql: str) -> None:
        with self._lock:
            try:
                self.connection.executescript(sql)
                self.connection.commit()
            except sqlite3.Error as exc:
                raise DatabaseError(f"script failed: {exc}") from exc

    def query(self, sql: str, params: Params = None) -> list[Row]:
        with self._cursor() as cursor:
            return self._run(cursor, sql, params).fetchall()

    def query_one(self, sql: str, params: Params = None) -> Row | None:
        with self._cursor() as cursor:
            return self._run(cursor, sql, params).fetchone()

    # --- writes -----------------------------------------------------------

    def insert(self, table: str, values: Mapping[str, Any]) -> int:
        if not values:
            raise ValueError("insert requires at least one column")
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        sql = f"INSERT INTO {table} ({columns}) VALUES ({placeholders})"
        with self._cursor() as cursor:
            self._run(cursor, sql, list(values.values()))
            if self._depth == 0:
                self.connection.commit()
            return int(cursor.lastrowid or 0)

    def upsert(
        self,
        table: str,
        values: Mapping[str, Any],
        *,
        conflict_columns: Sequence[str],
        update_columns: Sequence[str] | None = None,
        preserve_columns: Sequence[str] | None = None,
    ) -> int:
        """Insert, or update the row that conflicts.

        ``preserve_columns`` are updated only when the incoming value is not
        NULL, so a source that omits a field on a later fetch cannot erase
        what another source already established. Without it, NSE's
        corporate-actions API - which returns a null broadcast date - wipes
        the time its own RSS feed supplied for the same action.
        """
        if not values:
            raise ValueError("upsert requires at least one column")
        if not conflict_columns:
            raise ValueError("upsert requires conflict_columns")
        keep = set(preserve_columns or ())

        targets = (
            list(update_columns)
            if update_columns is not None
            else [c for c in values if c not in set(conflict_columns)]
        )
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        conflict = ", ".join(conflict_columns)
        sql = f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) ON CONFLICT({conflict}) "
        if targets:
            assignments = ", ".join(
                f"{col} = COALESCE(excluded.{col}, {table}.{col})"
                if col in keep
                else f"{col} = excluded.{col}"
                for col in targets
            )
            sql += f"DO UPDATE SET {assignments}"
        else:
            sql += "DO NOTHING"

        with self._cursor() as cursor:
            self._run(cursor, sql, list(values.values()))
            if self._depth == 0:
                self.connection.commit()
            row_id = int(cursor.lastrowid or 0)

        if row_id:
            return row_id
        # DO NOTHING does not report a rowid; look the row up.
        where = " AND ".join(f"{col} = ?" for col in conflict_columns)
        found = self.query_one(
            f"SELECT id FROM {table} WHERE {where}",
            [values[col] for col in conflict_columns],
        )
        return int(found["id"]) if found and "id" in found else 0

    # --- transactions -----------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator["SQLiteDatabase"]:
        """Atomic block. Nesting reuses the outermost transaction."""
        with self._lock:
            outermost = self._depth == 0
            if outermost:
                self.connection.execute("BEGIN")
            self._depth += 1
            try:
                yield self
            except Exception:
                self._depth -= 1
                if outermost:
                    self.connection.rollback()
                raise
            else:
                self._depth -= 1
                if outermost:
                    self.connection.commit()

    # --- introspection ----------------------------------------------------

    def table_names(self) -> list[str]:
        rows = self.query(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [row["name"] for row in rows]

    def column_names(self, table: str) -> list[str]:
        return [row["name"] for row in self.query(f"PRAGMA table_info({table})")]

    def index_names(self, table: str | None = None) -> list[str]:
        sql = (
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        )
        params: list[Any] = []
        if table:
            sql += " AND tbl_name = ?"
            params.append(table)
        return [row["name"] for row in self.query(sql + " ORDER BY name", params)]

    def integrity_check(self) -> str:
        """``"ok"`` when the file is sound, else the first problem reported."""
        result = self.scalar("PRAGMA integrity_check")
        return str(result)

    def file_size_bytes(self) -> int:
        if str(self.path) == ":memory:" or not self.path.exists():
            return 0
        return self.path.stat().st_size

    def checkpoint(self) -> None:
        """Flush the WAL into the main file. Called on clean shutdown so all
        collected data is persisted before the machine goes off."""
        if str(self.path) == ":memory:":
            return
        with self._lock:
            try:
                self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.connection.commit()
            except sqlite3.Error as exc:  # pragma: no cover
                logger.warning("wal checkpoint failed: %s", exc)


__all__ = ["SQLiteDatabase"]
