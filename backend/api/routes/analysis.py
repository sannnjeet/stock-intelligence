"""Market overview and one stock's price history, for the dashboard's charts.

Everything here is derived from NSE's published end-of-day file
(``daily_quotes``) and says so: these are closing prices, not a live feed -
except, from the open on a trading day until that day's file is loaded, a
provisional *today* built from live quotes (Dhan, else Upstox), labelled live
with its time (``backend/market_data/live_session.py``).
Nothing is filled in where the file has no value - a stock with no previous
close has no change, rather than a change of zero - and every derived figure
is named for what it is. The "equal-weight NIFTY 50" line in particular is an
average of the members' own closes, not the official index.
"""

from __future__ import annotations

import asyncio
import math
from statistics import median
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.api.routes.official import UNCONFIRMED_STATUSES
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.market_data import live, live_session
from backend.market_data.equity_history import equity_key
from backend.market_data.history_store import history_store, ist_day
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, format_precision, from_db

router = APIRouter()
logger = get_logger(__name__)

SOURCE = "NSE published end-of-day file (sec_bhavdata_full)"
NOT_LIVE = "Closing prices from NSE's end-of-day file, not a live feed."

#: Overview results keyed by what they were computed from. The file changes
#: once a day, and the dashboard asks every few seconds. Held as (dates, each
#: date's stocks, the result), so a live today can be added to the same sessions.
_OVERVIEW_CACHE: dict[tuple[Any, ...], tuple[list[str], dict[str, list[dict[str, Any]]], dict[str, Any]]] = {}


def _change(close: float | None, prev_close: float | None) -> float | None:
    if close is None or not prev_close:
        return None
    return (close - prev_close) / prev_close * 100


def _in_index(membership_json: str | None, index: str) -> bool:
    return f'"{index}"' in (membership_json or "")


def _round(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


# --------------------------------------------------------------------------- #
# market overview
# --------------------------------------------------------------------------- #

@router.get("/market/overview", summary="Breadth, movers and sectors from stored closes (and today, live)")
async def overview(
    sessions: int = Query(20, ge=2, le=250, description="How many sessions of history"),
    top: int = Query(10, ge=3, le=50, description="How many stocks in each mover list"),
) -> dict[str, Any]:
    state = get_state()
    db = state.db
    marker = db.query_one("SELECT MAX(trading_date) AS latest, COUNT(*) AS n FROM daily_quotes")
    latest = marker["latest"] if marker else None
    if latest is None:
        return {
            "trading_date": None,
            "source": SOURCE,
            "note": (
                "no end-of-day data loaded yet; NSE publishes the file after about "
                "18:30 IST on a trading day"
            ),
            "sessions": [],
        }

    key = (id(db), latest, marker["n"], sessions, top)
    if key not in _OVERVIEW_CACHE:
        dates, by_date = await asyncio.to_thread(_views, db, sessions)
        _OVERVIEW_CACHE.clear()
        _OVERVIEW_CACHE[key] = (dates, by_date, _assemble(dates, by_date, top))
    dates, by_date, stored = _OVERVIEW_CACHE[key]
    day = live_session.today_live(latest, calendar=getattr(state, "calendar", None))
    if day is None:
        return stored
    try:
        return await _live_overview(dates, by_date, day.isoformat(), sessions=sessions, top=top) or stored
    except Exception as exc:  # noqa: BLE001 - live quotes failing must not take the stored view down
        logger.warning("overview: no live session (%s)", type(exc).__name__)
        return stored


async def _live_overview(dates: list[str], by_date: dict[str, list[dict[str, Any]]], day: str, *,
                         sessions: int, top: int) -> dict[str, Any] | None:
    """The stored sessions with today's added from live quotes: same stocks as the latest file,
    today's price, change and volume so far. None when no quote came back."""
    latest = by_date[dates[-1]]
    quotes = await live_session.equity_quotes(
        [{"id": v["security_id"], "symbol": v["symbol"], "isin": v["isin"]} for v in latest])
    today = []
    for view in latest:
        quote = quotes.get(view["security_id"])
        if not quote or quote.get("last") is None:
            continue
        volume = quote.get("volume")
        today.append({
            **view, "close": quote["last"], "change_pct": quote.get("change_pct"), "volume": volume,
            "value": quote["last"] * volume if volume else None,
            "volume_ratio": volume / view["avg_volume"] if volume and view.get("avg_volume") else None,
            "delivery_pct": None,
        })
    if not today:
        return None
    live_dates = (dates + [day])[-sessions:]
    result = _assemble(live_dates, {**by_date, day: today}, top)
    names = sorted({str(q.get("source")) for q in quotes.values() if q.get("source")})
    when = live_session.as_of()
    result.update(
        live=True,
        live_as_of=when,
        source=f"live quotes ({' and '.join(names)}) for today; {SOURCE} before it",
        note=(f"Today is live from {' and '.join(names)} as of {when} IST - {len(today)} of {len(latest)} stocks "
              "quoted, refreshed every minute; volume is today's so far. Earlier sessions are NSE's end-of-day "
              "file, which replaces today's figures in the evening."),
    )
    return result


def _views(db: Any, sessions: int) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    """The last ``sessions`` sessions' stocks, by date, from the end-of-day file."""
    dates = sorted(
        row["trading_date"]
        for row in db.query(
            "SELECT DISTINCT trading_date FROM daily_quotes ORDER BY trading_date DESC LIMIT ?",
            [sessions],
        )
    )
    rows = db.query(
        """
        SELECT q.security_id, q.trading_date, q.prev_close, q.close, q.volume,
               q.avg_volume_20d, q.delivery_pct,
               s.nse_symbol, s.isin, s.company_name, s.index_membership_json, s.in_fno,
               COALESCE(sec.display_name, sec.sector) AS sector
        FROM daily_quotes q
        JOIN securities s ON s.id = q.security_id
        LEFT JOIN sectors sec ON sec.id = s.sector_id
        WHERE q.trading_date >= ?
        """,
        [dates[0]],
    )

    by_date: dict[str, list[dict[str, Any]]] = {day: [] for day in dates}
    for row in rows:
        view = {
            "security_id": row["security_id"],
            "symbol": row["nse_symbol"],
            "company_name": row["company_name"],
            "sector": row["sector"],
            "close": row["close"],
            "change_pct": _change(row["close"], row["prev_close"]),
            "volume": row["volume"],
            "value": (row["close"] * row["volume"]) if row["close"] and row["volume"] else None,
            "volume_ratio": (
                row["volume"] / row["avg_volume_20d"]
                if row["volume"] and row["avg_volume_20d"] else None
            ),
            "delivery_pct": row["delivery_pct"],
            "nifty50": _in_index(row["index_membership_json"], "NIFTY50"),
            "nifty500": _in_index(row["index_membership_json"], "NIFTY500"),
            "in_fno": bool(row["in_fno"]),
            # For a live today: how to find its quote, and its usual volume.
            "isin": row["isin"],
            "avg_volume": row["avg_volume_20d"],
        }
        by_date.setdefault(row["trading_date"], []).append(view)
    return dates, by_date


def _assemble(dates: list[str], by_date: dict[str, list[dict[str, Any]]], top: int) -> dict[str, Any]:
    """Breadth, movers, sectors and the ticker of the last of ``dates``, with their history."""
    latest = dates[-1]
    today = by_date[latest]
    changed = [v for v in today if v["change_pct"] is not None]
    universe = [v for v in changed if v["nifty500"]]
    universe_name = "NIFTY 500 members"
    if not universe:
        universe, universe_name = changed, "all stocks in the file"

    def public(view: dict[str, Any]) -> dict[str, Any]:
        return {
            "security_id": view["security_id"],
            "symbol": view["symbol"],
            "company_name": view["company_name"],
            "sector": view["sector"],
            "close": view["close"],
            "change_pct": _round(view["change_pct"]),
            "volume": view["volume"],
            "value_cr": _round(view["value"] / 1e7) if view["value"] else None,
            "volume_ratio": _round(view["volume_ratio"]),
            "delivery_pct": _round(view["delivery_pct"]),
        }

    ranked = sorted(universe, key=lambda v: v["change_pct"])
    unusual = sorted(
        (v for v in universe if v["volume_ratio"] is not None),
        key=lambda v: -v["volume_ratio"],
    )
    active = sorted((v for v in today if v["value"]), key=lambda v: -v["value"])

    sectors: dict[str, list[float]] = {}
    for view in changed:
        if view["sector"]:
            sectors.setdefault(view["sector"], []).append(view["change_pct"])
    # The ticker tape: NIFTY 50 members, or the most traded stocks without them.
    ticker = [v for v in changed if v["nifty50"]]
    if not ticker:
        ticker = [v for v in active if v["change_pct"] is not None][:50]

    return {
        "trading_date": latest,
        "sessions": dates,
        "live": False,
        "source": SOURCE,
        "note": NOT_LIVE,
        "universe": universe_name,
        "breadth": _breadth(today),
        "breadth_history": [{"date": day, **_breadth(by_date[day])} for day in dates],
        "equal_weight_nifty50": _equal_weight(by_date, dates, "nifty50"),
        "gainers": [public(v) for v in reversed(ranked[-top:]) if v["change_pct"] > 0],
        "losers": [public(v) for v in ranked[:top] if v["change_pct"] < 0],
        "most_active": [public(v) for v in active[:top]],
        "unusual_volume": [public(v) for v in unusual[:top]],
        "sectors": sorted(
            (
                {
                    "sector": name,
                    "stocks": len(values),
                    "median_change_pct": _round(median(values)),
                    "advancing": sum(1 for x in values if x > 0),
                    "declining": sum(1 for x in values if x < 0),
                }
                for name, values in sectors.items()
            ),
            key=lambda s: -s["median_change_pct"],
        ),
        "sector_note": (
            "Only stocks NSE assigns an industry to (index constituents) are grouped; "
            "the median change is shown, so one large move does not stand for a sector."
        ),
        "ticker": [public(v) for v in sorted(ticker, key=lambda v: v["symbol"] or "")],
    }


def _breadth(views: list[dict[str, Any]]) -> dict[str, int]:
    changes = [v["change_pct"] for v in views if v["change_pct"] is not None]
    return {
        "advancing": sum(1 for x in changes if x > 0),
        "declining": sum(1 for x in changes if x < 0),
        "unchanged": sum(1 for x in changes if x == 0),
        "no_previous_close": len(views) - len(changes),
    }


def _equal_weight(
    by_date: dict[str, list[dict[str, Any]]], dates: list[str], flag: str
) -> dict[str, Any] | None:
    """The average of each member's close relative to its first close, x100.

    Members are the ones with a close on the first session; each later session
    averages whichever of them traded that day. Not the official index, which
    is free-float weighted - and labelled so.
    """
    base = {v["security_id"]: v["close"] for v in by_date[dates[0]] if v[flag] and v["close"]}
    if len(base) < 5 or len(dates) < 2:
        return None
    points = []
    for day in dates:
        ratios = [
            v["close"] / base[v["security_id"]]
            for v in by_date[day]
            if v["security_id"] in base and v["close"]
        ]
        if ratios:
            points.append({"date": day, "level": round(sum(ratios) / len(ratios) * 100, 2),
                           "members": len(ratios)})
    return {
        "label": "Equal-weight average of NIFTY 50 members (base 100) - not the official index",
        "members": len(base),
        "points": points,
    }


# --------------------------------------------------------------------------- #
# one stock
# --------------------------------------------------------------------------- #

#: The stock and its sector, for the quick view.
SECURITY_SQL = """
    SELECT s.*, COALESCE(sec.display_name, sec.sector) AS sector
    FROM securities s LEFT JOIN sectors sec ON sec.id = s.sector_id
    WHERE s.id = ?
"""


@router.get(
    "/securities/{security_id}/prices",
    summary="One stock's daily prices (and today, live), with its events and corporate actions",
)
async def prices(
    security_id: int,
    days: int = Query(120, ge=5, le=1000, description="How many sessions, most recent"),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    """The quick view (the search bar's): the stock's daily candles - from Dhan, else Upstox,
    fetched the first time as Stock Analysis does, with NSE's end-of-day file for delivery -
    and, from the open until today's close is stored, today live (a quote, kept 5 seconds)."""
    from backend.api.routes.stock_analysis import fresh_prices

    db = get_state().db
    security = await asyncio.to_thread(db.query_one, SECURITY_SQL, [security_id])
    if security is None:
        raise HTTPException(404, f"no security with id {security_id}")
    symbol = (security["nse_symbol"] or "").upper()
    fetched = await fresh_prices(symbol) if symbol and live.configured() else None
    payload = await asyncio.to_thread(_stock_view, db, security, days, user.id)
    if fetched:
        payload["prices_note"] = fetched
    today = await _live_bar(security, payload["bars"])
    if today is not None:
        payload["bars"].append(today)
        payload["bars"] = payload["bars"][-days:]
        payload["stats"] = _price_stats(payload["bars"])
        payload["live"] = {"as_of": live_session.as_of(), "source": today.pop("source")}
        payload["note"] = (f"Today live from {payload['live']['source']} at {payload['live']['as_of']} "
                           f"(refreshed while this is open); earlier days {payload['prices_from']}.")
    return payload


def _stock_view(db: Any, security: Any, days: int, user_id: int) -> dict[str, Any]:
    security_id = int(security["id"])
    symbol = (security["nse_symbol"] or "").upper()
    eod = {row["trading_date"]: row for row in db.query(
        """
        SELECT trading_date, prev_close, open, high, low, close, volume,
               avg_volume_20d, delivery_pct
        FROM daily_quotes WHERE security_id = ?
        ORDER BY trading_date DESC LIMIT ?
        """,
        [security_id, days],
    )}
    # The stock's daily candles (Dhan / Upstox, years of them) where stored; NSE's file for
    # its own days - the official close, with delivery - and for any day the candles lack.
    candles = _daily_candles(symbol, days) if symbol else []
    bars = []
    previous = None
    for day in sorted(set(eod) | {c["date"] for c in candles})[-(days + 1):]:
        row = eod.get(day)
        candle = next((c for c in candles if c["date"] == day), None) if row is None else None
        if row is not None:
            bar = {"date": day, "open": row["open"], "high": row["high"], "low": row["low"], "close": row["close"],
                   "prev_close": row["prev_close"] if row["prev_close"] is not None else previous,
                   "volume": row["volume"], "avg_volume_20d": row["avg_volume_20d"], "delivery_pct": row["delivery_pct"]}
        else:
            bar = {**candle, "prev_close": previous, "avg_volume_20d": None, "delivery_pct": None}
        previous = bar["close"]
        bars.append(bar)
    bars = bars[-days:]
    bar_views = [
        {
            "date": bar["date"],
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "prev_close": bar["prev_close"],
            "change_pct": _round(_change(bar["close"], bar["prev_close"])),
            "volume": bar["volume"],
            "volume_ratio": _round(
                bar["volume"] / bar["avg_volume_20d"]
                if bar["volume"] and bar["avg_volume_20d"] else None
            ),
            "delivery_pct": _round(bar["delivery_pct"]),
        }
        for bar in bars
    ]

    events = db.query(
        """
        SELECT id, canonical_headline, event_type, category, sentiment,
               confirmation_status, event_at, event_at_precision, first_seen_at,
               importance_score, financial_value_text, source_count
        FROM events WHERE primary_security_id = ?
        ORDER BY COALESCE(event_at, first_seen_at) DESC LIMIT 80
        """,
        [security_id],
    )
    confirmed, unconfirmed = [], []
    for event in events:
        moment = from_db(event["event_at"])
        view = {
            "id": event["id"],
            "headline": event["canonical_headline"],
            "event_type": event["event_type"],
            "category": event["category"],
            "sentiment": event["sentiment"],
            "status": event["confirmation_status"],
            "at": event["event_at"],
            "at_display": format_precision(moment, event["event_at_precision"] or "unknown"),
            # The IST calendar day, for placing the event on a daily chart. Null
            # when the time is unknown: an undated item is listed, not plotted.
            "date": moment.astimezone(IST).date().isoformat() if moment else None,
            "importance": _round(event["importance_score"], 0),
            "value": event["financial_value_text"],
            "sources": event["source_count"],
        }
        (unconfirmed if view["status"] in UNCONFIRMED_STATUSES else confirmed).append(view)

    actions = db.query(
        """
        SELECT action_type, purpose, ex_date, record_date, amount_per_share, ratio
        FROM corporate_actions
        WHERE security_id = ? OR (security_id IS NULL AND symbol = ?)
        ORDER BY ex_date DESC LIMIT 30
        """,
        [security_id, security["nse_symbol"] or ""],
    )

    from_candles = sum(1 for bar in bars if bar["date"] not in eod)
    prices_from = ("from stored daily candles (Dhan / Upstox) and NSE's end-of-day file" if from_candles
                   else "from NSE's end-of-day file")
    return {
        "security": {
            "id": security["id"],
            "symbol": security["nse_symbol"],
            "isin": security["isin"],
            "company_name": security["company_name"],
            "sector": security["sector"],
            "in_fno": bool(security["in_fno"]),
            "indices": BaseRepository.load_json(security["index_membership_json"], []) or [],
            "listed": bool(security["listed"]) if "listed" in security.keys() else True,
            "watched": WatchlistRepository(db, user_id=user_id).is_watched(security_id),
        },
        "source": SOURCE,
        "note": NOT_LIVE if not from_candles else f"Closing prices {prices_from}, not a live feed.",
        "prices_from": prices_from,
        "live": None,
        "bars": bar_views,
        "stats": _price_stats(bar_views),
        "events": confirmed,
        "unconfirmed_events": unconfirmed,
        "unconfirmed_note": (
            "Not confirmed: reported, unconfirmed or rumoured items, kept apart from "
            "the confirmed record and never drawn on the chart."
        ),
        "corporate_actions": [dict(action) for action in actions],
    }


def _daily_candles(symbol: str, days: int) -> list[dict[str, Any]]:
    """The last ``days`` daily candles stored for the stock, before today (today is live)."""
    today = live_session.now_ist().date().isoformat()
    rows = history_store().query(
        "SELECT ts, open, high, low, close, volume FROM candles WHERE symbol = ? AND interval = '1d' "
        "ORDER BY ts DESC LIMIT ?", [equity_key(symbol), days + 2])
    out = [{"date": ist_day(row["ts"]), "open": row["open"], "high": row["high"], "low": row["low"],
            "close": row["close"], "volume": row["volume"]} for row in reversed(rows)]
    return [c for c in out if c["date"] < today]


async def _live_bar(security: Any, bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Today so far from the live quote (Dhan, else Upstox), from the open until today's close
    is stored; None outside it or without a quote."""
    from backend.market_data.dhan_instruments import instruments

    if not bars or live_session.today_live(bars[-1]["date"]) is None:
        return None
    try:
        dhan_id = (await instruments()).equity_id(security["nse_symbol"], security["isin"])
        if dhan_id is None:
            return None
        quote = (await live.quotes("NSE_EQ", [dhan_id], full=True)).get(dhan_id)
    except Exception as exc:  # noqa: BLE001 - the stored days stand without today
        logger.warning("quick view: no live quote for %s (%s)", security["nse_symbol"], type(exc).__name__)
        return None
    view = live.quote_view(quote or {})
    last = view["last"]
    if last is None:
        return None
    prev = view["prev_close"] or bars[-1]["close"]
    average = next((b["volume"] / b["volume_ratio"] for b in reversed(bars) if b["volume"] and b["volume_ratio"]), None)
    return {
        "date": live_session.now_ist().date().isoformat(),
        "open": view["open"] or last, "high": max(view["high"] or last, last), "low": min(view["low"] or last, last),
        "close": last, "prev_close": prev, "change_pct": _round(_change(last, prev)),
        "volume": view["volume"],
        "volume_ratio": _round(view["volume"] / average) if view["volume"] and average else None,
        "delivery_pct": None, "live": True, "source": view["source"],
    }


def _price_stats(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """Figures over the sessions returned. Each needs enough sessions to mean
    anything, and is null - with the count - when there are not."""
    closes = [b["close"] for b in bars if b["close"] is not None]
    changes = [b["change_pct"] for b in bars if b["change_pct"] is not None]
    if not closes:
        return {"sessions": 0}
    last = bars[-1]

    def back(n: int) -> float | None:
        if len(closes) <= n:
            return None
        return _round((closes[-1] - closes[-1 - n]) / closes[-1 - n] * 100)

    volatility = None
    if len(changes) >= 5:
        mean = sum(changes) / len(changes)
        volatility = math.sqrt(sum((c - mean) ** 2 for c in changes) / (len(changes) - 1))
    volumes = [b["volume"] for b in bars if b["volume"]]
    deliveries = [b["delivery_pct"] for b in bars if b["delivery_pct"] is not None]
    highs = [b["high"] for b in bars if b["high"] is not None]
    lows = [b["low"] for b in bars if b["low"] is not None]
    return {
        "sessions": len(bars),
        "first_date": bars[0]["date"],
        "last_date": last["date"],
        "last_close": last["close"],
        "change_pct": last["change_pct"],
        "return_5d_pct": back(5),
        "return_period_pct": back(len(closes) - 1) if len(closes) > 1 else None,
        "period_high": max(highs) if highs else None,
        "period_low": min(lows) if lows else None,
        "avg_volume": round(sum(volumes) / len(volumes)) if volumes else None,
        "last_volume_ratio": last["volume_ratio"],
        "avg_delivery_pct": _round(sum(deliveries) / len(deliveries)) if deliveries else None,
        "daily_volatility_pct": _round(volatility),
        "up_sessions": sum(1 for c in changes if c > 0),
        "down_sessions": sum(1 for c in changes if c < 0),
    }


__all__ = ["router"]
