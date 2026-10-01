"""Live market numbers for the Market tab, shared by everyone viewing it.

Two sources, each used for what it can legitimately give:

* **NSE's own feeds** (free, within its robots.txt): GIFT Nifty - which trades
  on NSE International Exchange in GIFT City, not on any broker API - and
  India VIX, NIFTY 50 and NIFTY BANK from NSE's index list. Refreshed at most
  every 30 seconds.
* **Dhan** (when ``DHAN_CLIENT_ID`` / ``DHAN_ACCESS_TOKEN`` are in ``.env``):
  live index levels including SENSEX, and live stock quotes for Top Gainers
  and the watchlist. Refreshed at most every 5 seconds.

Everything is cached here, so ten people watching the tab cost the same
requests as one, and Dhan's one-quote-request-a-second limit is kept.
Every number carries its source and time; nothing is shown as live that isn't.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from backend.market_data import dhan_client
from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_instruments import INDICES
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST

logger = get_logger(__name__)

NSE_MARKET_STATUS = "https://www.nseindia.com/api/marketStatus"
NSE_ALL_INDICES = "https://www.nseindia.com/api/allIndices"

NSE_TTL = 30.0
DHAN_TTL = 5.0

#: The strip across the top of the Market tab, in order.
STRIP = (
    ("GIFTNIFTY", "GIFT Nifty"),
    ("NIFTY", "NIFTY 50"),
    ("SENSEX", "SENSEX"),
    ("BANKNIFTY", "BANK NIFTY"),
    ("INDIAVIX", "India VIX"),
)
#: NSE's names for the indices it lists.
NSE_NAMES = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "INDIAVIX": "INDIA VIX"}


class _Cache:
    """Values with a lifetime, one producer at a time per key."""

    def __init__(self) -> None:
        self._values: dict[str, tuple[float, Any]] = {}
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}

    async def get(self, key: str, ttl: float, produce: Callable[[], Awaitable[Any]]) -> Any:
        held = self._values.get(key)
        if held and held[0] > time.monotonic():
            return held[1]
        lock_key = (id(asyncio.get_running_loop()), key)
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            held = self._values.get(key)
            if held and held[0] > time.monotonic():
                return held[1]
            value = await produce()
            self._values[key] = (time.monotonic() + ttl, value)
            return value

    def clear(self) -> None:
        self._values.clear()


cache = _Cache()


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "", "-") else float(str(value).replace(",", ""))
    except ValueError:
        return None


async def nse_snapshot() -> dict[str, Any]:
    """GIFT Nifty and NSE's indices, or an explanation of why not."""

    async def produce() -> dict[str, Any]:
        from backend.sources.http import HttpFetcher

        out: dict[str, Any] = {"items": {}, "errors": []}
        async with HttpFetcher() as fetcher:
            try:
                status = json.loads((await fetcher.get(NSE_MARKET_STATUS, source_name="nse_market_status", store_raw=False)).text)
                gift = status.get("giftnifty") or {}
                if gift.get("LASTPRICE") is not None:
                    out["items"]["GIFTNIFTY"] = {
                        "last": _num(gift.get("LASTPRICE")),
                        "change": _num(gift.get("DAYCHANGE")),
                        "change_pct": _num(gift.get("PERCHANGE")),
                        "as_of": gift.get("TIMESTMP"),
                        "note": f"NSE IX futures, expiry {gift.get('EXPIRYDATE')}" if gift.get("EXPIRYDATE") else "NSE IX futures",
                        "source": "NSE",
                    }
            except Exception as exc:  # noqa: BLE001 - one feed failing must not hide the other
                out["errors"].append(f"GIFT Nifty: {type(exc).__name__}")
            try:
                indices = json.loads((await fetcher.get(NSE_ALL_INDICES, source_name="nse_all_indices", store_raw=False)).text)
                wanted = {name: key for key, name in NSE_NAMES.items()}
                for row in indices.get("data") or []:
                    key = wanted.get(str(row.get("index") or "").upper())
                    if key:
                        out["items"][key] = {
                            "last": _num(row.get("last")),
                            "change": _num(row.get("variation")),
                            "change_pct": _num(row.get("percentChange")),
                            "prev_close": _num(row.get("previousClose")),
                            "as_of": indices.get("timestamp"),
                            "source": "NSE",
                        }
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"NSE indices: {type(exc).__name__}")
        return out

    return await cache.get("nse", NSE_TTL, produce)


async def dhan_quotes(segment: str, ids: list[int], *, full: bool = False) -> dict[int, dict[str, Any]]:
    """Live quotes from Dhan for one segment, cached a few seconds. {} without Dhan."""
    if not ids or not dhan_client.configured():
        return {}
    wanted = sorted(set(int(i) for i in ids))
    key = f"dhan|{segment}|{'quote' if full else 'ohlc'}|{','.join(map(str, wanted))}"

    async def produce() -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        async with DhanClient() as dhan:
            for start in range(0, len(wanted), 1000):
                chunk = wanted[start : start + 1000]
                answer = await dhan.post("/marketfeed/quote" if full else "/marketfeed/ohlc", {segment: chunk})
                for security_id, quote in (((answer or {}).get("data") or {}).get(segment) or {}).items():
                    out[int(security_id)] = quote
        return out

    try:
        return await cache.get(key, DHAN_TTL, produce)
    except DhanError as exc:
        logger.warning("live quotes: %s", exc)
        return {}


def quote_view(quote: dict[str, Any]) -> dict[str, Any]:
    """One Dhan quote, shaped for the dashboard."""
    last = _num(quote.get("last_price"))
    ohlc = quote.get("ohlc") or {}
    prev = _num(ohlc.get("close"))
    return {
        "last": last,
        "prev_close": prev,
        "open": _num(ohlc.get("open")),
        "high": _num(ohlc.get("high")),
        "low": _num(ohlc.get("low")),
        "change": round(last - prev, 2) if last is not None and prev else None,
        "change_pct": round((last - prev) / prev * 100, 2) if last is not None and prev else None,
        "volume": quote.get("volume"),
        "oi": quote.get("oi"),
        "source": "Dhan",
    }


async def strip() -> dict[str, Any]:
    """GIFT Nifty, NIFTY 50, SENSEX, BANK NIFTY and India VIX, best source each."""
    nse, live = await asyncio.gather(
        nse_snapshot(),
        dhan_quotes("IDX_I", [INDICES[k]["id"] for k in ("NIFTY", "SENSEX", "BANKNIFTY", "INDIAVIX")]),
    )
    now = datetime.now(IST).strftime("%H:%M:%S")
    items = []
    for key, label in STRIP:
        item: dict[str, Any] | None = None
        if key in INDICES and INDICES[key]["id"] in live:
            item = {**quote_view(live[INDICES[key]["id"]]), "as_of": now}
        elif key in nse["items"]:
            item = dict(nse["items"][key])
        items.append({"key": key, "label": label, **(item or {"last": None, "note": "needs a Dhan token" if key == "SENSEX" else "not available right now"})})

    gift = next((i for i in items if i["key"] == "GIFTNIFTY"), None)
    nifty = next((i for i in items if i["key"] == "NIFTY"), None)
    indication = None
    if gift and nifty and gift.get("last") and (nifty.get("last") or nifty.get("prev_close")):
        base = nifty.get("last")
        points = gift["last"] - base
        indication = {
            "points": round(points, 1),
            "pct": round(points / base * 100, 2),
            "note": (
                "GIFT Nifty minus NIFTY 50's last level. An indication only: GIFT Nifty is a "
                "futures price and normally trades a little above spot."
            ),
        }
    return {
        "items": items,
        "indication": indication,
        "live": bool(live),
        "dhan": dhan_client.status() | {"configured": dhan_client.configured()},
        "errors": nse["errors"],
    }


__all__ = ["strip", "dhan_quotes", "quote_view", "nse_snapshot", "cache"]
