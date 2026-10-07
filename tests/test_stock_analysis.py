"""The Stock Analysis tab.

What must hold:

* a stock is found by its NSE symbol; an unknown one is a 404;
* its price summary comes from its stored daily candles (returns from a
  week to five years, the 52-week range, the year's worst fall, volume
  against its average), else from NSE's stored end-of-day quotes;
* the last week's news linked to it is listed with its status and tone,
  older news is not; filings, corporate actions and the dividend yield too;
* the AI outlook asks Gemini with the stock's figures and headlines only,
  keeps one answer per day, refuses buy / sell wording by prompt, and falls
  back to a plain reading (saying so) without a key or when Gemini fails;
* financial statements are not shown, and the page says why.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

import pytest

from backend.analysis import stock_ai
from backend.api.routes import assistant as assistant_route
from backend.api.routes import stock_analysis as route
from backend.api.state import get_state
from backend.market_data import dhan_client
from backend.market_data.history_store import IST, HistoryStore
from backend.models.enums import ConfirmationStatus, Sentiment
from backend.utils.timeutils import to_db
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures

NOW = datetime(2026, 10, 2, 11, 0, tzinfo=IST)


@pytest.fixture
def analyst(make_client, monkeypatch, tmp_path):  # noqa: F811
    store = HistoryStore(tmp_path / "history.db")
    monkeypatch.setattr(route, "history_store", lambda: store)
    monkeypatch.setattr(route, "now_ist", lambda: NOW)
    monkeypatch.setattr(dhan_client, "configured", lambda: False)
    client = make_client()
    assert _signup(client, "asha1").status_code == 303
    db = get_state().db
    tcs = db.query_one("SELECT id FROM securities WHERE nse_symbol = 'TCS'")["id"]
    # 300 sessions of TCS: 3000 rising steadily to 3299, volume doubling in the last 20 days.
    day, closes, stamps, volumes = date(2025, 7, 1), [], [], []
    while len(closes) < 300:
        if day.weekday() < 5:
            closes.append(3000.0 + len(closes))
            stamps.append(int(datetime.combine(day, time(0, 0), tzinfo=IST).timestamp()))
            volumes.append(2000.0 if len(closes) > 280 else 1000.0)
        day += timedelta(days=1)
    store.put_candles("NSE:TCS", "1d", {"timestamp": stamps, "open": closes, "high": [c + 5 for c in closes],
                                        "low": [c - 5 for c in closes], "close": closes, "volume": volumes})
    from backend.database.repositories.events import EventRepository

    events = EventRepository(db)
    for key, headline, at, sentiment in (
        ("e1", "TCS wins a large deal", NOW - timedelta(days=2), Sentiment.POSITIVE),
        ("e2", "TCS faces a tax demand", NOW - timedelta(days=4), Sentiment.NEGATIVE),
        ("e3", "TCS old news", NOW - timedelta(days=20), Sentiment.POSITIVE),
    ):
        event_id = events.create(event_key=key, canonical_headline=headline, confirmation_status=ConfirmationStatus.REPORTED,
                                 event_at=at, event_type="big_order", category="business_event", sentiment=sentiment)
        db.insert("event_securities", {"event_id": event_id, "security_id": tcs, "relation": "primary"})
    db.insert("corporate_actions", {"security_id": tcs, "dedupe_key": "tcs-div-2026", "action_type": "dividend", "purpose": "Interim dividend",
                                    "ex_date": "2026-07-10", "amount_per_share": 33.0, "status": "completed",
                                    "created_at": to_db(NOW), "updated_at": to_db(NOW)})
    return client, store


def test_a_stock_summary(analyst):
    client, _ = analyst
    result = client.get("/api/stock-analysis/tcs").json()
    assert result["stock"]["symbol"] == "TCS" and result["stock"]["name"].startswith("Tata Consultancy")
    price = result["price"]
    assert price["available"] and price["close"] == 3299 and price["source"] == "Dhan daily candles"
    assert price["change_pct"]["1W"] == pytest.approx((3299 / 3294 - 1) * 100, abs=0.01)
    assert price["change_pct"]["6M"] is not None and price["change_pct"]["5Y"] is None   # not that much history
    assert price["max_fall_1y_pct"] == 0 and price["trend"]
    assert price["volume_20d_vs_1y"] > 1.5
    assert [n["headline"] for n in result["news"]] == ["TCS wins a large deal", "TCS faces a tax demand"]
    assert result["news_tone"] == {"positive": 1, "negative": 1, "neutral": 0}
    assert result["dividend_yield_pct"] == pytest.approx(33 / 3299 * 100, abs=0.01)
    assert len(result["chart"]["1Y"]) > 200
    assert "BharatStock" in result["fundamentals_note"] and result["prices_note"].startswith("No Dhan or Upstox token")
    assert client.get("/api/stock-analysis/NOSUCH").status_code == 404


def test_the_ai_outlook_and_its_fallbacks(analyst, monkeypatch):
    client, _ = analyst
    monkeypatch.setattr(assistant_route, "_api_key", lambda: None)
    plain = client.get("/api/stock-analysis/TCS/ai").json()
    assert plain["by"] == "rules" and "No GEMINI_API_KEY" in plain["note"] and plain["outlook"] == "mixed"
    assert "sent" not in plain                                   # nothing went to Google

    sent = []

    async def gemini(url, body, headers, timeout):
        sent.append(body)
        answer = {"summary": "TCS won a deal and faces a tax demand.", "outlook": "mixed",
                  "reasons": ["a large deal", "a tax demand"], "risks": ["the tax case"], "watch": ["the results"]}
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}

    monkeypatch.setattr(assistant_route, "_api_key", lambda: "key")
    monkeypatch.setattr(assistant_route, "_post", gemini)
    view = client.get("/api/stock-analysis/TCS/ai").json()
    assert view["by"] == "ai" and view["outlook"] == "mixed" and view["reasons"] == ["a large deal", "a tax demand"]
    data = json.loads(sent[0]["contents"][0]["parts"][0]["text"])
    assert [n["headline"] for n in data["news_last_week"]] == ["TCS wins a large deal", "TCS faces a tax demand"]
    assert "watchlist" not in json.dumps(data) and "Do NOT recommend buying" in sent[0]["system_instruction"]["parts"][0]["text"]
    assert "public market information" in view["sent"]
    again = client.get("/api/stock-analysis/TCS/ai").json()
    assert again["cached"] and len(sent) == 1                     # one answer per stock per day
    client.get("/api/stock-analysis/TCS/ai", params={"refresh": "true"})
    assert len(sent) == 2

    async def broken(url, body, headers, timeout):
        return 503, None

    monkeypatch.setattr(assistant_route, "_post", broken)
    fallback = client.get("/api/stock-analysis/TCS/ai", params={"refresh": "true"}).json()
    assert fallback["by"] == "rules" and "Gemini did not give an outlook" in fallback["note"]


def test_a_model_answer_is_kept_within_bounds():
    view = stock_ai._parse('Here: {"summary": "x", "outlook": "BUY", "reasons": ["a"], "risks": [], "watch": []}')
    assert view["outlook"] == "insufficient"                     # only the four outlooks are allowed


def test_without_candles_the_end_of_day_quotes_are_used(analyst):
    client, store = analyst
    db = get_state().db
    reliance = db.query_one("SELECT id FROM securities WHERE nse_symbol = 'RELIANCE'")["id"]
    for i, day in enumerate(("2026-09-28", "2026-09-29", "2026-09-30")):
        db.insert("daily_quotes", {"security_id": reliance, "trading_date": day, "close": 1400.0 + i * 10,
                                   "open": 1400.0, "high": 1430.0, "low": 1390.0, "created_at": to_db(NOW)})
    price = client.get("/api/stock-analysis/RELIANCE").json()["price"]
    assert price["available"] and price["close"] == 1420 and price["source"] == "NSE end-of-day quotes stored here"


def test_without_dhan_the_prices_come_from_upstox(tmp_path, monkeypatch):
    """Dhan's token expired: the stock's history is fetched through Upstox, not left at a few weeks."""
    import asyncio

    from backend.market_data import equity_history, live
    from backend.market_data.dhan_instruments import Instruments

    store = HistoryStore(tmp_path / "history.db")
    monkeypatch.setattr(route, "history_store", lambda: store)
    monkeypatch.setattr(route, "now_ist", lambda: NOW)
    monkeypatch.setattr(live, "configured", lambda: True)

    async def listed():
        return Instruments(by_symbol={"ADANIPORTS": 15083})

    asked = []

    async def fetch_daily(store_, symbol):
        asked.append(symbol)
        return equity_history.Fetched(pieces=2, rows=3000, source="Upstox")

    monkeypatch.setattr(route, "instruments", listed)
    monkeypatch.setattr(route, "fetch_daily", fetch_daily)
    monkeypatch.setattr(route, "_FETCHED", {})
    assert asyncio.run(route.fresh_prices("adaniports")) is None and asked == ["ADANIPORTS"]
    # Asked again within half an hour (the stock view refreshes every 10 seconds): not fetched again.
    assert asyncio.run(route.fresh_prices("ADANIPORTS")) is None and asked == ["ADANIPORTS"]

    async def refused(store_, symbol):
        return equity_history.Fetched(errors=["Upstox: rejected"], source="")

    monkeypatch.setattr(route, "fetch_daily", refused)
    monkeypatch.setattr(route, "_FETCHED", {})
    assert "could not be fetched (Upstox: rejected)" in asyncio.run(route.fresh_prices("ADANIPORTS"))
