"""History from Upstox - free, with the same Analytics Token as the live prices.

Used where the Dhan downloads would be, whenever Dhan is not set up or its token or
plan stopped working. It writes the same rows Dhan's download writes, into the same
``market_history.db``, so the backtests, charts and the simulator read them alike;
what Dhan already stored is kept and not fetched again.

* **Index candles** - NIFTY, BANK NIFTY, SENSEX, India VIX: daily from 2010 and
  1-minute from January 2022 (all Upstox keeps of minutes), from where the stored
  candles end.
* **Stocks and ETFs** - daily from 2010 and 1-minute from 2022, for the ETF and
  Stocks backtests (the main ETFs and every symbol a backtest has used).
* **Each day's option prices** - NIFTY (nearest weekly and nearest monthly expiry),
  SENSEX (nearest weekly) and crude oil (nearest monthly), ATM-10..+10 (crude +-3),
  calls and puts, minute by minute. Upstox gives each contract's own candles, so
  the rows are rebuilt the way Dhan's rolling-option history has them: each minute
  the ATM is the strike nearest the index (for crude, its futures) at that minute -
  half-way rounds down, as the backtest does - and ATM+k is that strike plus k
  steps; the implied volatility is worked out from the price (Black-Scholes).
  On an expiry day the next expiry's prices are stored too (expiry code 2, for STBT) -
  and, with ``backtest.next_week_daily``, every day's next weekly (a backtest leg in
  the next weekly expiry), from the day this runs and the last week back.

Upstox gives a contract's candles only while it is listed, so a day's options
must be fetched on that day or a later one before the contract expires - the
daily job does that, a week back. Expired contracts' history is only in Upstox's
paid "Expired Instruments" API, which this does not use.

Every piece is recorded in ``fetch_log`` (``upx|...``), so a run resumes where it
stopped; the piece holding today is fetched again next time, as it is still growing.
"""

from __future__ import annotations

import gzip
import json
import math
import time as clock
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from urllib.parse import quote

import httpx

from backend.config import paths
from backend.market_data import upstox_client
from backend.market_data.dhan_history import INDEX_SYMBOLS, OPTION_SERIES, OPTION_UNDERLYINGS
from backend.market_data.dhan_instruments import INDICES, Instruments, instruments
from backend.market_data.history_store import IST, HistoryStore, history_store, ist_day
from backend.market_data.upstox_client import UpstoxClient, UpstoxError
from backend.options.strategy import black_scholes, intrinsic
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

INSTRUMENT_FILES = "https://assets.upstox.com/market-quote/instruments/exchange/{exchange}.json.gz"
CACHE_FILE = paths.DATA_DIR / "upstox" / "contracts.json"
MAX_AGE_SECONDS = 20 * 3600

#: Upstox keeps 1-minute candles from here; daily ones from 2000 (2010 is used, like Dhan's).
MINUTES_SINCE = date(2022, 1, 1)
DAILY_SINCE = date(2010, 1, 1)
#: Where each underlying's options are listed, and the index its ATM follows (crude: its futures).
OPTION_SOURCES: dict[str, dict[str, Any]] = {
    "NIFTY": {"exchange": "NSE", "segment": "NSE_FO", "index": "NIFTY"},
    "SENSEX": {"exchange": "BSE", "segment": "BSE_FO", "index": "SENSEX"},
    "CRUDEOIL": {"exchange": "MCX", "segment": "MCX_FO", "index": None},
    # Listed for the live option chain's expiries only (no history is kept for them).
    "BANKNIFTY": {"exchange": "NSE", "segment": "NSE_FO", "index": "BANKNIFTY"},
    "FINNIFTY": {"exchange": "NSE", "segment": "NSE_FO", "index": "FINNIFTY"},
    "MIDCPNIFTY": {"exchange": "NSE", "segment": "NSE_FO", "index": "MIDCPNIFTY"},
    "BANKEX": {"exchange": "BSE", "segment": "BSE_FO", "index": "BANKEX"},
}
#: Bumped when the cached contract list's contents change, so an older copy is refreshed at once.
CACHE_VERSION = 2
#: When each underlying's day is over (IST); its options are priced to this time on expiry day.
CLOSES = {"NIFTY": time(15, 30), "SENSEX": time(15, 30), "CRUDEOIL": time(23, 30)}
#: Days looked back for options not stored yet (their contracts must still be listed).
OPTION_DAYS_BACK = 7
NOT_SET_UP = "Upstox is not set up (no UPSTOX_ANALYTICS_TOKEN in .env) - nothing to store"
EXPIRED = "the contract has expired - Upstox gives expired contracts only on its paid plan"


@dataclass(slots=True)
class Fetched:
    pieces: int = 0
    rows: int = 0
    errors: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Upstox's contract list (public, no login)
# --------------------------------------------------------------------------- #

def _expiry_day(epoch_ms: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(epoch_ms) / 1000, tz=IST).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def parse_contracts(rows: list[dict[str, Any]], underlying: str) -> list[dict[str, Any]]:
    """One underlying's listed options from an Upstox instrument file."""
    source = OPTION_SOURCES[underlying]
    out = []
    for row in rows:
        if (row.get("segment") != source["segment"] or row.get("underlying_symbol") != underlying
                or row.get("instrument_type") not in ("CE", "PE")):
            continue
        expiry = _expiry_day(row.get("expiry"))
        if expiry is None or row.get("strike_price") is None or not row.get("instrument_key"):
            continue
        out.append({"key": row["instrument_key"], "expiry": expiry, "strike": float(row["strike_price"]),
                    "type": row["instrument_type"], "weekly": row.get("weekly"),
                    "underlying": row.get("underlying_key")})
    return out


async def contracts(*, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, list[dict[str, Any]]]:
    """The listed options of every underlying in :data:`OPTION_SOURCES`, refreshed at most once a day
    (each exchange's file downloaded once).

    A failed download keeps the last good copy (a day-old list still names the
    contracts that are trading)."""
    try:
        held = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = {}
    if (held and held.get("version") == CACHE_VERSION
            and clock.time() - float(held.get("fetched_at") or 0) < MAX_AGE_SECONDS):
        return held["contracts"]
    fresh: dict[str, list[dict[str, Any]]] = {}
    try:
        async with httpx.AsyncClient(timeout=120, transport=transport) as client:
            for exchange in dict.fromkeys(source["exchange"] for source in OPTION_SOURCES.values()):
                response = await client.get(INSTRUMENT_FILES.format(exchange=exchange),
                                            headers={"User-Agent": "StockIntelligence/0.1 (personal research tool)"})
                response.raise_for_status()
                rows = json.loads(gzip.decompress(response.content))
                for underlying, source in OPTION_SOURCES.items():
                    if source["exchange"] == exchange:
                        fresh[underlying] = parse_contracts(rows, underlying)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        logger.warning("upstox contracts: could not refresh the list (%s)", type(exc).__name__)
        return held.get("contracts") or {}
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps({"version": CACHE_VERSION, "fetched_at": clock.time(), "contracts": fresh}),
                          encoding="utf-8")
    return fresh


def expiries(listed: list[dict[str, Any]], underlying: str, flag: str) -> list[str]:
    """The listed expiries of a series: NIFTY's monthly ones are those Upstox marks not weekly."""
    rows = listed
    if flag == "MONTH" and underlying != "CRUDEOIL":
        rows = [c for c in listed if c.get("weekly") is False]
    return sorted({c["expiry"] for c in rows})


# --------------------------------------------------------------------------- #
# candles
# --------------------------------------------------------------------------- #

def candle_path(key: str, unit: str, interval: int, day_from: date | None = None, day_to: date | None = None) -> str:
    """The candle endpoint for a key: the historical one for past days, the intraday one (no dates) for today."""
    quoted = quote(key, safe="")
    if day_from is None:
        return f"/v3/historical-candle/intraday/{quoted}/{unit}/{interval}"
    return f"/v3/historical-candle/{quoted}/{unit}/{interval}/{day_to.isoformat()}/{day_from.isoformat()}"


def as_series(answer: Any) -> dict[str, list[Any]]:
    """Upstox's candles (newest first, ISO times) in the shape ``put_candles`` stores, oldest first."""
    out: dict[str, list[Any]] = {name: [] for name in ("timestamp", "open", "high", "low", "close", "volume",
                                                       "open_interest")}
    candles = ((answer or {}).get("data") or {}).get("candles") or []
    stamped = []
    for candle in candles:
        try:
            stamped.append((int(datetime.fromisoformat(str(candle[0])).timestamp()), candle))
        except (ValueError, IndexError, TypeError):
            continue
    for ts, candle in sorted(stamped, key=lambda pair: pair[0]):
        values = list(candle) + [None] * 7
        out["timestamp"].append(ts)
        for name, value in zip(("open", "high", "low", "close", "volume", "open_interest"), values[1:7]):
            out[name].append(value)
    return out


def _merge(into: dict[str, list[Any]], more: dict[str, list[Any]]) -> None:
    seen = set(into["timestamp"])
    for i, ts in enumerate(more["timestamp"]):
        if ts not in seen:
            for name in into:
                into[name].append(more[name][i])


async def candles(upstox: UpstoxClient, key: str, unit: str, interval: int, start: date, end: date,
                  today: date) -> dict[str, list[Any]]:
    """Candles from ``start`` to ``end`` (inclusive): past days from the historical endpoint,
    today from the intraday one."""
    series: dict[str, list[Any]] = as_series(None)
    if start < today:
        _merge(series, as_series(await upstox.get(
            candle_path(key, unit, interval, start, min(end, today - timedelta(days=1))), {})))
    if end >= today:
        _merge(series, as_series(await upstox.get(candle_path(key, unit, interval), {})))
    return series


def _months(start: date, end: date) -> list[tuple[date, date]]:
    """Calendar months covering start..end, as (first day, last day), newest first."""
    out = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        following = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
        out.append((cursor, following - timedelta(days=1)))
        cursor = following
    return list(reversed(out))


def _decades(start: date, end: date) -> list[tuple[date, date]]:
    out = []
    for first in range(start.year - start.year % 10, end.year + 1, 10):
        out.append((max(start, date(first, 1, 1)), date(first + 9, 12, 31)))
    return list(reversed(out))


def _midnight(day: date) -> int:
    return int(datetime.combine(day, time(0), tzinfo=IST).timestamp())


def _has_candles(store: HistoryStore, symbol: str, interval: str, start: date, end: date) -> bool:
    rows = store.query("SELECT 1 FROM candles WHERE symbol = ? AND interval = ? AND ts >= ? AND ts < ? LIMIT 1",
                       [symbol, interval, _midnight(start), _midnight(end + timedelta(days=1))])
    return bool(rows)


async def ensure_candles(store: HistoryStore, upstox: UpstoxClient, *, stored_as: str, key: str, interval: str,
                         start: date, end: date, today: date, task: str,
                         progress: Callable[[int, int], None] | None = None) -> Fetched:
    """A symbol's daily (``1d``) or 1-minute (``1m``) candles for start..end that are not stored yet.

    Minutes go a month a request (Upstox's limit), days a decade. A past month whose
    last week is already stored (by Dhan, or an earlier run) is taken as complete.
    """
    out = Fetched()
    if interval == "1m":
        start = max(start, MINUTES_SINCE)
    end = min(end, today)
    if end < start:
        return out
    pieces = _months(start, end) if interval == "1m" else _decades(start, end)
    unit = "minutes" if interval == "1m" else "days"
    for done, (first, last) in enumerate(pieces, start=1):
        if progress is not None:
            progress(done, len(pieces))
        name = f"upx|{task}|{interval}|{first.isoformat()}"
        partial = last >= today
        if not partial and store.task_done(name):
            continue
        if (not partial and interval == "1m"
                and _has_candles(store, stored_as, interval, last - timedelta(days=6), last)):
            store.mark_task(name, "done", rows=0, error="already stored")
            continue
        try:
            series = await candles(upstox, key, unit, 1, first, min(last, end), today)
        except UpstoxError as exc:
            if exc.token_problem:
                raise
            store.mark_task(name, "failed", error=str(exc))
            out.errors.append(f"{first}: {exc}")
            if len(out.errors) >= 3:
                break
            continue
        rows = store.put_candles(stored_as, interval, series)
        store.mark_task(name, "partial" if partial else ("done" if rows else "empty"), rows=rows)
        out.pieces += 1
        out.rows += rows
    return out


def _last_stored(store: HistoryStore, symbol: str, interval: str) -> date | None:
    _, last = store.candle_range(symbol, interval)
    return date.fromisoformat(last) if last else None


async def index_history(store: HistoryStore, upstox: UpstoxClient, *, today: date,
                        report: Callable[[str], None] | None = None) -> Fetched:
    """NIFTY, BANK NIFTY, SENSEX and India VIX: daily and 1-minute candles, from where the stored ones end."""
    out = Fetched()
    for symbol in INDEX_SYMBOLS:
        key = INDICES[symbol]["upstox"]
        for interval, since in (("1d", DAILY_SINCE), ("1m", MINUTES_SINCE)):
            last = _last_stored(store, symbol, interval)
            start = max(since, last - timedelta(days=1)) if last else since
            got = await ensure_candles(store, upstox, stored_as=symbol, key=key, interval=interval, start=start,
                                       end=today, today=today, task=f"idx|{symbol}")
            out.pieces += got.pieces
            out.rows += got.rows
            out.errors += [f"{symbol} {interval} {e}" for e in got.errors]
    if report:
        report(f"index candles: {out.rows:,} stored")
    return out


# --------------------------------------------------------------------------- #
# stocks and ETFs
# --------------------------------------------------------------------------- #

def equity_upstox_key(listed: Instruments, symbol: str) -> str | None:
    """A stock's or ETF's Upstox key, ``NSE_EQ|<ISIN>``, from Dhan's public instrument list."""
    from backend.market_data.live import _isin_for

    security_id = listed.equity_id(symbol)
    isin = _isin_for(listed, security_id) if security_id is not None else None
    return f"NSE_EQ|{isin}" if isin else None


async def equity_daily(store: HistoryStore, upstox: UpstoxClient, symbol: str, key: str, *, today: date,
                       since: date = DAILY_SINCE) -> Fetched:
    from backend.market_data.equity_history import equity_key

    stored = equity_key(symbol)
    last = _last_stored(store, stored, "1d")
    start = max(since, last - timedelta(days=1)) if last else since
    return await ensure_candles(store, upstox, stored_as=stored, key=key, interval="1d", start=start, end=today,
                                today=today, task=f"eq|{symbol.upper()}")


async def equity_minutes(store: HistoryStore, upstox: UpstoxClient, symbol: str, key: str, start: date, end: date,
                         *, today: date, progress: Callable[[int, int], None] | None = None) -> Fetched:
    from backend.market_data.equity_history import equity_key

    return await ensure_candles(store, upstox, stored_as=equity_key(symbol), key=key, interval="1m", start=start,
                                end=end, today=today, task=f"eq|{symbol.upper()}", progress=progress)


# --------------------------------------------------------------------------- #
# options: each day rebuilt as Dhan's rolling-option rows
# --------------------------------------------------------------------------- #

def atm(spot: float, step: float) -> float:
    """The strike nearest the price; exactly half-way rounds down (as the backtest's)."""
    return math.ceil(spot / step - 0.5) * step


def implied_vol(option_type: str, price: float, spot: float, strike: float, years: float) -> float | None:
    """The implied volatility (in %) that prices the option at ``price``; None when no volatility can."""
    if not price or not spot or price <= 0 or years <= 0:
        return None
    floor = intrinsic(option_type, strike, spot)
    if price <= floor + 0.01 or price >= (spot if option_type == "CE" else strike):
        return None
    low, high = 0.5, 400.0
    if black_scholes(option_type, spot, strike, years, high) < price:
        return None
    for _ in range(60):
        middle = (low + high) / 2
        if black_scholes(option_type, spot, strike, years, middle) < price:
            low = middle
        else:
            high = middle
    return round((low + high) / 2, 2)


def rolling_rows(*, spot: dict[str, list[Any]], prices: dict[tuple[float, str], dict[int, tuple]], step: float,
                 offsets: tuple[int, ...], expiry_at: datetime) -> dict[tuple[int, str], dict[str, list[Any]]]:
    """Per (offset, type): each minute's ATM+offset strike's candle, as Dhan's rolling history has it."""
    out: dict[tuple[int, str], dict[str, list[Any]]] = {}
    for option_type in ("CE", "PE"):
        for offset in offsets:
            rows: dict[str, list[Any]] = {name: [] for name in ("timestamp", "open", "high", "low", "close", "iv",
                                                                "oi", "volume", "strike", "spot")}
            for i, ts in enumerate(spot["timestamp"]):
                level = spot["close"][i]
                if level is None:
                    continue
                strike = atm(level, step) + offset * step
                candle = prices.get((strike, option_type), {}).get(ts)
                if candle is None:
                    continue
                o, h, low, c, volume, oi = candle
                years = max((expiry_at.timestamp() - ts) / (365 * 86400), 1 / (365 * 24 * 60))
                for name, value in (("timestamp", ts), ("open", o), ("high", h), ("low", low), ("close", c),
                                    ("iv", implied_vol(option_type, c, level, strike, years)), ("oi", oi),
                                    ("volume", volume), ("strike", strike), ("spot", level)):
                    rows[name].append(value)
            if rows["timestamp"]:
                out[(offset, option_type)] = rows
    return out


async def _spot(store: HistoryStore, upstox: UpstoxClient, underlying: str, listed: list[dict[str, Any]],
                expiry: str, day: date, today: date, cache: dict[str, dict]) -> dict[str, list[Any]]:
    """The minute prices the ATM follows: the index (stored candles first), or crude's futures."""
    index = OPTION_SOURCES[underlying]["index"]
    if index:
        rows = store.candles(index, "1m", _midnight(day), _midnight(day + timedelta(days=1)))
        if rows and day < today:
            return {"timestamp": [int(r["ts"]) for r in rows], "close": [r["close"] for r in rows]}
        key = INDICES[index]["upstox"]
    else:
        key = next((c["underlying"] for c in listed if c["expiry"] == expiry and c.get("underlying")), None)
        if key is None:
            return {"timestamp": [], "close": []}
    if key not in cache:
        cache[key] = await candles(upstox, key, "minutes", 1, day, day, today)
    return cache[key]


async def _contract_minutes(upstox: UpstoxClient, key: str, day: date, today: date,
                            cache: dict[str, dict]) -> dict[int, tuple]:
    if key not in cache:
        cache[key] = await candles(upstox, key, "minutes", 1, day, day, today)
    series = cache[key]
    return {ts: (series["open"][i], series["high"][i], series["low"][i], series["close"][i], series["volume"][i],
                 series["open_interest"][i]) for i, ts in enumerate(series["timestamp"])}


async def store_option_day(store: HistoryStore, upstox: UpstoxClient, *, underlying: str, flag: str, day: date,
                           expiry: str, code: int, listed: list[dict[str, Any]], today: date,
                           cache: dict[str, dict]) -> int:
    """One day of one expiry's rolling ATM-k..ATM+k rows, stored as ``expiry_code`` ``code``."""
    contracts = [c for c in listed if c["expiry"] == expiry]
    strikes = sorted({c["strike"] for c in contracts})
    if len(strikes) < 2:
        return 0
    step = min(b - a for a, b in zip(strikes, strikes[1:]) if b > a)
    spot = await _spot(store, upstox, underlying, listed, expiry, day, today, cache)
    if not spot["timestamp"]:
        return 0
    offsets = OPTION_UNDERLYINGS[underlying]["offsets"]
    levels = {atm(level, step) for level in spot["close"] if level is not None}
    wanted = {strike + k * step for strike in levels for k in offsets}
    by_strike = {(c["strike"], c["type"]): c["key"] for c in contracts}
    prices: dict[tuple[float, str], dict[int, tuple]] = {}
    for (strike, option_type), key in sorted(by_strike.items()):
        if strike in wanted:
            prices[(strike, option_type)] = await _contract_minutes(upstox, key, day, today, cache)
    expiry_at = datetime.combine(date.fromisoformat(expiry), CLOSES[underlying], tzinfo=IST)
    total = 0
    for (offset, option_type), series in rolling_rows(spot=spot, prices=prices, step=step, offsets=offsets,
                                                      expiry_at=expiry_at).items():
        total += store.put_option_series(underlying=underlying, expiry_flag=flag, expiry_code=code, offset=offset,
                                         option_type=option_type, interval="1m", series=series)
    return total


def _has_option_day(store: HistoryStore, underlying: str, flag: str, day: date) -> bool:
    rows = store.query("SELECT 1 FROM option_days WHERE underlying = ? AND expiry_flag = ? AND expiry_code = 1 "
                       "AND offset = 0 AND day = ? LIMIT 1", [underlying, flag, day.isoformat()])
    return bool(rows)


def _rule_expiry(underlying: str, flag: str, day: date, calendar: Any) -> date | None:
    """The nearest expiry on ``day`` by the exchange's rule (holiday moves included), or None."""
    from backend.options.simulator import expiry_for

    try:
        return expiry_for(underlying, flag, day, calendar)
    except (ValueError, LookupError):
        return None


def _has_code(store: HistoryStore, underlying: str, flag: str, day: date, code: int) -> bool:
    return bool(store.query("SELECT 1 FROM option_days WHERE underlying = ? AND expiry_flag = ? AND expiry_code = ? "
                            "AND offset = 0 AND day = ? LIMIT 1", [underlying, flag, code, day.isoformat()]))


async def _next_week(store: HistoryStore, upstox: UpstoxClient, *, underlying: str, flag: str, day: date, today: date,
                     now: datetime, mine: list[dict[str, Any]], cache: dict[str, dict], calendar: Any, out: Fetched,
                     report: Callable[[str], None] | None) -> None:
    """A day's next weekly prices (expiry code 2) - for a backtest leg in the next weekly expiry:
    the contract after that day's nearest expiry (by the exchange's rule), while it is listed.
    A day whose next weekly has expired since is not stored (Upstox's free API has listed
    contracts only): it would be another week's prices."""
    task = f"upx|next|{underlying}|{flag}|{day.isoformat()}"
    if store.task_done(task):
        return
    if _has_code(store, underlying, flag, day, 2):
        store.mark_task(task, "done", error="already stored")
        return
    listed_expiries = expiries(mine, underlying, flag)
    nearest = _rule_expiry(underlying, flag, day, calendar)
    if nearest is None:
        upcoming = [e for e in listed_expiries if e >= day.isoformat()]
        nearest = date.fromisoformat(upcoming[0]) if upcoming else None
    after = [e for e in listed_expiries if nearest is not None and e > nearest.isoformat()]
    if not after or (date.fromisoformat(after[0]) - nearest).days > 8:
        store.mark_task(task, "unavailable", error=EXPIRED if mine else "no contracts listed")
        return
    complete = day < today or now.astimezone(IST).time() >= time(15, 45)
    try:
        rows = await store_option_day(store, upstox, underlying=underlying, flag=flag, day=day, expiry=after[0],
                                      code=2, listed=mine, today=today, cache=cache)
    except UpstoxError as exc:
        if exc.token_problem:
            raise
        store.mark_task(task, "failed", error=str(exc))
        out.errors.append(f"{underlying} next weekly {day}: {exc}")
        return
    store.mark_task(task, ("done" if rows else "empty") if complete else "partial", rows=rows)
    out.pieces += 1
    out.rows += rows
    if report and rows:
        report(f"{underlying} next weekly {day}: {rows:,} option minutes stored")


async def option_history(store: HistoryStore, upstox: UpstoxClient, *, today: date, now: datetime,
                         listed: dict[str, list[dict[str, Any]]], days_back: int = OPTION_DAYS_BACK,
                         report: Callable[[str], None] | None = None, calendar: Any = None,
                         next_week: bool = False) -> Fetched:
    """The last ``days_back`` days' option rows not stored yet, for each series Dhan's history keeps
    - and, with ``next_week``, each day's next weekly too (a backtest leg in it)."""
    out = Fetched()
    for back in range(days_back, -1, -1):
        day = today - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        cache: dict[str, dict] = {}
        for underlying, flag in OPTION_SERIES:
            if next_week and flag == "WEEK":
                await _next_week(store, upstox, underlying=underlying, flag=flag, day=day, today=today, now=now,
                                 mine=listed.get(underlying) or [], cache=cache, calendar=calendar, out=out, report=report)
            task = f"upx|opt|{underlying}|{flag}|{day.isoformat()}"
            if store.task_done(task):
                continue
            if _has_option_day(store, underlying, flag, day) and not store.query(
                    "SELECT 1 FROM fetch_log WHERE task = ?", [task]):
                store.mark_task(task, "done", error="already stored")      # Dhan stored it
                continue
            mine = listed.get(underlying) or []
            upcoming = [e for e in expiries(mine, underlying, flag) if e >= day.isoformat()]
            if not upcoming:
                store.mark_task(task, "unavailable", error=EXPIRED if mine else "no contracts listed")
                continue
            nearest = upcoming[0]
            # A past day whose nearest expiry (by the exchange's rule) has passed: that
            # contract is no longer listed, and the next one's prices would be wrong for it.
            expected = _rule_expiry(underlying, flag, day, calendar)
            if expected is not None and expected < today and expected.isoformat() not in upcoming:
                store.mark_task(task, "unavailable", error=EXPIRED)
                continue
            complete = day < today or (underlying != "CRUDEOIL" and now.astimezone(IST).time() >= time(15, 45))
            try:
                rows = await store_option_day(store, upstox, underlying=underlying, flag=flag, day=day, expiry=nearest,
                                              code=1, listed=mine, today=today, cache=cache)
                if (rows and nearest == day.isoformat() and len(upcoming) > 1
                        and not _has_code(store, underlying, flag, day, 2)):
                    # An expiry day: the next expiry's prices too, for STBT.
                    rows += await store_option_day(store, upstox, underlying=underlying, flag=flag, day=day,
                                                   expiry=upcoming[1], code=2, listed=mine, today=today, cache=cache)
            except UpstoxError as exc:
                if exc.token_problem:
                    raise
                store.mark_task(task, "failed", error=str(exc))
                out.errors.append(f"{underlying} {flag} {day}: {exc}")
                continue
            store.mark_task(task, ("done" if rows else "empty") if complete else "partial", rows=rows)
            out.pieces += 1
            out.rows += rows
            if report and rows:
                report(f"{underlying} {flag} {day}: {rows:,} option minutes stored")
    return out


# --------------------------------------------------------------------------- #
# the daily top-up
# --------------------------------------------------------------------------- #

async def equities(store: HistoryStore, upstox: UpstoxClient, *, today: date,
                   report: Callable[[str], None] | None = None, only: list[str] | None = None) -> dict[str, Any]:
    """The main ETFs and every stock or ETF a backtest has used (or just ``only``: the ones Dhan
    failed on): daily and 1-minute candles not stored yet."""
    from backend.market_data.equity_history import KEEPS_YEARS, MAIN_ETFS, stored_symbols

    found = await instruments()
    wanted = list(dict.fromkeys(only if only is not None else [*MAIN_ETFS, *stored_symbols(store)]))
    daily_rows = minute_rows = 0
    missing = []
    for symbol in wanted:
        key = equity_upstox_key(found, symbol)
        if key is None:
            missing.append(symbol)
            continue
        daily = await equity_daily(store, upstox, symbol, key, today=today)
        minutes = await equity_minutes(store, upstox, symbol, key, today - timedelta(days=365 * KEEPS_YEARS), today,
                                       today=today)
        daily_rows += daily.rows
        minute_rows += minutes.rows
        if report:
            report(f"  {symbol}: {daily.rows:,} daily and {minutes.rows:,} minute candles fetched")
    return {"symbols": len(wanted) - len(missing), "daily_rows": daily_rows, "minute_rows": minute_rows,
            "not_in_dhans_list": missing}


async def topup(store: HistoryStore | None = None, *, today: date | None = None, now: datetime | None = None,
                client: UpstoxClient | None = None, report: Callable[[str], None] | None = None,
                days_back: int = OPTION_DAYS_BACK, with_equities: bool = True, calendar: Any = None,
                next_week: bool | None = None) -> dict[str, Any]:
    """Whatever Upstox can give that is not stored yet: index candles, the ETFs' and stocks',
    and the last week's option days (and their next weekly's, ``backtest.next_week_daily``).
    Shaped like Dhan's top-up result, with ``source``."""
    if not upstox_client.configured():
        return {"skipped": NOT_SET_UP}
    if next_week is None:
        from backend.config.settings import get_settings

        next_week = get_settings().backtest.next_week_daily
    store = store or history_store()
    now = now or datetime.now(IST)
    today = today or now.astimezone(IST).date()
    if calendar is None:
        try:
            from backend.market_calendar.trading_calendar import get_calendar

            calendar = get_calendar()
        except Exception:  # noqa: BLE001 - the rule's weekday alone still works
            calendar = None
    listed = await contracts()
    async with (client or UpstoxClient()) as upstox:
        indices = await index_history(store, upstox, today=today, report=report)
        options = await option_history(store, upstox, today=today, now=now, listed=listed, days_back=days_back,
                                       report=report, calendar=calendar, next_week=next_week)
        stocks = await equities(store, upstox, today=today, report=report) if with_equities else {}
    errors = indices.errors + options.errors
    return {
        "source": "Upstox",
        "fetched": indices.pieces + options.pieces,
        "rows": indices.rows + options.rows,
        "failed": len(errors),
        "errors": errors[:10],
        "option_rows": options.rows,
        "etfs_and_stocks": stocks,
        "crude_futures": None,
    }


__all__ = [
    "EXPIRED", "MINUTES_SINCE", "NOT_SET_UP", "OPTION_SOURCES", "as_series", "atm", "candle_path", "candles",
    "contracts", "ensure_candles", "equities", "equity_daily", "equity_minutes", "equity_upstox_key", "expiries",
    "implied_vol", "index_history", "option_history", "parse_contracts", "rolling_rows", "store_option_day", "topup",
]
