"""World markets for Market -> Global Index: other countries' big indices, from Upstox.

Upstox's own list of instruments (the one the options already come from,
``assets.upstox.com/.../complete.json.gz``) has a GLOBAL_INDEX segment - the indices its
Pro app shows under Global Markets - and GLOBAL_INDICATOR (the rupee, crude oil):

* the US: Dow Jones, S&P 500, US Tech 100 (the Nasdaq 100) and Dow futures (US 30);
* Europe: FTSE 100, DAX, CAC 40;
* Asia: Nikkei 225, Hang Seng, GIFT Nifty;
* USD / INR, Brent and WTI crude.

(the same keys as its ``global.json.gz``). They are asked for with the free analytics token
(``UPSTOX_ANALYTICS_TOKEN``): from Upstox's live feed where it streams them, else its full
quotes - v3, the one Upstox documents for global indices (the v2 the rest of the dashboard
asks refused them: HTTP 400 UDAPI1087) - one request for all, kept 30 seconds. One key
Upstox does not take fails a whole request, so then each is asked on its own, one v3
refuses by v2. Neither quote API takes the GLOBAL_INDICATORs (the rupee, Brent, WTI - seen
on the server: HTTP 400 UDAPI1087 from both); Upstox's historical API documents them, so a
key the quotes refuse is priced from its candles instead: the last 1-minute candle today
(else the last day's), the previous close from the daily candles. One that has no candles
either is left out for a few hours (and named).
China, Korea, Australia, Singapore and Taiwan are not in Upstox's list - and
the sites that show them (Yahoo, Investing.com, Google Finance, Stooq) forbid automated
reading in their terms or robots.txt, so they are not shown.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

from backend.market_data import upstox_client, upstox_history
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
#: Upstox's full quotes, in the order asked: v3 (documented for global indices), then v2.
PATHS = ("/v3/market-quote/quotes", "/v2/market-quote/quotes")
#: Seconds a key that neither quote path takes is priced from candles before the quotes are tried again
#: (and one with no candles either is not asked).
REFUSED_FOR = 6 * 3600.0
#: Seconds the daily candles (the previous close) of a key priced from candles are kept.
DAILY_TTL = 1800.0

_path_of: dict[str, str] = {}      # a key v3 refused and v2 answered
_refused: dict[str, float] = {}    # a key neither quote path took -> until when (time.monotonic)
_no_candles: dict[str, float] = {}  # one with no candles either -> until when it is not asked


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "", "-") else float(str(value).replace(",", ""))
    except ValueError:
        return None


def _as_of(quote: dict[str, Any]) -> str | None:
    """When its last price was, IST (the trade time, else the quote's own time; a day's candle: the day)."""
    if quote.get("as_of"):
        return str(quote["as_of"])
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
    now = time.monotonic()
    wanted = [key for key in KEYS if key.upper() not in streamed and _refused.get(key, 0) <= now]
    error = None
    quotes: dict[str, dict[str, Any]] = {}
    if wanted:
        try:
            quotes = await live.cache.get(f"global|{','.join(wanted)}", TTL, lambda: _fetch(wanted))
        except UpstoxError as exc:
            error = f"Upstox did not answer: {exc}"
    # The ones its quotes refuse: from its candles.
    now = time.monotonic()
    by_candles = [key for key in KEYS if key.upper() not in streamed and _refused.get(key, 0) > now
                  and _no_candles.get(key, 0) <= now]
    candled: dict[str, dict[str, Any]] = {}
    if by_candles:
        try:
            candled = await live.cache.get(f"global-candles|{','.join(by_candles)}", TTL,
                                           lambda: _from_candles(by_candles))
        except UpstoxError as exc:
            error = error or f"Upstox did not answer: {exc}"
    found = {**quotes, **candled, **streamed}
    items = [item(row, found.get(row[0].upper())) for row in GLOBAL]
    for one in items:
        one["via"] = "candles" if one["key"].upper() in candled and one["key"].upper() not in streamed else None
    missing = [i["name"] for i in items if i["last"] is None]
    not_taken = [row[1] for row in GLOBAL if _no_candles.get(row[0], 0) > time.monotonic()]
    if not_taken and not error:
        error = (f"Upstox gives no prices for {', '.join(not_taken)} (neither its quotes nor its candles) - "
                 "asked again in a few hours.")
    from_candles = [i["name"] for i in items if i["via"]]
    source = "Upstox" + (" (live feed)" if streamed else "") + (
        f"; {', '.join(from_candles)} from its 1-minute candles (its quotes do not serve them)" if from_candles else "")
    return {"items": items, "source": source, "error": error, "missing": missing, "refused": not_taken,
            "note": NOT_COVERED}


async def _from_candles(keys: list[str]) -> dict[str, dict[str, Any]]:
    """Quote-shaped prices from Upstox's candles: the last 1-minute candle today (its day's open,
    high and low from today's), else the last daily candle; the previous close: the daily candle
    before that day. A key with no candles (HTTP 4xx) is left out for :data:`REFUSED_FOR`."""
    from backend.market_data import live

    today = datetime.now(IST).date()
    out: dict[str, dict[str, Any]] = {}
    async with UpstoxClient() as upstox:
        for key in keys:
            try:
                daily = upstox_history.as_series(await live.cache.get(
                    f"global-days|{key}|{today}", DAILY_TTL,
                    lambda: upstox.get(upstox_history.candle_path(key, "days", 1, today - timedelta(days=14), today), {})))
                minutes = upstox_history.as_series(await upstox.get(upstox_history.candle_path(key, "minutes", 1), {}))
            except UpstoxError as exc:
                if exc.status is None or not 400 <= exc.status < 500 or exc.token_problem:
                    raise
                logger.info("global indices: no candles for %s either (%s)", key, exc)
                _no_candles[key] = time.monotonic() + REFUSED_FOR
                continue
            quote = _candle_quote(daily, minutes)
            if quote:
                out[key.upper()] = quote
    return out


def _candle_quote(daily: dict[str, list[Any]], minutes: dict[str, list[Any]]) -> dict[str, Any] | None:
    def day_of(ts: int):
        return datetime.fromtimestamp(ts, IST).date()

    if minutes["timestamp"]:
        last_day = day_of(minutes["timestamp"][-1])
        rows = [i for i, ts in enumerate(minutes["timestamp"]) if day_of(ts) == last_day]
        last = _num(minutes["close"][-1])
        highs = [_num(minutes["high"][i]) for i in rows if _num(minutes["high"][i]) is not None]
        lows = [_num(minutes["low"][i]) for i in rows if _num(minutes["low"][i]) is not None]
        day_open, high, low = _num(minutes["open"][rows[0]]), max(highs, default=None), min(lows, default=None)
        as_of = datetime.fromtimestamp(minutes["timestamp"][-1], IST).isoformat(timespec="seconds")
    elif daily["timestamp"]:
        last_day = day_of(daily["timestamp"][-1])
        last, day_open = _num(daily["close"][-1]), _num(daily["open"][-1])
        high, low = _num(daily["high"][-1]), _num(daily["low"][-1])
        as_of = last_day.isoformat()
    else:
        return None
    if last is None:
        return None
    before = [i for i, ts in enumerate(daily["timestamp"]) if day_of(ts) < last_day]
    prev = _num(daily["close"][before[-1]]) if before else None
    return {"last_price": last, "net_change": round(last - prev, 4) if prev else None,
            "ohlc": {"open": day_open, "high": high, "low": low, "close": prev}, "as_of": as_of}


async def _quotes(upstox: UpstoxClient, path: str, keys: list[str]) -> dict[str, dict[str, Any]]:
    answer = await upstox.get(path, {"instrument_key": ",".join(keys)})
    out = {}
    for name, quote in ((answer or {}).get("data") or {}).items():
        if isinstance(quote, dict):
            # Keyed "GLOBAL_INDEX:^DJI"; the quote's own instrument_token is "GLOBAL_INDEX|^DJI".
            out[str(quote.get("instrument_token") or str(name).replace(":", "|", 1)).upper()] = quote
    return out


async def _fetch(keys: list[str]) -> dict[str, dict[str, Any]]:
    """The keys' quotes: v3 for all in one request (v2 for one v3 refused before); a key Upstox
    does not take fails a whole request (HTTP 400), so then each on its own - and the ones v3
    refuses by v2. One neither takes is left out for :data:`REFUSED_FOR`."""
    found: dict[str, dict[str, Any]] = {}
    left = list(keys)
    async with UpstoxClient() as upstox:
        for n, path in enumerate(PATHS):
            ask = [k for k in left if k not in _path_of] if n == 0 else left
            if not ask:
                continue
            taken: list[str] = []
            try:
                found.update(await _quotes(upstox, path, ask))
                taken = ask
            except UpstoxError as exc:
                if exc.status != 400:
                    raise
                logger.info("global indices: %s refused %d keys together (%s) - asking each", path, len(ask), exc)
                for key in ask if len(ask) > 1 else []:
                    try:
                        found.update(await _quotes(upstox, path, [key]))
                        taken.append(key)
                    except UpstoxError as one:
                        if one.status != 400:
                            raise
            for key in taken:
                if n:
                    _path_of[key] = path
                else:
                    _path_of.pop(key, None)
            left = [k for k in left if k not in taken]
    for key in left:
        logger.info("global indices: Upstox took %s by neither %s - from its candles", key, " nor ".join(PATHS))
        _refused[key] = time.monotonic() + REFUSED_FOR
    return found


__all__ = ["GLOBAL", "KEYS", "item", "snapshot"]
