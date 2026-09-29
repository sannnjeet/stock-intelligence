"""API tests for the pre-market and Daybook routes (Phase 5)."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.events import EventRepository
from backend.database.repositories.reports import PreMarketReportRepository
from backend.database.repositories.securities import SectorRepository, SecurityRepository
from backend.models.enums import ConfirmationStatus, Sentiment
from backend.premarket import PreMarketService
from backend.rendering.daybook import HEADING
from backend.utils.timeutils import IST

TRADING_DATE = "2025-08-11"
MONDAY_MORNING = datetime(2025, 8, 11, 7, 45, tzinfo=IST)


@pytest.fixture
def seeded(db, registry):
    registry.sync_to_database(db)
    sectors = SectorRepository(db)
    it_sector = sectors.get_or_create(
        sector="Information Technology", display_name="IT", importance=1.2
    )
    securities = SecurityRepository(db)
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited", sector_id=it_sector,
        indices=["NIFTY50"],
    )

    events = EventRepository(db)
    event_id = events.create(
        event_key="ev-order",
        canonical_headline="Tata Consultancy Services wins a Rs 2,000 crore deal",
        canonical_summary="TCS has won a multi-year contract.",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=MONDAY_MORNING, event_type="big_order", category="business_event",
        sentiment=Sentiment.POSITIVE,
        financial_value=2_000 * 10_000_000.0, financial_value_text="Rs 2,000 crore",
    )
    events.update_by_id(
        event_id,
        {"primary_security_id": tcs, "source_count": 2, "independent_source_count": 2},
    )
    return {"tcs": tcs}


@pytest.fixture
def client(db, settings, calendar, registry, seeded):
    state = AppState(
        settings=settings, db=db, calendar=calendar, registry=registry,
        run_startup_jobs=False,
    )
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# /api/premarket
# --------------------------------------------------------------------------- #

def test_premarket_generates_when_nothing_is_stored(client):
    # An explicit date is needed: without one the route reports today's window,
    # and the fixture's events sit in the 2025-08-11 Monday window.
    payload = client.get(f"/api/premarket?date={TRADING_DATE}&refresh=true").json()

    assert payload["window"]["start_display"].startswith("Friday")
    assert payload["window"]["end_display"].startswith("Monday")
    assert payload["sectors"]
    assert payload["sectors"][0]["display_name"] == "IT"


def test_premarket_returns_the_stored_report_by_default(client, db, settings, registry, calendar):
    generated = PreMarketService(db, settings, registry=registry).generate(
        TRADING_DATE, calendar=calendar, write_files=False
    )
    payload = client.get(f"/api/premarket?date={TRADING_DATE}").json()

    assert payload["stored"] is True
    assert payload["report_id"] == generated.report_id


def test_an_older_stored_report_says_a_newer_window_exists(client, db, settings, registry, calendar):
    """On a weekend the latest stored report is Friday's; Monday's is still open.

    The stored report here is for 11 Aug 2025, long before the session the
    calendar says comes next, so the payload must name that newer window.
    """
    PreMarketService(db, settings, registry=registry).generate(
        TRADING_DATE, calendar=calendar, write_files=False
    )
    payload = client.get("/api/premarket").json()

    newer = payload["newer_window"]
    assert newer is not None
    assert newer["trading_date"] > TRADING_DATE
    assert f"This is the {TRADING_DATE} report" in newer["note"]
    assert "08:25 IST" in newer["note"]


def test_the_current_report_has_no_newer_window(client, db, settings, registry, calendar):
    from backend.market_calendar.windows import get_premarket_window

    upcoming = get_premarket_window(None, calendar=calendar).trading_date
    PreMarketService(db, settings, registry=registry).generate(
        upcoming, calendar=calendar, write_files=False
    )
    assert client.get("/api/premarket").json()["newer_window"] is None


def test_a_preview_of_the_open_window_is_not_stored(client, db):
    before = db.scalar("SELECT COUNT(*) FROM pre_market_reports")
    payload = client.get("/api/premarket?refresh=true&store=false").json()
    assert payload["stored"] is False
    assert db.scalar("SELECT COUNT(*) FROM pre_market_reports") == before


def test_asking_for_a_past_date_with_nothing_stored_is_a_404(client):
    """It must not quietly build a report for an old date from today's data."""
    response = client.get("/api/premarket?date=2025-08-04")
    assert response.status_code == 404
    assert "refresh=true" in response.json()["detail"]


def test_refresh_generates_a_new_report(client, db, settings, registry, calendar):
    PreMarketService(db, settings, registry=registry).generate(
        TRADING_DATE, calendar=calendar, write_files=False
    )
    payload = client.get(f"/api/premarket?date={TRADING_DATE}&refresh=true&store=true").json()

    assert payload["stored"] is True
    # Append-only: the earlier report is still there.
    assert len(PreMarketReportRepository(db).for_date(TRADING_DATE)) == 2


def test_a_malformed_date_is_rejected(client):
    assert client.get("/api/premarket?date=11-08-2025").status_code == 400


def test_a_year_with_no_calendar_is_rejected(client):
    assert client.get("/api/premarket?date=2031-03-04&refresh=true").status_code == 422


def test_the_report_carries_its_coverage(client):
    payload = client.get(f"/api/premarket?date={TRADING_DATE}&refresh=true").json()
    assert "coverage" in payload
    assert "complete" in payload
    # Whether or not it is complete, the answer is explicit rather than absent.
    assert isinstance(payload["complete"], bool)


def test_history_is_append_only_and_says_so(client, db, settings, registry, calendar):
    service = PreMarketService(db, settings, registry=registry)
    service.generate(TRADING_DATE, calendar=calendar, write_files=False)
    service.generate(TRADING_DATE, calendar=calendar, write_files=False)

    payload = client.get("/api/premarket/history").json()
    assert payload["count"] == 2
    assert payload["stats"]["trading_dates"] == 1
    assert "append-only" in payload["note"]


# --------------------------------------------------------------------------- #
# renderings
# --------------------------------------------------------------------------- #

def test_markdown_route_returns_the_report(client):
    response = client.get(f"/api/premarket/markdown?date={TRADING_DATE}&refresh=true")
    assert response.status_code == 200
    assert "# Pre-Market Report" in response.text
    assert "## Sector → Stock → News" in response.text


def test_daybook_route_returns_the_daybook(client):
    response = client.get(f"/api/daybook?date={TRADING_DATE}&refresh=true")
    assert response.status_code == 200
    assert response.text.startswith(HEADING)
    assert "Daybook Summary" in response.text
    assert "Tata Consultancy Services Limited" in response.text


def test_the_stored_daybook_is_served_without_regenerating(client, db, settings, registry, calendar):
    PreMarketService(db, settings, registry=registry).generate(
        TRADING_DATE, calendar=calendar, write_files=False
    )
    text = client.get(f"/api/daybook?date={TRADING_DATE}").text
    row = PreMarketReportRepository(db).latest(TRADING_DATE)
    assert text == row["daybook_text"]


def test_the_premarket_section_is_now_live(client):
    payload = client.get("/api/sections").json()
    by_id = {section["id"]: section for section in payload["sections"]}

    assert by_id["premarket"]["available"] is True
    # Phases 6 and 7 delivered the market engine and investigations.
    assert by_id["investigation"]["available"] is True
    # Phase 9 delivered History.
    assert by_id["history"]["available"] is True
