"""Chart data and dashboard search.

``/api/market/overview`` and ``/api/securities/{id}/prices`` feed the charts;
the ``q`` / ``event_types`` parameters feed the search box and the action
filters on every tab. What matters most here is that derived numbers say what
they were derived from, that nothing is invented where the file is silent, and
that the stock view keeps unconfirmed items off the confirmed record.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
)
from backend.database.repositories.market import DailyQuoteRepository
from backend.database.repositories.securities import SecurityRepository
from backend.models.enums import ConfirmationStatus
from backend.utils.timeutils import IST, now_utc

from backend.api.state import set_state
from tests.test_api_market import StubProvider, make_client
from tests.test_premarket_report import make_event

DAYS = [date(2026, 9, 21) + timedelta(days=i) for i in range(5)]  # Mon..Fri


@pytest.fixture
def market(db, registry):
    registry.sync_to_database(db)
    securities = SecurityRepository(db)
    daily = DailyQuoteRepository(db)
    it = db.insert("sectors", {"sector": "Information Technology", "display_name": "IT",
                               "created_at": now_utc().isoformat()})

    ids = {}
    # Six NIFTY 50 members, so the equal-weight line has enough of them.
    for n, symbol in enumerate(["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]):
        ids[symbol], _, _ = securities.upsert_from_exchange(
            isin=f"INE00000{n}A01", nse_symbol=symbol, company_name=f"{symbol} Limited",
            indices=["NIFTY50", "NIFTY500"], sector_id=it if symbol in ("AAA", "BBB") else None,
        )
    for day_index, day in enumerate(DAYS):
        for n, (symbol, security_id) in enumerate(ids.items()):
            prev = 100.0 + day_index
            # AAA rises every day, BBB falls, the rest are flat.
            close = prev * (1.05 if symbol == "AAA" else 0.97 if symbol == "BBB" else 1.0)
            daily.store(
                security_id=security_id, trading_date=day.isoformat(), prev_close=prev,
                open=prev, high=max(prev, close) + 1, low=min(prev, close) - 1, close=close,
                volume=1_000_000 * (n + 1), avg_volume_20d=500_000.0 if symbol == "CCC" else None,
                provider="nse_bhavcopy",
            )
    return ids


@pytest.fixture
def client(db, settings, calendar, registry, market):
    made = make_client(db, settings, calendar, registry, provider=StubProvider("eod", delayed=True))
    with made as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# market overview
# --------------------------------------------------------------------------- #

def test_overview_with_no_prices_says_so(db, settings, calendar, registry):
    registry.sync_to_database(db)
    with make_client(db, settings, calendar, registry, provider=StubProvider("eod")) as c:
        payload = c.get("/api/market/overview").json()
    set_state(None)
    assert payload["trading_date"] is None
    assert "no end-of-day data" in payload["note"]


def test_overview_breadth_and_movers(client):
    payload = client.get("/api/market/overview").json()
    assert payload["trading_date"] == DAYS[-1].isoformat()
    assert "not a live feed" in payload["note"]
    assert payload["breadth"] == {"advancing": 1, "declining": 1, "unchanged": 4,
                                  "no_previous_close": 0}
    assert [g["symbol"] for g in payload["gainers"]] == ["AAA"]
    assert [g["symbol"] for g in payload["losers"]] == ["BBB"]
    # Only a stock with a 20-day baseline has a volume ratio.
    assert [u["symbol"] for u in payload["unusual_volume"]] == ["CCC"]
    assert payload["most_active"][0]["symbol"] == "FFF"
    assert len(payload["breadth_history"]) == 5


def test_sectors_use_the_median_and_only_assigned_stocks(client):
    sectors = client.get("/api/market/overview").json()["sectors"]
    assert [s["sector"] for s in sectors] == ["IT"]
    assert sectors[0]["stocks"] == 2
    assert sectors[0]["median_change_pct"] == pytest.approx(1.0)  # median of +5 and -3


def test_the_equal_weight_line_is_labelled_as_not_the_index(client):
    line = client.get("/api/market/overview").json()["equal_weight_nifty50"]
    assert "not the official index" in line["label"]
    assert line["points"][0]["level"] == 100.0
    assert len(line["points"]) == 5


# --------------------------------------------------------------------------- #
# one stock
# --------------------------------------------------------------------------- #

def test_prices_are_in_date_order_with_stats(client, market):
    payload = client.get(f"/api/securities/{market['AAA']}/prices").json()
    assert payload["security"]["symbol"] == "AAA"
    assert [b["date"] for b in payload["bars"]] == [d.isoformat() for d in DAYS]
    stats = payload["stats"]
    assert stats["sessions"] == 5
    assert stats["change_pct"] == pytest.approx(5.0)
    assert stats["up_sessions"] == 5
    assert stats["daily_volatility_pct"] is not None


def test_the_quick_view_has_the_candles_and_today_live(client, market, monkeypatch, tmp_path):
    """The search bar's view: the stock's stored daily candles before NSE's file, the file's own
    days as they are, and today from the live quote - labelled with its source and time."""
    from backend.api.routes import analysis, stock_analysis
    from backend.market_data import live, live_session
    from backend.market_data.history_store import HistoryStore

    store = HistoryStore(tmp_path / "history.db")
    earlier = [date(2026, 9, 16), date(2026, 9, 17), date(2026, 9, 18)]
    stamps = [int(datetime.combine(d, datetime.min.time(), tzinfo=IST).timestamp()) for d in earlier + [DAYS[0]]]
    store.put_candles("NSE:AAA", "1d", {"timestamp": stamps, "open": [90, 92, 95, 99], "high": [93, 96, 99, 106],
                                        "low": [89, 91, 94, 98], "close": [92, 95, 98, 104], "volume": [7, 8, 9, 10]})
    monkeypatch.setattr(analysis, "history_store", lambda: store)
    asked = []

    async def fresh(symbol):
        asked.append(symbol)

    async def quotes(segment, ids, *, full=False):
        return {ids[0]: {"last_price": 110.0, "ohlc": {"open": 106.0, "high": 111.0, "low": 105.5, "close": 105.0},
                         "volume": 3_000_000, "_source": "Upstox"}}

    class Listed:
        def equity_id(self, symbol=None, isin=None):
            return 501 if symbol == "AAA" else None

    async def instruments():
        return Listed()

    monkeypatch.setattr(stock_analysis, "fresh_prices", fresh)
    monkeypatch.setattr(live, "configured", lambda: True)
    monkeypatch.setattr(live, "quotes", quotes)
    monkeypatch.setattr("backend.market_data.dhan_instruments.instruments", instruments)
    monkeypatch.setattr(live_session, "now_ist", lambda now=None: datetime(2026, 9, 28, 11, 5, tzinfo=IST))
    payload = client.get(f"/api/securities/{market['AAA']}/prices").json()
    assert asked == ["AAA"]
    dates = [b["date"] for b in payload["bars"]]
    assert dates == ["2026-09-16", "2026-09-17", "2026-09-18", *[d.isoformat() for d in DAYS], "2026-09-28"]
    # NSE's file wins on its own days (the candle of 21 Sep closed at 104; the file says 105).
    assert payload["bars"][3]["close"] == pytest.approx(105.0) and payload["bars"][2]["close"] == 98
    today = payload["bars"][-1]
    assert today["live"] is True and today["close"] == 110.0 and today["change_pct"] == pytest.approx(4.76)
    assert payload["live"] == {"as_of": "11:05", "source": "Upstox"}
    assert payload["stats"]["last_close"] == 110.0 and "Today live from Upstox at 11:05" in payload["note"]
    # Before the open there is no today.
    monkeypatch.setattr(live_session, "now_ist", lambda now=None: datetime(2026, 9, 28, 9, 0, tzinfo=IST))
    early = client.get(f"/api/securities/{market['AAA']}/prices").json()
    assert early["live"] is None and early["bars"][-1]["date"] == DAYS[-1].isoformat()


def test_too_few_sessions_leave_figures_empty_not_zero(client, market, db):
    lonely, _, _ = SecurityRepository(db).upsert_from_exchange(
        isin="INE999Z01011", nse_symbol="ONE", company_name="One Day Limited")
    DailyQuoteRepository(db).store(security_id=lonely, trading_date=DAYS[-1].isoformat(),
                                   prev_close=None, open=10, high=11, low=9, close=10.5,
                                   volume=100, provider="nse_bhavcopy")
    stats = client.get(f"/api/securities/{lonely}/prices").json()["stats"]
    assert stats["sessions"] == 1
    assert stats["change_pct"] is None
    assert stats["daily_volatility_pct"] is None
    assert stats["return_5d_pct"] is None


def test_the_stock_view_keeps_unconfirmed_items_apart(client, market, db):
    at = datetime(2026, 9, 24, 10, 0, tzinfo=IST)
    make_event(db, event_key="c", canonical_headline="AAA wins an order",
               confirmation_status=ConfirmationStatus.CONFIRMED, event_at=at,
               event_type="big_order", primary_security_id=market["AAA"])
    make_event(db, event_key="r", canonical_headline="AAA said to be in talks",
               confirmation_status=ConfirmationStatus.RUMOUR, event_at=at,
               event_type="acquisition", primary_security_id=market["AAA"])
    payload = client.get(f"/api/securities/{market['AAA']}/prices").json()
    assert [e["headline"] for e in payload["events"]] == ["AAA wins an order"]
    assert payload["events"][0]["date"] == "2026-09-24"
    assert [e["headline"] for e in payload["unconfirmed_events"]] == ["AAA said to be in talks"]
    assert "never drawn on the chart" in payload["unconfirmed_note"]


def test_unknown_stock_is_404(client):
    assert client.get("/api/securities/999999/prices").status_code == 404


# --------------------------------------------------------------------------- #
# search and filters
# --------------------------------------------------------------------------- #

def test_events_search_by_symbol_and_filter_by_type(client, market, db):
    at = datetime(2026, 9, 24, 10, 0, tzinfo=IST)
    make_event(db, event_key="d", canonical_headline="Board recommends final dividend",
               confirmation_status=ConfirmationStatus.CONFIRMED, event_at=at,
               event_type="dividend", primary_security_id=market["AAA"])
    make_event(db, event_key="b", canonical_headline="Bonus issue approved",
               confirmation_status=ConfirmationStatus.CONFIRMED, event_at=at,
               event_type="bonus_issue", primary_security_id=market["BBB"])
    by_symbol = client.get("/api/events", params={"q": "aaa"}).json()["events"]
    assert [e["headline"] for e in by_symbol] == ["Board recommends final dividend"]
    by_words = client.get("/api/events", params={"q": "bonus"}).json()["events"]
    assert [e["nse_symbol"] for e in by_words] == ["BBB"]
    both = client.get("/api/events", params={"event_types": "dividend,bonus_issue"}).json()
    assert both["count"] == 2


def test_announcements_search_the_stated_company(client, db):
    source_id = db.query_one("SELECT id FROM sources LIMIT 1")["id"]
    repo = AnnouncementRepository(db)
    repo.store(source_id=source_id, exchange="NSE", subject="Outcome of board meeting",
               category="Board Meeting", raw_metadata={"symbol": "AAA", "company_name": "AAA Limited"},
               exchange_disseminated_at=now_utc())
    repo.store(source_id=source_id, exchange="NSE", subject="Record date for dividend",
               category="Dividend", raw_metadata={"symbol": "ZZZ", "company_name": "Zed Limited"},
               exchange_disseminated_at=now_utc())
    found = client.get("/api/announcements", params={"q": "zed"}).json()["announcements"]
    assert [a["symbol"] for a in found] == ["ZZZ"]
    assert client.get("/api/announcements", params={"q": "board"}).json()["count"] == 1


def test_corporate_actions_search_and_several_types(client, db, market):
    repo = CorporateActionRepository(db)
    repo.store(security_id=market["AAA"], action_type="dividend", symbol="AAA",
               company_name="AAA Limited", ex_date="2026-10-01", purpose="Final dividend")
    repo.store(security_id=market["BBB"], action_type="bonus_issue", symbol="BBB",
               company_name="BBB Limited", ex_date="2026-10-02", purpose="Bonus 1:1")
    repo.store(security_id=market["CCC"], action_type="stock_split", symbol="CCC",
               company_name="CCC Limited", ex_date="2026-10-03", purpose="Split")
    two = client.get("/api/corporate-actions",
                     params={"action_type": "dividend,bonus_issue", "upcoming_only": "false"}).json()
    assert sorted(a["action_type"] for a in two["corporate_actions"]) == ["bonus_issue", "dividend"]
    one = client.get("/api/corporate-actions", params={"q": "ccc"}).json()
    assert [a["symbol"] for a in one["corporate_actions"]] == ["CCC"]


def test_rumours_show_the_newest_items_not_the_first_stored(client, db):
    """The list used to take the first rows ever stored, so it never moved on."""
    base = datetime(2026, 9, 24, 9, 0, tzinfo=IST)
    for day in range(4):
        make_event(db, event_key=f"rep{day}", canonical_headline=f"Report from day {day}",
                   confirmation_status=ConfirmationStatus.REPORTED,
                   event_at=base + timedelta(days=day))
    found = client.get("/api/rumours", params={"limit": 2}).json()["events"]
    assert [e["headline"] for e in found] == ["Report from day 3", "Report from day 2"]


def test_rumour_search_stays_within_rumours(client, db, market):
    at = datetime(2026, 9, 24, 10, 0, tzinfo=IST)
    make_event(db, event_key="rr", canonical_headline="AAA said to plan a buyback",
               confirmation_status=ConfirmationStatus.RUMOUR, event_at=at,
               primary_security_id=market["AAA"])
    make_event(db, event_key="cc", canonical_headline="AAA confirms buyback",
               confirmation_status=ConfirmationStatus.CONFIRMED, event_at=at,
               primary_security_id=market["AAA"])
    found = client.get("/api/rumours", params={"q": "buyback"}).json()["events"]
    assert [e["headline"] for e in found] == ["AAA said to plan a buyback"]
