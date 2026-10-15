"""Stored market history: index candles and past option prices.

A separate SQLite file, ``data/market_history.db``, so a few hundred MB of
minute data never slows the main database or its pre-update backups.

* ``candles`` - index OHLC (daily and 1-minute), one row per candle.
* ``option_days`` - Dhan's expired-options history: for one underlying,
  expiry series (nearest weekly / nearest monthly), strike offset from ATM
  (-10..+10) and option type, one row per trading day holding that day's
  minute arrays compressed (open, high, low, close, iv, oi, volume, strike,
  spot, timestamp). About 400 minutes x 10 values per row.
* ``fetch_log`` - which download chunks are done, so a download resumes where
  it stopped instead of starting over.
* ``second_days`` - one option's whole day at 1 second (ICICI Breeze's history,
  ``run.py --breeze-backfill``): every second it traded, its open, high, low,
  close, volume and OI.
* ``chain_snapshots`` - the full live option chain (every strike's price, OI,
  OI change, volume, IV, Greeks, bid/ask) of an underlying's nearest expiry,
  taken every few minutes in market hours while a Dhan token is set - what
  the expired-options history does not keep (it has ATM-10..+10 only).

Nothing here comes from anyone's account: it is public market history.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from backend.config import paths

DEFAULT_PATH = paths.DATA_DIR / "market_history.db"
IST = timezone(timedelta(hours=5, minutes=30))

OPTION_FIELDS = ("timestamp", "open", "high", "low", "close", "iv", "oi", "volume", "strike", "spot")

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    symbol    TEXT    NOT NULL,
    interval  TEXT    NOT NULL,
    ts        INTEGER NOT NULL,
    open      REAL, high REAL, low REAL, close REAL,
    volume    INTEGER, oi INTEGER,
    PRIMARY KEY (symbol, interval, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS option_days (
    underlying   TEXT    NOT NULL,
    expiry_flag  TEXT    NOT NULL,
    expiry_code  INTEGER NOT NULL,
    offset       INTEGER NOT NULL,
    option_type  TEXT    NOT NULL,
    day          TEXT    NOT NULL,
    interval     TEXT    NOT NULL,
    points       INTEGER NOT NULL,
    data         BLOB    NOT NULL,
    PRIMARY KEY (underlying, expiry_flag, expiry_code, offset, option_type, day, interval)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_option_days_day ON option_days(underlying, expiry_flag, day);

CREATE TABLE IF NOT EXISTS chain_snapshots (
    underlying TEXT    NOT NULL,
    expiry     TEXT    NOT NULL,
    ts         INTEGER NOT NULL,
    spot       REAL,
    strikes    INTEGER NOT NULL,
    data       BLOB    NOT NULL,
    PRIMARY KEY (underlying, expiry, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fetch_log (
    task        TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    rows        INTEGER,
    fetched_at  TEXT NOT NULL,
    error       TEXT
);

-- One option's 1-second prices for one minute (backtests: which of a stop-loss and a
-- target that one minute reached came first). data: zlib JSON [[second, open, high, low, close], ...];
-- an empty list when the source had none (so it is not asked again).
CREATE TABLE IF NOT EXISTS second_prices (
    underlying   TEXT NOT NULL,
    expiry       TEXT NOT NULL,
    strike       REAL NOT NULL,
    option_type  TEXT NOT NULL,
    minute       INTEGER NOT NULL,
    source       TEXT NOT NULL,
    data         BLOB NOT NULL,
    PRIMARY KEY (underlying, expiry, strike, option_type, minute)
) WITHOUT ROWID;

-- One option's whole day at 1 second. data: zlib JSON [[second of the day (IST, from midnight),
-- open, high, low, close, volume, oi], ...] - the seconds it traded; an empty list when it did not.
CREATE TABLE IF NOT EXISTS second_days (
    underlying   TEXT NOT NULL,
    expiry       TEXT NOT NULL,
    strike       REAL NOT NULL,
    option_type  TEXT NOT NULL,
    day          TEXT NOT NULL,
    source       TEXT NOT NULL,
    seconds      INTEGER NOT NULL,
    data         BLOB NOT NULL,
    PRIMARY KEY (underlying, day, expiry, strike, option_type)
) WITHOUT ROWID;
"""


def ist_day(epoch: int | float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=IST).strftime("%Y-%m-%d")


def pack(series: dict[str, list[Any]]) -> bytes:
    return zlib.compress(json.dumps(series, separators=(",", ":")).encode("utf-8"), 9)


def unpack(blob: bytes) -> dict[str, list[Any]]:
    return json.loads(zlib.decompress(blob).decode("utf-8"))


class HistoryStore:
    """A small, thread-safe wrapper over ``market_history.db``."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(str(self.path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(SCHEMA)
        self._con.commit()

    def close(self) -> None:
        with self._lock:
            self._con.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._con
                self._con.commit()
            except Exception:
                self._con.rollback()
                raise

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._con.execute(sql, list(params)).fetchall()

    # --- candles -----------------------------------------------------------

    def put_candles(self, symbol: str, interval: str, data: dict[str, list[Any]]) -> int:
        stamps = data.get("timestamp") or []
        rows = []
        for i, ts in enumerate(stamps):
            def at(key: str) -> Any:
                values = data.get(key) or []
                return values[i] if i < len(values) else None

            rows.append((symbol, interval, int(ts), at("open"), at("high"), at("low"), at("close"),
                         at("volume"), at("open_interest")))
        with self._write() as con:
            con.executemany(
                "INSERT OR REPLACE INTO candles (symbol, interval, ts, open, high, low, close, volume, oi) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def candles(self, symbol: str, interval: str, start: int, end: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT ts, open, high, low, close, volume, oi FROM candles "
            "WHERE symbol = ? AND interval = ? AND ts >= ? AND ts < ? ORDER BY ts",
            [symbol, interval, start, end],
        )

    def candle_days(self, symbol: str, interval: str = "1m") -> list[str]:
        """The IST days a symbol has candles stored for."""
        rows = self.query(
            "SELECT DISTINCT (ts + 19800) / 86400 AS d FROM candles WHERE symbol = ? AND interval = ? ORDER BY d",
            [symbol, interval],
        )
        return [(datetime(1970, 1, 1) + timedelta(days=int(row["d"]))).strftime("%Y-%m-%d") for row in rows]

    def candle_range(self, symbol: str, interval: str = "1m") -> tuple[str | None, str | None]:
        """The first and last IST day a symbol has candles for."""
        row = self.query("SELECT MIN(ts) AS first, MAX(ts) AS last FROM candles WHERE symbol = ? AND interval = ?",
                         [symbol, interval])[0]
        return (ist_day(row["first"]) if row["first"] is not None else None,
                ist_day(row["last"]) if row["last"] is not None else None)

    # --- options -----------------------------------------------------------

    def put_option_series(
        self,
        *,
        underlying: str,
        expiry_flag: str,
        expiry_code: int,
        offset: int,
        option_type: str,
        interval: str,
        series: dict[str, list[Any]],
    ) -> int:
        """Split one Dhan response into per-day rows and store them."""
        stamps = series.get("timestamp") or []
        by_day: dict[str, dict[str, list[Any]]] = {}
        for i, ts in enumerate(stamps):
            day = by_day.setdefault(ist_day(ts), {name: [] for name in OPTION_FIELDS})
            for name in OPTION_FIELDS:
                values = series.get(name) or []
                day[name].append(values[i] if i < len(values) else None)
        with self._write() as con:
            con.executemany(
                "INSERT OR REPLACE INTO option_days (underlying, expiry_flag, expiry_code, offset, "
                "option_type, day, interval, points, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (underlying, expiry_flag, expiry_code, offset, option_type, day, interval,
                     len(values["timestamp"]), pack(values))
                    for day, values in by_day.items()
                ],
            )
        return len(stamps)

    def option_day(
        self, *, underlying: str, expiry_flag: str, expiry_code: int, day: str, interval: str = "1m",
        option_types: Iterable[str] | None = None,
    ) -> dict[tuple[int, str], dict[str, list[Any]]]:
        """Every strike offset and type stored for one day: ``{(offset, 'CE'): series}``
        (only calls or only puts when ``option_types`` says so)."""
        sql = ("SELECT offset, option_type, data FROM option_days WHERE underlying = ? AND expiry_flag = ? "
               "AND expiry_code = ? AND day = ? AND interval = ?")
        params: list[Any] = [underlying, expiry_flag, expiry_code, day, interval]
        if option_types is not None:
            kinds = sorted(set(option_types))
            sql += f" AND option_type IN ({', '.join('?' for _ in kinds)})"
            params.extend(kinds)
        rows = self.query(sql, params)
        return {(int(r["offset"]), r["option_type"]): unpack(r["data"]) for r in rows}

    def option_days_available(self, underlying: str, expiry_flag: str, expiry_code: int = 1) -> list[str]:
        rows = self.query(
            "SELECT DISTINCT day FROM option_days WHERE underlying = ? AND expiry_flag = ? AND expiry_code = ? "
            "AND offset = 0 ORDER BY day",
            [underlying, expiry_flag, expiry_code],
        )
        return [r["day"] for r in rows]

    # --- live chain snapshots -----------------------------------------------

    def put_chain_snapshot(
        self, *, underlying: str, expiry: str, ts: int, spot: float | None, rows: list[dict[str, Any]]
    ) -> None:
        with self._write() as con:
            con.execute(
                "INSERT OR REPLACE INTO chain_snapshots (underlying, expiry, ts, spot, strikes, data) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [underlying, expiry, int(ts), spot, len(rows), pack({"rows": rows})],
            )

    def chain_snapshot_times(self, underlying: str, day: str) -> list[dict[str, Any]]:
        """The snapshots taken on one IST day: ``[{expiry, ts, time, spot, strikes}]``."""
        start = int(datetime.fromisoformat(day).replace(tzinfo=IST).timestamp())
        rows = self.query(
            "SELECT expiry, ts, spot, strikes FROM chain_snapshots WHERE underlying = ? AND ts >= ? AND ts < ? "
            "ORDER BY ts",
            [underlying, start, start + 86400],
        )
        return [
            {"expiry": r["expiry"], "ts": r["ts"], "spot": r["spot"], "strikes": r["strikes"],
             "time": datetime.fromtimestamp(r["ts"], tz=IST).strftime("%H:%M")}
            for r in rows
        ]

    def chain_snapshot(self, underlying: str, expiry: str, ts: int) -> dict[str, Any] | None:
        rows = self.query(
            "SELECT spot, data FROM chain_snapshots WHERE underlying = ? AND expiry = ? AND ts = ?",
            [underlying, expiry, int(ts)],
        )
        if not rows:
            return None
        return {"spot": rows[0]["spot"], "rows": unpack(rows[0]["data"])["rows"]}

    # --- progress ----------------------------------------------------------

    # --- 1-second prices of single minutes -------------------------------------

    def put_second_minute(self, *, underlying: str, expiry: str, strike: float, option_type: str, minute: int,
                          source: str, rows: list[list[Any]]) -> None:
        with self._write() as con:
            con.execute("INSERT OR REPLACE INTO second_prices (underlying, expiry, strike, option_type, minute, source, data) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [underlying, expiry, float(strike), option_type, int(minute), source,
                         zlib.compress(json.dumps(rows, separators=(",", ":")).encode("utf-8"), 6)])

    def second_minute(self, *, underlying: str, expiry: str, strike: float, option_type: str,
                      minute: int) -> tuple[str, list[list[Any]]] | None:
        """(source, rows) kept for that option's minute, or None when never fetched."""
        rows = self.query("SELECT source, data FROM second_prices WHERE underlying = ? AND expiry = ? AND strike = ? "
                          "AND option_type = ? AND minute = ?", [underlying, expiry, float(strike), option_type, int(minute)])
        if not rows:
            return None
        return rows[0]["source"], json.loads(zlib.decompress(rows[0]["data"]))

    # --- whole days at 1 second -------------------------------------------------

    def put_second_day(self, *, underlying: str, expiry: str, strike: float, option_type: str, day: str,
                       source: str, rows: list[list[Any]]) -> None:
        with self._write() as con:
            con.execute("INSERT OR REPLACE INTO second_days (underlying, expiry, strike, option_type, day, source, "
                        "seconds, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [underlying, expiry, float(strike), option_type, day, source, len(rows),
                         zlib.compress(json.dumps(rows, separators=(",", ":")).encode("utf-8"), 9)])

    def second_day(self, *, underlying: str, expiry: str, strike: float, option_type: str,
                   day: str) -> tuple[str, list[list[Any]]] | None:
        """(source, rows) of that option's day at 1 second, or None when not fetched."""
        rows = self.query("SELECT source, data FROM second_days WHERE underlying = ? AND day = ? AND expiry = ? "
                          "AND strike = ? AND option_type = ?", [underlying, day, expiry, float(strike), option_type])
        if not rows:
            return None
        return rows[0]["source"], json.loads(zlib.decompress(rows[0]["data"]))

    def second_days_kept(self, underlying: str, day: str) -> set[tuple[str, float, str]]:
        """(expiry, strike, type) of the options whose ``day`` is kept at 1 second."""
        rows = self.query("SELECT expiry, strike, option_type FROM second_days WHERE underlying = ? AND day = ?",
                          [underlying, day])
        return {(r["expiry"], float(r["strike"]), r["option_type"]) for r in rows}

    def second_days_summary(self, underlying: str) -> dict[str, Any]:
        row = self.query("SELECT COUNT(DISTINCT day) AS days, COUNT(*) AS options, SUM(seconds) AS seconds, "
                         "SUM(LENGTH(data)) AS bytes, MIN(day) AS first, MAX(day) AS last FROM second_days "
                         "WHERE underlying = ?", [underlying])[0]
        return {"days": row["days"] or 0, "options": row["options"] or 0, "seconds": row["seconds"] or 0,
                "bytes": row["bytes"] or 0, "first": row["first"], "last": row["last"]}

    # --- requests counted per day (a source's daily limit, shared by everything asking it) ----

    def calls_used(self, name: str, day: str) -> int:
        rows = self.query("SELECT rows FROM fetch_log WHERE task = ?", [f"calls:{name}:{day}"])
        return int(rows[0]["rows"] or 0) if rows else 0

    def add_calls(self, name: str, day: str, n: int = 1) -> int:
        task = f"calls:{name}:{day}"
        with self._write() as con:
            row = con.execute("SELECT rows FROM fetch_log WHERE task = ?", [task]).fetchone()
            used = (int(row["rows"] or 0) if row else 0) + n
            con.execute("INSERT OR REPLACE INTO fetch_log (task, status, rows, fetched_at, error) VALUES (?, ?, ?, ?, ?)",
                        [task, "count", used, datetime.now(timezone.utc).isoformat(timespec="seconds"), None])
        return used

    def task_done(self, task: str) -> bool:
        rows = self.query("SELECT status FROM fetch_log WHERE task = ?", [task])
        return bool(rows) and rows[0]["status"] in ("done", "empty", "unavailable")

    def mark_task(self, task: str, status: str, *, rows: int = 0, error: str | None = None) -> None:
        with self._write() as con:
            con.execute(
                "INSERT OR REPLACE INTO fetch_log (task, status, rows, fetched_at, error) VALUES (?, ?, ?, ?, ?)",
                [task, status, rows, datetime.now(timezone.utc).isoformat(timespec="seconds"), error],
            )

    def summary(self) -> dict[str, Any]:
        candles = self.query(
            "SELECT symbol, interval, COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM candles "
            "GROUP BY symbol, interval ORDER BY symbol, interval"
        )
        options = self.query(
            "SELECT underlying, expiry_flag, expiry_code, COUNT(DISTINCT day) AS days, MIN(day) AS first, "
            "MAX(day) AS last, SUM(points) AS points FROM option_days GROUP BY underlying, expiry_flag, expiry_code"
        )
        tasks = self.query("SELECT status, COUNT(*) AS n FROM fetch_log GROUP BY status")
        snapshots = self.query(
            "SELECT underlying, COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM chain_snapshots "
            "GROUP BY underlying ORDER BY underlying"
        )
        return {
            "file": str(self.path),
            "size_mb": round(self.path.stat().st_size / 1e6, 1) if self.path.exists() else 0,
            "candles": [
                {"symbol": r["symbol"], "interval": r["interval"], "count": r["n"],
                 "first": ist_day(r["first"]) if r["first"] else None,
                 "last": ist_day(r["last"]) if r["last"] else None}
                for r in candles
            ],
            "options": [dict(r) for r in options],
            "chain_snapshots": [
                {"underlying": r["underlying"], "count": r["n"], "first": ist_day(r["first"]), "last": ist_day(r["last"])}
                for r in snapshots
            ],
            "tasks": {r["status"]: r["n"] for r in tasks},
        }


_shared: HistoryStore | None = None
_shared_lock = threading.Lock()


def history_store() -> HistoryStore:
    """The process-wide store: ``data/market_history.db``, or the file named by
    ``STOCK_INTEL_HISTORY_DB`` (used by tests and throwaway copies)."""
    global _shared
    with _shared_lock:
        if _shared is None:
            import os

            _shared = HistoryStore(os.environ.get("STOCK_INTEL_HISTORY_DB") or None)
        return _shared


__all__ = ["HistoryStore", "history_store", "ist_day", "pack", "unpack", "OPTION_FIELDS"]
