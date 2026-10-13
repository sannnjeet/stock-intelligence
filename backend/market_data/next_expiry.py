"""Expiry days' next-expiry option prices, for STBT trades on an expiry day - and, for a
backtest leg in the next weekly expiry (StockMock's per-leg "Next Weekly"), every day's
(``download(all_days=True, flags=("WEEK",))``: ``run.py --next-week-history``).

The expired-options history is the nearest expiry's (``expiryCode`` 1 in
Dhan's rolling-option API - the stored data shows it: its expiry-day straddle
decays to its intrinsic value). A position sold at 15:15 on an expiry day and
bought back the next morning is in the *next* expiry, whose prices that day
the history does not have. This fetches them - ``expiryCode`` 2 - for the
expiry days only (StockMock's "consider next week for STBT on expiry day"),
stored as expiry code 2 beside the history; the next morning the history's
own code 1 is that same contract.

Dhan's Annexure numbers expiry codes 0 / 1 / 2 as current / next / far for its
other APIs, so before anything is stored the answer is checked against the
data: the contract Dhan gives as code 2 on an expiry day must be the one the
history holds as code 1 the next trading day - their ATM straddles at the
expiry day's close and the next morning's open within 25% of each other (the
expiry after it would be about 40% dearer: a week more of time value). If it
is refused or different, nothing is downloaded and the answer is recorded
(``probe|next|<underlying>|<series>`` in the fetch log) and shown.

Fetched strike by strike for the expiry days still lacking them, in the same
fixed 28-day pieces as the history: a stopped run resumes, a strike whose
request failed is asked for again next time, and one Dhan answered with
nothing is recorded and not asked again. Part of ``run.py --dhan-history``
and the daily top-up, or alone with ``run.py --next-expiry-history``.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any, Callable

from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_history import (
    OPTION_DATA,
    OPTION_SERIES,
    OPTION_STEP_DAYS,
    OPTION_UNDERLYINGS,
    LowDiskSpace,
    _low_space_message,
    free_bytes,
    probe_answer,
    strike_label,
    windows,
)
from backend.market_data.history_store import HistoryStore, ist_day
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

CODE = 2
#: The same contract overnight: its ATM straddle at the close over the next morning's open.
SAME_CONTRACT = (0.8, 1.25)
TYPES = (("CE", "CALL", "ce"), ("PE", "PUT", "pe"))


def check_task(underlying: str, flag: str) -> str:
    return f"probe|next|{underlying}|{flag}"


def check_answer(store: HistoryStore, underlying: str, flag: str) -> dict[str, Any] | None:
    """The recorded check of Dhan's next-expiry prices: {status, said}, or None if not made yet."""
    rows = store.query("SELECT status, error FROM fetch_log WHERE task = ?", [check_task(underlying, flag)])
    return {"status": rows[0]["status"], "said": rows[0]["error"]} if rows else None


def expiry_days(store: HistoryStore, underlying: str, flag: str, calendar=None) -> list[date]:
    """The stored history's expiry days: where it really rolled to the next expiry
    (the backtest's own expiry dates - holiday- and Diwali-moved ones included)."""
    from backend.backtest.engine import _expiry, stored_calendar

    days = [date.fromisoformat(d) for d in store.option_days_available(underlying, flag)]
    if not days:
        return []
    trading = stored_calendar(store, underlying, calendar)
    return [d for d in days if _expiry(underlying, flag, d, trading) == d]


def _empty_task(underlying: str, flag: str, day: date, offset: int, kind: str) -> str:
    return f"next|{underlying}|{flag}|{day.isoformat()}|{offset:+d}|{kind}"


def _missing(store: HistoryStore, underlying: str, flag: str, days: list[date]) -> dict[date, set[tuple[int, str]]]:
    """Each expiry day's strikes (offset, CE / PE) still without next-expiry prices -
    neither stored nor answered empty by Dhan before - so a strike whose request
    failed is asked for again, and one Dhan has nothing for is not asked forever."""
    wanted = {(offset, kind) for offset in OPTION_UNDERLYINGS[underlying]["offsets"] for kind, _, _ in TYPES}
    have: dict[str, set[tuple[int, str]]] = {}
    for row in store.query("SELECT day, offset, option_type FROM option_days WHERE underlying = ? AND expiry_flag = ? "
                           "AND expiry_code = ? AND interval = '1m'", [underlying, flag, CODE]):
        have.setdefault(row["day"], set()).add((int(row["offset"]), row["option_type"]))
    for row in store.query("SELECT task FROM fetch_log WHERE task LIKE ? AND status = 'empty'",
                           [f"next|{underlying}|{flag}|%|%|%"]):
        _, _, _, day, offset, kind = row["task"].split("|")
        have.setdefault(day, set()).add((int(offset), kind))
    out = {}
    for day in days:
        left = wanted - have.get(day.isoformat(), set())
        if left:
            out[day] = left
    return out


def _edge(series: dict[str, Any], day: date, *, last: bool) -> float | None:
    """A series' last close on ``day`` (or, ``last=False``, its first open)."""
    stamps = series.get("timestamp") or []
    picked = None
    for i, ts in enumerate(stamps):
        if ts is None or ist_day(ts) != day.isoformat():
            continue
        values = series.get("close" if last else "open") or []
        value = values[i] if i < len(values) else None
        if value is None and not last:
            closes = series.get("close") or []
            value = closes[i] if i < len(closes) else None
        if value is not None:
            picked = float(value)
            if not last:
                return picked
    return picked


def _straddle(by_type: dict[str, dict[str, Any]], day: date, *, last: bool) -> float | None:
    legs = [_edge(by_type.get(kind) or {}, day, last=last) for kind in ("CE", "PE")]
    return None if None in legs else sum(legs)


async def _fetch(dhan: DhanClient, underlying: str, flag: str, offset: int, dhan_type: str, key: str,
                 first: date, last: date) -> dict[str, Any]:
    meta = OPTION_UNDERLYINGS[underlying]
    data = await dhan.post("/charts/rollingoption", {
        "exchangeSegment": meta["segment"], "interval": "1", "securityId": meta["id"],
        "instrument": meta["instrument"], "expiryFlag": flag, "expiryCode": CODE, "strike": strike_label(offset),
        "drvOptionType": dhan_type, "requiredData": OPTION_DATA,
        "fromDate": first.isoformat(), "toDate": (last + timedelta(days=1)).isoformat(),
    })
    return ((data or {}).get("data") or {}).get(key) or {}


async def check(store: HistoryStore, dhan: DhanClient, underlying: str, flag: str, day: date,
                next_day: date) -> tuple[bool, str]:
    """Is Dhan's expiry code 2 on the expiry day ``day`` the contract the history has on ``next_day``?"""
    given = {kind: await _fetch(dhan, underlying, flag, 0, dhan_type, key, day, day) for kind, dhan_type, key in TYPES}
    evening = _straddle(given, day, last=True)
    if evening is None:
        return False, f"Dhan gave no next-expiry (expiryCode 2) prices for {day}"
    stored = store.option_day(underlying=underlying, expiry_flag=flag, expiry_code=1, day=next_day.isoformat())
    morning = _straddle({kind: stored.get((0, kind)) or {} for kind in ("CE", "PE")}, next_day, last=False)
    expiring_today = store.option_day(underlying=underlying, expiry_flag=flag, expiry_code=1, day=day.isoformat())
    expiring = _straddle({kind: expiring_today.get((0, kind)) or {} for kind in ("CE", "PE")}, day, last=True)
    if morning is None or morning <= 0:
        return False, f"no stored prices for {next_day} to compare with"
    ratio = evening / morning
    numbers = (f"ATM straddle {evening:.2f} at the close of {day}, {morning:.2f} at the open of {next_day}"
               + (f" (the expiring one: {expiring:.2f})" if expiring is not None else ""))
    if SAME_CONTRACT[0] <= ratio <= SAME_CONTRACT[1]:
        return True, f"checked: {numbers}"
    return False, f"expiryCode 2 is not the contract the history has the next day - {numbers}"


async def download(
    store: HistoryStore, *, client: DhanClient | None = None, report: Callable[[str], None] | None = None,
    since: date | None = None, today: date | None = None, recheck: bool = False, calendar=None,
    keep_free_gb: float = 2.0, stop_after_failures: int = 25, all_days: bool = False,
    flags: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Fetch the next expiry's prices for every stored expiry day that lacks them - or, with
    ``all_days``, for every stored day (a backtest leg in the next weekly expiry: StockMock's
    per-leg "Next Weekly"); ``flags`` limits it to those series ("WEEK").

    ``since`` limits it to days from then (the daily top-up's recent ones); ``recheck``
    repeats a check that found Dhan's answer wrong. The check is made on an expiry day either way."""
    today = today or date.today()
    say = report or (lambda message: logger.info("next-expiry prices: %s", message))
    out: dict[str, Any] = {}
    failures = 0
    dhan = client or DhanClient()
    await dhan.__aenter__()
    try:
        for underlying, flag in OPTION_SERIES:
            if flags is not None and flag not in flags:
                continue
            series = f"{underlying} {flag}"
            if probe_answer(store, underlying):
                continue  # Dhan gives no expired options for it at all
            stored = store.option_days_available(underlying, flag)
            on_expiry = expiry_days(store, underlying, flag, calendar)
            days = [date.fromisoformat(d) for d in stored] if all_days else on_expiry
            if since is not None:
                days = [d for d in days if d >= since]
            report_for = out[series] = {"days" if all_days else "expiry_days": len(days), "fetched": 0, "already_had": 0,
                                        "empty": 0, "failed": 0, "rows": 0, "check": None}
            if not days:
                continue
            answer = check_answer(store, underlying, flag)
            if answer is None or (answer["status"] != "done" and recheck):
                later = {d: stored[stored.index(d.isoformat()) + 1] for d in on_expiry
                         if stored.index(d.isoformat()) + 1 < len(stored)}
                if not later:
                    report_for["check"] = "no expiry day with its next day stored yet"
                    continue
                day = max(later)
                ok, said = await check(store, dhan, underlying, flag, day, date.fromisoformat(later[day]))
                store.mark_task(check_task(underlying, flag), "done" if ok else "unavailable", rows=int(ok), error=said)
                answer = {"status": "done" if ok else "unavailable", "said": said}
                say(f"{series}: {said}")
            report_for["check"] = answer["said"]
            if answer["status"] != "done":
                say(f"{series}: not downloaded - {answer['said']}")
                continue
            # What is asked for is each expiry day's strikes still without these prices: a
            # day whose date was corrected (a Diwali-moved expiry), or a strike whose
            # request failed before, is fetched; the rest is not asked again.
            missing = _missing(store, underlying, flag, days)
            report_for["already_had"] = len(days) - len(missing)
            for chunk_from, chunk_to in windows(min(days), max(days), OPTION_STEP_DAYS):
                inside = sorted(d for d in missing if chunk_from <= d < chunk_to)
                if not inside:
                    continue
                pairs = sorted({pair for d in inside for pair in missing[d]}, key=lambda p: (p[0], p[1]))
                for offset, kind in pairs:
                    dhan_type, key = next((t, k) for name, t, k in TYPES if name == kind)
                    lacking = [d for d in inside if (offset, kind) in missing[d]]
                    free = free_bytes(store.path.parent)
                    if free < keep_free_gb * 1e9:
                        raise LowDiskSpace(_low_space_message(store, free))
                    try:
                        found = await _fetch(dhan, underlying, flag, offset, dhan_type, key, lacking[0], lacking[-1])
                    except DhanError as exc:
                        if exc.token_problem or exc.code == "DH-902":
                            raise
                        failures += 1
                        report_for["failed"] += 1
                        if failures >= stop_after_failures:
                            raise
                        continue  # asked for again next time
                    # Only the days lacking this strike: the history's own code 1 serves the rest.
                    wanted = {d.isoformat() for d in lacking}
                    keep = [i for i, ts in enumerate(found.get("timestamp") or []) if ts is not None and ist_day(ts) in wanted]
                    kept = {name: [values[i] if i < len(values) else None for i in keep]
                            for name, values in found.items() if isinstance(values, list)}
                    try:
                        rows = store.put_option_series(underlying=underlying, expiry_flag=flag, expiry_code=CODE,
                                                       offset=offset, option_type=kind, interval="1m", series=kept)
                    except sqlite3.OperationalError as exc:
                        if "full" in str(exc).lower():
                            raise LowDiskSpace(_low_space_message(store)) from exc
                        raise
                    report_for["rows"] += rows
                    report_for["fetched" if rows else "empty"] += 1
                    # A day Dhan answered with nothing for this strike: not asked again (a past day).
                    got = {ist_day(found["timestamp"][i]) for i in keep}
                    for day in lacking:
                        if day.isoformat() not in got and day < today:
                            store.mark_task(_empty_task(underlying, flag, day, offset, kind), "empty")
                say(f"{series}: next-expiry prices for the expiry days from {chunk_from} done")
    finally:
        await dhan.__aexit__(None, None, None)
    return out


def coverage(store: HistoryStore, underlying: str, flag: str, calendar=None) -> dict[str, Any]:
    """How many of the stored expiry days have their next expiry's prices, how many of all
    the stored days (a leg in the next weekly needs them every day), and the check's answer."""
    days = {d.isoformat() for d in expiry_days(store, underlying, flag, calendar)}
    every = store.option_days_available(underlying, flag, expiry_code=CODE)
    have = [d for d in every if d in days]
    answer = check_answer(store, underlying, flag)
    return {"expiry_days": len(days), "stored": len(have), "first": have[0] if have else None,
            "last": have[-1] if have else None, "check": answer,
            "all_days": len(store.option_days_available(underlying, flag)), "all_days_stored": len(every)}


__all__ = ["CODE", "check", "check_answer", "coverage", "download", "expiry_days"]
