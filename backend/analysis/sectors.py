"""Sector performance over 1, 5 and 20 sessions, from NSE's end-of-day file.

Per stock: 1 session = close against the file's previous close; n sessions =
close against the stock's own close n stored sessions earlier. Per sector:
the median of its stocks (so one big mover does not stand for a sector), and
how many rose and fell. NIFTY 500 members only when the security master
knows them; only stocks NSE assigns an industry to are grouped.
"""

from __future__ import annotations

from statistics import median
from typing import Any

PERIODS = (("1D", 1), ("5D", 5), ("20D", 20))
MIN_STOCKS = 3


def _change(now: float | None, then: float | None) -> float | None:
    if now is None or not then:
        return None
    return (now / then - 1) * 100


def sector_performance(db: Any) -> dict[str, Any]:
    longest = max(n for _, n in PERIODS)
    dates = [
        row["trading_date"]
        for row in db.query(
            "SELECT DISTINCT trading_date FROM daily_quotes ORDER BY trading_date DESC LIMIT ?", [longest + 1]
        )
    ]
    if not dates:
        return {
            "available": False,
            "note": "No end-of-day prices stored yet; NSE publishes the file after about 18:30 IST.",
        }
    latest = dates[0]
    marks = ",".join("?" for _ in dates)
    rows = db.query(
        f"""
        SELECT q.security_id, q.trading_date, q.close, q.prev_close, s.index_membership_json,
               COALESCE(sec.display_name, sec.sector) AS sector
        FROM daily_quotes q
        JOIN securities s ON s.id = q.security_id
        JOIN sectors sec ON sec.id = s.sector_id
        WHERE q.trading_date IN ({marks})
        """,
        dates,
    )
    closes: dict[int, dict[str, float]] = {}
    info: dict[int, dict[str, Any]] = {}
    for row in rows:
        closes.setdefault(row["security_id"], {})[row["trading_date"]] = row["close"]
        if row["trading_date"] == latest:
            info[row["security_id"]] = {
                "sector": row["sector"],
                "prev_close": row["prev_close"],
                "nifty500": '"NIFTY500"' in (row["index_membership_json"] or ""),
            }
    universe = {k: v for k, v in info.items() if v["nifty500"]}
    universe_name = "NIFTY 500 members"
    if not universe:
        universe, universe_name = info, "all stocks with an NSE industry"

    periods = []
    for key, n in PERIODS:
        base = dates[n] if len(dates) > n else None
        periods.append({"key": key, "sessions": n, "since": latest if n == 1 else base,
                        "available": n == 1 or base is not None})

    by_sector: dict[str, dict[str, list[float]]] = {}
    for security_id, meta in universe.items():
        own = closes.get(security_id, {})
        now = own.get(latest)
        bucket = by_sector.setdefault(meta["sector"], {key: [] for key, _ in PERIODS})
        for key, n in PERIODS:
            if n == 1:
                change = _change(now, meta["prev_close"])
            else:
                base = dates[n] if len(dates) > n else None
                change = _change(now, own.get(base)) if base else None
            if change is not None:
                bucket[key].append(change)

    sectors = []
    for name, values in by_sector.items():
        if len(values["1D"]) < MIN_STOCKS:
            continue
        entry: dict[str, Any] = {"sector": name, "stocks": len(values["1D"])}
        for key, _ in PERIODS:
            changes = values[key]
            entry[key] = {
                "median_pct": round(median(changes), 2) if len(changes) >= MIN_STOCKS else None,
                "up": sum(1 for c in changes if c > 0),
                "down": sum(1 for c in changes if c < 0),
            } if changes else None
        sectors.append(entry)
    sectors.sort(key=lambda s: -(s["1D"]["median_pct"] if s["1D"] and s["1D"]["median_pct"] is not None else -999))
    return {
        "available": True,
        "as_of": latest,
        "sessions_stored": len(dates),
        "periods": periods,
        "universe": universe_name,
        "sectors": sectors,
        "note": (
            "Median change of each sector's stocks, from NSE's end-of-day file (closing prices). "
            f"Sectors with fewer than {MIN_STOCKS} stocks are left out."
        ),
    }


__all__ = ["sector_performance", "PERIODS"]
