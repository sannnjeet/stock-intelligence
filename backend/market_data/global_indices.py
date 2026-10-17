"""World markets for Market -> Global Index: other countries' big indices, from Upstox.

Upstox's own list of instruments (the one the options already come from,
``assets.upstox.com/.../complete.json.gz``) has a GLOBAL_INDEX segment - the indices its
Pro app shows under Global Markets - and GLOBAL_INDICATOR (the rupee, crude oil):

* the US: Dow Jones, S&P 500, US Tech 100 (the Nasdaq 100) and Dow futures (US 30);
* Europe: FTSE 100, DAX, CAC 40;
* Asia: Nikkei 225, Hang Seng, GIFT Nifty;
* USD / INR, Brent and WTI crude.

They are asked for with the free analytics token (``UPSTOX_ANALYTICS_TOKEN``): from
Upstox's live feed where it streams them, else its quotes (one request for all, kept 30
seconds). China, Korea, Australia, Singapore and Taiwan are not in Upstox's list - and
the sites that show them (Yahoo, Investing.com, Google Finance, Stooq) forbid automated
reading in their terms or robots.txt, so they are not shown.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.market_data import upstox_client
from backend.market_data.upstox_client import UpstoxClient, UpstoxError
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST

logger = get_logger(__name__)

#: (Upstox key, name, country, region, kind) - in the order the page shows them.
GLOBAL = (
    ("GLOBAL_INDEX|^DJI", "Dow Jones", "United States", "Americas", "index"),
    ("GLOBAL_INDEX|^GSPC", "S&P 500", "United States", "Americas", "index"),
    ("GLOBAL_INDEX|IXIX", "US Tech 100 (Nasdaq 100)", "United States", "Americas", "index"),
    ("GLOBAL_INDEX|DOW FUTURES", "Dow futures (US 30)", "United States", "Americas", "futures"),
    ("GLOBAL_INDEX|^FTSE", "FTSE 100", "United Kingdom", "Europe", "index"),
    ("GLOBAL_INDEX|^GDAXI", "DAX", "Germany", "Europe", "index"),
    ("GLOBAL_INDEX|^FCHI", "CAC 40", "France", "Europe", "index"),
    ("GLOBAL_INDEX|^N225", "Nikkei 225", "Japan", "Asia", "index"),
    ("GLOBAL_INDEX|^HSI", "Hang Seng", "Hong Kong", "Asia", "index"),
    ("GLOBAL_INDEX|SGX NIFTY", "GIFT Nifty", "India (GIFT City)", "Asia", "futures"),
    ("GLOBAL_INDICATOR|USDINR", "USD / INR", "Currency", "Rupee & crude oil", "currency"),
    ("GLOBAL_INDICATOR|BZUSD", "Brent crude", "Oil ($ a barrel)", "Rupee & crude oil", "commodity"),
    ("GLOBAL_INDICATOR|CLUSD", "WTI crude", "Oil ($ a barrel)", "Rupee & crude oil", "commodity"),
)
KEYS = [row[0] for row in GLOBAL]
#: Upstox's quotes are kept this long (one request for all of them).
TTL = 30.0
NOT_COVERED = "China, Korea, Australia, Singapore and Taiwan are not in Upstox's list"


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "", "-") else float(str(value).replace(",", ""))
    except ValueError:
        return None


def _as_of(quote: dict[str, Any]) -> str | None:
    """When its last price was, IST (the trade time, else the quote's own time)."""
    trade = _num(quote.get("last_trade_time"))
    if trade:
        return datetime.fromtimestamp(trade / 1000 if trade > 1e11 else trade, IST).isoformat(timespec="seconds")
    stamp = quote.get("timestamp")
    if stamp:
        try:
            return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(IST).isoformat(timespec="seconds")
        except ValueError:
            return None
    return None


def item(row: tuple, quote: dict[str, Any] | None) -> dict[str, Any]:
    key, name, country, region, kind = row
    out = {"key": key, "name": name, "country": country, "region": region, "kind": kind, "last": None, "change": None,
           "change_pct": None, "open": None, "high": None, "low": None, "prev_close": None, "as_of": None}
    if not quote:
        return out
    last, change = _num(quote.get("last_price")), _num(quote.get("net_change"))
    ohlc = quote.get("ohlc") or {}
    prev = round(last - change, 4) if last is not None and change is not None else _num(ohlc.get("close"))
    if change is None and last is not None and prev:
        change = last - prev
    out.update(last=last, change=round(change, 4) if change is not None else None,
               change_pct=round(change / prev * 100, 2) if change is not None and prev else None,
               open=_num(ohlc.get("open")), high=_num(ohlc.get("high")), low=_num(ohlc.get("low")), prev_close=prev,
               as_of=_as_of(quote))
    return out


def _streamed() -> dict[str, dict[str, Any]]:
    """What Upstox's live feed already has of them - the page's live ticks put them on it
    (asking for them here would start the feed for a single request)."""
    from backend.market_data import upstox_stream

    feed = upstox_stream.stream()
    out = {}
    for key in KEYS:
        data = feed.snapshot([key]).get(key.upper())
        if data and data.get("ltp") is not None:
            out[key.upper()] = {"last_price": data.get("ltp"), "net_change": (data["ltp"] - data["cp"]) if data.get("cp") else None,
                                "ohlc": {"open": data.get("open"), "high": data.get("high"), "low": data.get("low"),
                                         "close": data.get("cp")},
                                "last_trade_time": data.get("ltt")}
    return out


async def snapshot() -> dict[str, Any]:
    """Every global index's latest: {items, source, note, error}."""
    from backend.market_data import live

    if not upstox_client.configured():
        return {"items": [item(row, None) for row in GLOBAL], "source": None, "error": (
            "World indices come from Upstox - put the free UPSTOX_ANALYTICS_TOKEN in .env (COMMANDS.txt N6)."),
            "note": NOT_COVERED}
    try:
        streamed = _streamed()
    except Exception as exc:  # noqa: BLE001 - the quotes still answer
        logger.debug("global indices: the feed: %s", exc)
        streamed = {}
    wanted = [key for key in KEYS if key.upper() not in streamed]
    error = None
    quotes: dict[str, dict[str, Any]] = {}
    if wanted:
        async def produce() -> dict[str, dict[str, Any]]:
            async with UpstoxClient() as upstox:
                answer = await upstox.get("/v2/market-quote/quotes", {"instrument_key": ",".join(wanted)})
            out = {}
            for quote in ((answer or {}).get("data") or {}).values():
                if isinstance(quote, dict) and quote.get("instrument_token"):
                    out[str(quote["instrument_token"]).upper()] = quote
            return out

        try:
            quotes = await live.cache.get(f"global|{','.join(wanted)}", TTL, produce)
        except UpstoxError as exc:
            error = f"Upstox did not answer: {exc}"
    found = {**quotes, **streamed}
    items = [item(row, found.get(row[0].upper())) for row in GLOBAL]
    missing = [i["name"] for i in items if i["last"] is None]
    return {"items": items, "source": "Upstox" + (" (live feed)" if streamed else ""), "error": error,
            "missing": missing, "note": NOT_COVERED}


__all__ = ["GLOBAL", "KEYS", "item", "snapshot"]
