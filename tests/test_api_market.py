"""API tests for the live-market, movers and alerts routes (Phase 6).

These exist mainly to hold the routes to the one thing that matters most here:
a delayed quote must never reach the client looking live, and a list that
cannot be complete must say why.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.market import DailyQuoteRepository
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.market_data.base import MarketDataProvider, ProviderCapabilities, Quote
from backend.market_data.manager import MarketDataManager
from backend.models.enums import MovementDirection, ReferenceType, TriggerType
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.movement_scanner.scanner import Trigger
from backend.utils.timeutils import IST, now_utc

TRIGGER_TIME = datetime(2026, 9, 25, 11, 30, tzinfo=IST)


class StubProvider(MarketDataProvider):
    """A provider whose delay the test controls."""

    def __init__(self, name="stub", *, delayed=False, serves=("RELIANCE", "TCS")):
        super().__init__({})
        self.name = name
        self._delayed = delayed
        self._serves = list(serves)

    @property
    def capabilities(self):
        return ProviderCapabilities(delay_seconds=3600 if self._delayed else 0)

    def is_configured(self):
        return True

    async def get_quotes(self, symbols):
        return {
            symbol: Quote(
                symbol=symbol,
                last_price=100.0,
                as_of=now_utc(),
                provider=self.name,
                delayed=self._delayed,
                prev_close=95.0,
                open=96.0,
                volume=1_000_000,
            )
            for symbol in symbols
            if symbol in self._serves
        }

    async def get_intraday(self, symbol, start, end, *, interval_seconds=60):
        return []


@pytest.fixture
def seeded(db, registry):
    registry.sync_to_database(db)
    securities = SecurityRepository(db)
    reliance, _, _ = securities.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE",
        company_name="Reliance Industries Limited", indices=["NIFTY50", "NIFTY500"],
    )
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited", indices=["NIFTY50"],
    )
    WatchlistRepository(db).add(security_id=reliance)

    DailyQuoteRepository(db).store(
        security_id=reliance, trading_date="2026-09-25",
        prev_close=1219.2, open=1210.5, high=1230.0, low=1208.0, close=1226.0,
        volume=13_138_735, avg_volume_20d=9_000_000.0, delivery_pct=63.26,
        provider="nse_bhavcopy",
    )

    MovementAlertRepository(db).store(
        Trigger(
            security_id=reliance, symbol="RELIANCE",
            trigger_type=TriggerType.PRICE_WINDOW.value,
            direction=MovementDirection.UP.value,
            reference_type=ReferenceType.ROLLING_LOW.value,
            window_minutes=120, threshold_pct=7.0,
            start_time=TRIGGER_TIME - timedelta(minutes=110),
            trigger_time=TRIGGER_TIME,
            price_start=1150.0, price_trigger=1232.0, change_pct=7.13,
            change_from_prev_close_pct=1.05, change_from_open_pct=1.78,
            volume=13_138_735, volume_ratio=1.46, price_band_pct=None,
            on_watchlist=True,
        )
    )
    return {"reliance": reliance, "tcs": tcs}


def make_client(db, settings, calendar, registry, *, provider):
    state = AppState(
        settings=settings, db=db, calendar=calendar, registry=registry,
        run_startup_jobs=False,
    )
    # The route reads state.market_data, so the stub goes there.
    state._market_data = MarketDataManager(settings, providers=[provider])
    set_state(state)
    return TestClient(build_app(state), client=("127.0.0.1", 50000))


@pytest.fixture
def delayed_client(db, settings, calendar, registry, seeded):
    client = make_client(
        db, settings, calendar, registry, provider=StubProvider("eod", delayed=True)
    )
    with client as test_client:
        yield test_client
    set_state(None)


@pytest.fixture
def live_client(db, settings, calendar, registry, seeded):
    client = make_client(
        db, settings, calendar, registry, provider=StubProvider("broker", delayed=False)
    )
    with client as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

def test_status_says_there_are_no_live_prices(delayed_client):
    payload = delayed_client.get("/api/market/status").json()
    assert payload["has_live_prices"] is False
    assert "NO LIVE PRICES" in payload["summary"]
    assert payload["delayed"] is True
    assert "robots.txt" in payload["why_no_free_live_feed"]


def test_status_says_when_prices_are_live(live_client):
    payload = live_client.get("/api/market/status").json()
    assert payload["has_live_prices"] is True
    assert "live prices" in payload["summary"]
    assert payload["delayed"] is False


def test_status_lists_the_alert_channels(delayed_client):
    payload = delayed_client.get("/api/market/status").json()
    names = {channel["name"] for channel in payload["alert_channels"]}
    assert "console" in names


# --------------------------------------------------------------------------- #
# /api/live
# --------------------------------------------------------------------------- #

def test_every_delayed_quote_is_flagged_on_its_own_row(delayed_client):
    """A closing price must not reach the client looking live."""
    payload = delayed_client.get("/api/live").json()
    assert payload["quotes"]
    for row in payload["quotes"]:
        assert row["delayed"] is True
        assert row["staleness_note"].startswith("DELAYED")


def test_a_live_quote_is_not_flagged_delayed(live_client):
    payload = live_client.get("/api/live").json()
    assert payload["quotes"]
    assert all(row["delayed"] is False for row in payload["quotes"])


def test_the_watchlist_is_listed_first_and_marked(delayed_client):
    payload = delayed_client.get("/api/live").json()
    assert payload["quotes"][0]["watched"] is True
    assert payload["quotes"][0]["symbol"] == "RELIANCE"


def test_a_symbol_nobody_served_is_reported_not_omitted(delayed_client):
    payload = delayed_client.get("/api/live?symbols=RELIANCE,NOSUCHSYM").json()
    assert "NOSUCHSYM" in payload["not_covered"]
    assert all(row["symbol"] != "NOSUCHSYM" for row in payload["quotes"])


def test_the_live_view_carries_the_data_status(delayed_client):
    payload = delayed_client.get("/api/live").json()
    assert payload["data"]["has_live_prices"] is False
    assert "market_open" in payload


# --------------------------------------------------------------------------- #
# /api/movers
# --------------------------------------------------------------------------- #

def test_movers_records_all_three_change_measures(delayed_client):
    """A gap-up that drifted to +7% must be distinguishable from a climb."""
    payload = delayed_client.get("/api/movers").json()
    assert payload["count"] == 1

    alert = payload["alerts"][0]
    assert alert["change_pct"] == pytest.approx(7.13)
    assert alert["change_from_prev_close_pct"] == pytest.approx(1.05)
    assert alert["change_from_open_pct"] == pytest.approx(1.78)
    assert alert["reference_type"] == ReferenceType.ROLLING_LOW.value
    assert alert["on_watchlist"] is True


def test_movers_says_when_the_list_cannot_be_complete(delayed_client):
    """Without a live feed, intraday movement cannot be detected at all."""
    payload = delayed_client.get("/api/movers").json()
    assert payload["note"]
    assert "cannot be detected" in payload["note"]


def test_movers_has_no_caveat_when_prices_are_live(live_client):
    payload = live_client.get("/api/movers").json()
    assert payload["note"] is None


def test_movers_reports_the_configuration_it_used(delayed_client):
    payload = delayed_client.get("/api/movers").json()
    config = payload["config"]
    assert config["reference"] == ReferenceType.ROLLING_LOW.value
    # The spec's headline window must be among them.
    assert any(
        window["minutes"] == 120 and window["price_change_pct"] == 7
        for window in config["windows"]
    )


def test_movers_can_be_filtered_to_the_watchlist(delayed_client):
    assert delayed_client.get("/api/movers?watchlist_only=true").json()["count"] == 1


def test_a_malformed_date_is_rejected(delayed_client):
    assert delayed_client.get("/api/movers?date=25-09-2026").status_code == 400


# --------------------------------------------------------------------------- #
# /api/alerts and /api/market/daily
# --------------------------------------------------------------------------- #

def test_the_alerts_route_explains_the_watchlist_rule(delayed_client):
    payload = delayed_client.get("/api/alerts").json()
    assert "always alerts" in payload["note"]
    assert "min_importance" in payload


def test_daily_quotes_are_served_with_their_source(delayed_client):
    payload = delayed_client.get("/api/market/daily").json()
    assert payload["trading_date"] == "2026-09-25"
    assert "sec_bhavdata_full" in payload["source"]

    row = payload["quotes"][0]
    assert row["symbol"] == "RELIANCE"
    assert row["volume_ratio"] == pytest.approx(13_138_735 / 9_000_000)
    assert row["change_pct"] == pytest.approx((1226.0 - 1219.2) / 1219.2 * 100)
    assert row["delivery_pct"] == 63.26


def test_a_forced_scan_on_delayed_data_notifies_nothing(delayed_client):
    """Triggers from end-of-day data are stored, never announced as live."""
    payload = delayed_client.post("/api/market/scan?force=true").json()
    assert payload["delayed"] is True
    assert payload["alerts_sent"] == 0


def test_the_phase_six_sections_are_now_live(delayed_client):
    payload = delayed_client.get("/api/sections").json()
    by_id = {section["id"]: section for section in payload["sections"]}

    assert by_id["live"]["available"] is True
    assert by_id["movers"]["available"] is True
    # Phase 7 delivered investigations; Phase 9 delivered History.
    assert by_id["investigation"]["available"] is True
    assert by_id["history"]["available"] is True
