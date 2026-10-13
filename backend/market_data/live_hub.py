"""Live ticks to the browser: each price Upstox's feed pushes, passed on at once to the
pages showing that instrument.

A page names what it shows by *refs* - ``ix:NIFTY`` (an index), ``eq:RELIANCE`` (an NSE
stock or ETF), ``mcx:GOLD`` (an MCX commodity's contract the Commodities tab shows),
``key:NSE_FO|12345`` (any Upstox instrument key, an option's) - over one WebSocket
(``/api/live/ws``). The hub turns them into Upstox instrument keys, keeps those on the
feed (:mod:`backend.market_data.upstox_stream`, the same connection the dashboard's
quotes already use) and, for every message the feed receives, hands each client the
latest numbers of its instruments: price, change from the previous close, the day's
open / high / low, volume, open interest, the trade time.

Ticks are handed over as they come; a client that is still sending its last batch gets
the newest numbers of each instrument in the next (never a backlog of stale ones).
Market data only - nothing of the account.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date
from typing import Any

from backend.market_data import live, upstox_client, upstox_stream
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Refs one page may follow at once.
MOST_REFS = 600
_KEY = re.compile(r"[A-Z_]{3,12}\|[A-Za-z0-9 &._-]{1,40}")


def tick_view(data: dict[str, Any]) -> dict[str, Any]:
    """The feed's numbers as a page shows them."""
    last, prev = data.get("ltp"), data.get("cp")
    out: dict[str, Any] = {"last": last, "prev_close": prev}
    if last is not None and prev:
        out["change"] = round(last - prev, 2)
        out["change_pct"] = round((last - prev) / prev * 100, 2)
    for key in ("open", "high", "low", "volume", "oi", "atp"):
        if data.get(key) is not None:
            out[key] = data[key]
    if data.get("ltt"):
        out["ts"] = int(data["ltt"])
    if data.get("received"):
        out["received"] = int(data["received"])
    return out


async def resolve(refs: list[str], *, today: date | None = None) -> dict[str, str]:
    """ref -> Upstox instrument key (as Upstox spells it), for the refs that have one."""
    from backend.commodities.market import pick_contract
    from backend.market_data.dhan_instruments import INDICES, instruments

    listed = None
    out: dict[str, str] = {}
    for ref in refs[:MOST_REFS]:
        kind, _, name = str(ref).partition(":")
        key = None
        if kind == "ix":
            key = (INDICES.get(name.upper()) or {}).get("upstox")
        elif kind == "key":
            key = name if _KEY.fullmatch(name) else None
        elif kind in ("eq", "mcx"):
            listed = listed or await instruments()
            if kind == "eq":
                security_id = listed.equity_id(name.upper())
                key = live.upstox_key("NSE_EQ", security_id, listed) if security_id is not None else None
            else:
                contract = pick_contract(listed.commodities.get(name.upper()) or [], today or date.today())
                key = live.upstox_key("MCX_COMM", int(contract["id"])) if contract else None
        if key:
            out[ref] = key
    return out


class Client:
    """One page's WebSocket: the refs it follows and the ticks waiting to be sent."""

    def __init__(self) -> None:
        self.by_key: dict[str, list[str]] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.ready = asyncio.Event()

    def follow(self, keys: dict[str, str]) -> None:
        """ref -> instrument key; matched against the feed's keys in upper case."""
        by_key: dict[str, list[str]] = {}
        for ref, key in keys.items():
            by_key.setdefault(key.upper(), []).append(ref)
        self.by_key = by_key
        self.pending = {ref: data for ref, data in self.pending.items() if ref in keys}

    def offer(self, updates: dict[str, dict[str, Any]]) -> None:
        for key, data in updates.items():
            for ref in self.by_key.get(key, ()):
                self.pending[ref] = data
        if self.pending:
            self.ready.set()

    def take(self) -> dict[str, dict[str, Any]]:
        out = {ref: tick_view(data) for ref, data in self.pending.items()}
        self.pending = {}
        self.ready.clear()
        return out


class LiveHub:
    """Every open page, fed from the one Upstox connection."""

    def __init__(self) -> None:
        self.clients: set[Client] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ticks = 0

    def join(self) -> Client:
        self.loop = asyncio.get_running_loop()
        client = Client()
        self.clients.add(client)
        upstox_stream.stream().listen(self._from_feed)
        return client

    def leave(self, client: Client) -> None:
        self.clients.discard(client)
        if not self.clients:
            upstox_stream.stream().unlisten(self._from_feed)

    def _from_feed(self, updates: dict[str, dict[str, Any]]) -> None:
        """On the feed's thread: hand over to the dashboard's loop."""
        loop = self.loop
        if loop is None or not updates:
            return
        try:
            loop.call_soon_threadsafe(self._publish, updates)
        except RuntimeError:   # the loop has closed
            pass

    def _publish(self, updates: dict[str, dict[str, Any]]) -> None:
        self.ticks += 1
        for client in list(self.clients):
            client.offer(updates)


_hub = LiveHub()


def hub() -> LiveHub:
    return _hub


def feed_status() -> dict[str, Any]:
    """Is the feed there to give ticks: set up, connected, its last error - no credentials."""
    stream = upstox_stream.stream()
    state = stream.status()
    return {"configured": upstox_client.configured(), "connected": bool(state.get("connected")),
            "error": state.get("last_error"), "since": state.get("since")}


def keep_wanted(keys: list[str]) -> None:
    """Keep these on the feed (each ask counts as a page still watching them)."""
    if keys:
        upstox_stream.stream().want(keys)


__all__ = ["Client", "LiveHub", "MOST_REFS", "feed_status", "hub", "keep_wanted", "resolve", "tick_view"]
