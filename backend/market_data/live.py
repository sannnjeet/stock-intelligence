"""Live market numbers for the Market tab, shared by everyone viewing it.

Two sources, each used for what it can legitimately give:

* **NSE's own feeds** (free, within its robots.txt): GIFT Nifty - which trades
  on NSE International Exchange in GIFT City, not on any broker API - and
  India VIX, NIFTY 50 and NIFTY BANK from NSE's index list. Refreshed at most
  every 30 seconds.
* **Dhan** (when ``DHAN_CLIENT_ID`` / ``DHAN_ACCESS_TOKEN`` are in ``.env``):
  live index levels including SENSEX, and live stock quotes for Top Gainers
  and the watchlist. Refreshed at most every 5 seconds.
* **Upstox** (when ``UPSTOX_ANALYTICS_TOKEN`` is in ``.env``): the same quotes,
  for whatever Dhan did not give - no Dhan token, an expired one, a lapsed Data
  API plan, a segment the plan leaves out (MCX). Dhan's ids are the exchanges'
  own tokens, so an MCX future is ``MCX_FO|<id>``, a stock ``NSE_EQ|<ISIN>`` and
  an index its key in ``INDICES``.
* **Upstox's live feed** (the same token; ``upstox_stream.py``): prices pushed
  as they trade. :func:`quotes` takes what the feed already has first - up to
  the moment, no request spent - then Dhan, then Upstox's REST quotes for the
  rest; each ask also puts its instruments on the feed for the next one.

Everything is cached here, so ten people watching the tab cost the same
requests as one, and each source's request limit is kept.
Every number carries its source and time; nothing is shown as live that isn't.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from backend.market_data import dhan_client, upstox_client, upstox_stream
from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_instruments import INDICES, Instruments, instruments
from backend.market_data.upstox_client import MAX_KEYS, UpstoxClient, UpstoxError
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST

logger = get_logger(__name__)

NSE_MARKET_STATUS = "https://www.nseindia.com/api/marketStatus"
NSE_ALL_INDICES = "https://www.nseindia.com/api/allIndices"

NSE_TTL = 30.0
DHAN_TTL = 5.0
UPSTOX_TTL = 5.0
#: After a Dhan error, Upstox (when set up) answers alone for this long, so a
#: dead Dhan token does not slow every request down.
DHAN_REST_SECONDS = 60.0
_dhan_failed_at = float("-inf")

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
        note_dhan_failure()
        logger.warning("live quotes: %s", exc)
        return {}


def note_dhan_failure() -> None:
    """Dhan just failed: while Upstox is set up, it answers alone for a while."""
    global _dhan_failed_at
    _dhan_failed_at = time.monotonic()


def dhan_resting() -> bool:
    """Is Dhan being skipped after a recent failure (only ever with Upstox set up)?"""
    return upstox_client.configured() and time.monotonic() - _dhan_failed_at < DHAN_REST_SECONDS


_isins: tuple[tuple[int, float, int], dict[int, str]] = ((0, 0.0, 0), {})


def _isin_for(listed: Instruments, dhan_id: int) -> str | None:
    """A stock's ISIN from its Dhan id (Upstox names stocks by ISIN)."""
    global _isins
    stamp = (id(listed), listed.fetched_at, len(listed.by_isin))
    if _isins[0] != stamp:
        _isins = (stamp, {security_id: isin for isin, security_id in listed.by_isin.items()})
    return _isins[1].get(int(dhan_id))


def upstox_key(segment: str, dhan_id: int, listed: Instruments | None = None) -> str | None:
    """The Upstox instrument key for a Dhan (segment, id), or None when there is none."""
    if segment == "IDX_I":
        return next((spec.get("upstox") for spec in INDICES.values() if spec["id"] == int(dhan_id)), None)
    if segment == "MCX_COMM":
        return f"MCX_FO|{int(dhan_id)}"
    if segment == "NSE_EQ" and listed is not None:
        isin = _isin_for(listed, dhan_id)
        return f"NSE_EQ|{isin}" if isin else None
    return None


def from_upstox(quote: dict[str, Any]) -> dict[str, Any]:
    """An Upstox full quote in Dhan's shape, so everything downstream reads one kind.

    Dhan's ``ohlc.close`` is the previous close; Upstox gives the change from it
    (``net_change``), so the previous close is the last price less that.
    """
    last = _num(quote.get("last_price"))
    change = _num(quote.get("net_change"))
    ohlc = quote.get("ohlc") or {}
    return {
        "last_price": last,
        "ohlc": {"open": ohlc.get("open"), "high": ohlc.get("high"), "low": ohlc.get("low"),
                 "close": round(last - change, 2) if last is not None and change is not None else None},
        "volume": quote.get("volume"),
        "oi": quote.get("oi"),
        "average_price": quote.get("average_price"),
        "depth": quote.get("depth"),
        "upper_circuit_limit": quote.get("upper_circuit_limit"),
        "lower_circuit_limit": quote.get("lower_circuit_limit"),
        "_source": "Upstox",
    }


async def _upstox_keys(segment: str, ids: list[int]) -> dict[str, int]:
    """Upstox instrument key -> Dhan id, for the ids Upstox has a key for."""
    listed = await instruments() if segment == "NSE_EQ" else None
    keys: dict[str, int] = {}
    for dhan_id in sorted(set(int(i) for i in ids)):
        key = upstox_key(segment, dhan_id, listed)
        if key:
            keys[key] = dhan_id
    return keys


async def stream_quotes(segment: str, ids: list[int]) -> dict[int, dict[str, Any]]:
    """What Upstox's live feed already has for these Dhan ids (in Dhan's shape) - and they are
    put on the feed for the next ask. {} without Upstox, or for an ask too big for the feed."""
    if not ids or not upstox_client.configured() or len(set(ids)) > upstox_stream.MOST_PER_ASK:
        return {}
    keys = await _upstox_keys(segment, ids)
    feed = upstox_stream.stream()
    feed.want(keys)
    out: dict[int, dict[str, Any]] = {}
    for key, dhan_id in keys.items():
        quote = feed.quote(key)
        if quote is not None:
            out[dhan_id] = quote
    return out


async def upstox_quotes(segment: str, ids: list[int]) -> dict[int, dict[str, Any]]:
    """Live quotes from Upstox for Dhan ids (in Dhan's shape): from the live feed where it has
    them, else REST, cached a few seconds. {} without Upstox."""
    if not ids or not upstox_client.configured():
        return {}
    streamed = await stream_quotes(segment, ids)
    keys = {key: dhan_id for key, dhan_id in (await _upstox_keys(segment, ids)).items() if dhan_id not in streamed}
    if not keys:
        return streamed
    cache_key = f"upstox|{segment}|{','.join(str(i) for i in sorted(keys.values()))}"

    async def produce() -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        wanted = list(keys)
        by_upper = {key.upper(): dhan_id for key, dhan_id in keys.items()}
        async with UpstoxClient() as upstox:
            for start in range(0, len(wanted), MAX_KEYS):
                answer = await upstox.get("/v2/market-quote/quotes",
                                          {"instrument_key": ",".join(wanted[start : start + MAX_KEYS])})
                for quote in ((answer or {}).get("data") or {}).values():
                    if not isinstance(quote, dict):
                        continue
                    dhan_id = by_upper.get(str(quote.get("instrument_token") or "").upper())
                    if dhan_id is not None and _num(quote.get("last_price")) is not None:
                        out[dhan_id] = from_upstox(quote)
        return out

    try:
        return {**await cache.get(cache_key, UPSTOX_TTL, produce), **streamed}
    except UpstoxError as exc:
        logger.warning("live quotes (Upstox): %s", exc)
        return streamed


async def quotes(segment: str, ids: list[int], *, full: bool = False) -> dict[int, dict[str, Any]]:
    """Live quotes by Dhan id, in Dhan's shape: Upstox's live feed for what it already has, then
    Dhan, then Upstox's REST quotes for whatever is left.

    Each quote says where it came from (``quote_view(...)["source"]``). {} with neither set up.
    """
    wanted = sorted(set(int(i) for i in ids))
    if not wanted:
        return {}
    upstox_on = upstox_client.configured()
    out: dict[int, dict[str, Any]] = dict(await stream_quotes(segment, wanted)) if upstox_on else {}
    missing = [i for i in wanted if i not in out]
    if missing and dhan_client.configured() and not dhan_resting():
        out.update(await dhan_quotes(segment, missing, full=full))
    missing = [i for i in wanted if i not in out]
    if missing and upstox_on:
        out.update(await upstox_quotes(segment, missing))
    return out


def configured() -> bool:
    """Is any live-price source set up (Dhan or Upstox)?"""
    return dhan_client.configured() or upstox_client.configured()


def sources() -> dict[str, dict[str, Any]]:
    """Each live-price source: set up, last success, last error. No credentials."""
    return {"Dhan": dhan_client.status(), "Upstox": upstox_client.status(),
            "Upstox live feed": {"configured": upstox_client.configured(), **upstox_stream.stream().status()}}


def problems() -> str:
    """The set-up sources' last errors, for a note; "" when none."""
    return "; ".join(f"{name}: {state['last_error']}" for name, state in sources().items()
                     if state["configured"] and state["last_error"])


def quote_view(quote: dict[str, Any]) -> dict[str, Any]:
    """One quote (Dhan's shape, from either source), shaped for the dashboard."""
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
        "source": quote.get("_source") or "Dhan",
    }


async def strip() -> dict[str, Any]:
    """GIFT Nifty, NIFTY 50, SENSEX, BANK NIFTY and India VIX, best source each."""
    nse, live = await asyncio.gather(
        nse_snapshot(),
        quotes("IDX_I", [INDICES[k]["id"] for k in ("NIFTY", "SENSEX", "BANKNIFTY", "INDIAVIX")]),
    )
    now = datetime.now(IST).strftime("%H:%M:%S")
    items = []
    for key, label in STRIP:
        item: dict[str, Any] | None = None
        if key in INDICES and INDICES[key]["id"] in live:
            item = {**quote_view(live[INDICES[key]["id"]]), "as_of": now}
        elif key in nse["items"]:
            item = dict(nse["items"][key])
        items.append({"key": key, "label": label, **(item or {
            "last": None, "note": "needs a Dhan or Upstox token" if key == "SENSEX" else "not available right now"})})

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
        "upstox": upstox_client.status(),
        "errors": nse["errors"],
    }


__all__ = ["strip", "quotes", "dhan_quotes", "upstox_quotes", "upstox_key", "from_upstox", "quote_view",
           "configured", "sources", "problems", "nse_snapshot", "cache", "dhan_resting", "note_dhan_failure"]
