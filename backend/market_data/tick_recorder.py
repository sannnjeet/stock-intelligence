"""Second-by-second option prices, recorded from Upstox's live feed - free, from the day it starts.

No free source sells past tick or per-second prices of Indian options: TrueData is
paid (and keeps about a month of ticks), AMFI publishes mutual funds only, NSE sells
its tick archive. The live feed (:mod:`backend.market_data.upstox_stream`, the free
analytics token) pushes every trade, so this keeps its own history going forward:
each second, for each contract followed, the last price, the best bid and offer,
the volume traded today and the open interest - a row only when one changed.

Followed (``tick_recorder.expiries``): NIFTY and SENSEX weekly and next weekly,
BANKNIFTY monthly and next monthly, CRUDEOIL monthly - calls and puts ATM ± N
strikes (``strikes_each_side``) around the underlying, more added as it moves
during the day - and the underlying itself (the index; crude oil: its futures).
NSE and BSE from 09:15 to 15:30 on trading days, MCX from 09:00 to 23:55.

Kept in ``data/ticks.db`` (its own file, so the main database stays small): a row
per contract per five minutes, the seconds packed (zlib JSON), each contract named
in ``contracts``. Recording pauses when the drive has less than ``min_free_gb``
free. ``run.py --ticks-status`` lists what is stored; ``run.py --ticks-export
NIFTY 2026-10-09`` writes a day as CSV.
"""

from __future__ import annotations

import asyncio
import csv
import json
import shutil
import sqlite3
import threading
import time
import zlib
from datetime import date, datetime, time as clock
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from backend.config import paths
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST

logger = get_logger(__name__)

#: When each segment trades (IST).
SESSIONS = {"NSE": (clock(9, 15), clock(15, 30)), "BSE": (clock(9, 15), clock(15, 30)), "MCX": (clock(9, 0), clock(23, 55))}
FLUSH_SECONDS = 300
REPLAN_SECONDS = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    key         TEXT PRIMARY KEY,
    underlying  TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- CE | PE | INDEX | FUT
    expiry      TEXT,
    strike      REAL,
    first_day   TEXT NOT NULL,
    last_day    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seconds (
    key    TEXT NOT NULL,
    day    TEXT NOT NULL,
    start  INTEGER NOT NULL,            -- epoch seconds of the first row
    rows   INTEGER NOT NULL,
    data   BLOB NOT NULL,               -- zlib JSON: t offsets, price, bid, ask, volume, oi
    PRIMARY KEY (key, start)
);
CREATE INDEX IF NOT EXISTS idx_seconds_day ON seconds(day, key);
"""

Row = tuple  # (epoch second, price, bid, ask, volume, oi)
FIELDS = ("price", "bid", "ask", "volume", "oi")


def segment(key: str) -> str:
    return key.split("|", 1)[0].split("_", 1)[0].upper()


def pack(rows: list[Row]) -> bytes:
    start = rows[0][0]
    data = {"t": [r[0] - start for r in rows], **{name: [r[i + 1] for r in rows] for i, name in enumerate(FIELDS)}}
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode("utf-8"), 6)


def unpack(start: int, blob: bytes) -> list[Row]:
    data = json.loads(zlib.decompress(blob))
    return [(start + dt, *(data[name][i] for name in FIELDS)) for i, dt in enumerate(data["t"])]


class TickStore:
    """``data/ticks.db``: the recorded seconds (thread-safe)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(str(self.path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def name(self, key: str, *, underlying: str, kind: str, expiry: str | None, strike: float | None, day: str) -> None:
        with self._lock, self._con:
            self._con.execute(
                "INSERT INTO contracts (key, underlying, kind, expiry, strike, first_day, last_day) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET last_day = excluded.last_day",
                [key.upper(), underlying, kind, expiry, strike, day, day])

    def put(self, chunks: Iterable[tuple[str, str, list[Row]]]) -> int:
        stored = 0
        with self._lock, self._con:
            for key, day, rows in chunks:
                if rows:
                    self._con.execute("INSERT OR REPLACE INTO seconds (key, day, start, rows, data) VALUES (?, ?, ?, ?, ?)",
                                      [key.upper(), day, rows[0][0], len(rows), pack(rows)])
                    stored += len(rows)
        return stored

    def read(self, key: str, day: str) -> list[Row]:
        with self._lock:
            chunks = self._con.execute("SELECT start, data FROM seconds WHERE key = ? AND day = ? ORDER BY start",
                                       [key.upper(), day]).fetchall()
        return [row for chunk in chunks for row in unpack(chunk["start"], chunk["data"])]

    def contracts(self, underlying: str | None = None, day: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM contracts WHERE 1 = 1"
        params: list[Any] = []
        if underlying:
            sql += " AND underlying = ?"
            params.append(underlying.upper())
        if day:
            sql += " AND first_day <= ? AND last_day >= ?"
            params += [day, day]
        with self._lock:
            return [dict(r) for r in self._con.execute(sql + " ORDER BY underlying, expiry, kind, strike", params)]

    def summary(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._con.execute(
                "SELECT day, COUNT(DISTINCT key) AS contracts, SUM(rows) AS seconds, SUM(LENGTH(data)) AS bytes "
                "FROM seconds GROUP BY day ORDER BY day").fetchall()
        return [dict(r) for r in rows]


def label(contract: dict[str, Any]) -> str:
    if contract["kind"] in ("CE", "PE"):
        return f"{contract['underlying']} {contract['expiry']} {contract['strike']:g} {contract['kind']}"
    return f"{contract['underlying']} {'futures' if contract['kind'] == 'FUT' else 'index'}"


def export_csv(store: TickStore, underlying: str, day: str, out: Path) -> int:
    """A day of one underlying as CSV: one line per contract per second recorded."""
    written = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as handle:
        sheet = csv.writer(handle)
        sheet.writerow(["time_ist", "contract", "key", "price", "bid", "ask", "volume", "oi"])
        for contract in store.contracts(underlying, day):
            for when, price, bid, ask, volume, oi in store.read(contract["key"], day):
                stamp = datetime.fromtimestamp(when, IST).strftime("%H:%M:%S")
                sheet.writerow([stamp, label(contract), contract["key"], price, bid, ask, volume, oi])
                written += 1
    return written


# --------------------------------------------------------------------------- #
# choosing the contracts
# --------------------------------------------------------------------------- #

def chosen_expiries(listed: list[dict[str, Any]], kind: str, count: int, today: str, underlying: str) -> list[str]:
    """The nearest ``count`` expiries from today: every listed one for weekly, the monthly ones
    (those Upstox does not mark weekly; crude oil's are all monthly) for monthly."""
    rows = listed
    if kind == "monthly" and underlying != "CRUDEOIL":
        rows = [c for c in listed if c.get("weekly") is False]
    return sorted({c["expiry"] for c in rows if c["expiry"] >= today})[:count]


def around(listed: list[dict[str, Any]], expiry: str, spot: float, each_side: int) -> list[dict[str, Any]]:
    """The calls and puts of an expiry ATM ± ``each_side`` strikes around ``spot``."""
    strikes = sorted({c["strike"] for c in listed if c["expiry"] == expiry})
    if not strikes:
        return []
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    wanted = set(strikes[max(0, atm - each_side):atm + each_side + 1])
    return [c for c in listed if c["expiry"] == expiry and c["strike"] in wanted]


# --------------------------------------------------------------------------- #
# recording
# --------------------------------------------------------------------------- #

class Recorder:
    """Follows the configured contracts on the live feed and keeps their seconds."""

    def __init__(self, config: Any, *, calendar: Any = None, store: TickStore | None = None, stream: Any = None,
                 contracts: Callable[[], Awaitable[dict[str, list[dict[str, Any]]]]] | None = None) -> None:
        self.config = config
        self.calendar = calendar
        self.store = store or TickStore(paths.resolve(config.path))
        if stream is None:
            from backend.market_data import upstox_stream

            stream = upstox_stream.stream()
        self.stream = stream
        if contracts is None:
            from backend.market_data import upstox_history

            contracts = upstox_history.contracts
        self._contracts = contracts
        self.day: str | None = None
        self.followed: dict[str, dict[str, Any]] = {}     # KEY -> contract
        self.underlyings: dict[str, str] = {}              # underlying KEY -> name
        self.plan: list[tuple[str, str, str]] = []          # (underlying, expiry, its underlying KEY)
        self.listed: dict[str, list[dict[str, Any]]] = {}
        self.buffers: dict[str, list[Row]] = {}
        self.last: dict[str, tuple] = {}
        self.paused: str | None = None
        self.recorded_today = 0

    # --- the day's plan -------------------------------------------------------

    async def plan_day(self, day: date) -> None:
        """Today's expiries, and the underlyings whose price picks the strikes."""
        self.day, self.followed, self.underlyings, self.plan, self.last = day.isoformat(), {}, {}, [], {}
        self.recorded_today = 0
        self.listed = await self._contracts() or {}
        for underlying, (kind, count) in self.config.expiries.items():
            listed = self.listed.get(underlying) or []
            for expiry in chosen_expiries(listed, kind, count, self.day, underlying):
                keys = {c.get("underlying") for c in listed if c["expiry"] == expiry and c.get("underlying")}
                if not keys:
                    continue
                key = sorted(keys)[0].upper()
                self.plan.append((underlying, expiry, key))
                self.underlyings[key] = underlying
                kind_of = "FUT" if segment(key) == "MCX" else "INDEX"
                self.store.name(key, underlying=underlying, kind=kind_of, expiry=None, strike=None, day=self.day)
        if not self.plan:
            logger.warning("tick recorder: no contracts to follow (is Upstox's contract list reachable?)")

    def widen(self) -> int:
        """Add the strikes now ATM ± N around each underlying's price (kept for the rest of the day)."""
        prices = self.stream.snapshot(self.underlyings)
        added = 0
        for underlying, expiry, key in self.plan:
            spot = (prices.get(key) or {}).get("ltp")
            if not spot:
                continue
            for contract in around(self.listed.get(underlying) or [], expiry, spot, self.config.strikes_each_side):
                code = contract["key"].upper()
                if code not in self.followed:
                    self.followed[code] = {**contract, "underlying_name": underlying}
                    self.store.name(code, underlying=underlying, kind=contract["type"], expiry=expiry,
                                    strike=contract["strike"], day=self.day or "")
                    added += 1
        self.stream.want([*self.underlyings, *self.followed])
        return added

    # --- each second ----------------------------------------------------------

    def open_now(self, key: str, moment: datetime) -> bool:
        opens, closes = SESSIONS.get(segment(key), SESSIONS["NSE"])
        return opens <= moment.time() <= closes

    def sample(self, moment: datetime) -> int:
        """One second: a row for each followed contract whose numbers changed."""
        keys = [*self.underlyings, *self.followed]
        latest = self.stream.snapshot(keys)
        second = int(moment.timestamp())
        added = 0
        for key in keys:
            data = latest.get(key)
            if not data or data.get("ltp") is None or not self.open_now(key, moment):
                continue
            depth = data.get("depth") or {}
            bid = ((depth.get("buy") or [{}])[0] or {}).get("price")
            ask = ((depth.get("sell") or [{}])[0] or {}).get("price")
            values = (data.get("ltp"), bid, ask, data.get("volume"), data.get("oi"))
            if self.last.get(key) == values:
                continue
            self.last[key] = values
            self.buffers.setdefault(key, []).append((second, *values))
            added += 1
        return added

    def flush(self) -> int:
        chunks = [(key, self.day or "", rows) for key, rows in self.buffers.items() if rows]
        self.buffers = {}
        stored = self.store.put(chunks) if chunks else 0
        self.recorded_today += stored
        return stored

    def room(self) -> bool:
        """Is there room on the drive? Recording pauses (once logged) below min_free_gb."""
        free = shutil.disk_usage(self.store.path.parent).free / 1e9
        if free < self.config.min_free_gb:
            if self.paused is None:
                logger.warning("tick recorder: only %.1f GB free - paused until there is %s GB", free, self.config.min_free_gb)
            self.paused = f"only {free:.1f} GB free"
            return False
        self.paused = None
        return True

    def trading(self, day: date) -> bool:
        if day.weekday() >= 5:
            return False
        if self.calendar is not None:
            try:
                # MCX trades some NSE holidays' evenings; crude still records on a weekday.
                return self.calendar.is_trading_day(day) or any(segment(k) == "MCX" for k in self.underlyings)
            except Exception:  # noqa: BLE001 - a year the calendar does not hold: weekdays
                return True
        return True

    async def run_forever(self) -> None:
        """Record while markets are open; idle (checking each minute) otherwise."""
        from backend.market_data import upstox_client

        last_plan = last_flush = 0.0
        while True:
            try:
                now = datetime.now(IST)
                if not self.config.enabled or not upstox_client.configured() or not self.trading(now.date()) \
                        or not (clock(8, 55) <= now.time() <= SESSIONS["MCX"][1]):
                    if self.buffers:
                        await asyncio.to_thread(self.flush)
                    await asyncio.sleep(60)
                    continue
                if self.day != now.date().isoformat():
                    if self.buffers:
                        await asyncio.to_thread(self.flush)
                    await self.plan_day(now.date())
                    last_plan = 0.0
                if time.monotonic() - last_plan >= (REPLAN_SECONDS if self.followed else 10):
                    added = self.widen()
                    if added:
                        logger.info("tick recorder: following %d contracts (%d new)", len(self.followed), added)
                    last_plan = time.monotonic()
                self.sample(now)
                if time.monotonic() - last_flush >= FLUSH_SECONDS:
                    if await asyncio.to_thread(self.room):
                        await asyncio.to_thread(self.flush)
                    else:
                        self.buffers = {}
                    last_flush = time.monotonic()
                await asyncio.sleep(1 - (time.time() % 1))
            except asyncio.CancelledError:
                if self.buffers:
                    self.flush()
                raise
            except Exception as exc:  # noqa: BLE001 - the recorder never takes the dashboard down
                logger.warning("tick recorder: %s: %s", type(exc).__name__, exc)
                await asyncio.sleep(30)

    def status(self) -> dict[str, Any]:
        return {"day": self.day, "following": len(self.followed), "underlyings": sorted(set(self.underlyings.values())),
                "recorded_today": self.recorded_today + sum(len(r) for r in self.buffers.values()),
                "paused": self.paused, "file": str(self.store.path)}


__all__ = ["Recorder", "SESSIONS", "TickStore", "around", "chosen_expiries", "export_csv", "label", "pack", "unpack"]
