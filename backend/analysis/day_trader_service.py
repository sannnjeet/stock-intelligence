"""Stock Analysis -> Day Trader: the prices its rules run on.

* A day's 1-minute candles of one stock (today's, or a past session's to replay it):
  one light request - Dhan's intraday chart for that day, else (Dhan not set up, any
  error, or nothing back) Upstox's intraday / historical candles. Kept 20 seconds
  for today, 10 minutes for a past day; a past day already in the history store is
  read from there.
* The Time Machine's pool: the stock's 1-minute candles of the last 100 days, from
  the history store (fetched by :func:`equity_history.fetch_minutes` - Dhan, else
  Upstox - at most every 30 minutes a stock), as 5-minute bars; full sessions only.
* The daily scan: NSE's own daily closes (``daily_quotes``, the end-of-day file the
  dashboard stores) - no request at all.
* The opening-range scan: each stock's day of 1-minute candles, as above, one after
  another (a background job).

The rules themselves are :mod:`backend.analysis.day_trader`.
"""

from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable

from backend.analysis import day_trader as dt
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, now_ist

logger = get_logger(__name__)

TODAY_TTL = 20.0
PAST_TTL = 600.0
HISTORY_DAYS = 100
HISTORY_EVERY = 1800.0
_HISTORY_FETCHED: dict[str, tuple[float, str | None]] = {}


class _Nothing(Exception):
    """No minutes came back: not kept, so the next look asks again."""

    def __init__(self, got: dict[str, Any]) -> None:
        super().__init__("no minutes")
        self.got = got
#: The universes a scan can run over (the opening-range scan asks for each stock's minutes).
UNIVERSES = {"nifty50": ("NIFTY 50", "NIFTY50"), "fno": ("F&O stocks", None), "nifty500": ("NIFTY 500", "NIFTY500")}
ORB_UNIVERSES = ("nifty50", "fno")
MIN_CLOSES = 30


def _calendar() -> Any:
    try:
        from backend.api.state import get_state

        found = getattr(get_state(), "calendar", None)
        if found is not None:
            return found
    except Exception:  # noqa: BLE001 - outside the app: the shared calendar
        pass
    from backend.market_calendar.trading_calendar import get_calendar

    return get_calendar()


def session_day(asked: str | None = None, *, moment: datetime | None = None) -> dict[str, Any]:
    """The day to look at: the one asked for (a weekend or a holiday: the session before it, said
    in the note), else today once NSE has opened on a trading day, else the last session (a
    replay). ``now_min`` is None for a past day (replayed whole)."""
    moment = (moment or now_ist()).astimezone(IST)
    today = moment.date()
    calendar = _calendar()

    def trading(day: date) -> bool:
        try:
            return bool(calendar.is_trading_day(day))
        except Exception:  # noqa: BLE001
            return day.weekday() < 5

    def previous(day: date) -> date:
        try:
            return calendar.previous_trading_day(day)
        except Exception:  # noqa: BLE001
            back = day - timedelta(days=1)
            while back.weekday() >= 5:
                back -= timedelta(days=1)
            return back

    minute = moment.hour * 60 + moment.minute + moment.second / 60
    moved = None
    if asked:
        day = date.fromisoformat(asked)
        if day > today:
            raise dt.PlanError(f"{day:%a %d %b %Y} has not happened yet - pick today or a day before it")
        if not trading(day):
            moved = (f"{day:%a %d %b %Y} was {'a weekend' if day.weekday() >= 5 else 'an NSE holiday'} - no session")
            day = previous(day)
    elif trading(today) and minute >= dt.OPEN_MIN:
        day = today
    else:
        day = previous(today)
    live = day == today and minute < dt.CLOSE_MIN + 1
    try:
        market_open = bool(calendar.is_market_open_at(moment)) if day == today else False
    except Exception:  # noqa: BLE001
        market_open = live and dt.OPEN_MIN <= minute < dt.CLOSE_MIN
    note = None if live else (
        f"A replay of {day:%a %d %b %Y}: the whole session, as it closed." if day != today else
        "Today's session has closed: the whole of it, as it closed.")
    if moved:
        note = f"{moved}; showing {day:%a %d %b %Y}, the session before it. " + (note or "")
    return {"day": day, "today": day == today, "now_min": minute if live else None, "market_open": market_open,
            "now": moment.strftime("%H:%M:%S"), "replay": not live, "note": note.strip() if note else None,
            "moved_from": asked if moved else None}


# --------------------------------------------------------------------------- #
# one day's minutes
# --------------------------------------------------------------------------- #

def _rows_of(series: dict[str, list[Any]]) -> list[tuple]:
    stamps = series.get("timestamp") or []
    return [(stamps[i], series["open"][i], series["high"][i], series["low"][i], series["close"][i],
             (series.get("volume") or [None] * len(stamps))[i]) for i in range(len(stamps))]


async def _from_dhan(security_id: int, day: date) -> list[tuple]:
    from backend.market_data.dhan_client import DhanClient

    async with DhanClient() as dhan:
        data = await dhan.post("/charts/intraday", {
            "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY", "interval": "1",
            "oi": False, "fromDate": f"{day.isoformat()} 09:15:00", "toDate": f"{day.isoformat()} 15:30:00"})
    return _rows_of(data or {})


async def _from_upstox(key: str, day: date, today: date) -> list[tuple]:
    from backend.market_data import upstox_history
    from backend.market_data.upstox_client import UpstoxClient

    async with UpstoxClient() as upstox:
        return _rows_of(await upstox_history.candles(upstox, key, "minutes", 1, day, day, today))


async def day_minutes(symbol: str, day: date, *, today: date | None = None) -> dict[str, Any]:
    """{rows, source, errors}: the day's 1-minute candles - the history store's for a past day it
    holds, else Dhan's, else Upstox's (when Dhan is not set up, fails, or sends nothing)."""
    from backend.market_data import dhan_client, live, upstox_client, upstox_history
    from backend.market_data.dhan_instruments import instruments
    from backend.market_data.equity_history import equity_key
    from backend.market_data.history_store import history_store

    today = today or now_ist().date()
    symbol = symbol.upper()
    if day < today:
        store = history_store()
        first = int(datetime.combine(day, datetime.min.time(), tzinfo=IST).timestamp())
        kept = await asyncio.to_thread(store.candles, equity_key(symbol), "1m", first, first + 86400)
        if len(kept) >= 300:
            return {"rows": kept, "source": "stored", "errors": []}

    async def produce() -> dict[str, Any]:
        listed = await instruments()
        errors: list[str] = []
        if dhan_client.configured() and listed.equity_id(symbol) is not None:
            try:
                rows = await _from_dhan(int(listed.equity_id(symbol)), day)
                if rows:
                    return {"rows": rows, "source": "Dhan", "errors": []}
                errors.append("Dhan: no candles")
            except Exception as exc:  # noqa: BLE001 - any Dhan failure: Upstox is asked
                errors.append(f"Dhan: {exc}")
        if upstox_client.configured():
            key = upstox_history.equity_upstox_key(listed, symbol)
            if key is None:
                errors.append(f"{symbol} is not in the stock list")
            else:
                try:
                    rows = await _from_upstox(key, day, today)
                    return {"rows": rows, "source": "Upstox", "errors": errors}
                except Exception as exc:  # noqa: BLE001 - said on the page
                    errors.append(f"Upstox: {exc}")
        if not dhan_client.configured() and not upstox_client.configured():
            errors.append("no Dhan or Upstox token in .env - the day's minutes cannot be read")
        raise _Nothing({"rows": [], "source": None, "errors": errors})

    try:
        return await live.cache.get(f"day-trader|{symbol}|{day}", TODAY_TTL if day >= today else PAST_TTL, produce)
    except _Nothing as nothing:
        return nothing.got


# --------------------------------------------------------------------------- #
# the Time Machine's sessions
# --------------------------------------------------------------------------- #

async def past_sessions(symbol: str, day: date) -> dict[str, Any]:
    """The stock's full sessions of 5-minute bars before ``day`` (the last 60), fetching the
    1-minute candles the history store lacks at most every 30 minutes."""
    from backend.market_data.equity_history import equity_key, fetch_minutes
    from backend.market_data.history_store import history_store

    store = history_store()
    symbol = symbol.upper()
    start, end = day - timedelta(days=HISTORY_DAYS), day - timedelta(days=1)
    seen = _HISTORY_FETCHED.get(f"{symbol}|{day}")
    note = seen[1] if seen else None
    if seen is None or time.monotonic() - seen[0] > HISTORY_EVERY:
        try:
            got = await fetch_minutes(store, symbol, start, end, today=now_ist().date())
            note = (f"The past minutes could not all be fetched ({'; '.join(got.errors)[:200]})"
                    if got.errors and not got.rows else None)
        except Exception as exc:  # noqa: BLE001 - what is stored still counts
            note = f"The past minutes could not be fetched ({type(exc).__name__}: {exc})"
        _HISTORY_FETCHED[f"{symbol}|{day}"] = (time.monotonic(), note)
    first = int(datetime.combine(start, datetime.min.time(), tzinfo=IST).timestamp())
    last = int(datetime.combine(day, datetime.min.time(), tzinfo=IST).timestamp())
    rows = await asyncio.to_thread(store.candles, equity_key(symbol), "1m", first, last)
    sessions, short = dt.full_sessions(dt.five_minute(rows), day.isoformat())
    return {"sessions": sessions, "short": short, "note": note}


# --------------------------------------------------------------------------- #
# one stock's trade
# --------------------------------------------------------------------------- #

def _num(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


async def trade(symbol: str, params: dict[str, Any], *, moment: datetime | None = None) -> dict[str, Any]:
    """The entry timer, the exit plan, the size and the risk check for one stock on one day."""
    when = session_day(params.get("day"), moment=moment)
    day = when["day"]
    got = await day_minutes(symbol, day, today=(moment or now_ist()).date())
    bars = dt.five_minute(got["rows"]).get(day.isoformat(), [])
    or_minutes = int(params.get("or_minutes") or dt.OR_MINUTES)
    limits = dt.limits_of(params.get("limits"))
    out: dict[str, Any] = {"symbol": symbol.upper(), "day": day.isoformat(), **{k: when[k] for k in (
        "today", "replay", "note", "market_open", "now", "moved_from")}, "source": got["source"], "errors": got["errors"],
        "bars": len(bars), "limits": limits, "plan": None, "plan_error": None, "size": None, "size_error": None,
        "risk": None}
    out["entry"] = dt.entry_check(bars, when["now_min"], or_minutes=or_minutes, min_volume_x=_num(params.get("min_volume_x")),
                                  before=limits["no_entries_before"], after=limits["no_entries_after"])
    finished = dt.closed_bars(bars, when["now_min"])
    out["last_price"] = round(float(got["rows"][-1][4] if not isinstance(got["rows"][-1], dict)
                                    else got["rows"][-1]["close"]), 2) if got["rows"] else None
    trigger = out["entry"].get("trigger")
    manual = _num(params.get("entry"))
    if trigger and not manual:
        entry, entry_min, slot = trigger["price"], dt.minutes_of(trigger["time"]), trigger["slot"]
    elif manual:
        entry_min = dt.minutes_of(params["entry_time"]) if params.get("entry_time") else None
        entry = manual
        slot = ((entry_min - dt.OPEN_MIN) // dt.BAR_MIN - 1) if entry_min is not None else None
    else:
        out["plan_error"] = ("no entry yet: " + (out["entry"].get("reason") or out["entry"]["status"])
                             + " - or plan ahead with your own entry price")
        return out
    orng = out["entry"].get("opening_range") or {}
    try:
        plan = dt.exit_plan(entry=entry, entry_min=entry_min, or_high=orng.get("high"), or_low=orng.get("low"),
                            stop_rule=params.get("stop") or "or-mid", stop_value=_num(params.get("stop_value")),
                            target=params.get("target") or "2R", target_price=_num(params.get("target_price")),
                            flat_by=limits["flat_by"],
                            bars_to_entry=[b for b in finished if slot is None or b["slot"] <= slot])
    except dt.PlanError as exc:
        out["plan_error"] = str(exc)
        return out
    plan["entry_slot"] = slot
    plan["planned_ahead"] = bool(manual)
    out["plan"] = plan
    fresh = out["last_price"] if when["now_min"] is not None and trigger and not manual else None
    try:
        sized = dt.size(plan, limits, price_now=fresh)
    except dt.PlanError as exc:
        out["size_error"] = str(exc)
        return out
    out["size"] = sized
    out["risk"] = dt.risk_check(sized, plan, limits, entry_min=entry_min,
                                market_open=when["market_open"] if when["today"] else None,
                                trades_today=int(_num(params.get("trades_today")) or 0),
                                risk_today=_num(params.get("risk_today")) or 0.0)
    return out


async def time_machine(symbol: str, params: dict[str, Any], *, moment: datetime | None = None) -> dict[str, Any]:
    """The plan of :func:`trade`, replayed 10,000 times from the stock's own last sessions, and the
    same rule on each of those sessions."""
    found = await trade(symbol, params, moment=moment)
    plan = found.get("plan")
    if plan is None:
        raise dt.PlanError(found.get("plan_error") or "there is no plan to replay")
    or_minutes = int(params.get("or_minutes") or dt.OR_MINUTES)
    slot = plan.get("entry_slot")
    if slot is None:
        slot = or_minutes // dt.BAR_MIN          # planned ahead with no time: from the first bar after the range
    day = date.fromisoformat(found["day"])
    past = await past_sessions(symbol, day)
    replays = min(max(int(_num(params.get("replays")) or dt.REPLAYS), 1000), 20000)
    seed = int(_num(params.get("seed")) or dt.SEED)
    result = await asyncio.to_thread(dt.time_machine, past["sessions"], plan, entry_slot=int(slot),
                                     until=found["limits"]["flat_by"], replays=replays, seed=seed, or_minutes=or_minutes)
    result["mc"].pop("sample_paths", None)
    result["plan"] = plan
    result["short_sessions"] = len(past["short"])
    result["note"] = past["note"]
    result["day"] = found["day"]
    result["symbol"] = found["symbol"]
    return result


# --------------------------------------------------------------------------- #
# the scans
# --------------------------------------------------------------------------- #

def members(db: Any, universe: str) -> list[dict[str, Any]]:
    label, index = UNIVERSES.get(universe, UNIVERSES["nifty50"])
    where, params = "s.nse_symbol IS NOT NULL AND s.active = 1", []
    if index:
        where += " AND s.index_membership_json LIKE ?"
        params.append(f'%"{index}"%')
    else:
        where += " AND s.in_fno = 1"
    return db.query(f"SELECT s.id, s.nse_symbol, s.company_name FROM securities s WHERE {where}", params)


def daily_scan(db: Any, universe: str = "nifty50", *, min_price: float = 20.0, min_volume: float = 100000.0) -> dict[str, Any]:
    """Before the open (or any time): the setups on NSE's daily closes - a 20-day closing-high
    breakout, a bull flag, a reclaim of the 20-day average, oversold, an oversold bounce."""
    stocks = members(db, universe)
    by_id = {int(s["id"]): s for s in stocks}
    out = {"universe": universe, "label": UNIVERSES.get(universe, UNIVERSES["nifty50"])[0], "requested": len(stocks),
           "scanned": 0, "short": 0, "illiquid": 0, "hits": [], "as_of": None, "days_kept": 0}
    if not stocks:
        return out
    days = [r["trading_date"] for r in db.query(
        "SELECT DISTINCT trading_date FROM daily_quotes ORDER BY trading_date DESC LIMIT 60")]
    if not days:
        return out
    out["as_of"], out["days_kept"] = days[0], len(days)
    holes = ", ".join("?" for _ in by_id)
    rows = db.query(f"SELECT security_id, trading_date, close, volume FROM daily_quotes WHERE trading_date >= ? "
                    f"AND security_id IN ({holes}) ORDER BY trading_date", [days[-1], *by_id])
    series: dict[int, list[tuple[float, float]]] = {}
    for row in rows:
        if row["close"] is not None:
            series.setdefault(int(row["security_id"]), []).append((float(row["close"]), float(row["volume"] or 0)))
    for security_id, stock in by_id.items():
        points = series.get(security_id) or []
        if len(points) < MIN_CLOSES:
            out["short"] += 1
            continue
        closes = [p[0] for p in points]
        last, volume = points[-1]
        if last < min_price or volume < min_volume:
            out["illiquid"] += 1
            continue
        out["scanned"] += 1
        tags, numbers = dt.daily_setups(closes)
        if tags:
            out["hits"].append({"symbol": stock["nse_symbol"], "name": stock["company_name"], "close": last,
                                "volume": volume, "value_cr": round(last * volume / 1e7, 2), "setups": tags,
                                "names": [dt.SETUP_NAMES[t] for t in tags], **numbers})
    out["hits"].sort(key=lambda h: -h["value_cr"])
    return out


async def orb_scan(db: Any, universe: str = "nifty50", *, day: str | None = None,
                   progress: Callable[[int, int, str], None] | None = None,
                   moment: datetime | None = None) -> dict[str, Any]:
    """The stocks whose first finished 5-minute bar after the opening range closed above it, and
    when - each stock's day of minutes, one after another."""
    if universe not in ORB_UNIVERSES:
        raise dt.PlanError("the opening-range scan runs over the NIFTY 50 or the F&O stocks")
    when = session_day(day, moment=moment)
    if when["now_min"] is not None and when["now_min"] < dt.OPEN_MIN + dt.OR_MINUTES + dt.BAR_MIN:
        raise dt.PlanError("too early: the first bar after the 15-minute range closes at 09:35")
    stocks = sorted(members(db, universe), key=lambda s: s["nse_symbol"])
    out = {"universe": universe, "label": UNIVERSES[universe][0], "day": when["day"].isoformat(), "replay": when["replay"],
           "note": when["note"], "time": when["now"] if not when["replay"] else "15:30", "requested": len(stocks),
           "fetched": 0, "usable": 0, "failed": [], "hits": []}
    for i, stock in enumerate(stocks):
        symbol = stock["nse_symbol"].upper()
        if progress:
            progress(i, len(stocks), symbol)
        try:
            got = await day_minutes(symbol, when["day"], today=(moment or now_ist()).date())
        except Exception as exc:  # noqa: BLE001 - one stock's failure does not stop the rest
            out["failed"].append(f"{symbol}: {type(exc).__name__}")
            continue
        if not got["rows"]:
            out["failed"].append(f"{symbol}: {'; '.join(got['errors'])[:80] or 'no prices'}")
            continue
        out["fetched"] += 1
        bars = dt.five_minute(got["rows"]).get(when["day"].isoformat(), [])
        finished = dt.closed_bars(bars, when["now_min"])
        if not finished or [b["slot"] for b in finished] != list(range(len(finished))):
            continue                                 # a missing bar: a halt or a thin stock
        out["usable"] += 1
        hit = dt.orb_hit(bars, when["now_min"])
        if hit:
            out["hits"].append({"symbol": symbol, "name": stock["company_name"], **hit})
    out["hits"].sort(key=lambda h: (h["time"], h["symbol"]))
    out["failed"] = out["failed"][:20]
    return out


__all__ = ["ORB_UNIVERSES", "UNIVERSES", "daily_scan", "day_minutes", "members", "orb_scan", "past_sessions",
           "session_day", "time_machine", "trade"]
