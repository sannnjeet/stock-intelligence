"""Past option days at 1 second from ICICI Breeze - ``run.py --breeze-backfill``, the ``breeze_backfill`` job.

Breeze (free with an ICICI Direct account) serves 1-second candles of expired options
(``run.py --breeze-check`` found them back to October 2023). This downloads whole days of
them for the backtests: a minute that reached both a leg's stop-loss and its target is
settled from its seconds (``backend/backtest/seconds.py``, setting "1-second prices").

Each trading day of the range (the stored daily index candles say which), newest first:
the nearest weekly expiry's calls and puts (with ``next_week`` the one after it too) at
every strike from the index's low to its high that day and ``strikes`` more each side -
at-the-money at the open first. One option's day, 09:15:00-15:29:59, is asked in
1,000-second pieces (Breeze's most rows a request): 23 requests. It is kept whole in
``second_days``; an option that did not trade, empty - so nothing is asked twice.

Breeze allows 100 requests a minute and 5,000 a day: this keeps to 85 a minute and to
4,500 a day together with the backtest's "Fetch 1-second prices" (counted per IST day),
then stops; the next run - each day, with that day's session key - carries on where it
stopped. When a day's at-the-money call has nothing in its first piece on 3 trading days
in a row, Breeze has nothing that far back (or not for the expiry asked): the run stops
and says from which day.

A timeout, the network or Breeze's own server failing ("Something went wrong") is asked
again after a wait (:data:`RETRY_WAITS`); a day it keeps failing on is left (what it kept
stays) and the run carries on with the older days - that day is asked again last, after
the others, in later runs. Failing again before anything answered (:data:`FAILED_DAYS`
days in a row): Breeze is not answering, the run stops.

Only Breeze's ``customerdetails`` (the session) and ``historicalcharts`` are asked
(:mod:`breeze_client`); the keys are read from ``.env`` on each run and never shown.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import shutil
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable

from backend.market_data.history_store import IST, HistoryStore, ist_day
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Breeze's name and exchange, and the strike step, of the underlyings this downloads.
UNDERLYINGS = {"NIFTY": ("NIFTY", "NFO", 50)}
OPENS, CLOSES = time(9, 15), time(15, 29, 59)
PIECE = 1000                       # seconds a request (Breeze returns at most 1,000 rows)
NOTHING_DAYS = 3                   # days in a row without prices before it says Breeze has none
#: Waits before asking a piece again after a timeout / network / Breeze server failure; then the run stops.
RETRY_WAITS = (10, 30, 90)
#: Days in a row Breeze kept failing on (nothing answered between) before the run stops.
FAILED_DAYS = 2
LEASE = "lease:breeze-backfill"
LEASE_SECONDS = 300
KEEP_FREE_GB = 3.0                 # stops when the drive has less free (as the tick recorder pauses)

_rejected_session: str | None = None   # the session key Breeze refused (not asked again until .env changes)


class _DayFailed(Exception):
    """Breeze kept failing on a piece after every retry: the day is left for later."""


def failed_days(store: HistoryStore, underlying: str) -> set[str]:
    """Days Breeze kept failing on in an earlier run (asked last, after the others)."""
    rows = store.query("SELECT task FROM fetch_log WHERE task LIKE ? AND status = 'failed'",
                       [f"breeze-failed:{underlying}:%"])
    return {row["task"].rsplit(":", 1)[1] for row in rows}


def pieces(day: date) -> list[tuple[datetime, datetime]]:
    """The day's 09:15:00-15:29:59 in 1,000-second pieces (IST clock times)."""
    start, end = datetime.combine(day, OPENS), datetime.combine(day, CLOSES)
    out = []
    while start <= end:
        out.append((start, min(start + timedelta(seconds=PIECE - 1), end)))
        start += timedelta(seconds=PIECE)
    return out


def strikes_of(open_: float, high: float, low: float, step: int, more: int) -> list[float]:
    """Every strike from the day's low to its high and ``more`` each side - at-the-money at the open first."""
    lowest = math.floor(min(low, open_) / step) * step - more * step
    highest = math.ceil(max(high, open_) / step) * step + more * step
    atm = round(open_ / step) * step
    return sorted((float(k) for k in range(int(lowest), int(highest) + step, step)), key=lambda k: (abs(k - atm), k))


def trading_days(store: HistoryStore, underlying: str, start: date, end: date) -> list[dict[str, Any]]:
    """The range's trading days from the stored daily candles, newest first: [{day, open, high, low}]."""
    from backend.backtest.special_days import not_a_regular_day

    first = int(datetime.combine(start, time(0), tzinfo=IST).timestamp())
    last = int(datetime.combine(end + timedelta(days=1), time(0), tzinfo=IST).timestamp())
    days = []
    for row in store.candles(underlying, "1d", first, last):
        day = date.fromisoformat(ist_day(row["ts"]))
        if not_a_regular_day(day) or not row["open"] or not row["high"] or not row["low"]:
            continue
        days.append({"day": day, "open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"])})
    return sorted(days, key=lambda d: d["day"], reverse=True)


def expiries_on(underlying: str, day: date, next_week: bool, held) -> list[date]:
    """The nearest weekly expiry on ``day`` (as the stored history rolled - ``held`` is
    :func:`engine.stored_calendar`; else the exchange's rules), and the one after it with ``next_week``."""
    from backend.backtest import engine

    out = [engine._expiry(underlying, "WEEK", day, held)]
    if next_week:
        out.append(engine._leg_expiry(underlying, "NEXT_WEEK", day, held))
    return out


def plan_of(info: dict[str, Any], underlying: str, strikes: int, next_week: bool,
            held) -> tuple[list[date], list[float], list[tuple[date, float, str]]]:
    """A day's expiries, strikes and options to keep (at-the-money at the open first)."""
    step = UNDERLYINGS[underlying][2]
    expiries = expiries_on(underlying, info["day"], next_week, held)
    levels = strikes_of(info["open"], info["high"], info["low"], step, strikes)
    return expiries, levels, [(e, k, kind) for e in expiries for k in levels for kind in ("CE", "PE")]


def nothing_before(store: HistoryStore, underlying: str) -> date | None:
    """The day before which Breeze was found to have nothing (kept, so it is not asked again)."""
    rows = store.query("SELECT error FROM fetch_log WHERE task = ?", [f"breeze-nothing-before:{underlying}"])
    return date.fromisoformat(rows[0]["error"]) if rows and rows[0]["error"] else None


def seconds_rows(rows: list[dict[str, Any]], day: date) -> dict[int, list[Any]]:
    """Breeze's candles -> {second of the day: [second, open, high, low, close, volume, oi]} (that day's only)."""
    out: dict[int, list[Any]] = {}
    for row in rows:
        try:
            stamp = datetime.strptime(str(row.get("datetime"))[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
            if stamp.date() != day:
                continue
            second = stamp.hour * 3600 + stamp.minute * 60 + stamp.second
            volume = row.get("volume")
            oi = row.get("open_interest", row.get("oi"))
            out[second] = [second, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]),
                           int(float(volume)) if volume not in (None, "") else None,
                           int(float(oi)) if oi not in (None, "") else None]
        except (TypeError, ValueError, KeyError):
            continue
    return out


def _lease_busy(store: HistoryStore) -> bool:
    rows = store.query("SELECT status, fetched_at FROM fetch_log WHERE task = ?", [LEASE])
    if not rows or rows[0]["status"] != "running":
        return False
    try:
        held = datetime.fromisoformat(rows[0]["fetched_at"])
    except (TypeError, ValueError):
        return False
    return (datetime.now(timezone.utc) - held).total_seconds() < LEASE_SECONDS


def status(store: HistoryStore, underlying: str = "NIFTY") -> dict[str, Any]:
    from backend.market_data import breeze_client

    gone = nothing_before(store, underlying)
    return {**store.second_days_summary(underlying), "requests_today": breeze_client.used_today(store),
            "per_day": breeze_client.PER_DAY, "nothing_before": gone.isoformat() if gone else None}


async def run(store: HistoryStore, *, underlying: str = "NIFTY", start: date, end: date, strikes: int = 5,
              next_week: bool = False, max_minutes: float | None = None, calendar=None,
              say: Callable[[str], None] | None = None,
              sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> dict[str, Any]:
    """Download more of the range's option days at 1 second; stops at today's request limit, after
    ``max_minutes``, on a Breeze error, or when Breeze has nothing further back. Returns what it did."""
    global _rejected_session
    import httpx

    from backend.market_data import breeze_client

    if underlying not in UNDERLYINGS:
        raise ValueError(f"{underlying}: only {', '.join(UNDERLYINGS)} is downloaded from Breeze")
    from backend.backtest import engine

    code, exchange, _ = UNDERLYINGS[underlying]
    report: dict[str, Any] = {"underlying": underlying, "requests": 0, "options": 0, "seconds": 0,
                              "days": 0, "oldest": None, "stopped": None, "nothing_before": None,
                              "without": [], "failed": [], "retries": 0}
    tell = say or (lambda text: None)

    api_key, session = breeze_client.keys()
    if not api_key or not session:
        report["stopped"] = "no ICICI_BREEZE_API_KEY / ICICI_BREEZE_SESSION in .env"
        return report
    fingerprint = hashlib.sha256(session.encode("utf-8")).hexdigest()
    if fingerprint == _rejected_session:
        report["stopped"] = "ICICI_BREEZE_SESSION is not today's - log in again and put the new one in .env"
        return report
    if breeze_client.used_today(store) >= breeze_client.PER_DAY:
        report["stopped"] = (f"today's {breeze_client.PER_DAY:,} Breeze requests are used - "
                             "it carries on tomorrow (with that day's session key)")
        return report
    days = trading_days(store, underlying, start, end)
    if not days:
        report["stopped"] = (f"no {underlying} daily candles stored for {start} - {end} "
                             "(run.py --dhan-history stores them) - the trading days and strikes come from them")
        return report
    gone = nothing_before(store, underlying)
    if gone is not None:
        days = [d for d in days if d["day"] >= gone]
    held = engine.stored_calendar(store, underlying, calendar)
    work = []
    for info in days:
        expiries, levels, plan = plan_of(info, underlying, strikes, next_week, held)
        kept = store.second_days_kept(underlying, info["day"].isoformat())
        todo = [p for p in plan if (p[0].isoformat(), p[1], p[2]) not in kept]
        if todo:
            first_of_day = (expiries[0].isoformat(), levels[0], "CE") not in kept
            work.append((info["day"], expiries, levels, plan, todo, first_of_day))
    tried = failed_days(store, underlying)
    work.sort(key=lambda w: w[0].isoformat() in tried)      # newest first; a day that failed before, last
    if not work:
        report["stopped"] = (f"every day from {start} to {end} is kept"
                             + (f" (Breeze has nothing before {gone})" if gone else ""))
        return report
    if _lease_busy(store):
        report["stopped"] = "another download is running (the dashboard's job or run.py --breeze-backfill)"
        return report

    deadline = None if max_minutes is None else asyncio.get_running_loop().time() + max_minutes * 60
    store.mark_task(LEASE, "running")
    nothing_streak, newest_without = 0, None
    failed_streak = 0
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            breeze_client.spend(store)
            try:
                token = await breeze_client.session_token(client, api_key, session)
            except breeze_client.BreezeError as exc:
                if "session" in str(exc).lower():
                    _rejected_session = fingerprint
                report["stopped"] = str(exc)
                return report

            async def ask(expiry: date, strike: float, right: str, begin: datetime, finish: datetime) -> list[dict] | None:
                """One piece; None when the run must stop (report["stopped"] says why). A timeout, the
                network or Breeze's server failing is asked again after a wait (:data:`RETRY_WAITS`);
                still failing: :class:`_DayFailed`."""
                nonlocal failed_streak
                for attempt in range(len(RETRY_WAITS) + 1):
                    if breeze_client.used_today(store) >= breeze_client.PER_DAY:
                        report["stopped"] = (f"today's {breeze_client.PER_DAY:,} Breeze requests are used - "
                                             "it carries on tomorrow (with that day's session key)")
                        return None
                    await breeze_client.wait_turn(sleep)
                    breeze_client.spend(store)
                    report["requests"] += 1
                    if report["requests"] % 50 == 0:
                        store.mark_task(LEASE, "running")
                    try:
                        rows = await breeze_client.option_seconds(
                            client, api_key, token, stock_code=code, exchange=exchange, expiry=expiry, right=right,
                            strike=strike, start=begin, end=finish)
                        failed_streak = 0
                        return rows
                    except breeze_client.BreezeError as exc:
                        if "no data" in str(exc).lower():
                            failed_streak = 0
                            return []
                        if not exc.passing:
                            report["stopped"] = f"Breeze: {exc}" + (f" (asked {attempt + 1} times)" if attempt else "")
                            return None
                        if attempt == len(RETRY_WAITS):
                            raise _DayFailed(f"Breeze: {exc} (asked {attempt + 1} times)") from None
                        report["retries"] += 1
                        tell(f"Breeze: {exc} - asking again in {RETRY_WAITS[attempt]} s")
                        store.mark_task(LEASE, "running")
                        await sleep(RETRY_WAITS[attempt])
                return None

            day_pieces = len(pieces(date(2000, 1, 3)))
            for day, expiries, levels, plan, todo, first_of_day in work:
                report["oldest"] = day.isoformat()
                day_seconds, fetched = 0, 0
                for n, (expiry, strike, kind) in enumerate(todo):
                    # A whole option-day or none: stop before one that cannot finish today / in this run.
                    if breeze_client.used_today(store) + day_pieces > breeze_client.PER_DAY:
                        report["stopped"] = (f"today's {breeze_client.PER_DAY:,} Breeze requests are used - "
                                             "it carries on tomorrow (with that day's session key)")
                        return report
                    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                        report["stopped"] = f"this run's {max_minutes:g} minutes are up - the next run carries on"
                        return report
                    if shutil.disk_usage(store.path.parent).free < KEEP_FREE_GB * 1e9:
                        report["stopped"] = (f"less than {KEEP_FREE_GB:g} GB free on the drive with {store.path.name} "
                                             "- stopped; it carries on when there is room")
                        return report
                    found: dict[int, list[Any]] = {}
                    try:
                        for i, (begin, finish) in enumerate(pieces(day)):
                            rows = await ask(expiry, strike, "call" if kind == "CE" else "put", begin, finish)
                            if rows is None:
                                return report
                            found.update(seconds_rows(rows, day))
                            if n == 0 and i == 0 and first_of_day and not found:
                                break        # the day's at-the-money call: nothing in its first piece
                    except _DayFailed as exc:
                        # What the day kept stays; it is asked again after the other days.
                        failed_streak += 1
                        report["failed"].append(day.isoformat())
                        store.mark_task(f"breeze-failed:{underlying}:{day.isoformat()}", "failed", error=str(exc))
                        if failed_streak >= FAILED_DAYS:
                            report["stopped"] = (f"{exc} - on {FAILED_DAYS} days in a row "
                                                 f"({', '.join(report['failed'][-FAILED_DAYS:])}): Breeze is not "
                                                 "answering now; the next run tries again")
                            return report
                        tell(f"{day}: {exc} - left for now (asked again after the other days); "
                             f"carrying on with the days before it")
                        break
                    if n == 0 and first_of_day and not found:
                        nothing_streak += 1
                        if nothing_streak == 1:
                            newest_without = day
                        report["without"].append(day.isoformat())
                        tell(f"{day} (expiry {expiry}): Breeze has no prices for the at-the-money call {strike:g} CE")
                        if nothing_streak >= NOTHING_DAYS:
                            # Nothing on the newest of those days or before it: not asked again.
                            report["nothing_before"] = (newest_without + timedelta(days=1)).isoformat()
                            store.mark_task(f"breeze-nothing-before:{underlying}", "done", error=report["nothing_before"])
                            report["stopped"] = (f"Breeze had no prices for the at-the-money call on {NOTHING_DAYS} trading "
                                                 f"days in a row (back to {day}) - nothing that far back, or not for "
                                                 "that expiry")
                            return report
                        break
                    nothing_streak = 0
                    rows_kept = [found[s] for s in sorted(found)]
                    store.put_second_day(underlying=underlying, expiry=expiry.isoformat(), strike=strike,
                                         option_type=kind, day=day.isoformat(), source="Breeze", rows=rows_kept)
                    report["options"] += 1
                    report["seconds"] += len(rows_kept)
                    day_seconds += len(rows_kept)
                    fetched += 1
                else:
                    report["days"] += 1
                    if day.isoformat() in tried:
                        store.mark_task(f"breeze-failed:{underlying}:{day.isoformat()}", "done")
                    earlier = f", {len(plan) - fetched} of them fetched earlier" if fetched < len(plan) else ""
                    tell(f"{day} done: expiry {', '.join(e.isoformat() for e in expiries)}, {len(plan)} options "
                         f"(strikes {min(levels):g}-{max(levels):g}{earlier}), {day_seconds:,} seconds fetched now - "
                         f"{breeze_client.used_today(store):,} of today's {breeze_client.PER_DAY:,} requests used")
            gaps = ([f"Breeze had no prices for {', '.join(report['without'])}"] if report["without"] else []) + (
                [f"Breeze kept failing on {', '.join(report['failed'])}"] if report["failed"] else [])
            report["stopped"] = (f"every day from {start} to {end} is kept" if not gaps else
                                 f"done from {end} back to {start}, but {' and '.join(gaps)} (asked again next run)")
            return report
    finally:
        store.mark_task(LEASE, "free")
        logger.info("breeze backfill: %s", {k: v for k, v in report.items() if k != "underlying"})


def from_settings(store: HistoryStore, config: Any, **kwargs: Any) -> Awaitable[dict[str, Any]]:
    """A run as ``backtest.breeze_seconds`` in config.yaml sets it."""
    return run(store, underlying=config.underlying.upper(), start=date.fromisoformat(config.start),
               end=date.fromisoformat(config.end), strikes=config.strikes, next_week=config.next_week, **kwargs)


__all__ = ["UNDERLYINGS", "expiries_on", "failed_days", "from_settings", "nothing_before", "pieces", "plan_of", "run", "seconds_rows",
           "status", "strikes_of", "trading_days"]
