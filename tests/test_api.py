"""API tests.

These check that the API is *honest*: sources with no adapter, jobs pending a
later phase, calendar warnings and window coverage gaps all have to be visible
in the responses, because the dashboard renders them directly.
"""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.sources import CoverageRepository, SourceRepository
from backend.models.enums import BackfillCapability
from backend.scheduler.scheduler import JobScheduler
from backend.utils.timeutils import IST


@pytest.fixture
def client(db, settings, calendar, registry):
    """A test client over real state, with the scheduler wired but not started."""
    registry.sync_to_database(db)
    scheduler = JobScheduler(db, settings=settings, calendar=calendar)
    scheduler.register_jobs()

    state = AppState(
        settings=settings,
        db=db,
        calendar=calendar,
        registry=registry,
        scheduler=scheduler,
        calendar_validation=calendar.validate(),
        # The tests must never reach the network: startup jobs collect from
        # live feeds.
        run_startup_jobs=False,
    )
    state.warn("test warning")
    set_state(state)
    app = build_app(state)
    with TestClient(app, client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# health / system
# --------------------------------------------------------------------------- #

def test_health(client):
    payload = client.get("/api/health").json()
    assert payload["status"] == "ok"
    # The phase advances as each one lands; the UI labels sections from it.
    assert payload["phase"] >= 2
    assert payload["database"]["schema_version"] >= 1
    assert "IST" in payload["now_ist"]
    assert payload["market_state"] in {"open", "closed", "unknown"}


def test_health_surfaces_startup_warnings(client):
    payload = client.get("/api/health").json()
    assert "test warning" in payload["warnings"]


def test_system_reports_row_counts_and_handler_inventory(client):
    payload = client.get("/api/system").json()
    assert payload["database"]["row_counts"]["sources"] > 0
    assert payload["database"]["row_counts"]["articles"] == 0
    assert "heartbeat" in payload["handlers"]["implemented"]
    for name in ("generate_premarket_report", "movement_scan_tick"):
        assert name in payload["handlers"]["implemented"]
    # Phases 1-6 implemented every scheduled job, so nothing is pending.
    assert payload["handlers"]["pending"] == {}


def test_system_states_plainly_that_no_market_data_exists_yet(client):
    payload = client.get("/api/system").json()
    assert payload["market_data"]["providers_configured"] == []
    assert "Phase 6" in payload["market_data"]["status"]


def test_config_route_redacts_secrets(client, monkeypatch):
    payload = client.get("/api/config").json()
    assert "secrets" in payload
    assert payload["secrets"]["broker"] in {"configured", "not configured"}
    assert "broker_api_key" not in str(payload)


# --------------------------------------------------------------------------- #
# sources
# --------------------------------------------------------------------------- #

def test_sources_route_lists_configured_sources(client, registry):
    payload = client.get("/api/sources").json()
    assert len(payload["sources"]) == len(registry.specs())
    names = {row["name"] for row in payload["sources"]}
    assert "nse_announcements" in names


def test_sources_route_flags_unimplemented_adapters(client):
    """Whatever still has no adapter must show as pending, not as healthy."""
    payload = client.get("/api/sources").json()
    by_name = {row["name"]: row for row in payload["sources"]}

    # News adapters exist from Phase 2, official ones from Phase 3.
    assert by_name["economic_times_markets"]["adapter_implemented"] is True
    for name in ("nse_announcements", "bse_announcements", "sebi_press_releases"):
        assert by_name[name]["adapter_implemented"] is True
        assert not by_name[name]["pending_adapter"]

    # BSE's corporate-action page serves only its SPA shell, so it must not
    # look like it is collecting.
    assert by_name["bse_corporate_actions"]["adapter_implemented"] is False
    assert by_name["bse_corporate_actions"]["pending_adapter"]
    assert by_name["bse_corporate_actions"]["health"] in {"unknown", "disabled"}

    assert "rss" in payload["registry"]["adapters_available"]
    assert payload["registry"]["adapters_pending"]


def test_sources_route_reports_backfill_capability(client):
    payload = client.get("/api/sources").json()
    by_name = {row["name"]: row for row in payload["sources"]}
    assert by_name["nse_announcements"]["backfill_capability"] == "date_range"
    assert by_name["economic_times_markets"]["backfill_capability"] == "recent_items_only"


def test_source_fetches_route(client, db):
    from backend.database.repositories.sources import FetchLogRepository

    repo = SourceRepository(db)
    source_id = repo.id_for("economic_times_markets")
    log = FetchLogRepository(db)
    log_id = log.start(source_id)
    log.finish(log_id, http_status=200, parse_ok=True, item_count=3)

    payload = client.get("/api/sources/economic_times_markets/fetches").json()
    assert len(payload["fetches"]) == 1
    assert payload["fetches"][0]["item_count"] == 3


def test_unknown_source_returns_404(client):
    assert client.get("/api/sources/nope/fetches").status_code == 404


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #

def test_jobs_route_marks_later_phase_jobs_pending(client):
    payload = client.get("/api/jobs").json()
    jobs = {job["name"]: job for job in payload["scheduler"]["jobs"]}
    assert jobs["heartbeat"]["state"] == "scheduled"
    assert jobs["generate_premarket_report"]["state"] == "scheduled"
    assert jobs["live_collection"]["state"] == "scheduled"
    assert jobs["movement_scan"]["state"] == "scheduled"
    # Any job still pending must name the phase that delivers it.
    for job in jobs.values():
        if job["state"] == "pending":
            assert job["pending_phase"]


def test_jobs_route_shows_gating(client):
    payload = client.get("/api/jobs").json()
    jobs = {job["name"]: job for job in payload["scheduler"]["jobs"]}
    assert jobs["movement_scan"]["trading_days_only"] is True
    assert jobs["movement_scan"]["market_hours_only"] is True


# --------------------------------------------------------------------------- #
# calendar and window
# --------------------------------------------------------------------------- #

def test_premarket_window_route_for_a_monday(client):
    payload = client.get("/api/calendar/premarket-window?date=2025-08-11").json()
    assert payload["trading_date"] == "2025-08-11"
    assert payload["previous_trading_date"] == "2025-08-08"
    assert payload["duration_hours"] == pytest.approx(65.5)
    assert payload["spans_weekend"] is True
    assert "Friday 15:00 IST -> Monday 08:30 IST" in payload["description"]
    assert "PRE-MARKET WINDOW" in payload["block"]


def test_premarket_window_route_defaults_to_today(client):
    payload = client.get("/api/calendar/premarket-window").json()
    assert payload["trading_date"]
    assert payload["previous_trading_date"] < payload["trading_date"]


def test_premarket_window_route_reports_no_coverage_yet(client):
    payload = client.get("/api/calendar/premarket-window?date=2025-08-11").json()
    assert payload["coverage"] == []
    assert payload["coverage_complete"] is False
    assert "No source has recorded coverage" in payload["coverage_note"]


def test_premarket_window_route_shows_a_recorded_gap(client, db):
    """The coverage block must show the gap, not hide it."""
    from datetime import datetime

    from backend.utils.timeutils import TimeWindow, from_db

    # Take the window straight from the API so the coverage row is keyed on
    # exactly the window the report will look up.
    described = client.get("/api/calendar/premarket-window?date=2025-08-11").json()
    stored = TimeWindow(from_db(described["start"]), from_db(described["end"]))
    source_id = SourceRepository(db).id_for("economic_times_markets")
    CoverageRepository(db).record(
        source_id=source_id,
        window=stored,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        covered_from=datetime(2025, 8, 10, 22, 40, tzinfo=IST),
        covered_to=stored.end,
        item_count=30,
        trading_date=date(2025, 8, 11),
    )

    payload = client.get("/api/calendar/premarket-window?date=2025-08-11").json()
    assert len(payload["coverage"]) == 1
    row = payload["coverage"][0]
    assert row["source"] == "economic_times_markets"
    assert row["complete"] is False
    assert "GAP" in row["gap_reason"]
    assert payload["coverage_complete"] is False


def test_calendar_session_route(client):
    holiday = client.get("/api/calendar/session?date=2025-08-15").json()
    assert holiday["is_trading_day"] is False
    assert holiday["name"] == "Independence Day"

    trading = client.get("/api/calendar/session?date=2025-08-12").json()
    assert trading["is_trading_day"] is True
    assert trading["open"] == "09:15"
    assert trading["close"] == "15:30"

    muhurat = client.get("/api/calendar/session?date=2025-10-21").json()
    assert muhurat["type"] == "muhurat"
    assert muhurat["is_trading_day"] is True
    assert muhurat["close"] == "14:45"


def test_calendar_validation_route(client):
    payload = client.get("/api/calendar/validation").json()
    assert payload["ok"] is True
    assert 2025 in payload["years_loaded"]


def test_bad_date_is_rejected(client):
    response = client.get("/api/calendar/session?date=12-08-2025")
    assert response.status_code == 400
    assert "YYYY-MM-DD" in response.json()["detail"]


def test_unknown_calendar_year_returns_422(client):
    response = client.get("/api/calendar/premarket-window?date=2031-03-04")
    assert response.status_code == 422
    assert "no entries for 2031" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# dashboard sections
# --------------------------------------------------------------------------- #

def test_sections_route_lists_all_ten_dashboard_sections(client):
    """The ten sections the spec names must all be present."""
    payload = client.get("/api/sections").json()
    ids = {section["id"] for section in payload["sections"]}
    assert {
        "premarket", "live", "corporate_actions", "business_events", "announcements",
        "rumours", "movers", "investigation", "history", "hot_stocks",
    } <= ids
    # Phase 2 adds a raw news-feed section on top of the spec's ten.
    assert "news" in ids


def test_sections_declare_which_phase_delivers_them(client):
    """A section is available only when its phase has actually landed."""
    payload = client.get("/api/sections").json()
    completed = set(payload["completed_phases"])
    for section in payload["sections"]:
        assert section["phase"] >= 1
        assert section["available"] is (section["phase"] in completed)
    assert payload["current_phase"] == max(completed)


def test_spec_sections_are_not_available_before_their_phase(client):
    """None of the spec's ten sections may claim data it does not have.

    A section is available exactly when the phase that fills it has landed -
    never earlier. That is the invariant worth holding as phases arrive; a
    fixed list of "not yet" sections only restates which phase is current.
    """
    payload = client.get("/api/sections").json()
    completed = set(payload["completed_phases"])
    for section in payload["sections"]:
        assert section["available"] is (section["phase"] in completed), section["id"]

    # Phase 3 delivered these two, so they must now be live.
    by_id = {section["id"]: section for section in payload["sections"]}
    assert by_id["announcements"]["available"] is True
    assert by_id["rumours"]["available"] is True
    # Phases 5 and 6 delivered these.
    for section_id in ("premarket", "live", "movers"):
        assert by_id[section_id]["available"] is True
    # Phase 7 delivered the investigation engine.
    assert by_id["investigation"]["available"] is True
    # Phase 9 delivered History.
    assert by_id["history"]["available"] is True


def test_five_sections_are_sub_tabs_of_the_news_feed(client):
    sections = client.get("/api/sections").json()["sections"]
    parents = {s["id"]: s["parent"] for s in sections}
    under_news = [s["id"] for s in sections if s["parent"] == "news"]
    assert under_news == ["nifty500", "corporate_actions", "business_events", "announcements", "rumours"]
    assert parents["news"] is None and parents["market"] is None and parents["hot_stocks"] is None


def test_rumours_has_its_own_section(client):
    """Unofficial items must never share a panel with confirmed news."""
    payload = client.get("/api/sections").json()
    rumours = next(s for s in payload["sections"] if s["id"] == "rumours")
    assert "separate" in rumours["description"].lower()
    assert payload["separate_rumour_section"] is True


# --------------------------------------------------------------------------- #
# dashboard shell
# --------------------------------------------------------------------------- #

def test_dashboard_html_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Stock Market Intelligence" in response.text


def test_static_assets_are_served(client):
    assert client.get("/static/js/app.js").status_code == 200
    assert client.get("/static/css/styles.css").status_code == 200


def test_openapi_schema_builds(client):
    schema = client.get("/openapi.json").json()
    assert "/api/health" in schema["paths"]
    assert "/api/calendar/premarket-window" in schema["paths"]


def test_favicon_returns_an_empty_204(client):
    """A 204 with a body is an ASGI protocol error, so it must stay empty."""
    response = client.get("/favicon.ico")
    assert response.status_code == 204
    assert response.content == b""
