"""Which days the stored option history really rolled to the next expiry.

The history holds each day's nearest expiry. On its expiry day that
contract's ATM straddle closes near its intrinsic value (NIFTY's at about 16
points), and the next morning the history is the next expiry's - a straddle
many times larger. So every roll shows in the data: the next day's opening
ATM straddle over this day's closing one jumps well above 1 (on other days
it stays near 1).

:func:`check` compares those observed rolls with the expiry dates the rules
give (``expiry_for``), for ``run.py --expiry-check``: an estimated expiry
with no roll, or a roll on a day not estimated, means the rule is wrong for
that day - as MCX crude oil's 19th-based one was. Backtests use the observed
rolls themselves where the history is stored (``engine.observed_expiries``),
so they follow the contracts the prices belong to.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from backend.market_data.history_store import HistoryStore, unpack

#: The next morning's ATM straddle over the evening's: above this, the history rolled.
#: Real rolls jump 8x and more (an expiring straddle closes near nothing); a shock
#: like 7 Apr 2025's crash moved it 2.5x, so 5 tells them apart.
ROLL_RATIO = 5.0


@dataclass(slots=True)
class Day:
    day: date
    open: float | None
    close: float | None
    spot: float | None


def atm_days(store: HistoryStore, underlying: str, flag: str) -> list[Day]:
    """Each stored day's ATM straddle at the open and the close (expiry code 1)."""
    rows = store.query(
        "SELECT day, option_type, data FROM option_days WHERE underlying = ? AND expiry_flag = ? AND expiry_code = 1 "
        "AND offset = 0 AND interval = '1m' ORDER BY day",
        [underlying, flag],
    )
    legs: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        legs.setdefault(row["day"], {})[row["option_type"]] = unpack(row["data"])
    out = []
    for text in sorted(legs):
        by_type = legs[text]

        def edge(kind: str, last: bool) -> float | None:
            series = by_type.get(kind) or {}
            values = series.get("close" if last else "open") or []
            picked = [v for v in values if v is not None]
            if not picked and not last:
                picked = [v for v in (series.get("close") or []) if v is not None]
            return (picked[-1] if last else picked[0]) if picked else None

        opened = [edge(kind, False) for kind in ("CE", "PE")]
        closed = [edge(kind, True) for kind in ("CE", "PE")]
        spots = [v for v in ((by_type.get("CE") or {}).get("spot") or []) if v is not None]
        out.append(Day(date.fromisoformat(text), None if None in opened else sum(opened),
                       None if None in closed else sum(closed), spots[-1] if spots else None))
    return out


def check(store: HistoryStore, underlying: str, flag: str, calendar=None) -> dict[str, Any]:
    """Observed rolls against the estimated expiry days."""
    from backend.backtest.engine import stored_calendar
    from backend.options.simulator import expiry_for

    days = atm_days(store, underlying, flag)
    trading = stored_calendar(store, underlying, calendar)
    estimated = {d.day for d in days[:-1] if expiry_for(underlying, flag, d.day, trading) == d.day}
    observed: dict[date, float] = {}
    ratios: dict[date, tuple[float | None, float | None, float | None]] = {}
    for today, tomorrow in zip(days, days[1:]):
        ratio = (tomorrow.open / today.close) if today.close and tomorrow.open else None
        ratios[today.day] = (today.close, tomorrow.open, ratio)
        if ratio is not None and ratio >= ROLL_RATIO:
            observed[today.day] = ratio
    differ = []
    for day in sorted(estimated | set(observed)):
        if (day in estimated) == (day in observed):
            continue
        close, next_open, ratio = ratios.get(day, (None, None, None))
        differ.append({
            "day": day.isoformat(), "weekday": f"{day:%a}",
            "estimated": day in estimated, "rolled": day in observed,
            "close": close, "next_open": next_open, "ratio": None if ratio is None else round(ratio, 2),
        })
    return {"series": f"{underlying} {flag}", "days": len(days),
            "first": days[0].day.isoformat() if days else None, "last": days[-1].day.isoformat() if days else None,
            "estimated": len(estimated), "rolled": len(observed), "agree": len(estimated & set(observed)),
            "differ": differ}


__all__ = ["ROLL_RATIO", "atm_days", "check"]
