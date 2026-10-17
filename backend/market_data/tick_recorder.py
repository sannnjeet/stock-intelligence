"""Tick-by-tick option prices, recorded from Upstox's live feed - free, from the day it starts.

No free source sells past tick prices of Indian options: TrueData is paid (and keeps
about a month of ticks), AMFI publishes mutual funds only, NSE sells its archive.
Upstox's live feed (:mod:`backend.market_data.upstox_stream`, the free analytics
token) pushes each instrument's update as it changes - about three a second for an
active NIFTY option; it is not the exchange's raw trade-by-trade feed, which no
retail source gives - so this keeps its own history going forward.

**Nothing is lost to a burst.** The feed's own thread queues every update of the
recorded instruments the moment it arrives (``UpstoxStream.record`` / ``drain``),
sized for ``queue_minutes`` (2) of a very busy market; this takes them four times
a second and writes them out each minute. A volatile spell waits in the queue
instead of being dropped; should the queue ever fill, the oldest updates go and
the loss is written down as a gap - as is any time the feed was disconnected
while a market was open (``run.py --ticks-status`` lists them).

A row is kept for each update that changed the trade - price, traded quantity,
trade time, volume or open interest - with the best bid and offer at that moment,
the option's Greeks as Upstox worked them out with that update (IV, delta, theta,
gamma, vega - from 17 Oct 2026; none for an index or a future, nor in the days
before) and the time it arrived (milliseconds); with ``with_quotes`` a change of
only the bid or offer is kept too (several times the size).

Followed (``tick_recorder.expiries``): NIFTY and SENSEX weekly and next weekly,
BANKNIFTY monthly and next monthly, CRUDEOIL monthly and next monthly - calls and puts ATM ± N
strikes (``strikes_each_side``) around the underlying, more added as it moves -
and the underlying itself (the index; crude oil: its futures). NSE and BSE 09:15
to 15:30 on trading days, MCX 09:00 to 23:55.

Kept in ``data/ticks.db`` (its own file): a row per contract per minute of ticks
(zlib JSON), each contract named in ``contracts``, each gap in ``gaps``; seconds
recorded by the first version (``seconds``) still read. Recording pauses when the
drive has less than ``min_free_gb`` free. ``run.py --ticks-export NIFTY <day>``
writes a day as CSV.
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
TAKE_SECONDS = 0.25
FLUSH_SECONDS = 60
REPLAN_SECONDS = 60
#: Rows held before writing early (a very busy minute).
MOST_BUFFERED = 300_000
#: Updates a second a very busy market can bring, for sizing the queue.
BUSY_RATE = 3000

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
CREATE TABLE IF NOT EXISTS ticks (
    key    TEXT NOT NULL,
    day    TEXT NOT NULL,
    start  INTEGER NOT NULL,            -- epoch milliseconds of the first row
    rows   INTEGER NOT NULL,
    data   BLOB NOT NULL,               -- zlib JSON (see pack)
    PRIMARY KEY (key, start)
);
CREATE INDEX IF NOT EXISTS idx_ticks_day ON ticks(day, key);
CREATE TABLE IF NOT EXISTS gaps (
    day     TEXT NOT NULL,
    start   INTEGER NOT NULL,           -- epoch milliseconds
    end     INTEGER NOT NULL,
    reason  TEXT NOT NULL
);
-- The first version's rows: one a second, kept readable.
CREATE TABLE IF NOT EXISTS seconds (
    key    TEXT NOT NULL,
    day    TEXT NOT NULL,
    start  INTEGER NOT NULL,
    rows   INTEGER NOT NULL,
    data   BLOB NOT NULL,
    PRIMARY KEY (key, start)
);
"""

#: A tick: (arrived ms, price, traded qty, trade time ms, bid, ask, volume, oi, iv, delta, theta, gamma, vega)
#: - the Greeks None where Upstox sent none (an index, a future) or before they were kept (17 Oct 2026).
Tick = tuple
FIELDS = ("p", "q", "lt", "b", "a", "v", "o", "iv", "de", "th", "ga", "ve")
#: Each Greek kept to this many decimals (enough for any use, and smaller to store).
GREEK_DIGITS = {"iv": 4, "de": 4, "th": 3, "ga": 6, "ve": 3}
TICK_WIDTH = 1 + len(FIELDS)


def full(row: tuple) -> tuple:
    """A tick padded to every field (an older row, or one without Greeks, gets None)."""
    return tuple(row) + (None,) * (TICK_WIDTH - len(row)) if len(row) < TICK_WIDTH else tuple(row)
SECOND_FIELDS = ("price", "bid", "ask", "volume", "oi")


def segment(key: str) -> str:
    return key.split("|", 1)[0].split("_", 1)[0].upper()


def pack(rows: list[Tick]) -> bytes:
    """Ticks as zlib JSON: arrival times as offsets from the first, trade times likewise."""
    start = rows[0][0]
    rows = [full(r) for r in rows]
    data: dict[str, list[Any]] = {"t": [r[0] - start for r in rows]}
    for i, name in enumerate(FIELDS, start=1):
        values = [(r[i] - start if r[i] is not None else None) if name == "lt" else r[i] for r in rows]
        if name in GREEK_DIGITS:
            if all(v is None for v in values):
                continue                     # an index's or a future's rows: no Greeks to keep
            values = [round(v, GREEK_DIGITS[name]) if isinstance(v, (int, float)) else None for v in values]
        data[name] = values
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode("utf-8"), 6)


def unpack(start: int, blob: bytes) -> list[Tick]:
    data = json.loads(zlib.decompress(blob))
    out = []
    empty = [None] * len(data["t"])
    for i, dt in enumerate(data["t"]):
        values = [(data.get(name) or empty)[i] for name in FIELDS]       # rows kept before the Greeks: None
        values[2] = start + values[2] if values[2] is not None else None
        out.append((start + dt, *values))
    return out


def unpack_seconds(start: int, blob: bytes) -> list[Tick]:
    """The first version's per-second rows, as ticks (no traded quantity or trade time)."""
    data = json.loads(zlib.decompress(blob))
    return [full(((start + dt) * 1000, data["price"][i], None, None, data["bid"][i], data["ask"][i], data["volume"][i],
                  data["oi"][i])) for i, dt in enumerate(data["t"])]


class TickStore:
    """``data/ticks.db`` (thread-safe)."""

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

    def put(self, chunks: Iterable[tuple[str, str, list[Tick]]]) -> int:
        stored = 0
        with self._lock, self._con:
            for key, day, rows in chunks:
                if rows:
                    self._con.execute("INSERT OR REPLACE INTO ticks (key, day, start, rows, data) VALUES (?, ?, ?, ?, ?)",
                                      [key.upper(), day, rows[0][0], len(rows), pack(rows)])
                    stored += len(rows)
        return stored

    def gap(self, day: str, start: int, end: int, reason: str) -> None:
        with self._lock, self._con:
            self._con.execute("INSERT INTO gaps (day, start, end, reason) VALUES (?, ?, ?, ?)", [day, start, end, reason])

    def gaps(self, day: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM gaps WHERE day = ? ORDER BY start", [day])]

    def read(self, key: str, day: str) -> list[Tick]:
        with self._lock:
            ticks = self._con.execute("SELECT start, data FROM ticks WHERE key = ? AND day = ? ORDER BY start",
                                      [key.upper(), day]).fetchall()
            seconds = self._con.execute("SELECT start, data FROM seconds WHERE key = ? AND day = ? ORDER BY start",
                                        [key.upper(), day]).fetchall()
        rows = [row for chunk in seconds for row in unpack_seconds(chunk["start"], chunk["data"])]
        rows += [row for chunk in ticks for row in unpack(chunk["start"], chunk["data"])]
        return sorted(rows, key=lambda r: r[0])

    def last_before(self, key: str, day: str, until_ms: int) -> Tick | None:
        """The contract's last update at or before ``until_ms`` that day (reads one stored minute)."""
        with self._lock:
            chunk = self._con.execute("SELECT start, data FROM ticks WHERE key = ? AND day = ? AND start <= ? "
                                      "ORDER BY start DESC LIMIT 1", [key.upper(), day, until_ms]).fetchone()
        if chunk is None:
            rows = [row for row in self.read(key, day) if row[0] <= until_ms]     # the first version's seconds
            return rows[-1] if rows else None
        rows = [row for row in unpack(chunk["start"], chunk["data"]) if row[0] <= until_ms]
        return rows[-1] if rows else None

    def days(self, underlying: str) -> list[str]:
        """The days with updates of this underlying's contracts."""
        with self._lock:
            rows = self._con.execute(
                "SELECT DISTINCT t.day FROM ticks t JOIN contracts c ON c.key = t.key WHERE c.underlying = ? "
                "UNION SELECT DISTINCT s.day FROM seconds s JOIN contracts c ON c.key = s.key WHERE c.underlying = ? "
                "ORDER BY 1", [underlying.upper(), underlying.upper()]).fetchall()
        return [row[0] for row in rows]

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
                """
                SELECT day, COUNT(DISTINCT key) AS contracts, SUM(rows) AS rows, SUM(LENGTH(data)) AS bytes,
                       (SELECT COUNT(*) FROM gaps g WHERE g.day = x.day) AS gaps
                FROM (SELECT day, key, rows, data FROM ticks UNION ALL SELECT day, key, rows, data FROM seconds) x
                GROUP BY day ORDER BY day
                """).fetchall()
        return [dict(r) for r in rows]


def label(contract: dict[str, Any]) -> str:
    if contract["kind"] in ("CE", "PE"):
        return f"{contract['underlying']} {contract['expiry']} {contract['strike']:g} {contract['kind']}"
    return f"{contract['underlying']} {'futures' if contract['kind'] == 'FUT' else 'index'}"


def _ms(epoch_ms: int | None) -> str:
    if epoch_ms is None:
        return ""
    moment = datetime.fromtimestamp(epoch_ms / 1000, IST)
    return moment.strftime("%H:%M:%S.") + f"{int(epoch_ms % 1000):03d}"


def export_csv(store: TickStore, underlying: str, day: str, out: Path) -> int:
    """A day of one underlying as CSV: one line per tick kept."""
    written = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as handle:
        sheet = csv.writer(handle)
        sheet.writerow(["time_ist", "contract", "key", "price", "qty", "trade_time", "bid", "ask", "volume", "oi",
                        "iv", "delta", "theta", "gamma", "vega"])
        for contract in store.contracts(underlying, day):
            for row in store.read(contract["key"], day):
                arrived, price, qty, traded, bid, ask, volume, oi, iv, delta, theta, gamma, vega = full(row)
                sheet.writerow([_ms(arrived), label(contract), contract["key"], price, qty, _ms(traded), bid, ask, volume, oi,
                                iv, delta, theta, gamma, vega])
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
    """Follows the configured contracts on the live feed and keeps every update of them."""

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
        self.capacity = int(max(getattr(config, "queue_minutes", 2), 0.5) * 60 * BUSY_RATE)
        self.day: str | None = None
        self.followed: dict[str, dict[str, Any]] = {}     # KEY -> contract
        self.underlyings: dict[str, str] = {}              # underlying KEY -> name
        self.plan: list[tuple[str, str, str]] = []          # (underlying, expiry, its underlying KEY)
        self.listed: dict[str, list[dict[str, Any]]] = {}
        self.buffers: dict[str, list[Tick]] = {}
        self.last_trade: dict[str, tuple] = {}
        self.last_quote: dict[str, tuple] = {}
        self.paused: str | None = None
        self.recorded_today = 0
        self.gap_since: int | None = None
        self.dropped_seen = getattr(stream, "dropped", 0)

    # --- the day's plan -------------------------------------------------------

    async def plan_day(self, day: date) -> None:
        """Today's expiries, and the underlyings whose price picks the strikes."""
        self.day, self.followed, self.underlyings, self.plan = day.isoformat(), {}, {}, []
        self.last_trade, self.last_quote, self.recorded_today = {}, {}, 0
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
        self.stream.record(self.underlyings, self.capacity)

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
        keys = [*self.underlyings, *self.followed]
        self.stream.record(keys, self.capacity)
        self.stream.want(keys)
        if hasattr(self.stream, "use_backup"):
            # A second connection for these: a drop of either is then no gap (gaps: both down).
            self.stream.use_backup(getattr(self.config, "backup_connection", True))
        return added

    # --- the queue ------------------------------------------------------------

    def open_at(self, key: str, moment: datetime) -> bool:
        opens, closes = SESSIONS.get(segment(key), SESSIONS["NSE"])
        return opens <= moment.time() <= closes

    def take(self) -> int:
        """Everything the feed queued since the last time: a row for each update that changed the trade
        (or, with ``with_quotes``, the best bid or offer)."""
        with_quotes = bool(getattr(self.config, "with_quotes", False))
        kept = 0
        for item in self.stream.drain():
            # (arrived, KEY, price, trade time, qty, bid, ask, volume, oi[, iv, delta, theta, gamma, vega])
            arrived, key, price, traded, qty, bid, ask, volume, oi, *greeks = tuple(item) + (None,) * (14 - len(item))
            if price is None or (key not in self.followed and key not in self.underlyings):
                continue
            if not self.open_at(key, datetime.fromtimestamp(arrived / 1000, IST)):
                continue
            trade, quote = (price, traded, qty, volume, oi), (bid, ask)
            if self.last_trade.get(key) == trade and (not with_quotes or self.last_quote.get(key) == quote):
                continue
            self.last_trade[key], self.last_quote[key] = trade, quote
            self.buffers.setdefault(key, []).append((arrived, price, qty, traded, bid, ask, volume, oi, *greeks[:5]))
            kept += 1
        return kept

    def watch(self, moment: datetime) -> None:
        """Write down a gap: the feed disconnected while a market was open, or the queue overflowed."""
        now = int(moment.timestamp() * 1000)
        open_now = any(self.open_at(key, moment) for key in self.underlyings)
        if open_now and not self.stream.connected:
            if self.gap_since is None:
                self.gap_since = now
        elif self.gap_since is not None:
            self.store.gap(self.day or "", self.gap_since, now, "the live feed was disconnected")
            logger.warning("tick recorder: feed back after %.0f s without it", (now - self.gap_since) / 1000)
            self.gap_since = None
        dropped = getattr(self.stream, "dropped", 0)
        if dropped > self.dropped_seen:
            self.store.gap(self.day or "", now, now, f"the queue was full: {dropped - self.dropped_seen} updates lost")
            logger.warning("tick recorder: queue full - %d updates lost", dropped - self.dropped_seen)
            self.dropped_seen = dropped

    def flush(self) -> int:
        chunks = [(key, self.day or "", rows) for key, rows in self.buffers.items() if rows]
        self.buffers = {}
        stored = self.store.put(chunks) if chunks else 0
        self.recorded_today += stored
        return stored

    def buffered(self) -> int:
        return sum(len(rows) for rows in self.buffers.values())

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

    async def _write(self) -> None:
        if await asyncio.to_thread(self.room):
            await asyncio.to_thread(self.flush)
        else:
            self.buffers = {}

    async def run_forever(self) -> None:
        """Record while markets are open (taking the queue four times a second); idle otherwise."""
        from backend.market_data import upstox_client

        last_plan = last_flush = 0.0
        while True:
            try:
                now = datetime.now(IST)
                if not self.config.enabled or not upstox_client.configured() or not self.trading(now.date()) \
                        or not (clock(8, 55) <= now.time() <= SESSIONS["MCX"][1]):
                    if self.followed or self.underlyings:
                        self.take()
                        await self._write()
                    await asyncio.sleep(60)
                    continue
                if self.day != now.date().isoformat():
                    self.take()
                    await self._write()
                    await self.plan_day(now.date())
                    last_plan = 0.0
                if time.monotonic() - last_plan >= (REPLAN_SECONDS if self.followed else 10):
                    added = self.widen()
                    if added:
                        logger.info("tick recorder: following %d contracts (%d new)", len(self.followed), added)
                    last_plan = time.monotonic()
                self.take()
                self.watch(now)
                if time.monotonic() - last_flush >= FLUSH_SECONDS or self.buffered() >= MOST_BUFFERED:
                    await self._write()
                    last_flush = time.monotonic()
                await asyncio.sleep(TAKE_SECONDS)
            except asyncio.CancelledError:
                self.take()
                if self.buffers:
                    self.flush()
                raise
            except Exception as exc:  # noqa: BLE001 - the recorder never takes the dashboard down
                logger.warning("tick recorder: %s: %s", type(exc).__name__, exc)
                await asyncio.sleep(30)

    def status(self) -> dict[str, Any]:
        feed = self.stream.status() if hasattr(self.stream, "status") else {}
        return {"day": self.day, "following": len(self.followed), "underlyings": sorted(set(self.underlyings.values())),
                "recorded_today": self.recorded_today + self.buffered(), "queued": self.stream.queued()
                if hasattr(self.stream, "queued") else None, "paused": self.paused, "file": str(self.store.path),
                "backup_feed": feed.get("backup")}


__all__ = ["Recorder", "SESSIONS", "TickStore", "around", "chosen_expiries", "export_csv", "label", "pack", "unpack"]
