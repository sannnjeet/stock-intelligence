"""The ETFs tab's data, gathered: the screener's rows, one ETF's analysis, today's
premiums for alerts, fetching the ETFs' prices and the evening's NAV update.

The figures are worked out in :mod:`backend.analysis.etf`; this module reads what they
need - the instrument list, the stored candles and NAVs, live quotes, and the indices'
and MCX gold and silver's moves today.
"""

from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable

from backend.analysis import etf
from backend.market_data import amfi_nav, live, live_session
from backend.market_data.dhan_instruments import instruments
from backend.market_data.history_store import HistoryStore, history_store
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, now_ist

logger = get_logger(__name__)

#: The screener's figures from stored prices and NAVs (not the live ones), kept a few minutes.
_STATIC: dict[str, Any] = {"key": None, "at": 0.0, "rows": None}
STATIC_SECONDS = 600
#: Index candles kept here (Dhan / Upstox history): what tracking can be measured against.
TRACKED = {"NIFTY": "NIFTY", "BANKNIFTY": "BANKNIFTY", "SENSEX": "SENSEX"}


def _calendar() -> Any:
    try:
        from backend.api.state import get_state

        calendar = getattr(get_state(), "calendar", None)
        if calendar is not None:
            return calendar
    except Exception:  # noqa: BLE001 - outside the app (a job, a test): the shared calendar
        pass
    from backend.market_calendar.trading_calendar import get_calendar

    return get_calendar()


def days(moment: datetime | None = None) -> dict[str, Any]:
    """Today, the trading day before it, and whether today's session has begun."""
    moment = moment or now_ist()
    today = moment.date()
    calendar = _calendar()
    try:
        trading = calendar.is_trading_day(today)
        previous = calendar.previous_trading_day(today).isoformat()
    except Exception:  # noqa: BLE001 - a calendar that cannot answer: weekdays
        trading = today.weekday() < 5
        back = today - timedelta(days=1)
        while back.weekday() >= 5:
            back -= timedelta(days=1)
        previous = back.isoformat()
    started = trading and (moment.hour, moment.minute) >= (9, 15)
    try:
        is_open = bool(calendar.is_market_open_at(moment))
    except Exception:  # noqa: BLE001
        is_open = False
    return {"today": today.isoformat(), "previous": previous, "started": started, "open": is_open, "at": moment,
            "trading": trading}


async def etfs() -> tuple[list[dict[str, Any]], Any]:
    """Every NSE ETF with its kind and what it follows, and the instrument list."""
    listed = await instruments()
    return etf.universe(listed), listed


def isins(universe: list[dict[str, Any]]) -> set[str]:
    return {e["isin"] for e in universe if e.get("isin")}


async def ensure_navs(db: Any, universe: list[dict[str, Any]], config: Any, *, force: bool = False) -> str | None:
    """Read AMFI's file when the NAVs kept are older than the last trading day (or ``force``);
    why not, or None."""
    if not config.etf.amfi_nav:
        return "AMFI NAVs are switched off (etf.amfi_nav in config.yaml)"
    newest = await asyncio.to_thread(amfi_nav.newest_day, db)
    when = days()
    # Tonight's NAVs are due by about 23:00 on a trading day (the evening job reads them at 22:40).
    behind = newest is None or newest < when["previous"] or (
        when.get("trading", True) and newest < when["today"] and when["at"].hour >= 23)
    if not (force or behind):
        return None
    try:
        await amfi_nav.update(db, isins(universe), keep_days=config.etf.nav_keep_days,
                              today=date.fromisoformat(when["today"]), force=force)
    except amfi_nav.NavError as exc:
        return f"AMFI's NAVs could not be read: {exc}"
    return None


def describe(universe: list[dict[str, Any]], navs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The ETFs with their NAV row, kind and what they follow (AMFI's scheme name helps)."""
    out = []
    for item in universe:
        nav_row = navs.get(item.get("isin") or "")
        scheme = (nav_row or {}).get("scheme_name")
        followed = etf.follows(item["symbol"], item["name"], scheme)
        out.append({**item, "nav_row": nav_row, "scheme_name": scheme, "kind": etf.kind(item["symbol"], item["name"], scheme),
                    "follows": {"key": followed[0], "name": followed[1]} if followed else None})
    return out


# --------------------------------------------------------------------------- #
# live
# --------------------------------------------------------------------------- #

async def quotes(described: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Live quote views by symbol (kept a minute), {} without Dhan or Upstox."""
    if not live.configured():
        return {}
    members = [{"id": e["id"], "symbol": e["symbol"], "isin": e.get("isin")} for e in described if e.get("id")]
    by_id = {e["id"]: e["symbol"] for e in described if e.get("id")}
    try:
        views = await live_session.equity_quotes(members)
    except Exception as exc:  # noqa: BLE001 - the screener goes on with stored prices
        logger.info("ETF quotes: %s", exc)
        return {}
    return {by_id[i]: v for i, v in views.items() if i in by_id and v.get("last") is not None}


async def moves() -> dict[str, float]:
    """Today's move, in %, of what ETFs follow: the indices, and MCX gold and silver futures."""
    if not live.configured():
        return {}
    out: dict[str, float] = {}
    try:
        for key, candle in (await live_session.index_candles(["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY",
                                                               "SENSEX"])).items():
            if candle.get("prev_close") and candle.get("close"):
                out[key] = round((candle["close"] / candle["prev_close"] - 1) * 100, 3)
    except Exception as exc:  # noqa: BLE001
        logger.info("ETF index moves: %s", exc)
    try:
        from backend.alerts.prices import Instrument, live_prices

        wanted = [Instrument("commodity", "GOLD", "Gold", ""), Instrument("commodity", "SILVER", "Silver", "")]
        for (_, symbol), price in (await live_prices(wanted, date.fromisoformat(days()["today"]))).items():
            if price.get("change_pct") is not None:
                out[symbol] = float(price["change_pct"])
    except Exception as exc:  # noqa: BLE001
        logger.info("ETF gold / silver moves: %s", exc)
    return out


# --------------------------------------------------------------------------- #
# the screener
# --------------------------------------------------------------------------- #

def _static_rows(store: HistoryStore, described: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Each ETF's figures from its stored candles (the last ~15 months) and its close premium."""
    out = []
    for item in described:
        rows = etf.bars(store, item["symbol"], days=460, today=today)
        figures = etf.stats(rows)
        nav_row = item.get("nav_row")
        close_premium = None
        if nav_row and rows:
            close_on = {b["date"]: b["close"] for b in rows[-15:]}
            if nav_row["nav_date"] in close_on:
                close_premium = etf.premium_pct(close_on[nav_row["nav_date"]], float(nav_row["nav"]))
        out.append({"item": item, "figures": figures, "close_premium": close_premium})
    return out


async def screener(db: Any, config: Any, *, store: HistoryStore | None = None) -> dict[str, Any]:
    """Every ETF's line: price, NAV, premium (at the last close, and live), returns, momentum,
    distance from its 52-week high, traded value."""
    universe, _ = await etfs()
    note = await ensure_navs(db, universe, config)
    navs = await asyncio.to_thread(amfi_nav.latest, db)
    described = describe(universe, navs)
    store = store or history_store()
    when = days()
    key = (len(described), await asyncio.to_thread(amfi_nav.newest_day, db), when["today"])
    if _STATIC["key"] != key or time.time() - _STATIC["at"] > STATIC_SECONDS or _STATIC["rows"] is None:
        _STATIC.update(key=key, at=time.time(),
                       rows=await asyncio.to_thread(_static_rows, store, described, date.fromisoformat(when["today"])))
    static = _STATIC["rows"]
    live_quotes, today_moves = await asyncio.gather(quotes(described), moves())
    rows = []
    for entry in static:
        item = entry["item"]
        quote = live_quotes.get(item["symbol"])
        followed = (item["follows"]["key"], item["follows"]["name"]) if item.get("follows") else None
        estimated = etf.estimate(item.get("nav_row"), followed, today_moves, today=when["today"],
                                 previous_day=when["previous"], started=when["started"])
        rows.append(etf.row(item, entry["figures"], item.get("nav_row"), quote, estimated, entry["close_premium"]))
    with_prices = sum(1 for r in rows if r["has_prices"])
    return {
        "rows": rows, "kinds": list(etf.KIND_NAMES), "count": len(rows), "with_prices": with_prices,
        "with_nav": sum(1 for r in rows if r["nav"] is not None),
        "nav_date": max((r["nav_date"] for r in rows if r["nav_date"]), default=None),
        "live": bool(live_quotes), "market_open": when["open"], "liquid_crore": config.etf.liquid_crore,
        "note": note, "moves": today_moves,
    }


def peers(screened: dict[str, Any], symbol: str, kind: str, most: int = 8) -> list[dict[str, Any]]:
    """The most traded ETFs of the same kind (for the analysis and the AI)."""
    same = [r for r in screened["rows"] if r["kind"] == kind and r["symbol"] != symbol and r["has_prices"]]
    same.sort(key=lambda r: -(r["value_20d_cr"] or 0))
    return same[:most]


# --------------------------------------------------------------------------- #
# one ETF
# --------------------------------------------------------------------------- #

def _index_closes(store: HistoryStore, key: str, today: date) -> dict[str, float]:
    from backend.market_data.history_store import ist_day

    end = int(datetime.combine(today + timedelta(days=2), datetime.min.time(), tzinfo=IST).timestamp())
    return {ist_day(r["ts"]): float(r["close"]) for r in store.candles(key, "1d", end - 420 * 86400, end)
            if r["close"] is not None}


async def analysis(db: Any, config: Any, symbol: str, *, store: HistoryStore | None = None,
                   fresh: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """One ETF: its figures and chart, price against NAV (at the close, live, its history),
    tracking against its index, liquidity and the most traded ETFs of its kind."""
    universe, _ = await etfs()
    wanted = symbol.strip().upper()
    if not any(e["symbol"] == wanted for e in universe):
        raise LookupError(f"{wanted} is not an NSE-listed ETF")
    prices_note = await fresh(wanted) if fresh else None
    nav_note = await ensure_navs(db, universe, config)
    navs = await asyncio.to_thread(amfi_nav.latest, db)
    described = describe(universe, navs)
    item = next(e for e in described if e["symbol"] == wanted)
    store = store or history_store()
    when = days()
    today = date.fromisoformat(when["today"])
    rows = await asyncio.to_thread(etf.bars, store, wanted, today=today)
    figures = etf.stats(rows)
    nav_row = item.get("nav_row")
    nav_series = await asyncio.to_thread(amfi_nav.history, db, item["isin"]) if item.get("isin") else []
    history = etf.premium_history(rows, nav_series)
    quote_raw = None
    quote = None
    if live.configured() and item.get("id"):
        try:
            got = await live.quotes("NSE_EQ", [int(item["id"])], full=True)
            quote_raw = got.get(int(item["id"]))
            quote = live.quote_view(quote_raw) if quote_raw else None
        except Exception as exc:  # noqa: BLE001 - shown without the live price
            logger.info("ETF quote %s: %s", wanted, exc)
    today_moves = await moves() if quote and quote.get("last") is not None else {}
    followed = (item["follows"]["key"], item["follows"]["name"]) if item.get("follows") else None
    estimated = etf.estimate(nav_row, followed, today_moves, today=when["today"], previous_day=when["previous"],
                             started=when["started"])
    close = next((h for h in reversed(history) if h["premium_pct"] is not None), None)
    tracking: dict[str, Any] | None = None
    tracking_note = None
    index_key = TRACKED.get(followed[0]) if followed else None
    if index_key:
        index = await asyncio.to_thread(_index_closes, store, index_key, today)
        mine, basis = ({d: v for d, v in nav_series}, "NAV") if len(nav_series) >= 60 else \
            ({b["date"]: b["close"] for b in rows[-400:]}, "price (too few NAVs kept yet)")
        tracking = etf.tracking(mine, index, basis=basis)
        if tracking is None:
            tracking_note = f"Too few days of both the ETF and {followed[1]} stored to measure it."
    else:
        tracking_note = (f"It follows {followed[1]} - no daily series of it is stored here to measure against."
                         if followed else "Its index has no daily series stored here (NIFTY 50, NIFTY BANK and "
                                          "SENSEX have) - tracking cannot be measured.")
    volume_today = (quote or {}).get("volume")
    screened = await screener(db, config, store=store)
    return {
        "etf": {k: item.get(k) for k in ("symbol", "name", "isin", "kind", "follows", "scheme_name")}
        | {k: (nav_row or {}).get(k) for k in ("scheme_code", "amc", "section")},
        "prices_note": prices_note, "nav_note": nav_note or (None if nav_row else "AMFI's file has no NAV for its ISIN."),
        "figures": figures, "chart": etf.chart(rows) if rows else None,
        "nav": {"nav": float(nav_row["nav"]), "date": nav_row["nav_date"], "days_kept": len(nav_series)} if nav_row else None,
        "premium": {
            "close": close,
            "live": {"price": quote["last"], **estimated, "premium_pct": etf.premium_pct(quote["last"], estimated["nav"])}
            if quote and quote.get("last") is not None and estimated else None,
            "history": history[-250:], "summary": etf.premium_summary(history),
        },
        "tracking": tracking, "tracking_note": tracking_note,
        "liquidity": {"volume_20d": figures.get("volume_20d"), "value_20d_cr": figures.get("value_20d_cr"),
                      "value_1y_cr": figures.get("value_1y_cr"), "traded_days_20d": figures.get("traded_days_20d"),
                      "volume_today": volume_today,
                      "today_vs_20d_pct": round(volume_today / figures["volume_20d"] * 100) if volume_today and
                      figures.get("volume_20d") else None,
                      "spread": etf.spread(quote_raw), "liquid_crore": config.etf.liquid_crore},
        "live": quote, "market_open": when["open"],
        "peers": peers(screened, wanted, item["kind"]),
    }


# --------------------------------------------------------------------------- #
# alerts and the evening update
# --------------------------------------------------------------------------- #

async def live_premiums(db: Any, symbols: list[str], prices: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """For price alerts: each ETF's premium now, from its live price (``prices``: symbol ->
    quote view) and its estimated NAV - {symbol: {premium_pct, nav, basis, estimated}}."""
    if not symbols:
        return {}
    universe, _ = await etfs()
    navs = await asyncio.to_thread(amfi_nav.latest, db)
    described = {e["symbol"]: e for e in describe([u for u in universe if u["symbol"] in set(symbols)], navs)}
    when = days()
    today_moves = await moves()
    out = {}
    for symbol in symbols:
        item, price = described.get(symbol), prices.get(symbol)
        if not item or not price or price.get("last") is None or not item.get("nav_row"):
            continue
        followed = (item["follows"]["key"], item["follows"]["name"]) if item.get("follows") else None
        estimated = etf.estimate(item["nav_row"], followed, today_moves, today=when["today"],
                                 previous_day=when["previous"], started=when["started"])
        out[symbol] = {**estimated, "premium_pct": etf.premium_pct(price["last"], estimated["nav"])}
    return out


async def fetch_prices(symbols: list[str], *, store: HistoryStore | None = None, years: int = 6,
                       progress: Callable[[int, int, str], None] | None = None) -> dict[str, Any]:
    """Daily candles for these ETFs (what is not stored yet, the last ``years`` - enough for
    5-year returns; a backtest fetches older ones when it needs them), from Dhan or Upstox,
    one after another."""
    from backend.market_data.equity_history import fetch_daily

    store = store or history_store()
    since = date.fromisoformat(days()["today"]).replace(month=1, day=1)
    since = since.replace(year=since.year - years)
    done, failed, rows = 0, [], 0
    for i, symbol in enumerate(symbols):
        if progress:
            progress(i, len(symbols), symbol)
        try:
            got = await fetch_daily(store, symbol, since=since)
            rows += got.rows
            if got.errors and not got.rows and not got.pieces:
                failed.append(f"{symbol}: {'; '.join(got.errors)[:120]}")
            else:
                done += 1
        except Exception as exc:  # noqa: BLE001 - one ETF's failure does not stop the rest
            failed.append(f"{symbol}: {type(exc).__name__}: {str(exc)[:120]}")
    _STATIC["rows"] = None
    return {"symbols": len(symbols), "fetched": done, "rows": rows, "failed": failed[:20], "failed_count": len(failed)}


async def missing_prices(store: HistoryStore | None = None) -> list[str]:
    """The ETFs whose daily candles are not stored, or end before the last trading day."""
    store = store or history_store()
    universe, _ = await etfs()
    previous = days()["previous"]
    from backend.market_data.equity_history import equity_key

    def behind() -> list[str]:
        out = []
        for item in universe:
            _, last = store.candle_range(equity_key(item["symbol"]), "1d")
            if last is None or last < previous:
                out.append(item["symbol"])
        return out

    return await asyncio.to_thread(behind)


async def daily_update(db: Any, config: Any) -> dict[str, Any]:
    """The evening job: AMFI's NAVs, and the stored ETFs' candles brought up to date."""
    universe, _ = await etfs()
    note = await ensure_navs(db, universe, config, force=True)
    store = history_store()
    from backend.market_data.equity_history import equity_key

    stored = [e["symbol"] for e in universe if store.candle_range(equity_key(e["symbol"]), "1d")[1] is not None]
    prices = await fetch_prices(stored, store=store) if live.configured() and stored else {"symbols": 0}
    return {"nav": note or "read", "nav_date": await asyncio.to_thread(amfi_nav.newest_day, db), "prices": prices}


__all__ = ["analysis", "daily_update", "days", "describe", "ensure_navs", "etfs", "fetch_prices", "live_premiums",
           "missing_prices", "moves", "peers", "quotes", "screener"]
