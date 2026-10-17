"""Upstox's live market-data feed: prices pushed the moment they trade.

REST quotes (``/v2/market-quote/quotes``) are asked for and cached a few seconds,
and every ask counts against Upstox's limit (2,000 requests in 30 minutes - the
same with or without an Upstox Plus plan). Upstox's Market Data Feed V3 is a
WebSocket that pushes each subscribed instrument's price as it changes, over one
connection, without counting against that limit. The free analytics token
(``UPSTOX_ANALYTICS_TOKEN``, read-only, a year) may open it: two connections per
user (Plus: five); this uses one, and a second as a backup for the tick recorder's
instruments (below). It is market data only - prices, the day's
candle, volume, open interest, five levels of bids and offers - never the
account's orders, positions or holdings (that is a different feed, not used).

How it is used: :func:`backend.market_data.live.quotes` asks :func:`stream` for
the instruments it wants (:meth:`UpstoxStream.want`); those it already has come
from here at once, the rest from Dhan / Upstox REST as before, and the next ask
finds them here. An ask for more than :data:`MOST_PER_ASK` instruments (the
Overview's every stock) stays on REST, so the feed keeps the instruments people
are watching: at most :data:`MOST_KEYS`, in "full" mode (Upstox allows 2,000 a
connection), each dropped after :data:`IDLE_KEY_SECONDS` without an ask.

It runs in its own thread with its own event loop - the quotes are read from the
dashboard's loop and from scheduler threads alike - connects only while
something is wanted on a weekday from 08:55 to midnight (MCX trades until 23:55).
A connection that worked and dropped is made again after a second; one that cannot
be made is tried again after a growing pause (2 seconds up to 2 minutes) - which
starts again from a second once a connection works (:func:`next_pause`). Each drop
is logged with how long the connection had lasted.

The backup (:meth:`UpstoxStream.use_backup`, the tick recorder's
``backup_connection``): a second connection subscribed to the recorded instruments
only. Both bring the same updates; each is kept once - from whichever connection
brings it first - and the other's copy is recognised (the same price, trade time,
quantity, volume, OI and bids and offers, from the other connection) and skipped
(:meth:`UpstoxStream._fresh`). When one drops, the other's updates carry on, so a
gap is written only while both are down. Upstox's feed drops a connection now and
then without a close frame (14-15 Oct 2026: 5-8 times a day).

The feed's messages are Protocol Buffers (Upstox's ``MarketDataFeedV3.proto``);
the few messages read here are decoded by :func:`decode` without the protobuf
package. Subscribing is a JSON request sent as a binary frame.
"""

from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
import uuid
from collections import deque
from datetime import datetime, time as clock
from typing import Any, Iterable, Iterator

from backend.market_data import upstox_client
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST

logger = get_logger(__name__)

#: Upstox's market-data feed (V3); it answers by redirecting to the feed server.
FEED_URL = "wss://api.upstox.com/v3/feed/market-data-feed"
#: Instruments kept on the feed at once ("full" mode allows 2,000 a connection).
MOST_KEYS = 1500
#: An ask for more than this many instruments is answered by REST alone.
MOST_PER_ASK = 1000
#: An instrument nobody has asked for in this long is dropped from the feed.
IDLE_KEY_SECONDS = 15 * 60
#: Updates remembered per instrument to recognise the other connection's copy of each.
RECENT = 64
#: Connections dropping this soon after opening, this often within SHORT_WINDOW seconds, mean the two
#: knock each other off (an account allowed one): the backup is then off for the rest of the day.
SHORT_LIVED, SHORT_DROPS, SHORT_WINDOW = 30.0, 5, 600.0
#: Instruments per subscribe request.
BATCH = 200
#: When the feed may run (IST, weekdays): NSE/BSE from 09:00, MCX until 23:55.
OPENS, CLOSES = clock(8, 55), clock(23, 59)


# --------------------------------------------------------------------------- #
# decoding (Protocol Buffers wire format)
# --------------------------------------------------------------------------- #

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    """Each field of a message: (number, wire type, value); length-delimited values as bytes,
    64-bit ones as doubles (the only 64-bit fields read here are doubles)."""
    i, end = 0, len(buf)
    while i < end:
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 1:
            value = struct.unpack_from("<d", buf, i)[0]
            i += 8
        elif wire == 2:
            length, i = _varint(buf, i)
            value = bytes(buf[i:i + length])
            i += length
        elif wire == 5:
            value = struct.unpack_from("<f", buf, i)[0]
            i += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield number, wire, value


def _ltpc(buf: bytes, out: dict[str, Any]) -> None:
    for number, wire, value in _fields(buf):
        if number == 1 and wire == 1:
            out["ltp"] = value
        elif number == 2 and wire == 0:
            out["ltt"] = value
        elif number == 3 and wire == 0:
            out["ltq"] = value
        elif number == 4 and wire == 1:
            out["cp"] = value


def _day_candle(buf: bytes, out: dict[str, Any]) -> None:
    """MarketOHLC: the "1d" candle gives today's open, high and low."""
    for number, wire, value in _fields(buf):
        if number != 1 or wire != 2:
            continue
        candle: dict[str, Any] = {}
        for n, w, v in _fields(value):
            if n == 1 and w == 2:
                candle["interval"] = v.decode("utf-8", "replace")
            elif n in (2, 3, 4) and w == 1:
                candle[{2: "open", 3: "high", 4: "low"}[n]] = v
        if candle.get("interval") == "1d":
            out.update({k: candle[k] for k in ("open", "high", "low") if k in candle})


def _depth(buf: bytes, out: dict[str, Any]) -> None:
    """MarketLevel: bids and offers, as Dhan's depth ({buy: [{price, quantity}], sell: [...]})."""
    buy, sell = [], []
    for number, wire, value in _fields(buf):
        if number != 1 or wire != 2:
            continue
        level: dict[str, Any] = {}
        for n, w, v in _fields(value):
            level[{1: "bid_q", 2: "bid_p", 3: "ask_q", 4: "ask_p"}.get(n, "")] = v
        buy.append({"price": level.get("bid_p"), "quantity": level.get("bid_q")})
        sell.append({"price": level.get("ask_p"), "quantity": level.get("ask_q")})
    out["depth"] = {"buy": buy, "sell": sell}


def _greeks(buf: bytes, out: dict[str, Any]) -> None:
    """OptionGreeks: delta, theta, gamma, vega, rho - as Upstox works them out with each update."""
    names = {1: "delta", 2: "theta", 3: "gamma", 4: "vega", 5: "rho"}
    for number, wire, value in _fields(buf):
        if number in names and wire == 1:
            out[names[number]] = value


def _market_full(buf: bytes, out: dict[str, Any]) -> None:
    for number, wire, value in _fields(buf):
        if number == 1 and wire == 2:
            _ltpc(value, out)
        elif number == 2 and wire == 2:
            _depth(value, out)
        elif number == 3 and wire == 2:
            _greeks(value, out)
        elif number == 8 and wire == 1:
            out["iv"] = value
        elif number == 4 and wire == 2:
            _day_candle(value, out)
        elif number == 5 and wire == 1:
            out["atp"] = value
        elif number == 6 and wire == 0:
            out["volume"] = value
        elif number == 7 and wire == 1:
            out["oi"] = value


def _index_full(buf: bytes, out: dict[str, Any]) -> None:
    for number, wire, value in _fields(buf):
        if number == 1 and wire == 2:
            _ltpc(value, out)
        elif number == 2 and wire == 2:
            _day_candle(value, out)


def _feed(buf: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for number, wire, value in _fields(buf):
        if wire != 2:
            continue
        if number == 1:
            _ltpc(value, out)
        elif number == 2:
            for n, w, v in _fields(value):
                if n == 1 and w == 2:
                    _market_full(v, out)
                elif n == 2 and w == 2:
                    _index_full(v, out)
        elif number == 3:                 # firstLevelWithGreeks ("option_greeks" mode)
            for n, w, v in _fields(value):
                if n == 1 and w == 2:
                    _ltpc(v, out)
                elif n == 3 and w == 2:
                    _greeks(v, out)
                elif n == 4 and w == 0:
                    out["volume"] = v
                elif n == 5 and w == 1:
                    out["oi"] = v
                elif n == 6 and w == 1:
                    out["iv"] = v
    return out


#: FeedResponse.type
TYPES = {0: "initial_feed", 1: "live_feed", 2: "market_info"}


def decode(buf: bytes) -> tuple[str, dict[str, dict[str, Any]]]:
    """A FeedResponse: its type and, per instrument key, what changed."""
    kind, feeds = "initial_feed", {}
    for number, wire, value in _fields(buf):
        if number == 1 and wire == 0:
            kind = TYPES.get(value, str(value))
        elif number == 2 and wire == 2:   # map<string, Feed> entry
            key, data = None, None
            for n, w, v in _fields(value):
                if n == 1 and w == 2:
                    key = v.decode("utf-8", "replace")
                elif n == 2 and w == 2:
                    data = _feed(v)
            if key is not None and data is not None:
                feeds[key] = data
    return kind, feeds


def as_quote(data: dict[str, Any]) -> dict[str, Any]:
    """The feed's numbers in Dhan's quote shape (``ohlc.close`` is the previous close)."""
    last = data.get("ltp")
    return {
        "last_price": last,
        "ohlc": {"open": data.get("open"), "high": data.get("high"), "low": data.get("low"), "close": data.get("cp")},
        "volume": data.get("volume"),
        "oi": data.get("oi"),
        "average_price": data.get("atp"),
        "depth": data.get("depth"),
        "_source": "Upstox",
        "_streamed": True,
    }


def subscription(method: str, keys: list[str]) -> bytes:
    """A subscribe / unsubscribe request, as the binary frame the feed expects."""
    data: dict[str, Any] = {"instrumentKeys": keys}
    if method == "sub":
        data["mode"] = "full"
    return json.dumps({"guid": uuid.uuid4().hex, "method": method, "data": data}).encode("utf-8")


# --------------------------------------------------------------------------- #
# the connection
# --------------------------------------------------------------------------- #

def _open_now(now: datetime | None = None) -> bool:
    moment = (now or datetime.now(IST)).astimezone(IST)
    return moment.weekday() < 5 and OPENS <= moment.time() <= CLOSES


class UpstoxStream:
    """One feed connection, shared by the whole dashboard (thread-safe)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wanted: dict[str, float] = {}
        self._latest: dict[str, dict[str, Any]] = {}
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._changed: asyncio.Event | None = None
        self._backup_changed: asyncio.Event | None = None
        # Each connection's state: "main" (everything wanted) and "backup" (the recorded instruments).
        self._up = {"main": False, "backup": False}
        self._since: dict[str, float | None] = {"main": None, "backup": None}
        self.backup_enabled = False
        self._backup_blocked: str | None = None       # the day the backup was turned off (flapping)
        self._short_drops: deque[float] = deque(maxlen=SHORT_DROPS)
        self.backup_error: str | None = None
        self.backup_messages = 0
        self._recent: dict[str, deque] = {}
        self.connected_at: float | None = None
        self.last_error: str | None = None
        self.messages = 0
        # Every update of the recorded instruments, queued as it arrives for the tick recorder to
        # take (``drain``): a burst waits here instead of being lost. When full the oldest go, counted.
        self._record: set[str] = set()
        self._ticks: deque[tuple] = deque(maxlen=360_000)
        self.dropped = 0
        # Called with each message's instruments (KEY -> its latest numbers) as they arrive - the
        # browsers' live ticks (backend/market_data/live_hub.py). On the feed's thread: hand over fast.
        self._listeners: list[Any] = []

    @property
    def connected(self) -> bool:
        """Prices are arriving: the main connection or the backup is up."""
        return self._up["main"] or self._up["backup"]

    @connected.setter
    def connected(self, value: bool) -> None:
        self._up["main"] = bool(value)

    def use_backup(self, on: bool) -> None:
        """Keep a second connection for the recorded instruments (the tick recorder asks) - unless
        it was turned off today for knocking the main one off (:meth:`_dropped`)."""
        self.backup_enabled = bool(on) and self._backup_blocked != datetime.now(IST).date().isoformat()
        self._poke()

    def _dropped(self, lasted: float) -> None:
        """A connection that worked dropped after ``lasted`` seconds. Many quick drops with the backup
        on: the two connections knock each other off - the backup goes, for today."""
        if lasted >= SHORT_LIVED or not self.backup_enabled:
            return
        now = time.time()
        self._short_drops.append(now)
        if len(self._short_drops) == SHORT_DROPS and now - self._short_drops[0] <= SHORT_WINDOW:
            self.backup_enabled = False
            self._backup_blocked = datetime.now(IST).date().isoformat()
            self.backup_error = "turned off for today: the connections kept dropping within seconds of each other"
            self._short_drops.clear()
            logger.warning("Upstox live feed: %d connections dropped within %.0f s of opening in %.0f minutes - "
                           "the backup connection is off for today (Upstox may allow this account one)",
                           SHORT_DROPS, SHORT_LIVED, SHORT_WINDOW / 60)

    def listen(self, callback: Any) -> None:
        """``callback(updates)`` for every message: {KEY: latest numbers (a copy)}."""
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def unlisten(self, callback: Any) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    # --- for everyone else ----------------------------------------------------

    def want(self, keys: Iterable[str]) -> None:
        """Keep these instruments on the feed (started on the first ask)."""
        if not upstox_client.configured():
            return
        now = time.monotonic()
        with self._lock:
            for key in keys:
                self._wanted[key] = now
            if len(self._wanted) > MOST_KEYS:
                for key in sorted(self._wanted, key=self._wanted.__getitem__)[:len(self._wanted) - MOST_KEYS]:
                    del self._wanted[key]
            started = self._thread is not None and self._thread.is_alive()
            if not started:
                self._thread = threading.Thread(target=self._run, name="upstox-feed", daemon=True)
                self._thread.start()
        self._poke()

    def quote(self, key: str) -> dict[str, Any] | None:
        """The instrument's latest price in Dhan's quote shape, while the feed is up and has it."""
        with self._lock:
            data = self._latest.get(key.upper()) if self.connected else None
            return as_quote(data) if data and data.get("ltp") is not None else None

    def record(self, keys: Iterable[str], capacity: int | None = None) -> None:
        """Queue every update of these instruments (``capacity``: updates held before the oldest go)."""
        with self._lock:
            self._record = {key.upper() for key in keys}
            if capacity and capacity != self._ticks.maxlen:
                self._ticks = deque(self._ticks, maxlen=capacity)

    def drain(self, most: int = 100_000) -> list[tuple]:
        """The queued updates, oldest first: (received ms, KEY, price, trade ms, trade qty, bid, ask, volume, oi,
        iv, delta, theta, gamma, vega)."""
        with self._lock:
            take = min(most, len(self._ticks))
            return [self._ticks.popleft() for _ in range(take)]

    def queued(self) -> int:
        return len(self._ticks)

    def snapshot(self, keys: Iterable[str]) -> dict[str, dict[str, Any]]:
        """The feed's latest numbers for these instruments (copies; KEY in upper case), while it is up."""
        with self._lock:
            if not self.connected:
                return {}
            out = {}
            for key in keys:
                data = self._latest.get(key.upper())
                if data:
                    out[key.upper()] = {**data, "depth": data.get("depth")}
            return out

    def status(self) -> dict[str, Any]:
        with self._lock:
            backup_since = self._since["backup"]
            return {"connected": self.connected, "instruments": len(self._latest), "wanted": len(self._wanted),
                    "since": datetime.fromtimestamp(self.connected_at, IST).strftime("%H:%M:%S")
                    if self._up["main"] and self.connected_at else None,
                    "messages": self.messages, "last_error": self.last_error,
                    "recording": len(self._record), "queued": len(self._ticks), "dropped": self.dropped,
                    "backup": {"on": self.backup_enabled, "connected": self._up["backup"],
                               "since": datetime.fromtimestamp(backup_since, IST).strftime("%H:%M:%S")
                               if self._up["backup"] and backup_since else None,
                               "messages": self.backup_messages, "last_error": self.backup_error}}

    # --- the feed's own thread ------------------------------------------------

    def _poke(self) -> None:
        loop = self._loop
        for changed in (self._changed, self._backup_changed):
            if loop is not None and changed is not None:
                try:
                    loop.call_soon_threadsafe(changed.set)
                except RuntimeError:   # the loop has closed
                    pass

    def _backup_keys(self) -> set[str]:
        with self._lock:
            return set(self._record) if self.backup_enabled else set()

    def _fresh(self, code: str, data: dict[str, Any], name: str) -> bool:
        """False for the other connection's copy of an update already kept (lock held)."""
        depth = data.get("depth") or {}
        levels = tuple((level.get("price"), level.get("quantity")) for side in ("buy", "sell") for level in depth.get(side) or [])
        sig = (data.get("ltp"), data.get("ltt"), data.get("ltq"), data.get("volume"), data.get("oi"), data.get("atp"), levels)
        recent = self._recent.get(code)
        if recent is None:
            recent = self._recent[code] = deque(maxlen=RECENT)
        for i, (seen, who) in enumerate(recent):
            if seen == sig and who != name:
                del recent[i]           # the pair is matched: a third copy would be new
                return False
        recent.append((sig, name))
        return True

    def _keys(self) -> set[str]:
        """The instruments asked for lately (dropping the rest)."""
        cutoff = time.monotonic() - IDLE_KEY_SECONDS
        with self._lock:
            for key in [k for k, at in self._wanted.items() if at < cutoff]:
                del self._wanted[key]
            return set(self._wanted)

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001 - the feed is extra; REST still answers
            logger.warning("Upstox live feed stopped: %s", exc)

    async def _main(self) -> None:
        self._loop, self._changed, self._backup_changed = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()
        pause = FIRST_PAUSE
        self._backup_task = None
        while True:
            # The backup runs beside the main connection while the recorder asks for it (it ends when
            # that stops; asyncio.run ends it with this loop).
            if self.backup_enabled and (self._backup_task is None or self._backup_task.done()):
                self._backup_task = asyncio.create_task(self._backup_loop())
            if not self._keys() or not _open_now() or not upstox_client.configured():
                if not self._keys():
                    # Nothing asked for in IDLE_KEY_SECONDS: the thread ends; the next ask starts it.
                    with self._lock:
                        self._thread = None
                    return
                # Markets shut: look again in a minute. A plain sleep - every ask pokes the
                # event, and waiting on it here would wake (or spin) on each one.
                await asyncio.sleep(60)
                continue
            failed, worked = False, False
            try:
                await self._session()
            except Exception as exc:  # noqa: BLE001 - reconnect after a pause
                failed = True
                text = _reason(exc)
                with self._lock:
                    worked, since = self._up["main"], self.connected_at
                if worked:
                    lasted = time.time() - (since or time.time())
                    logger.warning("Upstox live feed dropped after %s: %s - reconnecting", _lasted(lasted), text)
                    self._dropped(lasted)
                elif text != self.last_error:
                    logger.warning("Upstox live feed: %s - reconnecting", text)
                self.last_error = text
            finally:
                with self._lock:
                    self._up["main"] = False
                    if not self.connected:
                        self._latest.clear()
            # A connection that worked: back after a second. One that cannot be made: a growing
            # pause (2 s .. 2 min), whatever is asked meanwhile.
            pause = next_pause(pause, failed=failed, worked=worked)
            await asyncio.sleep(pause if failed else 5.0)

    async def _backup_loop(self) -> None:
        """The second connection: the recorded instruments only, reconnecting as the main one does."""
        pause = FIRST_PAUSE
        while self.backup_enabled:
            if not self._backup_keys() or not _open_now() or not upstox_client.configured():
                await asyncio.sleep(30)
                continue
            failed, worked = False, False
            try:
                await self._session("backup", self._backup_keys, self._backup_changed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect after a pause
                failed = True
                text = _reason(exc)
                with self._lock:
                    worked, since = self._up["backup"], self._since["backup"]
                if worked:
                    lasted = time.time() - (since or time.time())
                    logger.warning("Upstox backup feed dropped after %s: %s - reconnecting", _lasted(lasted), text)
                    self._dropped(lasted)
                elif text != self.backup_error:
                    logger.warning("Upstox backup feed: %s - reconnecting", text)
                self.backup_error = text
            finally:
                with self._lock:
                    self._up["backup"] = False
                    if not self.connected:
                        self._latest.clear()
            pause = next_pause(pause, failed=failed, worked=worked)
            await asyncio.sleep(pause if failed else 5.0)

    async def _session(self, name: str = "main", keys: Any = None, changed: asyncio.Event | None = None) -> None:
        import websockets

        keys = keys or self._keys
        changed = changed or self._changed
        token = upstox_client.token()
        if not token:
            return
        # A ping unanswered for a minute closes it (not 20 s: a busy dashboard may answer late).
        async with websockets.connect(FEED_URL, additional_headers={"Authorization": f"Bearer {token}", "Accept": "*/*"},
                                      open_timeout=20, max_size=2**24, ping_interval=20, ping_timeout=60) as ws:
            subscribed: set[str] = set()
            reader = asyncio.create_task(self._read(ws, name))
            try:
                while not reader.done():
                    assert changed is not None
                    changed.clear()
                    wanted = keys()
                    if not wanted or not _open_now():
                        return
                    new, gone = sorted(wanted - subscribed), sorted(subscribed - wanted)
                    for start in range(0, len(gone), BATCH):
                        await ws.send(subscription("unsub", gone[start:start + BATCH]))
                    for start in range(0, len(new), BATCH):
                        await ws.send(subscription("sub", new[start:start + BATCH]))
                    if gone and name == "main":
                        with self._lock:
                            for key in gone:
                                self._latest.pop(key.upper(), None)
                    subscribed = (subscribed - set(gone)) | set(new)
                    waiter = asyncio.create_task(changed.wait())
                    await asyncio.wait({reader, waiter}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
                    waiter.cancel()
                reader.result()
            finally:
                reader.cancel()

    async def _read(self, ws: Any, name: str = "main") -> None:
        async for message in ws:
            if not isinstance(message, (bytes, bytearray)):
                continue
            kind, feeds = decode(bytes(message))
            received = int(time.time() * 1000)
            updates: dict[str, dict[str, Any]] = {}
            with self._lock:
                if not self._up[name]:
                    self._up[name], self._since[name] = True, time.time()
                    if name == "main":
                        self.connected_at, self.last_error = self._since[name], None
                    else:
                        self.backup_error = None
                if name == "main":
                    self.messages += 1
                else:
                    self.backup_messages += 1
                listeners = list(self._listeners)
                # Keys as Upstox spells them may differ in case from those asked for.
                for key, data in feeds.items():
                    code = key.upper()
                    if self.backup_enabled and not self._fresh(code, data, name):
                        continue        # the other connection brought this one already
                    state = self._latest.setdefault(code, {})
                    state.update(data)
                    if listeners:
                        updates[code] = {k: v for k, v in state.items() if k != "depth"} | {"received": received}
                    if code in self._record:
                        if len(self._ticks) == self._ticks.maxlen:
                            self.dropped += 1
                        depth = state.get("depth") or {}
                        self._ticks.append((received, code, state.get("ltp"), state.get("ltt"), state.get("ltq"),
                                            ((depth.get("buy") or [{}])[0] or {}).get("price"),
                                            ((depth.get("sell") or [{}])[0] or {}).get("price"),
                                            state.get("volume"), state.get("oi"),
                                            # The option's Greeks as Upstox sent them with this update.
                                            state.get("iv"), state.get("delta"), state.get("theta"),
                                            state.get("gamma"), state.get("vega")))
            for listener in listeners:
                try:
                    listener(updates)
                except Exception as exc:  # noqa: BLE001 - a listener never stops the feed
                    logger.debug("live feed listener failed: %s", exc)


FIRST_PAUSE = 1.0
MOST_PAUSE = 120.0


def next_pause(pause: float, *, failed: bool, worked: bool) -> float:
    """The wait before connecting again: a second after a connection that worked (or a session that
    ended as it should); after one that could not be made, twice the last (2 s .. 2 min)."""
    if not failed or worked:
        return FIRST_PAUSE
    return min(max(pause, FIRST_PAUSE) * 2, MOST_PAUSE)


def _lasted(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m" if seconds >= 3600 else f"{seconds // 60}m{seconds % 60:02d}s"


def _reason(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return f"Upstox refused the live feed (HTTP {status}) - check UPSTOX_ANALYTICS_TOKEN"
    return f"{type(exc).__name__}: {exc}"[:200]


async def check(keys: list[str], seconds: float = 15.0) -> dict[str, Any]:
    """One short connection of its own (``run.py --upstox-check``): subscribe to ``keys`` and
    collect what arrives for up to ``seconds``. {connected, messages, feeds: {KEY: data}, error}."""
    import websockets

    out: dict[str, Any] = {"connected": False, "messages": 0, "feeds": {}, "error": None}
    token = upstox_client.token()
    if not token:
        out["error"] = "UPSTOX_ANALYTICS_TOKEN is not in .env"
        return out
    try:
        async with websockets.connect(FEED_URL, additional_headers={"Authorization": f"Bearer {token}", "Accept": "*/*"},
                                      open_timeout=20, max_size=2**24) as ws:
            out["connected"] = True
            await ws.send(subscription("sub", keys))
            end = time.monotonic() + seconds
            while time.monotonic() < end and not all(key.upper() in out["feeds"] for key in keys):
                try:
                    message = await asyncio.wait_for(ws.recv(), timeout=max(end - time.monotonic(), 0.1))
                except asyncio.TimeoutError:
                    break
                if isinstance(message, (bytes, bytearray)):
                    out["messages"] += 1
                    for key, data in decode(bytes(message))[1].items():
                        out["feeds"].setdefault(key.upper(), {}).update(data)
    except Exception as exc:  # noqa: BLE001 - reported to the person running the check
        out["error"] = _reason(exc)
        if not out["connected"]:
            out["error"] += (" (Upstox allows two feed connections an account: a running dashboard keeps both - its "
                             "main one and the tick recorder's backup - so this check's own may be refused then; "
                             "the dashboard's live ticks show whether its feed works)")
    return out


_stream: UpstoxStream | None = None
_stream_lock = threading.Lock()


def stream() -> UpstoxStream:
    """The dashboard's one feed connection."""
    global _stream
    with _stream_lock:
        if _stream is None:
            _stream = UpstoxStream()
        return _stream


__all__ = ["FEED_URL", "MOST_KEYS", "MOST_PER_ASK", "UpstoxStream", "as_quote", "decode", "stream", "subscription"]
