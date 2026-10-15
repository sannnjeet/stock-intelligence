"""1-second prices to settle a minute that reached both a stop-loss and a target.

A 1-minute candle says the price touched both levels in that minute, not which
first. With the backtest setting "1-second prices" (``Spec.inside_minute``
"seconds") the engine asks :class:`Resolver`, which looks for that option's
prices inside that minute:

* the tick recorder's own (``data/ticks.db``, next to ``market_history.db``),
  from the day it started - every update of the contracts it follows;
* 1-second candles fetched from ICICI Breeze for just those minutes
  (:func:`fetch`, kept in ``second_prices``);
* whole days at 1 second downloaded from Breeze ahead of time (``second_days``,
  ``backend/market_data/breeze_backfill.py``).

Without either, the candle's shape decides (the level nearer the minute's open
first) and the minute is listed so it can be fetched. Only these minutes are ever
asked for - a few hundred or thousand, not years of ticks.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Any, Callable

from backend.market_data.history_store import IST, HistoryStore, ist_day

#: Breeze's names for the underlyings it has options of.
BREEZE_CODES = {"NIFTY": ("NIFTY", "NFO"), "SENSEX": ("BSESEN", "BFO")}
#: Kept under Breeze's limits (100 a minute, 5,000 a day) - with the backfill, together.
PER_MINUTE = 85
PER_DAY = 4500


def walk(path: list[tuple[float, float, float]], sl: float, target: float, buying: bool) -> str | None:
    """Which level the prices reached first: "sl", "tp" or None. ``path`` is (open, high, low) a second
    (or a tick, all three the same); a second reaching both is decided by its open."""
    for opened, high, low in path:
        hit_sl = low <= sl if buying else high >= sl
        hit_tp = high >= target if buying else low <= target
        if hit_sl and hit_tp:
            return "sl" if abs(opened - sl) <= abs(opened - target) else "tp"
        if hit_sl:
            return "sl"
        if hit_tp:
            return "tp"
    return None


def _tick_store(store: HistoryStore):
    from backend.market_data.tick_recorder import TickStore

    file = store.path.parent / "ticks.db"
    return TickStore(file) if file.exists() else None


class Resolver:
    """The engine's question: which of ``sl`` and ``target`` did this leg's option reach first in the
    minute starting at ``ts``? (``"sl"`` / ``"tp"``, and where that came from) or (None, None)."""

    def __init__(self, store: HistoryStore, underlying: str) -> None:
        self.store = store
        self.underlying = underlying
        self.ticks = _tick_store(store)
        self._day_ticks: dict[tuple[str, str], list[tuple]] = {}
        self._second_days: dict[tuple[str, float, str, str], list[list[Any]] | None] = {}

    def __call__(self, state: Any, ts: int, sl: float, target: float, buying: bool,
                 expiry: date | None) -> tuple[str | None, str | None]:
        if expiry is None or state.strike is None:
            return None, None
        option_type = state.spec.option_type
        kept = self.store.second_minute(underlying=self.underlying, expiry=expiry.isoformat(), strike=state.strike,
                                        option_type=option_type, minute=ts)
        if kept and kept[1]:
            first = walk([(row[1], row[2], row[3]) for row in sorted(kept[1])], sl, target, buying)
            if first:
                return first, f"1-second prices ({kept[0]})"
        path = self._whole_day(option_type, state.strike, expiry, ts)
        if path:
            first = walk(path, sl, target, buying)
            if first:
                return first, "1-second prices (Breeze)"
        path = self._recorded(option_type, state.strike, expiry, ts)
        if path:
            first = walk(path, sl, target, buying)
            if first:
                return first, "1-second prices (recorded ticks)"
        return None, None

    def _whole_day(self, option_type: str, strike: float, expiry: date, ts: int) -> list[tuple[float, float, float]]:
        """The minute's seconds from the option's whole day kept at 1 second (the backfill), if it is."""
        day = ist_day(ts)
        key = (expiry.isoformat(), float(strike), option_type, day)
        if key not in self._second_days:
            if len(self._second_days) > 200:
                self._second_days.clear()
            kept = self.store.second_day(underlying=self.underlying, expiry=key[0], strike=key[1], option_type=key[2],
                                         day=day)
            self._second_days[key] = kept[1] if kept else None
        rows = self._second_days[key]
        if not rows:
            return []
        midnight = int(datetime.fromisoformat(day).replace(tzinfo=IST).timestamp())
        start, end = ts - midnight, ts - midnight + 60
        return [(row[1], row[2], row[3]) for row in rows if start <= row[0] < end]

    def _recorded(self, option_type: str, strike: float, expiry: date, ts: int) -> list[tuple[float, float, float]]:
        if self.ticks is None:
            return []
        match = [c for c in self.ticks.contracts(self.underlying, ist_day(ts))
                 if c["kind"] == option_type and c["expiry"] == expiry.isoformat() and c["strike"] == float(strike)]
        if not match:
            return []
        key = (match[0]["key"], ist_day(ts))
        if key not in self._day_ticks:
            if len(self._day_ticks) > 50:
                self._day_ticks.clear()
            self._day_ticks[key] = self.ticks.read(*key)
        start, end = ts * 1000, (ts + 60) * 1000
        return [(row[1], row[1], row[1]) for row in self._day_ticks[key] if start <= row[0] < end and row[1] is not None]


def missing(store: HistoryStore, minutes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The minutes not kept yet (and of an underlying Breeze has), each once."""
    out, seen = [], set()
    for m in minutes:
        key = (m["underlying"], m["expiry"], float(m["strike"]), m["type"], int(m["minute"]))
        if key in seen or m["underlying"] not in BREEZE_CODES:
            continue
        seen.add(key)
        if store.second_minute(underlying=key[0], expiry=key[1], strike=key[2], option_type=key[3], minute=key[4]) is None:
            out.append(m)
    return out


async def fetch(store: HistoryStore, minutes: list[dict[str, Any]], *,
                progress: Callable[[int, int], bool] | None = None,
                sleep: Callable[[float], Any] = asyncio.sleep) -> dict[str, Any]:
    """Each minute's 1-second prices from Breeze into ``second_prices`` (an empty list when Breeze had
    none). Stops at :data:`PER_DAY` requests; paced at :data:`PER_MINUTE` a minute."""
    import httpx

    from backend.market_data import breeze_client

    api_key, session = breeze_client.keys()
    if not api_key or not session:
        raise breeze_client.BreezeError("ICICI_BREEZE_API_KEY and today's ICICI_BREEZE_SESSION are needed in .env")
    todo = missing(store, minutes)
    report = {"asked": 0, "with_prices": 0, "without": 0, "left": 0, "errors": []}
    async with httpx.AsyncClient(timeout=60) as client:
        token = await breeze_client.session_token(client, api_key, session)
        for n, m in enumerate(todo):
            if report["asked"] >= PER_DAY or breeze_client.used_today(store) >= PER_DAY:
                # Today's requests (this and the backfill's together) are used: the rest tomorrow.
                report["left"] = len(todo) - n
                break
            if progress is not None and progress(n, len(todo)):
                report["left"] = len(todo) - n
                break
            code, exchange = BREEZE_CODES[m["underlying"]]
            start = datetime.fromtimestamp(int(m["minute"]), IST).replace(tzinfo=None)
            await breeze_client.wait_turn(sleep)
            breeze_client.spend(store)
            try:
                rows = await breeze_client.option_seconds(
                    client, api_key, token, stock_code=code, exchange=exchange, expiry=date.fromisoformat(m["expiry"]),
                    right="call" if m["type"] == "CE" else "put", strike=float(m["strike"]),
                    start=start, end=start + timedelta(seconds=59))
            except breeze_client.BreezeError as exc:
                if "no data" not in str(exc).lower():
                    # Not "nothing for that minute" (a limit, a lapsed session, the network): stop, keep the rest.
                    report["errors"].append(str(exc))
                    report["left"] = len(todo) - n
                    break
                rows = []
            report["asked"] += 1
            seconds = []
            for row in rows:
                try:
                    stamp = datetime.strptime(str(row.get("datetime"))[:19], "%Y-%m-%d %H:%M:%S")
                    seconds.append([stamp.second, float(row["open"]), float(row["high"]), float(row["low"]),
                                    float(row["close"])])
                except (TypeError, ValueError, KeyError):
                    continue
            store.put_second_minute(underlying=m["underlying"], expiry=m["expiry"], strike=float(m["strike"]),
                                    option_type=m["type"], minute=int(m["minute"]), source="Breeze", rows=seconds)
            report["with_prices" if seconds else "without"] += 1
    if progress is not None:
        progress(len(todo), len(todo))
    return report


__all__ = ["BREEZE_CODES", "PER_DAY", "PER_MINUTE", "Resolver", "fetch", "missing", "walk"]
