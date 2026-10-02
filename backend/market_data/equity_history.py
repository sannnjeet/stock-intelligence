"""1-minute candles of NSE stocks and ETFs, fetched on demand for Backtest.

The ETF and Stocks backtests replay rules on a symbol's own price. Its
minutes come from Dhan (``/charts/intraday``, market data only - the same
allowlisted client as everything else), up to the last 5 years Dhan keeps,
in 85-day pieces anchored like the index history so a repeated run asks for
the same pieces. Each piece is recorded in the history file's fetch log:
only what is missing is asked for again (the piece holding today always
is, as it is still growing). Stored as candles of ``NSE:<SYMBOL>``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable

from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_history import ANCHOR, INTRADAY_STEP_DAYS, _beyond_range, windows
from backend.market_data.history_store import HistoryStore

#: Dhan keeps about this many years of 1-minute candles.
KEEPS_YEARS = 5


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
    dhan = client or DhanClient()
    await dhan.__aenter__()
    try:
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
    finally:
        await dhan.__aexit__(None, None, None)
    return out


__all__ = ["ensure_minutes", "equity_key", "Fetched", "KEEPS_YEARS"]
