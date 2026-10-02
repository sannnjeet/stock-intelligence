"""Download market history from Dhan into ``market_history.db``.

Run while a Dhan Data API plan is active; what is stored stays usable after
it ends (the simulator and the charts read only the local file).

What is fetched, most useful first:

1. **Index daily candles** - NIFTY, BANKNIFTY, SENSEX, INDIA VIX, back to 2010.
2. **Past option prices** - Dhan's expired-options history: NIFTY (nearest
   weekly and nearest monthly expiry) from 2021 and SENSEX (nearest weekly)
   from 2023 by default; every strike from ATM-10 to ATM+10, calls and puts,
   minute by minute, newest month first.
3. **Index 1-minute candles** - the same indices, from 2021 by default.

Every chunk is recorded in ``fetch_log``, so a stopped download resumes where
it left off; the chunk that contains today is fetched again each run, since
it is still growing. Chunks are cut on fixed dates (not "30 days back from
today"), so a resumed run asks for exactly the same pieces.

Dhan keeps "up to 5 years". Once a series has returned data, an older chunk
that Dhan refuses as a bad request is taken to be beyond what it keeps: it is
recorded as unavailable and the rest of that series' older chunks are
skipped, instead of each counting as a failure.

The download stops by itself (``LowDiskSpace``) before the drive holding the
history file gets full - the news database usually shares that drive, and a
full drive stops the website from saving anything.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable

from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_instruments import INDICES
from backend.market_data.history_store import HistoryStore
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Fixed chunk anchors, so resumed runs ask for identical pieces.
ANCHOR = date(2020, 1, 1)
#: Dhan allows 30 days per expired-options request and 90 per intraday one.
#: Shorter steps stay inside the limit whether Dhan's end date is inclusive
#: or not; an overlapping day is simply stored again.
OPTION_STEP_DAYS = 28
INTRADAY_STEP_DAYS = 85

INDEX_SYMBOLS = ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX")
#: Whose expired options are downloaded: Dhan's id for the underlying, the
#: segment and instrument, and the strikes Dhan keeps (index options ATM±10
#: near expiry, other contracts ATM±3). ``probe``: Dhan's documentation does
#: not name it, so one request is tried first and the underlying is left out
#: (with Dhan's answer) if it is refused.
OPTION_UNDERLYINGS: dict[str, dict[str, Any]] = {
    "NIFTY": {"id": 13, "segment": "NSE_FNO", "instrument": "OPTIDX", "offsets": tuple(range(-10, 11))},
    "SENSEX": {"id": 51, "segment": "BSE_FNO", "instrument": "OPTIDX", "offsets": tuple(range(-10, 11))},
    # MCX crude oil options (on its futures); 294 is CRUDEOIL's underlying id in Dhan's instrument list.
    "CRUDEOIL": {"id": 294, "segment": "MCX_COMM", "instrument": "OPTFUT", "offsets": tuple(range(-3, 4)),
                 "probe": True},
}
#: (underlying, expiry series) whose past options are downloaded.
OPTION_SERIES = (("NIFTY", "WEEK"), ("NIFTY", "MONTH"), ("SENSEX", "WEEK"), ("CRUDEOIL", "MONTH"))
#: How far back each underlying's option history is asked for, by default.
OPTION_SINCE = {"NIFTY": date(2021, 1, 1), "SENSEX": date(2023, 1, 1), "CRUDEOIL": date(2022, 1, 1)}
INTRADAY_SINCE = date(2021, 1, 1)
OPTION_DATA = ["open", "high", "low", "close", "iv", "volume", "strike", "oi", "spot"]


def probe_answer(store: HistoryStore, underlying: str) -> str | None:
    """Why an underlying's expired options are not being downloaded (Dhan's answer to the probe), if so."""
    rows = store.query("SELECT status, error FROM fetch_log WHERE task = ?", [f"probe|{underlying}"])
    return rows[0]["error"] if rows and rows[0]["status"] == "unavailable" else None


def strike_label(offset: int) -> str:
    return "ATM" if offset == 0 else f"ATM{offset:+d}"


def windows(start: date, end: date, step: int) -> list[tuple[date, date]]:
    """Fixed-anchored [from, to) windows covering start..end, newest first."""
    first = ANCHOR + timedelta(days=((start - ANCHOR).days // step) * step)
    out = []
    cursor = first
    while cursor <= end:
        out.append((cursor, cursor + timedelta(days=step)))
        cursor += timedelta(days=step)
    return list(reversed(out))


def _beyond_range(exc: DhanError) -> bool:
    """A refusal that means "no data that far back", not a broken request."""
    return exc.status == 400 or exc.code in {"DH-905", "DH-907"}


class LowDiskSpace(RuntimeError):
    """The history file's drive is (nearly) full: stopped, resumable later."""


def free_bytes(folder) -> int:
    """Free space on the drive holding ``folder``."""
    return shutil.disk_usage(folder).free


def _low_space_message(store: HistoryStore, free: float | None = None) -> str:
    left = "no space" if free is None else f"only {free / 1e9:.1f} GB"
    return (
        f"{left} left on the drive holding {store.path} - stopped so the website keeps room to "
        "save news. Free some space or move the history file to a bigger drive (docs/COMMANDS.txt, "
        "section N), then run this again: it continues where it stopped."
    )


@dataclass(slots=True)
class Progress:
    done: int = 0
    skipped: int = 0
    empty: int = 0
    unavailable: int = 0
    failed: int = 0
    rows: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fetched": self.done, "already_had": self.skipped, "empty": self.empty,
            "older_than_dhan_keeps": self.unavailable, "failed": self.failed,
            "rows": self.rows, "errors": self.errors[:10],
        }


async def download(
    store: HistoryStore,
    *,
    today: date | None = None,
    option_since: dict[str, date] | None = None,
    intraday_since: date | None = None,
    option_months: int | None = None,
    intraday_years: int | None = None,
    daily_since: date = date(2010, 1, 1),
    client: DhanClient | None = None,
    report: Callable[[str], None] | None = None,
    stop_after_failures: int = 25,
    keep_free_gb: float = 2.0,
) -> Progress:
    """Fetch everything not yet stored. Safe to run again at any time.

    ``option_months`` / ``intraday_years`` override the start dates with "this
    far back from today" (used by tests and quick top-ups). Raises
    ``LowDiskSpace`` once less than ``keep_free_gb`` is free on the history
    file's drive.
    """
    today = today or date.today()
    since = dict(OPTION_SINCE if option_since is None else option_since)
    if option_months is not None:
        since = {key: today - timedelta(days=31 * option_months) for key in since}
    intraday_from = intraday_since or INTRADAY_SINCE
    if intraday_years is not None:
        intraday_from = today - timedelta(days=365 * intraday_years)

    progress = Progress()
    say = report or (lambda message: logger.info("dhan history: %s", message))
    series_with_data: set[str] = set()
    series_exhausted: set[str] = set()

    async def run(task: str, partial: bool, fetch: Callable[[], Any], series: str | None = None) -> None:
        if series and series in series_exhausted:
            return
        if not partial and store.task_done(task):
            progress.skipped += 1
            if series:
                series_with_data.add(series)
            return
        free = free_bytes(store.path.parent)
        if free < keep_free_gb * 1e9:
            raise LowDiskSpace(_low_space_message(store, free))
        try:
            rows = await fetch()
        except sqlite3.OperationalError as exc:
            if "full" in str(exc).lower():
                raise LowDiskSpace(_low_space_message(store)) from exc
            raise
        except DhanError as exc:
            if exc.token_problem or exc.code == "DH-902":
                store.mark_task(task, "failed", error=str(exc))
                raise
            if series and series in series_with_data and _beyond_range(exc):
                progress.unavailable += 1
                store.mark_task(task, "unavailable", error=str(exc))
                series_exhausted.add(series)
                say(f"{series}: Dhan has nothing older than {task.rsplit('|', 1)[-1]} - stopping that series there")
                return
            progress.failed += 1
            progress.errors.append(f"{task}: {exc}")
            store.mark_task(task, "failed", error=str(exc))
            if progress.failed >= stop_after_failures:
                raise
            return
        progress.rows += rows
        if rows:
            progress.done += 1
            if series:
                series_with_data.add(series)
        else:
            progress.empty += 1
        # The chunk that includes today is still growing: never "done".
        store.mark_task(task, "partial" if partial else ("done" if rows else "empty"), rows=rows)
        total = progress.done + progress.empty
        if total and total % 50 == 0:
            say(f"{total} chunks fetched, {progress.rows:,} data points so far")

    dhan = client or DhanClient()
    await dhan.__aenter__()
    try:
        # 1. Index daily candles, one year per request.
        for symbol in INDEX_SYMBOLS:
            meta = INDICES[symbol]
            for year in range(daily_since.year, today.year + 1):
                start, end = date(year, 1, 1), min(date(year + 1, 1, 1), today + timedelta(days=1))
                partial = end > today

                async def fetch_daily(symbol=symbol, meta=meta, start=start, end=end) -> int:
                    data = await dhan.post("/charts/historical", {
                        "securityId": str(meta["id"]), "exchangeSegment": meta["segment"],
                        "instrument": "INDEX", "expiryCode": 0, "oi": False,
                        "fromDate": start.isoformat(), "toDate": end.isoformat(),
                    })
                    return store.put_candles(symbol, "1d", data or {})

                await run(f"daily|{symbol}|{year}", partial, fetch_daily)
        say(f"index daily candles done ({progress.rows:,} rows)")

        # 2. Past option prices, newest month first, each series from its own start.
        # An underlying Dhan's documentation does not name (MCX crude) is tried
        # with one request first, and left out with Dhan's answer if refused.
        for underlying in [u for u in since if OPTION_UNDERLYINGS[u].get("probe")]:
            meta = OPTION_UNDERLYINGS[underlying]
            flag = next(f for u, f in OPTION_SERIES if u == underlying)
            try:
                data = await dhan.post("/charts/rollingoption", {
                    "exchangeSegment": meta["segment"], "interval": "1", "securityId": meta["id"],
                    "instrument": meta["instrument"], "expiryFlag": flag, "expiryCode": 1, "strike": "ATM",
                    "drvOptionType": "CALL", "requiredData": OPTION_DATA,
                    "fromDate": (today - timedelta(days=OPTION_STEP_DAYS)).isoformat(),
                    "toDate": (today + timedelta(days=1)).isoformat(),
                })
                found = bool((((data or {}).get("data") or {}).get("ce") or {}).get("timestamp"))
                answer = "" if found else "Dhan returned no prices for the last four weeks"
            except DhanError as exc:
                if exc.token_problem or exc.code == "DH-902":
                    raise
                answer = f"Dhan refused it: {exc}"
            if answer:
                since.pop(underlying)
                store.mark_task(f"probe|{underlying}", "unavailable", error=answer)
                say(f"{underlying}: no expired options from Dhan ({answer}) - left out")
            else:
                store.mark_task(f"probe|{underlying}", "done", rows=1)
                say(f"{underlying}: Dhan gives expired options - downloading from {since[underlying]}")
        if since:
            for chunk_from, chunk_to in windows(min(since.values()), today, OPTION_STEP_DAYS):
                partial = chunk_to > today
                for underlying, flag in OPTION_SERIES:
                    start = since.get(underlying)
                    if start is None or chunk_to <= start:
                        continue
                    meta = OPTION_UNDERLYINGS[underlying]
                    series = f"{underlying} {flag}"
                    for offset in meta["offsets"]:
                        for option_type, dhan_type, key in (("CE", "CALL", "ce"), ("PE", "PUT", "pe")):

                            async def fetch_options(meta=meta, underlying=underlying, flag=flag, offset=offset,
                                                    option_type=option_type, dhan_type=dhan_type, key=key,
                                                    chunk_from=chunk_from, chunk_to=chunk_to) -> int:
                                data = await dhan.post("/charts/rollingoption", {
                                    "exchangeSegment": meta["segment"], "interval": "1",
                                    "securityId": meta["id"], "instrument": meta["instrument"],
                                    "expiryFlag": flag, "expiryCode": 1, "strike": strike_label(offset),
                                    "drvOptionType": dhan_type, "requiredData": OPTION_DATA,
                                    "fromDate": chunk_from.isoformat(), "toDate": chunk_to.isoformat(),
                                })
                                found = ((data or {}).get("data") or {}).get(key) or {}
                                return store.put_option_series(
                                    underlying=underlying, expiry_flag=flag, expiry_code=1, offset=offset,
                                    option_type=option_type, interval="1m", series=found,
                                )

                            await run(
                                f"opt|{underlying}|{flag}|1|{offset:+d}|{option_type}|1m|{chunk_from}",
                                partial, fetch_options, series=series,
                            )
                say(f"options back to {chunk_from} done ({progress.rows:,} data points so far)")

        # 3. Index 1-minute candles, newest first.
        for chunk_from, chunk_to in windows(intraday_from, today, INTRADAY_STEP_DAYS):
            partial = chunk_to > today
            for symbol in INDEX_SYMBOLS:
                meta = INDICES[symbol]

                async def fetch_intraday(symbol=symbol, meta=meta, chunk_from=chunk_from, chunk_to=chunk_to) -> int:
                    data = await dhan.post("/charts/intraday", {
                        "securityId": str(meta["id"]), "exchangeSegment": meta["segment"],
                        "instrument": "INDEX", "interval": "1", "oi": False,
                        "fromDate": f"{chunk_from.isoformat()} 00:00:00",
                        "toDate": f"{chunk_to.isoformat()} 00:00:00",
                    })
                    return store.put_candles(symbol, "1m", data or {})

                await run(f"intraday|{symbol}|1m|{chunk_from}", partial, fetch_intraday, series=f"{symbol} 1m")
        say(f"index minute candles done ({progress.rows:,} data points in all)")
    finally:
        await dhan.__aexit__(None, None, None)
    return progress


__all__ = [
    "download", "windows", "strike_label", "OPTION_SERIES", "OPTION_SINCE", "OPTION_UNDERLYINGS", "INDEX_SYMBOLS",
    "Progress", "LowDiskSpace", "probe_answer",
]
