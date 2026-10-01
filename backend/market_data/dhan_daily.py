"""What is stored automatically while a Dhan token is set.

* **After the close** - the day's minute option prices (ATM-10..+10) and index
  candles: the same pieces as ``run.py --dhan-history``, which by then has
  only the newest ones to fetch.
* **Every few minutes in market hours** - the full option chain (every
  strike's price, OI and its change, volume, IV, Greeks, bid/ask) of NIFTY,
  BANK NIFTY and SENSEX for their nearest expiry, which the history download
  does not keep.

Both read only market data (the Dhan client refuses account endpoints) and
write only ``market_history.db``. Without a token both do nothing and say so.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.market_data import dhan_client
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_history import download
from backend.market_data.history_store import IST, HistoryStore, history_store
from backend.options import chain

SNAPSHOT_UNDERLYINGS = ("NIFTY", "BANKNIFTY", "SENSEX")
NOT_SET_UP = "Dhan is not set up (no token in .env) - nothing to store"


async def topup(store: HistoryStore | None = None, *, client=None) -> dict[str, Any]:
    """Fetch whatever history is not stored yet (after the close: today's)."""
    if not dhan_client.configured():
        return {"skipped": NOT_SET_UP}
    progress = await download(store or history_store(), client=client)
    return progress.to_dict()


async def snapshot(store: HistoryStore | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Store one full chain per underlying (nearest expiry), stamped to the minute.

    A rejected token or an ended plan stops the round (every request would
    fail the same way); any other problem skips that underlying only.
    """
    if not dhan_client.configured():
        return {"skipped": NOT_SET_UP}
    store = store or history_store()
    moment = (now or datetime.now(IST)).astimezone(IST).replace(second=0, microsecond=0)
    today = moment.date().isoformat()
    stored: list[dict[str, Any]] = []
    errors: list[str] = []
    for underlying in SNAPSHOT_UNDERLYINGS:
        try:
            upcoming = [day for day in await chain.expiries(underlying) if day >= today]
            if not upcoming:
                errors.append(f"{underlying}: Dhan listed no expiry from today on")
                continue
            live = await chain.live_chain(underlying, upcoming[0])
        except DhanError as exc:
            if exc.token_problem or exc.code == "DH-902":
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


__all__ = ["SNAPSHOT_UNDERLYINGS", "snapshot", "topup", "NOT_SET_UP"]
