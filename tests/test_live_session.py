"""The Overview and Analysis with a live today.

What must hold:

* a live today is added only on a trading day, from the open, with a live source
  set up, and only while the stored data stops before today;
* the Overview then shows today from live quotes - the same stocks as the latest
  file, today's change and volume so far - as the last of its sessions, labelled
  live with its time and how many stocks were quoted; without quotes it is the
  stored view, unchanged;
* the Analysis cards and chart take today's live level as the last day, labelled
  live; a stored close for today is never replaced by a live one.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time

import pytest

from backend.analysis import indices
from backend.api.routes import analysis as overview_route
from backend.api.routes import market_analysis
from backend.market_data import live, live_session
from backend.market_data.history_store import IST, HistoryStore
from tests.history_fixtures import add_daily, build_daily
from tests.test_api_analysis import DAYS, client, market  # noqa: F401 - fixtures

LIVE_DAY = date(2026, 9, 28)        # the Monday after the stored week


@pytest.fixture(autouse=True)
def _fresh():
    overview_route._OVERVIEW_CACHE.clear()
    market_analysis._CACHE.clear()
    yield
    overview_route._OVERVIEW_CACHE.clear()
    market_analysis._CACHE.clear()


class Calendar:
    def __init__(self, holidays=()):
        self.holidays = set(holidays)

    def is_trading_day(self, day):
        return day.weekday() < 5 and day not in self.holidays


def test_when_a_live_today_belongs(monkeypatch):
    monday = datetime(2026, 9, 28, 10, 0, tzinfo=IST)
    assert live_session.today_live("2026-09-25", now=monday, calendar=Calendar()) is None    # no source
    monkeypatch.setattr(live, "configured", lambda: True)
    assert live_session.today_live("2026-09-25", now=monday, calendar=Calendar()) == date(2026, 9, 28)
    assert live_session.today_live("2026-09-25", now=monday.replace(hour=9, minute=10), calendar=Calendar()) is None
    assert live_session.today_live("2026-09-28", now=monday, calendar=Calendar()) is None    # today is stored
    assert live_session.today_live(None, now=monday, calendar=Calendar()) == date(2026, 9, 28)
    assert live_session.today_live("2026-09-25", now=monday, calendar=Calendar({date(2026, 9, 28)})) is None
    sunday = datetime(2026, 9, 27, 11, 0, tzinfo=IST)
    assert live_session.today_live("2026-09-25", now=sunday, calendar=Calendar()) is None
    # After the close, until the evening's file: still today's live figures.
    assert live_session.today_live("2026-09-25", now=monday.replace(hour=17), calendar=Calendar()) == date(2026, 9, 28)


def _live_overview(monkeypatch, market, quotes):
    monkeypatch.setattr(live_session, "today_live", lambda stored, **kw: LIVE_DAY)

    async def equity_quotes(members):
        assert {m["symbol"] for m in members} == set(market)          # the latest file's stocks
        assert all(m["isin"] for m in members)
        return quotes

    monkeypatch.setattr(live_session, "equity_quotes", equity_quotes)
    monkeypatch.setattr(live_session, "as_of", lambda moment=None: "10:42")


def test_the_overview_adds_today_from_live_quotes(client, market, monkeypatch):  # noqa: F811
    _live_overview(monkeypatch, market, {
        market["AAA"]: {"last": 120.0, "change_pct": -2.0, "volume": 2_000_000, "source": "Upstox"},
        market["BBB"]: {"last": 90.0, "change_pct": 3.0, "volume": 3_000_000, "source": "Upstox"},
        market["CCC"]: {"last": 104.0, "change_pct": 0.0, "volume": 1_000_000, "source": "Upstox"},
    })
    payload = client.get("/api/market/overview").json()
    assert payload["live"] is True and payload["live_as_of"] == "10:42"
    assert payload["trading_date"] == LIVE_DAY.isoformat()
    assert payload["sessions"] == [d.isoformat() for d in DAYS] + [LIVE_DAY.isoformat()]
    assert payload["breadth"] == {"advancing": 1, "declining": 1, "unchanged": 1, "no_previous_close": 0}
    assert [g["symbol"] for g in payload["gainers"]] == ["BBB"] and [g["symbol"] for g in payload["losers"]] == ["AAA"]
    assert payload["unusual_volume"][0]["symbol"] == "CCC" and payload["unusual_volume"][0]["volume_ratio"] == 2.0
    assert payload["breadth_history"][-1]["date"] == LIVE_DAY.isoformat()
    assert "live from Upstox as of 10:42" in payload["note"] and "3 of 6 stocks quoted" in payload["note"]
    assert payload["equal_weight_nifty50"]["points"][-1]["date"] == LIVE_DAY.isoformat()


def test_with_no_quotes_the_overview_is_the_stored_one(client, market, monkeypatch):  # noqa: F811
    _live_overview(monkeypatch, market, {})
    payload = client.get("/api/market/overview").json()
    assert payload["live"] is False and payload["trading_date"] == DAYS[-1].isoformat()
    assert "not a live feed" in payload["note"]


def test_a_live_level_is_the_analysis_last_day(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    days = build_daily(store, start=date(2025, 1, 6), sessions=300)
    day = "2030-01-02"
    candles = {"NIFTY": {"open": 25000.0, "high": 25100.0, "low": 24900.0, "close": 25050.0, "source": "Upstox"},
               "INDIAVIX": {"open": 13.0, "high": 13.5, "low": 12.8, "close": 13.1, "source": "Upstox"}}
    out = indices.overview(store, live=candles, day=day, live_as_of="11:05")
    nifty = next(card for card in out["indices"] if card["symbol"] == "NIFTY")
    assert out["live"] is True and nifty["as_of"] == day and nifty["close"] == 25050.0
    assert "live from Upstox as of 11:05" in out["note"]
    # An index with no live level keeps its stored last day.
    sensex = next(card for card in out["indices"] if card["symbol"] == "SENSEX")
    assert sensex["as_of"] == days[-1].isoformat()
    # A stored close for that day is never replaced by a live level.
    add_daily(store, "NIFTY", [date(2030, 1, 2)], [24000.0])
    again = indices.overview(store, live=candles, day=day, live_as_of="11:06")
    assert next(c for c in again["indices"] if c["symbol"] == "NIFTY")["close"] == 24000.0


def test_the_analysis_routes_go_live(tmp_path, monkeypatch):
    store = HistoryStore(tmp_path / "history.db")
    build_daily(store, start=date(2025, 1, 6), sessions=300)
    monkeypatch.setattr(market_analysis, "history_store", lambda: store)
    monkeypatch.setattr(live_session, "today_live", lambda stored, **kw: date(2030, 1, 2))
    monkeypatch.setattr(live_session, "as_of", lambda moment=None: "11:05")

    async def candles(symbols):
        return {s: {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "source": "Upstox"} for s in symbols}

    monkeypatch.setattr(live_session, "index_candles", candles)
    got = asyncio.run(market_analysis.analysis_indices())
    assert got["live"] is True and got["as_of"] == "2030-01-02"
    chart = asyncio.run(market_analysis.analysis_chart(symbol="NIFTY", period="6M"))
    assert chart["live"] is True and chart["points"][-1]["date"] == "2030-01-02"

    # No live today: the stored view, cached as before.
    monkeypatch.setattr(live_session, "today_live", lambda stored, **kw: None)
    stored = asyncio.run(market_analysis.analysis_indices())
    assert stored["live"] is False and stored["as_of"] != "2030-01-02"


def test_index_candles_from_the_live_quotes(monkeypatch):
    async def quotes(segment, ids, *, full=False):
        assert segment == "IDX_I"
        return {13: {"last_price": 25050.0, "ohlc": {"open": 24990.0, "high": 25100.0, "low": 24950.0, "close": 24980.0},
                     "_source": "Upstox"}}

    monkeypatch.setattr(live, "quotes", quotes)
    got = asyncio.run(live_session.index_candles(["NIFTY", "SENSEX"]))
    assert got == {"NIFTY": {"open": 24990.0, "high": 25100.0, "low": 24950.0, "close": 25050.0,
                             "prev_close": 24980.0, "source": "Upstox"}}
