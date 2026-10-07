"""Live market, movers and market-data status routes (Phase 6).

The thing these routes work hardest at is not hiding the data situation. Every
quote payload carries its provider, whether it is delayed and how old it is;
``/api/live`` leads with a plain-English summary of whether live prices exist
at all; and a symbol nobody could serve is listed as not covered rather than
omitted.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.alerts.dispatcher import AlertDispatcher, AlertRepository
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.database.repositories.market import (
    MIN_BASELINE_DAYS,
    VOLUME_BASELINE_DAYS,
    DailyQuoteRepository,
)
from backend.database.repositories.watchlist import WatchlistRepository
from backend.market_data import MarketDataManager
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.utils.timeutils import format_precision, from_db

router = APIRouter()


def _manager(state) -> MarketDataManager:
    """The process-wide manager, so the provider's day cache survives."""
    return state.market_data


#: How many rows one SQL "IN (...)" list carries. SQLite's parameter limit is
#: far higher, but chunking keeps a 300-symbol page to a handful of queries.
_SQL_CHUNK = 900


def _latest_news_by_security(state, security_ids: list[int]) -> dict[int, dict]:
    """The most recent event attached to each of ``security_ids``.

    One query for the page rather than one per row. Each entry carries the
    event's confirmation status, because "related news" that does not say
    whether it is confirmed is exactly the mixing the spec forbids.
    """
    out: dict[int, dict] = {}
    for start in range(0, len(security_ids), _SQL_CHUNK):
        chunk = security_ids[start : start + _SQL_CHUNK]
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        rows = state.db.query(
            f"""
            SELECT e.primary_security_id AS security_id, e.id, e.canonical_headline,
                   e.confirmation_status, e.event_at, e.event_at_precision,
                   e.first_seen_at
            FROM events e
            WHERE e.primary_security_id IN ({placeholders})
            ORDER BY e.primary_security_id,
                     COALESCE(e.event_at, e.first_seen_at) DESC
            """,
            chunk,
        )
        for row in rows:
            security_id = int(row["security_id"])
            # Ordered newest-first within each security, so the first row wins.
            if security_id in out:
                continue
            out[security_id] = {
                "event_id": row["id"],
                "headline": row["canonical_headline"],
                "status": row["confirmation_status"],
                "at_display": format_precision(
                    from_db(row["event_at"] or row["first_seen_at"]),
                    row["event_at_precision"] or "unknown",
                ),
            }
    return out


def _alert_counts(state, security_ids: list[int], trading_date: str | None) -> dict[int, int]:
    """Movement alerts per security on ``trading_date`` - one query, not N."""
    if not security_ids or not trading_date:
        return {}
    out: dict[int, int] = {}
    for start in range(0, len(security_ids), _SQL_CHUNK):
        chunk = security_ids[start : start + _SQL_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        rows = state.db.query(
            f"""
            SELECT security_id, COUNT(*) AS n FROM movement_alerts
            WHERE security_id IN ({placeholders})
              AND substr(trigger_time, 1, 10) = ?
            GROUP BY security_id
            """,
            [*chunk, trading_date],
        )
        for row in rows:
            out[int(row["security_id"])] = int(row["n"])
    return out


@router.get("/market/status", summary="Which market-data provider is live, if any")
def market_status() -> dict[str, Any]:
    """The data-source panel: providers, health and what the user must do."""
    state = get_state()
    manager = _manager(state)
    dispatcher = AlertDispatcher(state.db, state.settings)
    return {
        **manager.status(),
        "daily_quotes": DailyQuoteRepository(state.db).stats(),
        "alert_channels": dispatcher.channel_status(),
    }


@router.get("/live", summary="Live market view")
async def live(
    symbols: str | None = Query(None, description="Comma-separated NSE symbols"),
    watchlist_only: bool = Query(False),
    limit: int = Query(50, ge=1, le=300),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    """Quotes for your Hot Stocks, or for the symbols asked for.

    ``delayed`` and ``as_of`` are on every row for a reason: with no broker
    token the only provider is NSE's end-of-day file, and a closing price must
    never be presented as a live one.
    """
    state = get_state()
    manager = _manager(state)
    # The stored data is read in a worker thread: the dashboard's event loop answers
    # everyone else meanwhile (this tab refreshes every few seconds).
    wanted, watched_symbols = await asyncio.to_thread(_live_wanted, state, user.id, symbols, watchlist_only, limit)
    result = await manager.get_quotes(wanted, must_include=watched_symbols)
    rows_out, latest_day = await asyncio.to_thread(_live_rows, state, result, watched_symbols)

    return {
        "count": len(rows_out),
        "requested": len(wanted),
        "market_open": _market_open(state),
        "data": manager.status(),
        # Named so a reader knows the anomaly and volatility columns are
        # end-of-day derivations, not live measurements.
        "derived_from": {
            "baseline_days": VOLUME_BASELINE_DAYS,
            "min_days": MIN_BASELINE_DAYS,
            "latest_trading_date": latest_day,
            "note": (
                "Volume anomaly and volatility are computed from stored daily "
                "bars. Both are blank where too little history is stored."
            ),
        },
        "quotes": rows_out,
        # Never silently omitted: a symbol nobody served is named.
        "not_covered": result.missing,
        "trimmed_for_provider_cap": result.trimmed,
        "errors": result.errors,
        "notes": result.notes,
    }


def _live_wanted(state: Any, user_id: int, symbols: str | None, watchlist_only: bool,
                 limit: int) -> tuple[list[str], list[str]]:
    """The symbols to quote, and the account's Hot Stocks among them."""
    watched = WatchlistRepository(state.db, user_id=user_id).active()
    watched_symbols = [
        (row["nse_symbol"] or "").upper() for row in watched if row["nse_symbol"]
    ]

    if symbols:
        wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    elif watchlist_only or watched_symbols:
        wanted = watched_symbols
    else:
        # Nothing watched and nothing asked for: show the most traded names
        # from the last stored session rather than an empty page.
        latest = DailyQuoteRepository(state.db).latest_trading_date()
        rows = (
            DailyQuoteRepository(state.db).on_day(latest, limit=limit) if latest else []
        )
        wanted = [(row["nse_symbol"] or "").upper() for row in rows if row["nse_symbol"]]
    return wanted[:limit], watched_symbols


def _live_rows(state: Any, result: Any, watched_symbols: list[str]) -> tuple[list[dict[str, Any]], str | None]:
    """Each quote with what the stored data says about it: volume anomaly, volatility,
    today's alerts and the latest news."""
    stale_after = state.settings.market_data.stale_after_seconds
    served = list(result.quotes)
    by_symbol = {}
    if served:
        holes = ", ".join("?" for _ in served)
        for row in state.db.query(
            f"SELECT id, nse_symbol, company_name FROM securities WHERE UPPER(nse_symbol) IN ({holes})", served
        ):
            by_symbol[(row["nse_symbol"] or "").upper()] = dict(row)

    # Section 15.2 asks for volume anomaly, volatility, alerts and related
    # news alongside the price. All four come from stored data, gathered in
    # batch: the per-row version of this is what made the pre-market report
    # take 22 seconds.
    daily = DailyQuoteRepository(state.db)
    served_ids = [
        int(by_symbol[symbol]["id"])
        for symbol in result.quotes
        if by_symbol.get(symbol, {}).get("id") is not None
    ]
    latest_day = daily.latest_trading_date()
    news_by_security = _latest_news_by_security(state, served_ids)
    alerts_by_security = _alert_counts(state, served_ids, latest_day)

    rows_out = []
    for symbol, quote in result.quotes.items():
        security = by_symbol.get(symbol, {})
        security_id = security.get("id")

        # Volume against its own 20-day baseline. Null when the baseline does
        # not exist - an anomaly judged against nothing is not a judgement.
        volume_ratio = None
        baseline = None
        if security_id is not None:
            baseline, _ = daily.average_volume(int(security_id))
            if baseline and quote.volume:
                volume_ratio = quote.volume / baseline

        volatility = None
        volatility_days = 0
        if security_id is not None:
            volatility, volatility_days = daily.realised_volatility(int(security_id))

        rows_out.append(
            {
                **quote.to_dict(),
                "security_id": security_id,
                "company_name": security.get("company_name"),
                "watched": symbol in set(watched_symbols),
                # The warning the dashboard shows, or null when fresh.
                "staleness_note": quote.staleness_note(stale_after_seconds=stale_after),
                "avg_volume_20d": baseline,
                "volume_ratio": volume_ratio,
                # Daily bars cannot produce an intraday volatility, so the
                # payload names what this actually is and how many days it used.
                "volatility_pct": volatility,
                "volatility_basis": (
                    f"stdev of daily close-to-close returns over {volatility_days} day(s)"
                    if volatility is not None
                    else (
                        "not enough stored daily history "
                        f"({volatility_days} of {MIN_BASELINE_DAYS} days needed)"
                    )
                ),
                "alert_count": alerts_by_security.get(int(security_id), 0)
                if security_id is not None
                else 0,
                # Null rather than an empty string: "no news attached" and
                # "news we have not shown" are different statements.
                "related_news": news_by_security.get(int(security_id))
                if security_id is not None
                else None,
            }
        )
    rows_out.sort(key=lambda row: (not row["watched"], row["symbol"]))
    return rows_out, latest_day



@router.get("/movers", summary="Movement alerts")
def movers(
    day: str | None = Query(None, alias="date"),
    watchlist_only: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    """Stocks that triggered a movement rule.

    Each alert records the change from its reference point *and* from the
    previous close *and* from the day's open, so a gap-up that drifted to +7%
    is distinguishable from a climb off an intraday low.
    """
    state = get_state()
    repo = MovementAlertRepository(state.db)

    trading_date = None
    if day:
        try:
            trading_date = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "date must be in YYYY-MM-DD form") from None

    rows = repo.recent(
        limit=limit, watchlist_only=watchlist_only, trading_date=trading_date
    )
    manager = _manager(state)

    # Section 15.7: "unusual movements **and investigation status**". Without
    # this the tab shows a move with no indication of whether anyone has
    # looked into it.
    by_alert: dict[int, dict[str, Any]] = {}
    alert_ids = [int(row["id"]) for row in rows]
    for start in range(0, len(alert_ids), _SQL_CHUNK):
        chunk = alert_ids[start : start + _SQL_CHUNK]
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        for found in state.db.query(
            f"""
            SELECT id, movement_alert_id, status, conclusion_code, conclusion,
                   completed_at
            FROM investigations
            WHERE movement_alert_id IN ({placeholders})
            ORDER BY id DESC
            """,
            chunk,
        ):
            # Newest first, so a re-run investigation is the one reported.
            by_alert.setdefault(
                int(found["movement_alert_id"]),
                {
                    "id": found["id"],
                    "status": found["status"],
                    "conclusion_code": found["conclusion_code"],
                    "conclusion": found["conclusion"],
                    "completed_at": found["completed_at"],
                },
            )

    return {
        "count": len(rows),
        "stats": repo.stats(),
        "data": manager.status(),
        # Stated because it decides whether this list can be complete at all.
        "note": (
            None
            if manager.has_live_prices
            else (
                "No live feed is configured, so intraday movement cannot be "
                "detected. Any rows here are observations from end-of-day data "
                "(for example unusual traded volume), not live moves."
            )
        ),
        "config": {
            "reference": state.settings.movement_alerts.reference,
            "direction": state.settings.movement_alerts.direction,
            "windows": [
                {"minutes": w.minutes, "price_change_pct": w.price_change_pct}
                for w in state.settings.movement_alerts.windows
            ],
            "cooldown_minutes": state.settings.movement_alerts.cooldown_minutes,
        },
        "alerts": [
            {
                "id": row["id"],
                "security_id": row["security_id"],
                "symbol": row["nse_symbol"],
                "company_name": row["company_name"],
                "sector": row["sector_display"] or row["sector_name"],
                "trigger_type": row["trigger_type"],
                "direction": row["direction"],
                "reference_type": row["reference_type"],
                "window_minutes": row["window_minutes"],
                "threshold_pct": row["threshold_pct"],
                "start_time": row["start_time"],
                "trigger_time": row["trigger_time"],
                "price_start": row["price_start"],
                "price_trigger": row["price_trigger"],
                "change_pct": row["change_pct"],
                "change_from_prev_close_pct": row["change_from_prev_close_pct"],
                "change_from_open_pct": row["change_from_open_pct"],
                "volume": row["volume"],
                "volume_ratio": row["volume_ratio"],
                "price_band_pct": row["price_band_pct"],
                "distance_to_circuit_pct": row["distance_to_circuit_pct"],
                "on_watchlist": bool(row["on_watchlist"]),
                "notified_at": row["notified_at"],
                # Null means nobody has investigated this move yet - stated
                # rather than left to look like "nothing was found".
                "investigation": by_alert.get(int(row["id"])),
            }
            for row in rows
        ],
    }


@router.get("/alerts", summary="Notifications sent, failed and suppressed")
def alerts(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    """Every alerting decision, including the ones that went nowhere.

    A suppressed alert is recorded with its reason, so "why did I not get an
    alert" has an answer.
    """
    state = get_state()
    repo = AlertRepository(state.db)
    rows = repo.recent(limit=limit)
    dispatcher = AlertDispatcher(state.db, state.settings)
    return {
        "count": len(rows),
        "stats": repo.stats(),
        "channels": dispatcher.channel_status(),
        "min_importance": state.settings.alerts.min_importance,
        "note": (
            "a watched stock always alerts, whatever its importance score; "
            "everything else must clear the importance threshold"
        ),
        "alerts": [
            {
                "id": row["id"],
                "alert_type": row["alert_type"],
                "channel": row["channel"],
                "status": row["status"],
                "sent_at": row["sent_at"],
                "title": row["title"],
                "body": row["body"],
                "error": row["error"],
                "symbol": row["nse_symbol"],
                "company_name": row["company_name"],
            }
            for row in rows
        ],
    }


@router.post("/market/scan", summary="Run one movement-scan tick now")
async def scan_now(force: bool = Query(False, description="Scan outside market hours")) -> dict[str, Any]:
    """Run a scan on demand, for testing the configuration.

    ``force`` evaluates outside market hours. It does not make delayed data
    live: triggers found in end-of-day data are stored but never notified as
    movement.
    """
    state = get_state()
    from backend.movement_scanner import ScanRunner

    runner = ScanRunner(
        state.db, state.settings, calendar=state.calendar, manager=state.market_data
    )
    report = await runner.tick(force=force)
    return report.to_dict()


@router.get("/market/daily", summary="Stored end-of-day quotes")
def daily(
    day: str | None = Query(None, alias="date"),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    state = get_state()
    repo = DailyQuoteRepository(state.db)
    trading_date = day or repo.latest_trading_date()
    if trading_date is None:
        return {
            "trading_date": None,
            "count": 0,
            "stats": repo.stats(),
            "note": (
                "no end-of-day data loaded yet; NSE publishes the file after "
                "about 18:30 IST on a trading day"
            ),
            "quotes": [],
        }

    rows = repo.on_day(trading_date, limit=limit)
    return {
        "trading_date": trading_date,
        "count": len(rows),
        "stats": repo.stats(),
        "source": "NSE published end-of-day file (sec_bhavdata_full)",
        "quotes": [
            {
                "security_id": row["security_id"],
                "symbol": row["nse_symbol"],
                "company_name": row["company_name"],
                "sector": row["sector_display"] or row["sector_name"],
                "prev_close": row["prev_close"],
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": row["volume"],
                "avg_volume_20d": row["avg_volume_20d"],
                "volume_ratio": (
                    row["volume"] / row["avg_volume_20d"]
                    if row["volume"] and row["avg_volume_20d"]
                    else None
                ),
                "delivery_pct": row["delivery_pct"],
                "change_pct": (
                    (row["close"] - row["prev_close"]) / row["prev_close"] * 100
                    if row["close"] and row["prev_close"]
                    else None
                ),
                "in_fno": bool(row["in_fno"]),
            }
            for row in rows
        ],
    }


def _market_open(state) -> bool:
    try:
        from backend.utils.timeutils import now_utc

        return bool(state.calendar.is_market_open_at(now_utc()))
    except Exception:
        return False


__all__ = ["router"]
