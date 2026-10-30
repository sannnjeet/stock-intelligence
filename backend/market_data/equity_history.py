"""Candles of NSE stocks and ETFs: 1-minute (for Backtest) and daily.

The ETF and Stocks backtests replay rules on a symbol's own price. Its
minutes come from Dhan (``/charts/intraday``, market data only - the same
allowlisted client as everything else), up to the last 5 years Dhan keeps,
in 85-day pieces anchored like the index history so a repeated run asks for
the same pieces; daily candles (``/charts/historical``) a year at a time
from 2010. Each piece is recorded in the history file's fetch log: only
what is missing is asked for again (the piece holding today always is, as
it is still growing). Stored as candles of ``NSE:<SYMBOL>``.

:func:`fetch_daily` and :func:`fetch_minutes` are what the backtests, the ETFs tab and
Stock Analysis call: Dhan when it is set up and gives the prices, otherwise Upstox (free,
with the analytics token - minutes from 2022, days from 2000;
``backend/market_data/upstox_history.py``). Upstox is asked whenever Dhan leaves them
missing: not set up, any error (not only a refused token or plan), or an answer with no
candles - for days, also when the stored ones are still more than a few days old.

:data:`MAIN_ETFS` are kept up to date by the daily history job (and fetched
in full by ``run.py --etf-history``), so their backtests never wait; any
other symbol is fetched the first time a backtest uses it, then kept up to
date too.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, AsyncIterator, Callable

from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_history import ANCHOR, INTRADAY_STEP_DAYS, _beyond_range, windows
from backend.market_data.history_store import HistoryStore

#: Dhan keeps about this many years of 1-minute candles.
KEEPS_YEARS = 5
#: Daily candles from here (an ETF or stock listed later starts at its listing).
DAILY_SINCE = date(2010, 1, 1)
#: The ETFs kept up to date: broad market, sectors and themes, gold and silver, abroad.
MAIN_ETFS = (
    "NIFTYBEES", "BANKBEES", "JUNIORBEES", "MID150BEES", "HDFCSML250", "MOMENTUM", "NV20IETF",
    "ITBEES", "ITETF", "PSUBNKBEES", "BANKPSU", "PHARMABEES", "HEALTHIETF", "AUTOBEES", "CONSUMBEES",
    "FMCGIETF", "METALIETF", "CPSEETF", "ICICIB22", "MOREALTY", "MOCAPITAL", "TNIDETF",
    "GROWWDEFNC", "MODEFENCE",
    "GOLDBEES", "GOLDETF", "SILVERBEES", "SILVERAG",
    "MON100", "MONQ50", "MAFANG", "MASPTOP50", "HNGSNGBEES", "LIQUIDBEES",
)


def equity_key(symbol: str) -> str:
    """How a symbol's candles are stored."""
    return f"NSE:{symbol.upper()}"


@dataclass(slots=True)
class Fetched:
    pieces: int = 0
    rows: int = 0
    #: The oldest piece Dhan refused as too old, if any.
    older_than_dhan_keeps: str | None = None
    errors: list[str] = field(default_factory=list)
    #: Where the candles came from: "Dhan", "Upstox", or "" when neither could be asked.
    source: str = "Dhan"


async def ensure_minutes(
    store: HistoryStore, symbol: str, security_id: int, start: date, end: date, *,
    today: date | None = None, client: DhanClient | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> Fetched:
    """Fetch the symbol's minutes for ``start``..``end`` that are not stored yet."""
    today = today or date.today()
    start = max(start, today - timedelta(days=365 * KEEPS_YEARS), ANCHOR)
    end = min(end, today)
    out = Fetched()
    if end < start:
        return out
    pieces = windows(start, end, INTRADAY_STEP_DAYS)  # newest first
    async with _session(client) as dhan:
        for done, (chunk_from, chunk_to) in enumerate(pieces, start=1):
            if progress is not None:
                progress(done, len(pieces))
            task = f"eq|{symbol.upper()}|1m|{chunk_from}"
            partial = chunk_to > today
            if not partial and store.task_done(task):
                continue
            try:
                data = await dhan.post("/charts/intraday", {
                    "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                    "interval": "1", "oi": False,
                    "fromDate": f"{chunk_from.isoformat()} 00:00:00", "toDate": f"{chunk_to.isoformat()} 00:00:00",
                })
            except DhanError as exc:
                if exc.token_problem or exc.code == "DH-902":
                    raise
                if _beyond_range(exc) and out.pieces:
                    store.mark_task(task, "unavailable", error=str(exc))
                    out.older_than_dhan_keeps = chunk_from.isoformat()
                    break
                store.mark_task(task, "failed", error=str(exc))
                out.errors.append(f"{chunk_from}: {exc}")
                if len(out.errors) >= 3:
                    break
                continue
            rows = store.put_candles(equity_key(symbol), "1m", data or {})
            store.mark_task(task, "partial" if partial else ("done" if rows else "empty"), rows=rows)
            out.pieces += 1
            out.rows += rows
    return out


@asynccontextmanager
async def _session(client: DhanClient | None) -> AsyncIterator[DhanClient]:
    """The client given, as it is if already open; otherwise opened (and closed) here."""
    if client is not None and client.is_open:
        yield client
        return
    async with (client or DhanClient()) as dhan:
        yield dhan


async def ensure_daily(
    store: HistoryStore, symbol: str, security_id: int, *, since: date = DAILY_SINCE,
    today: date | None = None, client: DhanClient | None = None,
) -> Fetched:
    """Fetch the symbol's daily candles, a year at a time, that are not stored yet."""
    today = today or date.today()
    out = Fetched()
    async with _session(client) as dhan:
        for year in range(today.year, since.year - 1, -1):  # newest first
            task = f"eqd|{symbol.upper()}|{year}"
            partial = year == today.year
            if not partial and store.task_done(task):
                continue
            try:
                data = await dhan.post("/charts/historical", {
                    "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                    "expiryCode": 0, "oi": False, "fromDate": date(year, 1, 1).isoformat(),
                    "toDate": min(date(year + 1, 1, 1), today + timedelta(days=1)).isoformat(),
                })
            except DhanError as exc:
                if exc.token_problem or exc.code == "DH-902":
                    raise
                # Before the listing, or older than Dhan keeps: nothing further back.
                store.mark_task(task, "unavailable", error=str(exc))
                if out.pieces:
                    out.older_than_dhan_keeps = str(year)
                    break
                out.errors.append(f"{year}: {exc}")
                break
            rows = store.put_candles(equity_key(symbol), "1d", data or {})
            store.mark_task(task, "partial" if partial else ("done" if rows else "empty"), rows=rows)
            out.pieces += 1
            out.rows += rows
            if not rows and not partial:
                # A year with nothing: before the listing - so is every older year.
                for older in range(year - 1, since.year - 1, -1):
                    store.mark_task(f"eqd|{symbol.upper()}|{older}", "empty")
                break
    return out


async def keep_up(
    store: HistoryStore, symbols: dict[str, int], *, client: DhanClient | None = None,
    report: Callable[[str], None] | None = None, today: date | None = None,
) -> dict[str, Any]:
    """For each symbol (-> its Dhan id): daily candles from 2010 and 1-minute ones
    for the last 5 years, whatever is not stored yet."""
    today = today or date.today()
    out: dict[str, Any] = {}
    async with _session(client) as dhan:
        for symbol, security_id in symbols.items():
            daily = await ensure_daily(store, symbol, security_id, today=today, client=dhan)
            minutes = await ensure_minutes(store, symbol, security_id, today - timedelta(days=365 * KEEPS_YEARS), today,
                                           today=today, client=dhan)
            out[symbol] = {"daily_rows": daily.rows, "minute_rows": minutes.rows,
                           "errors": daily.errors + minutes.errors}
            if report:
                report(f"  {symbol}: {daily.rows:,} daily and {minutes.rows:,} minute candles fetched"
                       + (f" - problems: {daily.errors + minutes.errors}" if daily.errors or minutes.errors else ""))
    return out


NO_SOURCE = "neither Dhan nor Upstox is set up (no token in .env)"
#: Days the stored daily candles may lag (a weekend and a holiday) before Dhan's answer is not enough.
DAILY_LAG_DAYS = 5


def daily_behind(store: HistoryStore, symbol: str, today: date) -> bool:
    """No daily candles stored, or the newest more than :data:`DAILY_LAG_DAYS` old."""
    _, last = store.candle_range(equity_key(symbol), "1d")
    return last is None or last < (today - timedelta(days=DAILY_LAG_DAYS)).isoformat()


def minutes_missing(store: HistoryStore, symbol: str, start: date, end: date) -> bool:
    """No 1-minute candles stored anywhere in start..end."""
    first, last = store.candle_range(equity_key(symbol), "1m")
    return first is None or first > end.isoformat() or last < start.isoformat()


async def _from_either(store: HistoryStore, symbol: str, dhan_fetch: Callable[[int], Any],
                       upstox_fetch: Callable[[Any, str], Any], short: Callable[[Fetched], bool]) -> Fetched:
    """Dhan when it is set up and gives the prices; Upstox when Dhan is not set up, fails (any
    error - not only a refused token or plan) or leaves them missing (``short``)."""
    from backend.market_data import dhan_client, upstox_client, upstox_history
    from backend.market_data.dhan_instruments import instruments
    from backend.market_data.upstox_client import UpstoxClient, UpstoxError

    listed = await instruments()
    errors: list[str] = []
    dhan_got: Fetched | None = None
    if dhan_client.configured():
        security_id = listed.equity_id(symbol)
        if security_id is not None:
            try:
                dhan_got = await dhan_fetch(security_id)
                dhan_got.source = "Dhan"
            except Exception as exc:  # noqa: BLE001 - any Dhan failure: Upstox is asked instead
                if not upstox_client.configured():
                    raise
                errors.append(f"Dhan: {exc}" if isinstance(exc, DhanError) else f"Dhan: {type(exc).__name__}: {exc}")
            else:
                if not upstox_client.configured() or not short(dhan_got):
                    return dhan_got
                errors += [f"Dhan: {e}" for e in dhan_got.errors] or ["Dhan: no candles"]
    if upstox_client.configured():
        key = upstox_history.equity_upstox_key(listed, symbol)
        if key is None:
            return dhan_got or Fetched(errors=errors + [f"{symbol} is not in the stock list"], source="")
        try:
            async with UpstoxClient() as upstox:
                got = await upstox_fetch(upstox, key)
        except UpstoxError as exc:
            if dhan_got is not None:
                dhan_got.errors.append(f"Upstox: {exc}")
                return dhan_got
            return Fetched(errors=errors + [f"Upstox: {exc}"], source="")
        kept = dhan_got.rows if dhan_got else 0
        return Fetched(pieces=got.pieces + (dhan_got.pieces if kept else 0), rows=got.rows + kept,
                       errors=errors + got.errors, source="Dhan + Upstox" if kept else "Upstox")
    return Fetched(errors=errors or [NO_SOURCE], source="")


async def fetch_daily(store: HistoryStore, symbol: str, *, today: date | None = None,
                      since: date = DAILY_SINCE) -> Fetched:
    """The symbol's daily candles not stored yet (from ``since``), from Dhan or else Upstox
    (``source`` says which)."""
    from backend.market_data import upstox_history

    day = today or date.today()
    return await _from_either(
        store, symbol,
        lambda security_id: ensure_daily(store, symbol, security_id, since=since, today=day),
        lambda upstox, key: upstox_history.equity_daily(store, upstox, symbol, key, today=day, since=since),
        lambda got: bool(got.errors) and not got.rows or daily_behind(store, symbol, day))


async def fetch_minutes(store: HistoryStore, symbol: str, start: date, end: date, *, today: date | None = None,
                        progress: Callable[[int, int], None] | None = None) -> Fetched:
    """The symbol's 1-minute candles for start..end not stored yet, from Dhan or else Upstox."""
    from backend.market_data import upstox_history

    day = today or date.today()
    return await _from_either(
        store, symbol,
        lambda security_id: ensure_minutes(store, symbol, security_id, start, end, today=day, progress=progress),
        lambda upstox, key: upstox_history.equity_minutes(store, upstox, symbol, key, start, end, today=day,
                                                          progress=progress),
        lambda got: not got.rows and (bool(got.errors) or minutes_missing(store, symbol, start, min(end, day))))


def stored_symbols(store: HistoryStore) -> list[str]:
    """Every stock or ETF with minutes stored (fetched once by a backtest): kept up to date too."""
    rows = store.query("SELECT DISTINCT symbol FROM candles WHERE symbol LIKE 'NSE:%' AND interval = '1m'")
    return sorted(row["symbol"].split(":", 1)[1] for row in rows)


__all__ = ["daily_behind", "ensure_daily", "ensure_minutes", "equity_key", "fetch_daily", "fetch_minutes", "keep_up",
           "minutes_missing", "stored_symbols", "Fetched", "KEEPS_YEARS", "MAIN_ETFS", "DAILY_SINCE", "NO_SOURCE"]
