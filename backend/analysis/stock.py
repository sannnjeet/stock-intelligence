"""The Stock Analysis tab: one stock's summary, from what may be used.

* **Prices** - daily candles from Dhan (the account's market-data plan),
  fetched the first time a stock is analysed and kept up to date after;
  NSE's end-of-day quotes already stored are the fallback. From them:
  returns over 1 week to 5 years, the 52-week range, averages, RSI, trend,
  volatility, volume against its average, the worst fall of the last year.
* **News and filings** the system has collected and linked to the stock:
  the last week's events (with their confirmation status and the news's
  tone), the last month's filings, corporate actions, brokers' calls.
* **An AI outlook** (:mod:`backend.analysis.stock_ai`) on the last week's
  news and price - an outlook, never a buy or sell call.

The company's profile and its shareholding, results, balance sheet and cash
flow are in :mod:`backend.analysis.company` (Wikipedia / Wikidata, and the
licensed BharatStock API) - never from NSE's website or Screener, whose
terms forbid automated collection (NSE) and copying (Screener).
"""

from __future__ import annotations

import math
import re
import time
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any

from backend.analysis.indices import Daily, _pct, _r, chart, load_daily, snapshot
from backend.market_data.equity_history import equity_key
from backend.market_data.history_store import HistoryStore, ist_day
from backend.utils.timeutils import to_db

#: How far back each part looks.
NEWS_DAYS = 7
FILING_DAYS = 30
CALL_DAYS = 180
LONG_PERIODS = (("6M", 126), ("3Y", 756), ("5Y", 1260))


class StockNotFound(LookupError):
    """No listed security with that NSE symbol."""


#: (database, loaded at, [(symbol, name, cleaned name, its words, sector, weight)]) - the listed stocks, re-read hourly.
_UNIVERSE: tuple[int, float, list[tuple[str, str, str, list[str], str | None, float]]] | None = None
_NOISE = re.compile(r"(limited|ltd|the|india|company|co|corporation|corp|inc|and)|[^a-z0-9 ]")


def _clean(text: str) -> str:
    return " ".join(_NOISE.sub(" ", (text or "").lower()).split())


def _universe(db: Any) -> list[tuple[str, str, str, list[str], str | None, float]]:
    global _UNIVERSE
    if _UNIVERSE is None or _UNIVERSE[0] != id(db) or time.time() - _UNIVERSE[1] > 3600:
        rows = db.query(
            "SELECT s.nse_symbol, s.company_name, s.in_fno, s.index_membership_json, sec.display_name AS sector "
            "FROM securities s LEFT JOIN sectors sec ON sec.id = s.sector_id "
            "WHERE s.active = 1 AND s.nse_symbol IS NOT NULL AND s.nse_symbol != ''")
        out = []
        for r in rows:
            # Well-known stocks first among equals: F&O, then index members.
            weight = (2.0 if r["in_fno"] else 0.0) + (2.0 if "NIFTY" in (r["index_membership_json"] or "") else 0.0)
            cleaned = _clean(r["company_name"])
            out.append((r["nse_symbol"].upper(), r["company_name"], cleaned, cleaned.split(), r["sector"], weight))
        _UNIVERSE = (id(db), time.time(), out)
    return _UNIVERSE[2]


def search(db: Any, text: str, limit: int = 10) -> list[dict[str, Any]]:
    """Stocks matching a symbol or name - exact and prefix matches first, then
    close spellings ("relaince" finds RELIANCE, "infosis" finds INFY)."""
    query = (text or "").strip()
    if len(query) < 2:
        return []
    upper, words = query.upper().replace(" ", ""), _clean(query)
    by_symbol, by_name = SequenceMatcher(), SequenceMatcher()
    by_symbol.set_seq2(upper)  # the query's side is worked out once
    by_name.set_seq2(words)
    scored = []
    for symbol, name, cleaned, parts, sector, weight in _universe(db):
        if symbol == upper:
            score = 100.0
        elif symbol.startswith(upper):
            score = 92 - min(len(symbol) - len(upper), 10) * 0.5
        elif words and cleaned.startswith(words):
            score = 88.0
        elif words and any(w.startswith(words) for w in parts):
            score = 82.0
        elif (words and words in cleaned) or upper in symbol:
            score = 75.0
        else:
            # A close spelling: of the symbol (counted a little higher), the name's start, or one of its words.
            by_symbol.set_seq1(symbol)
            near = by_symbol.ratio() * 72 if by_symbol.real_quick_ratio() * 72 >= 45 else 0.0
            if words:
                for candidate in (cleaned[:len(words) + 3], *parts):
                    by_name.set_seq1(candidate)
                    if by_name.real_quick_ratio() * 70 > max(near, 44) and by_name.quick_ratio() * 70 > max(near, 44):
                        near = max(near, by_name.ratio() * 70)
            score = near
        if score >= 45:
            scored.append((score + weight, symbol, name, sector, score))
    scored.sort(key=lambda s: (-s[0], len(s[1]), s[1]))
    return [{"symbol": symbol, "name": name, "sector": sector, "close_spelling": raw < 75}
            for _, symbol, name, sector, raw in scored[:limit]]


def find(db: Any, symbol: str) -> dict[str, Any]:
    row = db.query_one(
        """
        SELECT s.id, s.isin, s.nse_symbol, s.bse_code, s.company_name, s.series, s.face_value, s.in_fno,
               s.index_membership_json, s.market_cap_band, sec.display_name AS sector
        FROM securities s LEFT JOIN sectors sec ON sec.id = s.sector_id
        WHERE UPPER(s.nse_symbol) = ? AND s.active = 1
        ORDER BY s.listed DESC LIMIT 1
        """,
        [symbol.strip().upper()],
    )
    if row is None:
        raise StockNotFound(f"no listed NSE stock with the symbol {symbol!r}")
    return dict(row)


def daily_from_quotes(db: Any, security_id: int) -> Daily:
    """NSE's end-of-day quotes already stored, as daily candles (the fallback)."""
    rows = db.query(
        "SELECT trading_date, open, high, low, close FROM daily_quotes WHERE security_id = ? AND close IS NOT NULL "
        "ORDER BY trading_date", [security_id])
    return Daily(dates=[r["trading_date"] for r in rows], open=[r["open"] for r in rows], high=[r["high"] for r in rows],
                 low=[r["low"] for r in rows], close=[float(r["close"]) for r in rows])


def volumes(store: HistoryStore, symbol: str) -> list[float]:
    """Daily volumes, oldest first (one per day)."""
    by_day: dict[str, float] = {}
    for row in store.candles(equity_key(symbol), "1d", 0, 2**31):
        if row["volume"] is not None:
            by_day[ist_day(row["ts"])] = float(row["volume"])
    return [by_day[d] for d in sorted(by_day)]


def price_summary(series: Daily, symbol: str, vols: list[float]) -> dict[str, Any]:
    """The index snapshot's figures, plus longer returns, yearly volatility, volume and the year's worst fall."""
    out = snapshot(series, symbol)
    if not out.get("available"):
        return out
    c = series.close
    for label, k in LONG_PERIODS:
        out["change_pct"][label] = _r(_pct(c[-1], c[-1 - k])) if len(c) > k else None
    year = c[-253:]
    moves = [math.log(b / a) for a, b in zip(year, year[1:]) if a and b]
    out["volatility_1y_pct"] = _r(statistics_stdev(moves) * math.sqrt(252) * 100, 1) if len(moves) > 20 else None
    peak, worst = year[0], 0.0
    for value in year:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    out["max_fall_1y_pct"] = _r(worst * 100, 1)
    if len(vols) >= 21:
        recent, longer = sum(vols[-20:]) / 20, sum(vols[-250:]) / len(vols[-250:])
        out["volume_20d_vs_1y"] = _r(recent / longer, 2) if longer else None
        out["volume_last"] = vols[-1]
    out["name"] = symbol
    return out


def statistics_stdev(values: list[float]) -> float:
    m = sum(values) / len(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))


def news(db: Any, security_id: int, since: datetime) -> list[dict[str, Any]]:
    rows = db.query(
        """
        SELECT e.id, e.canonical_headline, e.canonical_summary, e.event_type, e.category, e.confirmation_status,
               e.sentiment, e.importance_score, e.source_count, e.official_source_count, e.financial_value_text,
               COALESCE(e.event_at, e.first_seen_at) AS at, es.relation
        FROM events e JOIN event_securities es ON es.event_id = e.id
        WHERE es.security_id = ? AND COALESCE(e.event_at, e.first_seen_at) >= ?
        ORDER BY COALESCE(e.event_at, e.first_seen_at) DESC LIMIT 60
        """,
        [security_id, to_db(since)],
    )
    return [{"id": r["id"], "headline": r["canonical_headline"], "summary": r["canonical_summary"],
             "type": r["event_type"], "category": r["category"], "status": r["confirmation_status"],
             "sentiment": r["sentiment"], "importance": r["importance_score"], "sources": r["source_count"],
             "official_sources": r["official_source_count"], "value": r["financial_value_text"], "at": r["at"],
             "relation": r["relation"]} for r in rows]


def filings(db: Any, security_id: int, since: datetime) -> list[dict[str, Any]]:
    rows = db.query(
        """
        SELECT subject, category, exchange, attachment_url,
               COALESCE(exchange_disseminated_at, announcement_at, detected_at) AS at
        FROM announcements WHERE security_id = ? AND COALESCE(exchange_disseminated_at, announcement_at, detected_at) >= ?
        ORDER BY at DESC LIMIT 40
        """,
        [security_id, to_db(since)],
    )
    return [dict(r) for r in rows]


def corporate_actions(db: Any, security_id: int, since: date) -> list[dict[str, Any]]:
    rows = db.query(
        """
        SELECT action_type, purpose, ex_date, record_date, ratio, amount_per_share, status
        FROM corporate_actions WHERE security_id = ? AND (ex_date IS NULL OR ex_date >= ?)
        ORDER BY COALESCE(ex_date, record_date, announced_at) DESC LIMIT 30
        """,
        [security_id, since.isoformat()],
    )
    return [dict(r) for r in rows]


def broker_calls(db: Any, security_id: int, since: datetime) -> list[dict[str, Any]]:
    try:
        rows = db.query(
            """
            SELECT broker, rating, action, target, upside_stated, called_at
            FROM broker_calls WHERE security_id = ? AND called_at >= ? ORDER BY called_at DESC LIMIT 20
            """,
            [security_id, to_db(since)],
        )
    except Exception:  # noqa: BLE001 - an older database without the table
        return []
    return [dict(r) for r in rows]


def dividend_yield(actions: list[dict[str, Any]], close: float | None, today: date) -> float | None:
    """Dividends with an ex-date in the last year, over the price (%)."""
    year_ago = (today - timedelta(days=365)).isoformat()
    paid = sum(a["amount_per_share"] or 0 for a in actions
               if (a["action_type"] or "").lower() in {"dividend", "special_dividend"} and a["ex_date"]
               and year_ago <= a["ex_date"] <= today.isoformat())
    return _r(paid / close * 100, 2) if paid and close else None


def analyse(db: Any, store: HistoryStore, symbol: str, *, now: datetime) -> dict[str, Any]:
    """Everything the tab shows for one stock (the AI outlook comes separately)."""
    stock = find(db, symbol)
    key = stock["nse_symbol"].upper()
    series = load_daily(store, equity_key(key))
    source = "Dhan daily candles"
    if len(series) < 2:
        series = daily_from_quotes(db, stock["id"])
        source = "NSE end-of-day quotes stored here"
    price = price_summary(series, key, volumes(store, key))
    price["source"] = source if price.get("available") else None
    today = now.date()
    actions = corporate_actions(db, stock["id"], today - timedelta(days=400))
    week = news(db, stock["id"], now - timedelta(days=NEWS_DAYS))
    tone = {label: sum(1 for n in week if (n["sentiment"] or "").lower() == label) for label in ("positive", "negative", "neutral")}
    return {
        "stock": {"symbol": key, "name": stock["company_name"], "isin": stock["isin"], "bse_code": stock["bse_code"],
                  "sector": stock["sector"], "series": stock["series"], "face_value": stock["face_value"],
                  "in_fno": bool(stock["in_fno"]), "market_cap_band": stock["market_cap_band"]},
        "price": price,
        "chart": {period: chart(series, period)["points"] for period in ("1Y", "5Y")} if len(series) > 1 else {},
        "dividend_yield_pct": dividend_yield(actions, price.get("close"), today),
        "news": week,
        "news_tone": tone,
        "filings": filings(db, stock["id"], now - timedelta(days=FILING_DAYS)),
        "corporate_actions": actions,
        "broker_calls": broker_calls(db, stock["id"], now - timedelta(days=CALL_DAYS)),
        "fundamentals_note": (
            "Shareholding, results, balance sheet and cash flow come from the BharatStock API (companies' statutory "
            "filings, licensed) when its key is set - never from NSE's website or Screener, whose terms forbid "
            "automated collection and copying."
        ),
        "as_of": now.isoformat(timespec="minutes"),
    }


__all__ = ["StockNotFound", "analyse", "find", "price_summary", "search", "NEWS_DAYS"]
