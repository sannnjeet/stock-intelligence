"""Today's session, live, for the views built from closing prices.

The Market tab's Overview reads NSE's end-of-day file (loaded about 19:00) and its
Analysis the stored daily index candles (added by the 16:05 history top-up), so
during the day both stop at yesterday. From the open (09:15 IST) on a trading day
until today's closes are stored, they add a provisional *today* built from live
quotes - Dhan, else Upstox (``backend/market_data/live.py``) - labelled as live with
its time; once the stored closes arrive, those replace it.

* :func:`today_live` - is there a live "today" to add?
* :func:`index_candles` - today's open / high / low / last for the indices.
* :func:`equity_quotes` - every stock's live quote, kept a minute (a few thousand
  stocks are several requests, so everyone watching shares one round a minute).
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, Iterable

from backend.market_data import live
from backend.market_data.dhan_instruments import INDICES, instruments
from backend.market_data.history_store import IST
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

OPEN = time(9, 15)
#: How long every stock's live quotes are kept.
EQUITY_TTL = 60.0


def now_ist(now: datetime | None = None) -> datetime:
    return (now or datetime.now(IST)).astimezone(IST)


def today_live(stored_last: str | None, *, now: datetime | None = None, calendar: Any = None) -> date | None:
    """Today, when a live "today" belongs in a view whose stored data ends at ``stored_last``:
    a trading day, past the open, a live source set up, and nothing stored for today yet."""
    if not live.configured():
        return None
    moment = now_ist(now)
    day = moment.date()
    if moment.time() < OPEN or (stored_last and stored_last >= day.isoformat()):
        return None
    if calendar is None:
        try:
            from backend.market_calendar.trading_calendar import get_calendar

            calendar = get_calendar()
        except Exception:  # noqa: BLE001 - weekends are still known without it
            calendar = None
    if calendar is not None:
        try:
            return day if calendar.is_trading_day(day) else None
        except Exception:  # noqa: BLE001 - a year the calendar does not hold: weekdays
            pass
    return day if day.weekday() < 5 else None


def as_of(moment: datetime | None = None) -> str:
    return now_ist(moment).strftime("%H:%M")


async def index_candles(symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Today's candle so far for each index: {symbol: {open, high, low, close, prev_close, source}}."""
    wanted = {INDICES[s]["id"]: s for s in symbols if s in INDICES}
    quotes = await live.quotes("IDX_I", list(wanted), full=True)
    out: dict[str, dict[str, Any]] = {}
    for security_id, quote in quotes.items():
        view = live.quote_view(quote)
        if view.get("last") is None or security_id not in wanted:
            continue
        out[wanted[security_id]] = {
            "open": view.get("open") or view["last"], "high": view.get("high") or view["last"],
            "low": view.get("low") or view["last"], "close": view["last"], "prev_close": view.get("prev_close"),
            "source": view["source"],
        }
    return out


async def equity_quotes(members: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Live quote views by our security id, for ``members`` ({id, symbol, isin}); kept a minute."""
    listed = await instruments()
    dhan_ids: dict[int, int] = {}
    for member in members:
        dhan_id = listed.equity_id(member.get("symbol"), member.get("isin"))
        if dhan_id is not None:
            dhan_ids[dhan_id] = int(member["id"])
    if not dhan_ids:
        return {}

    async def produce() -> dict[int, dict[str, Any]]:
        quotes = await live.quotes("NSE_EQ", list(dhan_ids), full=True)
        return {dhan_ids[d]: live.quote_view(q) for d, q in quotes.items() if d in dhan_ids}

    key = f"session|NSE_EQ|{len(dhan_ids)}|{min(dhan_ids)}|{max(dhan_ids)}"
    return await live.cache.get(key, EQUITY_TTL, produce)


__all__ = ["EQUITY_TTL", "OPEN", "as_of", "equity_quotes", "index_candles", "today_live"]
