"""What is stored automatically while a Dhan (or Upstox) token is set.

* **After the close** - the day's minute option prices (ATM-10..+10) and index
  candles: the same pieces as ``run.py --dhan-history``, which by then has
  only the newest ones to fetch - and, on an expiry day, the next expiry's
  prices (for STBT on an expiry day; ``backend/market_data/next_expiry.py``).
* **Every few minutes in market hours** - the full option chain (every
  strike's price, OI and its change, volume, IV, Greeks, bid/ask) of NIFTY,
  BANK NIFTY and SENSEX for their nearest expiry, which the history download
  does not keep - and, in MCX hours (09:00-23:30), crude oil's. From Dhan, or
  Upstox when Dhan is not there (crude from Upstox: prices, OI and IV, no Greeks).
* **After the close** as well: the main ETFs' (and every stock or ETF a
  backtest has used) daily and 1-minute candles, and crude oil futures'
  minutes if ``run.py --crude-futures`` found a way Dhan gives them.

Both read only market data (the Dhan client refuses account endpoints) and
write only ``market_history.db``. Without a token both do nothing and say so.

The after-close top-up falls back to **Upstox** (``upstox_history.topup``, free
with the analytics token) when Dhan is not set up, or refuses the token or the
plan: index and ETF / stock candles, and the last week's option days rebuilt from
each strike's own candles. The in-market chain snapshots stay Dhan's.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from backend.market_data import dhan_client
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_history import download
from backend.market_data.history_store import IST, HistoryStore, history_store
from backend.options import chain

SNAPSHOT_UNDERLYINGS = ("NIFTY", "BANKNIFTY", "SENSEX")
#: MCX crude oil trades 09:00 to 23:30 (23:55 in the US winter).
MCX_HOURS = (time(9, 0), time(23, 30))
NOT_SET_UP = "Dhan is not set up (no token in .env) - nothing to store"
NEITHER_SET_UP = "Neither Dhan nor Upstox is set up (no token in .env) - nothing to store"


async def topup(store: HistoryStore | None = None, *, client=None) -> dict[str, Any]:
    """Fetch whatever history is not stored yet (after the close: today's) - from Dhan, or
    from Upstox when Dhan is not set up or refuses the token or the plan."""
    from backend.market_data import upstox_client, upstox_history

    if not dhan_client.configured():
        if upstox_client.configured():
            return await upstox_history.topup(store)
        return {"skipped": NEITHER_SET_UP}
    store = store or history_store()
    try:
        progress = await download(store, client=client)
    except DhanError as exc:
        if (exc.token_problem or exc.code == "DH-902") and upstox_client.configured():
            result = await upstox_history.topup(store)
            result["dhan_error"] = str(exc)
            return result
        raise
    result = progress.to_dict()
    result["source"] = "Dhan"
    result["next_expiry"] = await _next_expiry(store, client)
    result["etfs_and_stocks"] = await _equities(store, client)
    result["crude_futures"] = await _crude_futures(store, client)
    return result


async def _next_expiry(store: HistoryStore, client=None) -> dict[str, Any]:
    """The recent expiry days' next-expiry prices (the full history: run.py --next-expiry-history)."""
    from datetime import timedelta

    from backend.market_data import next_expiry

    since = date.today() - timedelta(days=60)
    try:
        done = await next_expiry.download(store, client=client, since=since)
        from backend.config.settings import get_settings

        if get_settings().backtest.next_week_daily:
            # Every day's next weekly prices (a backtest leg in the next weekly expiry): the recent days.
            done["next_week"] = await next_expiry.download(store, client=client, since=since, all_days=True,
                                                           flags=("WEEK",))
        return done
    except DhanError as exc:
        return {"error": str(exc)}


async def _equities(store: HistoryStore, client=None) -> dict[str, Any]:
    """The main ETFs and every stock or ETF a backtest has fetched: what is new."""
    from backend.market_data.dhan_instruments import instruments
    from backend.market_data.equity_history import MAIN_ETFS, keep_up, stored_symbols

    found = await instruments()
    wanted = dict.fromkeys([*MAIN_ETFS, *stored_symbols(store)])
    ids = {symbol: found.equity_id(symbol) for symbol in wanted}
    done = await keep_up(store, {s: i for s, i in ids.items() if i is not None}, client=client)
    result = {"symbols": len(done), "daily_rows": sum(d["daily_rows"] for d in done.values()),
              "minute_rows": sum(d["minute_rows"] for d in done.values()),
              "not_in_dhans_list": [s for s, i in ids.items() if i is None]}
    # What Dhan failed on, or left more than a few days behind: from Upstox.
    from backend.market_data import upstox_client
    from backend.market_data.equity_history import daily_behind

    today = date.today()
    short = [s for s, d in done.items() if d["errors"] or daily_behind(store, s, today)]
    if short and upstox_client.configured():
        from backend.market_data import upstox_history
        from backend.market_data.upstox_client import UpstoxClient, UpstoxError

        try:
            async with UpstoxClient() as upstox:
                result["from_upstox"] = await upstox_history.equities(store, upstox, today=today, only=short)
        except UpstoxError as exc:
            result["from_upstox"] = {"error": str(exc), "symbols": short}
    return result


async def _crude_futures(store: HistoryStore, client=None) -> dict[str, Any] | None:
    """Crude futures' new minutes, if run.py --crude-futures found a way Dhan gives them."""
    from backend.market_data import crude_futures
    from backend.market_data.dhan_client import DhanClient
    from backend.market_data.dhan_instruments import instruments

    found = await instruments()
    near = crude_futures.near_contract(found.commodities.get("CRUDEOIL") or [], date.today())
    way = crude_futures.remembered_way(store, near)
    if way is None:
        return None
    async with (client or DhanClient()) as dhan:
        done = await crude_futures.download(store, dhan, way)
    return {"pieces": done.pieces, "rows": done.rows, "errors": done.errors}


async def crude_snapshot(store: HistoryStore | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Crude oil's full chain, in MCX hours on weekdays (otherwise nothing)."""
    moment = (now or datetime.now(IST)).astimezone(IST)
    if moment.weekday() >= 5 or not MCX_HOURS[0] <= moment.time() <= MCX_HOURS[1]:
        return {"skipped": "MCX is closed"}
    return await snapshot(store, now=now, underlyings=("CRUDEOIL",))


async def snapshot(store: HistoryStore | None = None, *, now: datetime | None = None,
                   underlyings: tuple[str, ...] = SNAPSHOT_UNDERLYINGS) -> dict[str, Any]:
    """Store one full chain per underlying (nearest expiry), stamped to the minute.

    A rejected token or an ended plan stops the round (every request would
    fail the same way); any other problem skips that underlying only. The chain
    is Dhan's, or Upstox's when Dhan is not set up or fails (``options.chain``).
    """
    from backend.market_data import live as live_prices
    from backend.market_data.upstox_client import UpstoxError

    if not live_prices.configured():
        return {"skipped": NEITHER_SET_UP}
    store = store or history_store()
    moment = (now or datetime.now(IST)).astimezone(IST).replace(second=0, microsecond=0)
    today = moment.date().isoformat()
    stored: list[dict[str, Any]] = []
    errors: list[str] = []
    for underlying in underlyings:
        try:
            upcoming = [day for day in await chain.expiries(underlying) if day >= today]
            if not upcoming:
                errors.append(f"{underlying}: no expiry listed from today on")
                continue
            live = await chain.live_chain(underlying, upcoming[0])
        except (DhanError, UpstoxError) as exc:
            if exc.token_problem or getattr(exc, "code", None) == "DH-902":
                return {"stored": stored, "stopped": str(exc)}
            errors.append(f"{underlying}: {exc}")
            continue
        if not live.get("rows"):
            errors.append(f"{underlying}: empty chain")
            continue
        store.put_chain_snapshot(underlying=underlying, expiry=upcoming[0], ts=int(moment.timestamp()),
                                 spot=live.get("spot"), rows=live["rows"])
        stored.append({"underlying": underlying, "expiry": upcoming[0], "strikes": len(live["rows"])})
    return {"time": moment.strftime("%H:%M"), "stored": stored, "errors": errors}


__all__ = ["SNAPSHOT_UNDERLYINGS", "crude_snapshot", "snapshot", "topup", "NOT_SET_UP"]
