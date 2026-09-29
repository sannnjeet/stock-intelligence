"""API tests for the History routes (Phase 9), plus the two dashboard fixes
Phase 9 needed: files that revalidate, and a refresh that does not wipe what
the user typed.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.models.enums import Sentiment

from tests.test_history import Market, at

APP_JS = Path(__file__).resolve().parents[1] / "frontend" / "static" / "js" / "app.js"


@pytest.fixture
def client(db, settings, calendar, registry):
    registry.sync_to_database(db)
    market = Market(db, calendar)
    market.flat_market(count=40)
    for n in range(8):
        sid = market.security(f"ORD{n}")
        market.prices(sid, {date(2025, 8, 21): 104.0})
        market.event(sid, at(date(2025, 8, 20), 18))
    unpriced = market.security("NOPRICE")
    market.event(unpriced, at(date(2025, 8, 20), 18), sentiment=Sentiment.NEUTRAL)

    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry,
                     run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        assert test_client.post("/api/history/recompute").status_code == 200
        yield test_client
    set_state(None)


def test_the_summary_states_what_everything_rests_on(client):
    payload = client.get("/api/history/summary").json()
    assert payload["price_sessions_stored"] > 0
    assert payload["first_session"] and payload["last_session"]
    assert payload["observations"] == 8
    assert payload["rules"]["min_sample"] >= 2
    statuses = {row["status"]: row for row in payload["by_status"]}
    assert "no_price_data" in statuses
    assert statuses["no_price_data"]["meaning"]


def test_the_options_list_only_measured_types(client):
    payload = client.get("/api/history/options").json()
    assert [t["event_type"] for t in payload["event_types"]] == ["big_order"]
    assert 0 in payload["horizons"] and "open" in payload["bases"]


def test_search_returns_reactions_and_reasons(client):
    rows = client.get("/api/history/search?symbol=NOPRICE").json()["results"]
    assert len(rows) == 1
    assert rows[0]["reaction_status"] == "no_price_data"
    assert rows[0]["reaction_status_reason"]

    measured = client.get("/api/history/search?measured_only=true").json()
    assert measured["count"] == 8


def test_event_types_and_detail(client):
    table = client.get("/api/history/event-types?horizon=0").json()
    assert table["groups"][0]["observations"] == 8

    event_id = client.get("/api/history/search?symbol=ORD0").json()["results"][0]["event_id"]
    detail = client.get(f"/api/history/events/{event_id}").json()
    assert detail["reaction"]["ret_d0"] == pytest.approx(4.0)
    assert detail["similar"]["available"] is True


def test_the_questions_route_carries_its_coverage(client):
    payload = client.get("/api/history/questions").json()
    assert len(payload["questions"]) == 5
    assert payload["coverage"]["observations"] == 8


def test_a_backtest_through_the_api(client):
    response = client.post("/api/history/backtest", json={"event_types": ["big_order"], "horizon": 0})
    assert response.status_code == 200
    result = response.json()
    assert result["observations"] == 8
    assert result["caveats"]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/api/history/event-types?horizon=2", None),
        ("get", "/api/history/calibration?horizon=7", None),
        ("get", "/api/history/search?date_from=21-08-2025", None),
        ("post", "/api/history/backtest", {"basis": "midpoint"}),
        ("post", "/api/history/backtest", {"horizon": 4}),
    ],
)
def test_bad_input_is_a_400(client, method, path, body):
    response = client.post(path, json=body) if method == "post" else client.get(path)
    assert response.status_code == 400


def test_unknown_ids_are_404(client):
    assert client.get("/api/history/events/999999").status_code == 404
    assert client.get("/api/history/securities/999999").status_code == 404


def test_history_is_a_live_section(client):
    by_id = {s["id"]: s for s in client.get("/api/sections").json()["sections"]}
    assert by_id["history"]["available"] is True


def test_dashboard_files_revalidate(client):
    """After an upgrade the browser kept running the previous app.js."""
    for path in ("/", "/static/js/app.js", "/static/css/styles.css"):
        assert client.get(path).headers.get("cache-control") == "no-cache", path
    # API responses are not affected.
    assert client.get("/api/health").headers.get("cache-control") != "no-cache"


def test_the_history_tab_is_wired():
    source = APP_JS.read_text(encoding="utf-8")
    assert "history: renderHistorySection" in source
    # Built once: forms and results survive the periodic refresh.
    assert 'body.dataset.built === "1"' in source


def test_refresh_does_not_rebuild_the_panels_every_time():
    """Rebuilding every panel each tick wiped whatever was being typed."""
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function renderTabs(")
    body = source[start : start + 2500]
    assert "state.tabSignature" in body
    refresh = source[source.index("async function refresh()") :]
    refresh = refresh[: refresh.index("\n}\n")]
    assert "renderNewsSection" not in refresh
