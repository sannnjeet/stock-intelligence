"""Global News: world markets, government action, Trump and world rumours.

What must hold:

* world feeds keep items for a world-market, economy or government signal,
  not an Indian-equity one, and still drop lifestyle and crime stories;
* their items never become events, so they cannot reach the News Feed, the
  Pre-Market report or its coverage;
* each item lands in the right sub-tab, and a rumour is shown only under
  Rumours - never beside the reported news, the same rule as the Indian tab;
* ``/api/global`` counts every sub-tab, merges the same story from several
  outlets, and marks a claim resting on unnamed sources UNCONFIRMED.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.sources import SourceRepository
from backend.deduplication.clustering import EventClusterer
from backend.filtering.relevance import RelevanceFilter
from backend.global_news.topics import classify, india_angle, is_speculative
from backend.models.enums import (
    GLOBAL_SOURCE_GROUP,
    BackfillCapability,
    ConfirmationStatus,
    SourceTier,
)
from backend.sources.base import RawItem
from backend.utils.timeutils import now_utc

# --------------------------------------------------------------------------- #
# relevance: the world-news scope
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "headline",
    [
        "Fed holds rates steady as inflation cools",
        "Wall Street closes higher as Nvidia rallies",
        "US, China agree to lower tariffs on $60 billion of goods",
        "Govt lowers foodgrain production target over El Nino fears",
        "RBI amends valuation rules for InvIT, REIT units",
        "Why UK diesel prices have hit an all-time high",
        "Warren Buffett steps down as chairman of Berkshire Hathaway",
    ],
)
def test_world_market_and_government_news_is_kept(headline):
    decision = RelevanceFilter().evaluate(headline, tier=SourceTier.CREDIBLE_NEWS, scope="global")
    assert decision.relevant, decision.reason


@pytest.mark.parametrize(
    "headline",
    [
        "Scientists name first new penguin species in over 100 years",
        "10 of the best railway station pubs in the UK",
        "How a loaded gun ended up in a toddler's backpack",
    ],
)
def test_lifestyle_and_crime_stories_are_dropped(headline):
    decision = RelevanceFilter().evaluate(headline, tier=SourceTier.CREDIBLE_NEWS, scope="global")
    assert not decision.relevant


def test_an_official_world_source_is_always_kept():
    """A White House proclamation is Trump news whatever its wording."""
    decision = RelevanceFilter().evaluate(
        "National POW/MIA Recognition Day, 2026",
        tier=SourceTier.OFFICIAL_REGULATOR,
        scope="global",
    )
    assert decision.relevant


def test_the_indian_scope_is_unchanged_for_other_sources():
    """Without the global scope a world-politics headline is still off-topic."""
    decision = RelevanceFilter().evaluate(
        "Senate advances college sports bill", tier=SourceTier.CREDIBLE_NEWS
    )
    assert not decision.relevant


# --------------------------------------------------------------------------- #
# sub-tab placement
# --------------------------------------------------------------------------- #


def test_markets_news_goes_to_news():
    assert classify(headline="Nasdaq hits record high as Apple, Nvidia rally").sections == ["news"]


def test_policy_goes_to_gov():
    assert "gov" in classify(headline="Bank of England leaves interest rates unchanged").sections
    assert "gov" in classify(headline="Centre cuts import duty on edible oils").sections


def test_trump_goes_to_trump_and_policy_too():
    sections = classify(headline="Trump announces new tariffs on Canadian lumber").sections
    assert "trump" in sections and "gov" in sections


def test_everything_the_white_house_publishes_is_trump_news():
    item = classify(
        headline="Reinvigorating America's Hunting Heritage",
        source="whitehouse_presidential_actions",
        status="CONFIRMED",
    )
    assert item.sections == ["trump"]
    assert not item.speculative


def test_federal_reserve_speeches_are_gov_news():
    assert classify(headline="Cook, Economic Outlook", source="federal_reserve_speeches").sections == ["gov"]


def test_a_rumour_is_shown_only_under_rumours():
    item = classify(
        headline="Apple in talks to buy a streaming service",
        status=ConfirmationStatus.REPORTED.value,
    )
    assert item.speculative
    assert item.sections == ["rumours"]


def test_unnamed_sourcing_in_the_summary_makes_a_rumour():
    item = classify(
        headline="Goldman Sachs CEO succession planning faces one big problem",
        summary="The board has reportedly discussed replacing the CEO as early as next year.",
        status="REPORTED",
    )
    assert item.sections == ["rumours"]


def test_an_unconfirmed_source_is_a_rumour_whatever_the_wording():
    assert classify(headline="Oil jumps on supply fears", status="UNCONFIRMED").sections == ["rumours"]


@pytest.mark.parametrize(
    "headline",
    [
        # Said on the record by the person weighing it.
        "Trump says US is 'very seriously' considering diesel export ban",
        # A market move, not a plan.
        "Tariff fears weigh on European stocks",
    ],
)
def test_on_record_plans_and_market_moves_are_not_rumours(headline):
    assert not is_speculative(headline)


def test_an_official_publication_is_never_a_rumour():
    item = classify(
        headline="Federal Reserve considering changes to its framework",
        source="federal_reserve_monetary",
        status="CONFIRMED",
    )
    assert not item.speculative
    assert "rumours" not in item.sections


def test_an_item_that_names_no_sub_tab_is_not_listed():
    """A passing mention let it through the filter; it is not index or policy news."""
    assert classify(headline="Would you buy branded clothing from your favourite tech firm?").sections == []


def test_one_passing_word_in_the_summary_does_not_place_an_item():
    item = classify(
        headline="Mary Zmudowski donated coastal land to the state in 1950",
        summary="The beach was rescued during California's 2011 budget crisis.",
    )
    assert item.sections == []
    # Two policy terms in the summary of a vague headline do.
    item = classify(
        headline="Here's what to expect next week",
        summary="The central bank meets as the government prepares its budget.",
    )
    assert item.sections == ["gov"]


def test_india_angle():
    assert india_angle("US exempts select Indian specialty drugs from 100% tariff")
    assert india_angle("Oil rises", "Rupee weakens past 88 per dollar")
    assert not india_angle("Bank of Japan holds rates")


# --------------------------------------------------------------------------- #
# config and the event pipeline
# --------------------------------------------------------------------------- #


def test_the_world_feeds_are_configured_as_the_global_group(registry):
    specs = registry.specs(group=GLOBAL_SOURCE_GROUP)
    names = {spec.name for spec in specs}
    assert {"cnbc_markets", "whitehouse_presidential_actions", "federal_reserve_monetary"} <= names
    assert all(spec.extra.get("relevance") == "global" for spec in specs)


def test_truth_social_is_recorded_as_blocked_not_worked_around(registry):
    spec = registry.spec("truthsocial_trump")
    assert spec is not None
    assert not spec.enabled
    assert "403" in (spec.notes or "")


def test_a_world_feed_adapter_knows_its_group(registry):
    source = registry.build("cnbc_markets")
    assert source is not None
    assert source.source_group == GLOBAL_SOURCE_GROUP
    assert source.config.get("relevance") == "global"
    assert source.descriptor()["source_group"] == GLOBAL_SOURCE_GROUP


# --------------------------------------------------------------------------- #
# /api/global
# --------------------------------------------------------------------------- #


def _register(db, name, *, tier=SourceTier.CREDIBLE_NEWS, group=GLOBAL_SOURCE_GROUP):
    return SourceRepository(db).register(
        name=name,
        adapter="rss",
        source_group=group,
        tier=tier,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        url=f"https://example.test/{name}",
    )


@pytest.fixture
def world(db):
    """World items from three outlets and the White House, plus Indian news."""
    cnbc = _register(db, "cnbc_markets")
    bbc = _register(db, "bbc_business")
    whitehouse = _register(db, "whitehouse_presidential_actions", tier=SourceTier.OFFICIAL_REGULATOR)
    paper = _register(db, "economic_times_markets", group="news")
    repo = ArticleRepository(db)
    now = now_utc()

    def add(source_id, headline, *, minutes_ago, status, summary=None, relevant=True):
        item = RawItem(
            source_name="x",
            original_headline=headline,
            summary=summary,
            url=f"https://example.test/{source_id}/{abs(hash(headline)) % 10**8}",
            published_at=now - timedelta(minutes=minutes_ago),
        )
        repo.store(
            item,
            source_id=source_id,
            status=status,
            display_headline=headline,
            is_relevant=relevant,
        )

    reported = ConfirmationStatus.REPORTED
    add(cnbc, "Nasdaq hits record high as Nvidia rallies", minutes_ago=10, status=reported)
    # The same wire story from a second outlet: one row, two links.
    add(bbc, "Nasdaq hits record high as Nvidia rallies", minutes_ago=20, status=reported)
    add(cnbc, "Trump announces new tariffs on Indian pharmaceuticals", minutes_ago=30, status=reported)
    add(cnbc, "Apple in talks to buy a streaming service", minutes_ago=40, status=reported)
    add(whitehouse, "Adjusting Imports of Timber and Lumber", minutes_ago=50,
        status=ConfirmationStatus.CONFIRMED)
    add(bbc, "Bank of England holds interest rates", minutes_ago=60, status=reported)
    add(bbc, "10 of the best railway station pubs", minutes_ago=70, status=reported, relevant=False)
    add(cnbc, "Oil price slumps on OPEC output news", minutes_ago=60 * 24 * 5, status=reported)
    add(paper, "Nifty ends higher; banks lead", minutes_ago=15, status=reported)
    return {"cnbc": cnbc, "bbc": bbc, "whitehouse": whitehouse, "paper": paper}


@pytest.fixture
def client(db, settings, calendar, registry, world):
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


def _headlines(payload):
    return [item["headline"] for item in payload["items"]]


def test_global_is_a_dashboard_section(client):
    ids = [section["id"] for section in client.get("/api/sections").json()["sections"]]
    assert "global" in ids
    assert ids.index("global") == ids.index("news") + 1


def test_every_sub_tab_is_counted(client):
    payload = client.get("/api/global?section=news").json()
    counts = {section["id"]: section["count"] for section in payload["sections"]}
    assert [section["id"] for section in payload["sections"]] == ["news", "gov", "trump", "rumours"]
    assert counts == {"news": 1, "gov": 3, "trump": 2, "rumours": 1}


def test_the_same_story_from_two_outlets_is_one_row(client):
    items = client.get("/api/global?section=news").json()["items"]
    assert len(items) == 1
    assert items[0]["source"] == "cnbc_markets"
    assert [other["source"] for other in items[0]["also_in"]] == ["bbc_business"]
    assert items[0]["url"]


def test_a_rumour_is_listed_only_under_rumours_and_marked_unconfirmed(client):
    rumours = client.get("/api/global?section=rumours").json()
    assert _headlines(rumours) == ["Apple in talks to buy a streaming service"]
    item = rumours["items"][0]
    assert item["status"] == ConfirmationStatus.UNCONFIRMED.value
    assert item["source_status"] == ConfirmationStatus.REPORTED.value
    for section in ("news", "gov", "trump"):
        listed = _headlines(client.get(f"/api/global?section={section}").json())
        assert "Apple in talks to buy a streaming service" not in listed


def test_the_trump_list_has_the_white_house_and_the_note(client):
    payload = client.get("/api/global?section=trump").json()
    assert set(_headlines(payload)) == {
        "Trump announces new tariffs on Indian pharmaceuticals",
        "Adjusting Imports of Timber and Lumber",
    }
    assert "Truth Social" in payload["note"]


def test_filtered_out_and_old_items_are_not_listed(client):
    listed = []
    for section in ("news", "gov", "trump", "rumours"):
        listed += _headlines(client.get(f"/api/global?section={section}&days=3").json())
    assert "10 of the best railway station pubs" not in listed
    assert "Oil price slumps on OPEC output news" not in listed
    # A longer period reaches the five-day-old item.
    assert "Oil price slumps on OPEC output news" in _headlines(
        client.get("/api/global?section=news&days=7").json()
    )


def test_indian_news_sources_are_not_in_global_news(client):
    listed = _headlines(client.get("/api/global?section=news").json())
    assert "Nifty ends higher; banks lead" not in listed


def test_search_and_india_filter(client):
    assert _headlines(client.get("/api/global?section=gov&q=pharma").json()) == [
        "Trump announces new tariffs on Indian pharmaceuticals"
    ]
    india = client.get("/api/global?section=trump&india=true").json()
    assert _headlines(india) == ["Trump announces new tariffs on Indian pharmaceuticals"]
    assert india["items"][0]["india_angle"]


def test_the_news_feed_article_list_leaves_world_items_out(client):
    payload = client.get("/api/articles?limit=100").json()
    assert [a["headline"] for a in payload["articles"]] == ["Nifty ends higher; banks lead"]
    assert payload["stats"]["total"] == 1


def test_an_unknown_section_is_refused(client):
    assert client.get("/api/global?section=sports").status_code == 400


def test_world_articles_never_become_events(db, settings, world):
    """They would otherwise reach the News Feed and the Pre-Market report."""
    EventClusterer.from_settings(db, settings).cluster_pending()
    clustered = db.query(
        """
        SELECT s.source_group FROM article_events ae
        JOIN articles a ON a.id = ae.article_id
        JOIN sources s ON s.id = a.source_id
        """
    )
    groups = {row["source_group"] for row in clustered}
    assert groups == {"news"}
    assert ArticleRepository(db).unclustered_count() == 0
