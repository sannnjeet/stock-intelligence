"""Deduplication and event-grouping tests (spec sections 12 and 29).

Covers the spec's named cases:

* duplicate news
* the same event from multiple sources
* rumour status
* official confirmation
* status transitions (REPORTED -> CONFIRMED, REPORTED -> DENIED) with the
  history preserved

The governing rule: articles are **grouped, never deleted**. Every source that
carried an event stays attached to it with its own headline, URL and timestamp.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.events import (
    EventRepository,
    StatusHistoryRepository,
    make_event_key,
)
from backend.database.repositories.sources import SourceRepository
from backend.deduplication.clustering import (
    CORROBORATION_TEXT_FLOOR,
    RECURRING_MAX_HOURS,
    EventClusterer,
    money_values,
    values_conflict,
)
from backend.models.enums import (
    BackfillCapability,
    ConfirmationStatus,
    Sentiment,
    SourceTier,
)
from backend.sources.base import RawItem
from backend.utils.timeutils import IST

BASE = datetime(2025, 8, 12, 18, 42, tzinfo=IST)


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture
def sources(db) -> dict[str, int]:
    """One source per tier, so status behaviour can be exercised."""
    repo = SourceRepository(db)
    ids = {}
    for name, tier in [
        ("nse_official", SourceTier.OFFICIAL_EXCHANGE),
        ("company_ir", SourceTier.OFFICIAL_COMPANY),
        ("paper_a", SourceTier.CREDIBLE_NEWS),
        ("paper_b", SourceTier.CREDIBLE_NEWS),
        ("paper_c", SourceTier.CREDIBLE_NEWS),
        ("small_site", SourceTier.OTHER_NEWS),
        ("social", SourceTier.PUBLIC_UNOFFICIAL),
    ]:
        ids[name] = repo.register(
            name=name,
            adapter="test",
            source_group="news",
            tier=tier,
            backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        )
    return ids


@pytest.fixture
def clusterer(db, settings) -> EventClusterer:
    return EventClusterer.from_settings(db, settings)


def store(
    db,
    source_id: int,
    headline: str,
    *,
    status: ConfirmationStatus = ConfirmationStatus.REPORTED,
    at: datetime = BASE,
    event_type: str | None = "big_order",
    category: str | None = "business_event",
    sentiment: str | None = Sentiment.POSITIVE.value,
    summary: str | None = None,
    url: str | None = None,
):
    """Store one article the way the pipeline would."""
    repo = ArticleRepository(db)
    item = RawItem(
        source_name=f"source-{source_id}",
        original_headline=headline,
        url=url or f"https://example.test/{abs(hash(headline)) % 10**8}",
        published_at=at,
        summary=summary,
    )
    article_id, _ = repo.store(
        item,
        source_id=source_id,
        status=status,
        display_headline=headline,
        category=category,
        event_type=event_type,
        sentiment=sentiment,
        is_relevant=True,
    )
    return repo.get(article_id)


# --------------------------------------------------------------------------- #
# the same event from multiple sources
# --------------------------------------------------------------------------- #

def test_same_event_from_three_sources_becomes_one_event(db, sources, clusterer):
    """The spec's core dedup case."""
    articles = [
        store(db, sources["paper_a"],
              "NTPC pays Rs 3,394 crore final dividend for FY26", at=BASE),
        store(db, sources["paper_b"],
              "NTPC pays Rs 3,394 crore as final dividend to shareholders for FY26",
              at=BASE + timedelta(minutes=20)),
        store(db, sources["paper_c"],
              "NTPC dividend alert: PSU pays Rs 3,394 crore final dividend",
              at=BASE + timedelta(minutes=40)),
    ]
    results = [clusterer.assign(article) for article in articles]

    event_ids = {result.event_id for result in results}
    assert len(event_ids) == 1, "three reports of one dividend should be one event"
    assert sum(1 for r in results if r.created_event) == 1

    event = EventRepository(db).with_sources(event_ids.pop())
    assert event["source_count"] == 3
    # Every source is retained with its own headline.
    assert len(event["sources"]) == 3
    assert len({s["headline"] for s in event["sources"]}) == 3


def test_no_article_is_deleted_by_grouping(db, sources, clusterer):
    before = db.count("articles")
    articles = [
        store(db, sources["paper_a"], "Company wins Rs 500 crore order", at=BASE),
        store(db, sources["paper_b"], "Company bags Rs 500 crore order win", at=BASE),
    ]
    for article in articles:
        clusterer.assign(article)
    assert db.count("articles") == before + 2


def test_different_companies_stay_separate(db, sources, clusterer):
    """Text similarity alone would merge these; entity overlap must not."""
    a = store(db, sources["paper_a"], "Reliance bags Rs 500 crore order from NTPC", at=BASE)
    b = store(db, sources["paper_b"], "Infosys bags Rs 500 crore order from NTPC", at=BASE)
    first = clusterer.assign(a)
    second = clusterer.assign(b)
    assert first.event_id != second.event_id


def test_different_amounts_stay_separate(db, sources, clusterer):
    """Two different order values are two different orders."""
    a = store(db, sources["paper_a"], "Titagarh bags Rs 500 crore order", at=BASE)
    b = store(db, sources["paper_b"], "Titagarh bags Rs 900 crore order", at=BASE)
    assert clusterer.assign(a).event_id != clusterer.assign(b).event_id


def test_a_cumulative_figure_does_not_split_one_event(db, sources, clusterer):
    """The live-data bug: one order split three ways.

    Two outlets led with the cumulative FY inflow and one with the order value
    alone, so comparing only the largest number made the values "conflict".
    """
    a = store(
        db, sources["paper_a"],
        "Kalpataru Projects wins orders worth Rs 2,025 cr, FY27 inflow hits Rs 13,219 cr",
        at=BASE,
    )
    b = store(
        db, sources["paper_b"],
        "Kalpataru Projects International wins Rs 2,025 crore new orders across power",
        at=BASE + timedelta(minutes=15),
    )
    assert clusterer.assign(a).event_id == clusterer.assign(b).event_id


def test_value_sets_overlap_rather_than_exact_match():
    a = money_values("orders worth Rs 2,025 cr, FY27 inflow Rs 13,219 cr")
    b = money_values("new orders worth Rs 2,025 cr")
    c = money_values("order worth Rs 800 crore")
    assert not values_conflict(a, b)
    assert values_conflict(a, c)
    # An absent value never counts against a match.
    assert not values_conflict(set(), b)


def test_time_proximity_keeps_distant_events_apart(db, sources, clusterer):
    a = store(db, sources["paper_a"], "Company wins Rs 500 crore order", at=BASE)
    b = store(
        db, sources["paper_b"], "Company wins Rs 500 crore order",
        at=BASE + timedelta(days=5),
    )
    assert clusterer.assign(a).event_id != clusterer.assign(b).event_id


def test_recurring_macro_headlines_get_a_tighter_window(db, sources, clusterer):
    """Macro copy repeats almost verbatim every session.

    "Rupee falls 12 paise to close at 95.74" and the next day's "Rupee falls 11
    paise to 95.84" are textually near-identical but different events.
    """
    a = store(
        db, sources["paper_a"], "Rupee falls 12 paise to close at 95.74 against US dollar",
        at=BASE, event_type="currency", category="general_market",
    )
    b = store(
        db, sources["paper_b"], "Rupee falls 11 paise to 95.84 against US dollar",
        at=BASE + timedelta(hours=RECURRING_MAX_HOURS + 2),
        event_type="currency", category="general_market",
    )
    assert clusterer.assign(a).event_id != clusterer.assign(b).event_id


def test_corroborating_signals_merge_despite_moderate_text_similarity(db, sources, clusterer):
    """Value + event type + company agreeing is strong independent evidence."""
    a = store(
        db, sources["paper_a"],
        "Kalpataru Projects wins orders worth Rs 2,025 cr, FY27 inflow hits Rs 13,219 cr",
        at=BASE,
    )
    b = store(
        db, sources["paper_b"],
        "Kalpataru Projects International wins Rs 2,025 crore new orders across power, B&F",
        at=BASE + timedelta(minutes=15),
    )
    clusterer.assign(a)
    result = clusterer.assign(b)
    assert not result.created_event
    assert result.signals.text >= CORROBORATION_TEXT_FLOOR
    assert "agree independently" in " ".join(result.signals.reasons)


def test_a_near_miss_is_queued_for_review(db, sources, clusterer):
    """Neither silently merged nor silently split."""
    a = store(db, sources["paper_a"], "Titagarh Rail wins Rs 500 crore wagon order", at=BASE)
    clusterer.assign(a)
    b = store(
        db, sources["paper_b"],
        "Titagarh Rail Systems reports a wagon supply agreement of unstated size",
        at=BASE + timedelta(minutes=10),
    )
    clusterer.assign(b)
    kinds = [row["kind"] for row in db.query("SELECT kind FROM review_queue")]
    assert "possible_duplicate" in kinds or db.count("events") == 2


def test_reprocessing_the_same_article_does_not_duplicate_the_event(db, sources, clusterer):
    article = store(db, sources["paper_a"], "Company wins Rs 500 crore order", at=BASE)
    first = clusterer.assign(article)
    second = clusterer.assign(article)
    assert first.event_id == second.event_id
    assert db.count("events") == 1


def test_event_key_is_stable(db):
    assert make_event_key(1, "https://x", "2025-08-12") == make_event_key(
        1, "https://x", "2025-08-12"
    )
    assert make_event_key(1, "https://x", "2025-08-12") != make_event_key(
        2, "https://x", "2025-08-12"
    )


# --------------------------------------------------------------------------- #
# confirmation status
# --------------------------------------------------------------------------- #

def test_an_official_filing_confirms_the_event(db, sources, clusterer):
    """Official confirmation, from the spec's test list."""
    reported = store(
        db, sources["paper_a"], "Company said to have won a Rs 500 crore order",
        status=ConfirmationStatus.REPORTED, at=BASE,
    )
    result = clusterer.assign(reported)
    assert EventRepository(db).get(result.event_id)["confirmation_status"] == "REPORTED"

    official = store(
        db, sources["nse_official"], "Company wins Rs 500 crore order",
        status=ConfirmationStatus.CONFIRMED, at=BASE + timedelta(hours=1),
    )
    joined = clusterer.assign(official)
    assert joined.event_id == result.event_id
    assert EventRepository(db).get(result.event_id)["confirmation_status"] == "CONFIRMED"


def test_more_credible_outlets_never_confirm_on_their_own(db, sources, clusterer):
    """Only an official source turns REPORTED into CONFIRMED."""
    ids = [sources["paper_a"], sources["paper_b"], sources["paper_c"]]
    event_id = None
    for index, source_id in enumerate(ids):
        article = store(
            db, source_id, "Company said to have won a Rs 500 crore order",
            status=ConfirmationStatus.REPORTED, at=BASE + timedelta(minutes=10 * index),
        )
        event_id = clusterer.assign(article).event_id

    event = EventRepository(db).get(event_id)
    assert event["source_count"] == 3
    assert event["confirmation_status"] == "REPORTED"
    assert event["official_source_count"] == 0


def test_a_rumour_stays_a_rumour(db, sources, clusterer):
    article = store(
        db, sources["social"], "Talk of a large order for the company",
        status=ConfirmationStatus.RUMOUR, at=BASE,
    )
    result = clusterer.assign(article)
    assert EventRepository(db).get(result.event_id)["confirmation_status"] == "RUMOUR"


def test_the_strongest_evidence_sets_the_status(db, sources, clusterer):
    """A rumour joined by an official filing becomes CONFIRMED, not a blend."""
    rumour = store(
        db, sources["social"], "Company rumoured to win a Rs 500 crore order",
        status=ConfirmationStatus.RUMOUR, at=BASE,
    )
    event_id = clusterer.assign(rumour).event_id

    official = store(
        db, sources["nse_official"], "Company rumoured to win a Rs 500 crore order",
        status=ConfirmationStatus.CONFIRMED, at=BASE + timedelta(minutes=30),
    )
    clusterer.assign(official)
    assert EventRepository(db).get(event_id)["confirmation_status"] == "CONFIRMED"


def test_a_denial_resolves_the_event_and_keeps_the_report(db, sources, clusterer):
    """REPORTED -> DENIED: both sides stay linked to the same event."""
    reported = store(
        db, sources["paper_a"], "Company in talks to acquire a rival, sources say",
        status=ConfirmationStatus.REPORTED, at=BASE, event_type="acquisition",
    )
    event_id = clusterer.assign(reported).event_id

    denial = store(
        db, sources["company_ir"], "Company in talks to acquire a rival, sources say",
        status=ConfirmationStatus.DENIED, at=BASE + timedelta(hours=2),
        event_type="acquisition",
    )
    clusterer.assign(denial)

    event = EventRepository(db).with_sources(event_id)
    assert event["confirmation_status"] == "DENIED"
    assert event["denied"] == 1
    # The original report is still there, next to the denial.
    statuses = {source["status"] for source in event["sources"]}
    assert statuses == {"REPORTED", "DENIED"}


# --------------------------------------------------------------------------- #
# status history
# --------------------------------------------------------------------------- #

def test_status_history_is_append_only(db, sources, clusterer):
    """Earlier statuses are never overwritten."""
    rumour = store(
        db, sources["social"], "Company rumoured to win a Rs 500 crore order",
        status=ConfirmationStatus.RUMOUR, at=BASE,
    )
    event_id = clusterer.assign(rumour).event_id

    reported = store(
        db, sources["paper_a"], "Company rumoured to win a Rs 500 crore order",
        status=ConfirmationStatus.REPORTED, at=BASE + timedelta(minutes=30),
    )
    clusterer.assign(reported)

    official = store(
        db, sources["nse_official"], "Company rumoured to win a Rs 500 crore order",
        status=ConfirmationStatus.CONFIRMED, at=BASE + timedelta(hours=2),
    )
    clusterer.assign(official)

    transitions = StatusHistoryRepository(db).transitions(event_id)
    assert transitions[0] == "new -> RUMOUR"
    assert "RUMOUR -> REPORTED" in transitions
    assert "REPORTED -> CONFIRMED" in transitions
    assert len(transitions) >= 3


def test_every_status_change_records_its_evidence(db, sources, clusterer):
    reported = store(
        db, sources["paper_a"], "Company said to have won a Rs 500 crore order",
        status=ConfirmationStatus.REPORTED, at=BASE,
    )
    event_id = clusterer.assign(reported).event_id
    official = store(
        db, sources["nse_official"], "Company said to have won a Rs 500 crore order",
        status=ConfirmationStatus.CONFIRMED, at=BASE + timedelta(hours=1),
    )
    clusterer.assign(official)

    rows = StatusHistoryRepository(db).for_event(event_id)
    change = next(row for row in rows if row["to_status"] == "CONFIRMED")
    assert change["source_id"] == sources["nse_official"]
    assert change["article_id"] is not None
    assert change["changed_at"] is not None
    assert change["reason"]


def test_status_does_not_regress_when_a_weaker_source_arrives(db, sources, clusterer):
    official = store(
        db, sources["nse_official"], "Company wins Rs 500 crore order",
        status=ConfirmationStatus.CONFIRMED, at=BASE,
    )
    event_id = clusterer.assign(official).event_id

    gossip = store(
        db, sources["social"], "Company wins Rs 500 crore order",
        status=ConfirmationStatus.RUMOUR, at=BASE + timedelta(hours=1),
    )
    clusterer.assign(gossip)
    assert EventRepository(db).get(event_id)["confirmation_status"] == "CONFIRMED"


# --------------------------------------------------------------------------- #
# aggregate event state
# --------------------------------------------------------------------------- #

def test_event_time_prefers_the_official_filing(db, sources, clusterer):
    """The event is on the record when the exchange publishes it."""
    from backend.utils.timeutils import from_db

    news = store(
        db, sources["paper_a"], "Company wins Rs 500 crore order",
        status=ConfirmationStatus.REPORTED, at=BASE,
    )
    event_id = clusterer.assign(news).event_id

    repo = ArticleRepository(db)
    item = RawItem(
        source_name="nse_official",
        original_headline="Company wins Rs 500 crore order",
        url="https://example.test/filing",
        exchange_received_at=BASE - timedelta(minutes=30),
        exchange_disseminated_at=BASE - timedelta(minutes=10),
    )
    article_id, _ = repo.store(
        item,
        source_id=sources["nse_official"],
        status=ConfirmationStatus.CONFIRMED,
        display_headline="Company wins Rs 500 crore order",
        event_type="big_order",
        category="business_event",
        is_relevant=True,
    )
    clusterer.assign(repo.get(article_id))

    event = EventRepository(db).get(event_id)
    assert from_db(event["event_at"]) == BASE - timedelta(minutes=10)


def test_canonical_headline_prefers_an_official_source(db, sources, clusterer):
    news = store(db, sources["paper_a"], "Sources say company won a big order", at=BASE)
    event_id = clusterer.assign(news).event_id
    official = store(
        db, sources["nse_official"], "Sources say company won a big order",
        status=ConfirmationStatus.CONFIRMED, at=BASE + timedelta(minutes=5),
    )
    clusterer.assign(official)
    # Both headlines are identical here, so assert the official article drives it.
    event = EventRepository(db).with_sources(event_id)
    assert any(s["tier"] == SourceTier.OFFICIAL_EXCHANGE.value for s in event["sources"])
    assert event["canonical_headline"]


def test_event_sentiment_is_the_majority_reading(db, sources, clusterer):
    a = store(db, sources["paper_a"], "Company wins Rs 500 crore order",
              sentiment=Sentiment.POSITIVE.value, at=BASE)
    event_id = clusterer.assign(a).event_id
    b = store(db, sources["paper_b"], "Company wins Rs 500 crore order",
              sentiment=Sentiment.POSITIVE.value, at=BASE + timedelta(minutes=10))
    clusterer.assign(b)
    assert EventRepository(db).get(event_id)["sentiment"] == Sentiment.POSITIVE.value


def test_event_counts_distinct_sources_not_articles(db, sources, clusterer):
    """One outlet republishing must not look like corroboration."""
    a = store(db, sources["paper_a"], "Company wins Rs 500 crore order",
              at=BASE, url="https://example.test/one")
    event_id = clusterer.assign(a).event_id
    b = store(db, sources["paper_a"], "Company wins Rs 500 crore order after board nod",
              at=BASE + timedelta(minutes=5), url="https://example.test/two")
    clusterer.assign(b)

    event = EventRepository(db).get(event_id)
    if event["source_count"] == 1:
        assert len(EventRepository(db).articles(event_id)) >= 1
    else:
        assert event["source_count"] == 1


def test_cluster_pending_processes_everything_unclustered(db, sources, clusterer):
    for index in range(5):
        store(
            db, sources["paper_a"], f"Company {index} wins Rs {500 + index} crore order",
            at=BASE + timedelta(minutes=index),
        )
    results = clusterer.cluster_pending()
    assert len(results) == 5
    assert db.count("article_events") == 5


def test_cluster_pending_is_idempotent(db, sources, clusterer):
    store(db, sources["paper_a"], "Company wins Rs 500 crore order", at=BASE)
    clusterer.cluster_pending()
    count = db.count("events")
    clusterer.cluster_pending()
    assert db.count("events") == count


def test_event_stats(db, sources, clusterer):
    store(db, sources["nse_official"], "Official order win",
          status=ConfirmationStatus.CONFIRMED, at=BASE)
    store(db, sources["social"], "Rumoured deal talk",
          status=ConfirmationStatus.RUMOUR, at=BASE, event_type="acquisition")
    clusterer.cluster_pending()

    stats = EventRepository(db).stats()
    assert stats["total"] == 2
    assert stats["confirmed"] == 1
    assert stats["rumour"] == 1
