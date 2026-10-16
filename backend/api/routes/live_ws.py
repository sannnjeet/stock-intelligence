"""Live ticks over a WebSocket (``/api/live/ws``): each price the Upstox feed pushes, sent
on at once to the pages showing that instrument (:mod:`backend.market_data.live_hub`).

The page sends ``{"want": ["ix:NIFTY", "eq:RELIANCE", "mcx:GOLD", ...]}`` whenever what it
shows changes; the server answers with what the feed already has, then with
``{"ticks": {ref: {last, change, change_pct, open, high, low, volume, ...}}}`` as they
arrive, and ``{"feed": {...}}`` - the feed's state - with each answer and every 15 seconds
when nothing moves. Signed-in accounts only (or the owner at the server), from the
dashboard's own pages only (a WebSocket carries the login cookie from any site, so another
site's page is refused by its Origin).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from backend.market_data import live_hub, upstox_stream
from backend.utils.logging_setup import get_logger

router = APIRouter()
logger = get_logger(__name__)

#: The page's instruments are asked for again this often, so the feed never drops them as idle.
KEEP_EVERY = 300
#: Between two batches to one page (10 a second): each batch carries every instrument's newest
#: tick since the last. Was 0.02 - 50 a second, more than a page can usefully draw.
BATCH_GAP = 0.1


def same_origin(websocket: WebSocket) -> bool:
    """A browser's WebSocket from the dashboard's own pages (no Origin: not a browser - allowed)."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    host = websocket.headers.get("x-forwarded-host") or websocket.headers.get("host") or ""
    return urlsplit(origin).netloc.lower() == host.split(",")[0].strip().lower()


@router.websocket("/live/ws")
async def live_ws(websocket: WebSocket) -> None:
    who = getattr(websocket.app.state, "websocket_user", None)
    user = who(websocket) if who is not None else None
    if user is None or not same_origin(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    hub = live_hub.hub()
    client = hub.join()
    sending = asyncio.Lock()
    followed: dict[str, str] = {}

    async def send(message: dict[str, Any]) -> None:
        async with sending:
            await websocket.send_json(message)

    async def receive() -> None:
        nonlocal followed
        while True:
            message = await websocket.receive_json()
            wanted = message.get("want") if isinstance(message, dict) else None
            if not isinstance(wanted, list):
                continue
            refs = [str(ref) for ref in wanted][:live_hub.MOST_REFS]
            followed = await live_hub.resolve(refs)
            client.follow(followed)
            live_hub.keep_wanted(sorted(set(followed.values())))
            # What the feed already has, at once; the rest as it trades.
            have = upstox_stream.stream().snapshot(followed.values())
            first = {ref: live_hub.tick_view(have[key.upper()]) for ref, key in followed.items() if key.upper() in have}
            await send({"ticks": first, "followed": len(followed), "unknown": [r for r in refs if r not in followed][:50],
                        "feed": live_hub.feed_status()})

    receiver = asyncio.create_task(receive())
    kept = time.monotonic()
    try:
        while not receiver.done():
            ready = asyncio.create_task(client.ready.wait())
            done, _ = await asyncio.wait({ready, receiver}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
            ready.cancel()
            if receiver in done:
                break
            if ready in done:
                await send({"ticks": client.take()})
                await asyncio.sleep(BATCH_GAP)
            else:
                await send({"feed": live_hub.feed_status()})
            if followed and time.monotonic() - kept > KEEP_EVERY:
                live_hub.keep_wanted(sorted(set(followed.values())))
                kept = time.monotonic()
    except (WebSocketDisconnect, RuntimeError, ConnectionError):
        pass
    finally:
        receiver.cancel()
        hub.leave(client)


__all__ = ["router", "same_origin"]
