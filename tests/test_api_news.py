"""API tests for the Phase 2 news routes.

The responses must carry what the dashboard needs to stay honest: each item's
source, its status, and how precisely its timestamp is known; each event's
source list and status history; and coverage gaps as explicit fields.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.sources import FetchLogRepository, SourceRepository
from backend.deduplication.clustering import EventClusterer
from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.sources.base import RawItem
from backend.utils.timeutils import IST, PRECISION_DAY

#: Inside the Monday window (Friday 15:00 -> Monday 08:30).
IN_WINDOW = datetime(2025, 8, 10, 22, 40, tzinfo=IST)


@pytest.fixture
def seeded(db, registry):
    """A database with articles, events and one coverage gap."""
    # Bootstrap writes every configured source, including the ones whose
    # adapter arrives in Phase 3, so coverage can report them as not
    # collecting.
    registry.sync_to_database(db)
    sources = SourceRepository(db)
    news_id = sources.register(
        name="paper_a",
        adapter="rss",
        source_group="news",
        tier=SourceTier.CREDIBLE_NEWS,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        url="https://example.test/feed",
    )
    other_id = sources.register(
        name="paper_b",
        adapter="rss",
        source_group="news",
        tier=SourceTier.CREDIBLE_NEWS,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        url="https://example.test/feed2",
    )
    social_id = sources.register(
        name="social",
        adapter="rss",
        source_group="unofficial",
        tier=SourceTier.PUBLIC_UNOFFICIAL,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )

    repo = ArticleRepository(db)

    def add(source_id, headline, *, status, at, precision=None, event_type="big_order"):
        item = RawItem(
            source_name="x",
            original_headline=headline,
            url=f"https://example.test/{abs(hash(headline)) % 10**8}",
            published_at=at,
        )
        if precision:
            item.published_precision = precision
        article_id, _ = repo.store(
            item,
            source_id=source_id,
            status=status,
            display_headline=headline,
            category="business_event",
            event_type=event_type,
            sentiment="Positive",
            is_relevant=True,
        )
        return article_id

    add(news_id, "NTPC pays Rs 3,394 crore final dividend for FY26",
        status=ConfirmationStatus.REPORTED, at=IN_WINDOW, event_type="dividend")
    add(other_id, "NTPC pays Rs 3,394 crore as final dividend for FY26",
        status=ConfirmationStatus.REPORTED, at=IN_WINDOW + timedelta(minutes=20),
        event_type="dividend")
    add(social_id, "Chatter about a large order for a small-cap",
        status=ConfirmationStatus.RUMOUR, at=IN_WINDOW + timedelta(hours=1))
    add(news_id, "Board meeting intimation dated only to the day",
        status=ConfirmationStatus.REPORTED,
        at=datetime(2025, 8, 10, 0, 0, tzinfo=IST), precision=PRECISION_DAY,
        event_type="board_meeting")

    # One item with no publication time at all.
    undated = RawItem(
        source_name="x",
        original_headline="Item with no publication time",
        url="https://example.test/undated",
    )
    repo.store(
        undated, source_id=news_id, status=ConfirmationStatus.REPORTED,
        display_headline="Item with no publication time", is_relevant=True,
    )

    # One filtered-out item, kept with its reason.
    off_topic = RawItem(
        source_name="x",
        original_headline="Bigg Boss Telugu 10: contestants pay revealed",
        url="https://example.test/offtopic",
        published_at=IN_WINDOW,
    )
    repo.store(
        off_topic, source_id=news_id, status=ConfirmationStatus.REPORTED,
        display_headline="Bigg Boss Telugu 10: contestants pay revealed",
        is_relevant=False, filtered_reason="off-topic content (Bigg Boss)",
    )

    # A fetch that only reaches back to Sunday 22:40 -> a real gap.
    log = FetchLogRepository(db)
    log_id = log.start(news_id, at=datetime(2025, 8, 11, 8, 20, tzinfo=IST))
    log.finish(
        log_id, http_status=200, parse_ok=True, item_count=4,
        earliest_item_at=IN_WINDOW,
        latest_item_at=datetime(2025, 8, 11, 7, 55, tzinfo=IST),
        at=datetime(2025, 8, 11, 8, 22, tzinfo=IST),
    )

    return {"news": news_id, "other": other_id, "social": social_id}


@pytest.fixture
def client(db, settings, calendar, registry, seeded):
    clusterer = EventClusterer.from_settings(db, settings)
    clusterer.cluster_pending()

    state = AppState(
        settings=settings,
        db=db,
        calendar=calendar,
        registry=registry,
        run_startup_jobs=False,
    )
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# articles
# --------------------------------------------------------------------------- #

def test_articles_route(client):
    payload = client.get("/api/articles?limit=50").json()
    assert payload["stats"]["total"] == 6
    assert payload["stats"]["relevant"] == 5
    assert payload["stats"]["filtered_out"] == 1
    assert payload["stats"]["undated"] == 1
    assert payload["count"] >= 4


def test_each_article_carries_source_status_and_precision(client):
    article = client.get("/api/articles?limit=50").json()["articles"][0]
    for field in ("source", "source_tier", "status", "at", "at_display", "precision"):
        assert field in article, field
    assert article["source"]


def test_the_original_headline_is_exposed_separately(client):
    articles = client.get("/api/articles?limit=50").json()["articles"]
    assert all("original_headline" in a for a in articles)


def test_a_day_precision_item_shows_no_clock_time(client):
    """A date-only item must never be rendered with an invented time."""
    articles = client.get("/api/articles?limit=50").json()["articles"]
    day_only = next(a for a in articles if a["precision"] == "day")
    assert "time not published" in day_only["at_display"]
    assert ":" not in day_only["at_display"]


def test_filtering_by_status(client):
    rumours = client.get("/api/articles?status=RUMOUR&limit=50").json()
    assert rumours["count"] == 1
    assert rumours["articles"][0]["status"] == "RUMOUR"


def test_an_unknown_status_is_rejected(client):
    response = client.get("/api/articles?status=MAYBE")
    assert response.status_code == 400
    assert "unknown status" in response.json()["detail"]


def test_relevant_only_can_be_turned_off(client):
    strict = client.get("/api/articles?limit=50").json()["count"]
    everything = client.get("/api/articles?limit=50&relevant_only=false").json()["count"]
    assert everything > strict


def test_the_filtered_item_keeps_its_reason(client):
    payload = client.get("/api/articles?limit=50&relevant_only=false").json()
    dropped = next(a for a in payload["articles"] if a["is_relevant"] is False)
    assert dropped["filtered_reason"]


def test_undated_route_explains_itself(client):
    payload = client.get("/api/articles/undated").json()
    assert payload["count"] == 1
    assert payload["articles"][0]["at"] is None
    assert payload["articles"][0]["at_display"] == "time unknown"
    assert "excluded from window-based reports" in payload["note"]
    assert "guessed" in payload["note"]


# --------------------------------------------------------------------------- #
# events
# --------------------------------------------------------------------------- #

def test_events_route(client):
    payload = client.get("/api/events?limit=50").json()
    assert payload["stats"]["total"] >= 2
    assert payload["count"] >= 2
    event = payload["events"][0]
    for field in ("headline", "status", "source_count", "at_display"):
        assert field in event, field


def test_multi_source_events_can_be_isolated(client):
    payload = client.get("/api/events?multi_source_only=true").json()
    assert payload["count"] >= 1
    assert all(event["source_count"] > 1 for event in payload["events"])


def test_event_detail_lists_every_source(client):
    multi = client.get("/api/events?multi_source_only=true").json()["events"][0]
    detail = client.get(f"/api/events/{multi['id']}").json()
    assert len(detail["sources"]) == multi["source_count"]
    for source in detail["sources"]:
        assert source["source"]
        assert source["headline"]
        assert source["status"]
    assert "status_history" in detail


def test_event_detail_404_for_a_missing_event(client):
    assert client.get("/api/events/999999").status_code == 404


def test_rumour_events_are_distinguishable(client):
    payload = client.get("/api/events?status=RUMOUR").json()
    assert payload["count"] == 1
    assert payload["events"][0]["status"] == "RUMOUR"


def test_event_stats_split_by_status(client):
    stats = client.get("/api/events").json()["stats"]
    assert stats["rumour"] == 1
    assert stats["confirmed"] == 0
    assert stats["reported"] >= 1


# --------------------------------------------------------------------------- #
# coverage
# --------------------------------------------------------------------------- #

def test_coverage_route_reports_the_gap(client):
    payload = client.get("/api/coverage?date=2025-08-11").json()
    assert payload["complete"] is False
    assert payload["gap_count"] >= 1
    assert "WINDOW COVERAGE" in payload["block"]

    by_source = {row["source"]: row for row in payload["sources"]}
    assert by_source["paper_a"]["complete"] is False
    assert "GAP" in by_source["paper_a"]["gap_reason"]


def test_coverage_route_names_sources_with_no_adapter(client, db):
    """A news source that cannot be read reports the gap instead of hiding it."""
    SourceRepository(db).register(
        name="future_paper", adapter="no_such_adapter", source_group="news",
        tier=SourceTier.CREDIBLE_NEWS, backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )
    payload = client.get("/api/coverage?date=2025-08-11").json()
    by_source = {row["source"]: row for row in payload["sources"]}
    assert by_source["future_paper"]["adapter_missing"] is True
    # Phase 3 gave nse_announcements an adapter, so it is no longer missing.
    assert by_source["nse_announcements"]["adapter_missing"] is False
    # Daily reference lists publish nothing overnight: not part of a window.
    assert "nse_equity_list" not in by_source


def test_coverage_route_rejects_a_bad_date(client):
    response = client.get("/api/coverage?date=11-08-2025")
    assert response.status_code == 400


def test_coverage_route_rejects_an_unknown_calendar_year(client):
    response = client.get("/api/coverage?date=2031-03-04")
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
# window items
# --------------------------------------------------------------------------- #

def test_window_items_route_warns_when_incomplete(client):
    payload = client.get("/api/premarket/window-items?date=2025-08-11").json()
    assert payload["complete"] is False
    assert payload["warning"]
    assert "not complete" in payload["warning"]
    assert payload["window"]["previous_trading_date"] == "2025-08-08"
    assert "PRE-MARKET WINDOW" in payload["block"]


def test_window_items_only_include_items_inside_the_window(client):
    payload = client.get("/api/premarket/window-items?date=2025-08-11").json()
    assert payload["article_count"] >= 1
    # The undated item cannot be placed in a window, so it is not here.
    assert all(article["at"] for article in payload["articles"])


def test_window_items_excludes_the_filtered_item(client):
    payload = client.get("/api/premarket/window-items?date=2025-08-11").json()
    headlines = {article["headline"] for article in payload["articles"]}
    assert not any("Bigg Boss" in headline for headline in headlines)


# --------------------------------------------------------------------------- #
# review queue
# --------------------------------------------------------------------------- #

def test_review_queue_route(client, db):
    db.insert(
        "review_queue",
        {
            "kind": "missing_timestamp",
            "payload_json": "{}",
            "suggestion": "no publication time could be parsed",
            "state": "open",
            "created_at": "2025-08-11T03:00:00+00:00",
        },
    )
    payload = client.get("/api/review-queue").json()
    assert payload["counts"].get("missing_timestamp") == 1
    assert payload["count"] == 1


def test_review_queue_can_be_filtered_by_kind(client, db):
    for kind in ("missing_timestamp", "ambiguous_category"):
        db.insert(
            "review_queue",
            {"kind": kind, "payload_json": "{}", "state": "open",
             "created_at": "2025-08-11T03:00:00+00:00"},
        )
    payload = client.get("/api/review-queue?kind=ambiguous_category").json()
    assert payload["count"] == 1
    assert payload["items"][0]["kind"] == "ambiguous_category"


# --------------------------------------------------------------------------- #
# the news section is now available
# --------------------------------------------------------------------------- #

def test_the_news_section_is_available(client):
    sections = client.get("/api/sections").json()
    news = next(s for s in sections["sections"] if s["id"] == "news")
    assert news["available"] is True
    assert news["phase"] == 2


def test_openapi_includes_the_new_routes(client):
    paths = client.get("/openapi.json").json()["paths"]
    for route in (
        "/api/articles",
        "/api/articles/undated",
        "/api/events",
        "/api/coverage",
        "/api/review-queue",
        "/api/premarket/window-items",
    ):
        assert route in paths, route
