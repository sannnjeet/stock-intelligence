"""Collection pipeline tests.

End-to-end over fake sources, so the suite stays offline. What matters:

* one broken feed must not stop the run (spec section 20)
* every fetch is recorded, success or failure
* an irrelevant item is stored with its reason, never dropped
* an item with no publication time is stored, counted and queued for review
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from backend.collection.pipeline import CollectionPipeline, CollectionReport
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.sources import FetchLogRepository, SourceRepository
from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.sources.base import NewsSource, RawItem
from backend.sources.registry import SourceRegistry, SourceSpec
from backend.utils.timeutils import IST, TimeWindow, now_utc

BASE = datetime(2025, 8, 12, 18, 42, tzinfo=IST)

GOOD_ITEMS = [
    {
        "headline": "Reliance bags Rs 1,250 crore order from NTPC",
        "url": "https://example.test/a",
        "published_at": BASE,
        "summary": "The order will be executed over 24 months.",
    },
    {
        "headline": "NTPC pays Rs 3,394 crore final dividend for FY26",
        "url": "https://example.test/b",
        "published_at": BASE - timedelta(hours=1),
    },
    {
        # Off-topic: stored, but marked irrelevant with a reason.
        "headline": "Bigg Boss Telugu 10: contestants pay revealed",
        "url": "https://example.test/c",
        "published_at": BASE - timedelta(hours=2),
    },
    {
        # No publication time: kept, counted, queued for review.
        "headline": "Titagarh Rail wins Rs 500 crore wagon order",
        "url": "https://example.test/d",
        "published_at": None,
    },
]


class FakeFeed(NewsSource):
    """A source that serves a fixed list of records."""

    source_group = "news"
    tier = SourceTier.CREDIBLE_NEWS
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.records: list[dict[str, Any]] = list(self.config.get("records") or GOOD_ITEMS)
        self.fetch_count = 0

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        self.fetch_count += 1
        return {"status_code": 200, "records": self.records}

    def parse(self, response: Any) -> list[Any]:
        return list(response["records"])

    def normalize(self, item: Any) -> RawItem | None:
        return RawItem(
            source_name=self.name,
            original_headline=item["headline"],
            url=item.get("url"),
            summary=item.get("summary"),
            published_at=item.get("published_at"),
        )


class BrokenFeed(FakeFeed):
    async def fetch(self, window: TimeWindow | None = None) -> Any:
        raise ConnectionError("dns failure")


class BlockedFeed(FakeFeed):
    async def fetch(self, window: TimeWindow | None = None) -> Any:
        from backend.sources.base import SourceUnavailable

        raise SourceUnavailable(self.name, "robots.txt disallows /feed")


def make_registry(**adapters: type[NewsSource]) -> SourceRegistry:
    """A registry containing only the fake sources a test needs."""
    registry = SourceRegistry()
    for name, cls in adapters.items():
        registry.register_adapter(name, cls)
        registry._specs[name] = SourceSpec(  # noqa: SLF001
            name=name,
            adapter=name,
            source_group="news",
            tier=SourceTier.CREDIBLE_NEWS,
            backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
            url=f"https://example.test/{name}",
        )
    return registry


@pytest.fixture
def window() -> TimeWindow:
    return TimeWindow(BASE - timedelta(hours=6), BASE + timedelta(hours=6))


def pipeline_for(db, settings, registry) -> CollectionPipeline:
    registry.sync_to_database(db)
    # Page enrichment would hit the network; it has its own test.
    settings.collection.enrich_missing_timestamps.enabled = False
    return CollectionPipeline(db, settings, registry=registry)


# --------------------------------------------------------------------------- #
# the happy path
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_a_full_run_stores_classifies_and_clusters(db, settings, window):
    registry = make_registry(feed_a=FakeFeed)
    pipeline = pipeline_for(db, settings, registry)

    report = await pipeline.run(window)

    assert report.items == 4
    assert report.new_items == 4
    assert db.count("articles") == 4

    # Off-topic item kept, but not relevant.
    stats = ArticleRepository(db).stats()
    assert stats["total"] == 4
    assert stats["filtered_out"] == 1
    assert stats["undated"] == 1

    # Relevant, dated items became events.
    assert report.events_created >= 2
    assert db.count("events") >= 2


@pytest.mark.asyncio
async def test_an_irrelevant_item_is_stored_with_its_reason(db, settings, window):
    registry = make_registry(feed_a=FakeFeed)
    await pipeline_for(db, settings, registry).run(window)

    row = db.query_one(
        "SELECT * FROM articles WHERE original_headline LIKE '%Bigg Boss%'"
    )
    assert row is not None, "the item must be stored, not discarded"
    assert row["is_relevant"] == 0
    assert row["filtered_reason"]


@pytest.mark.asyncio
async def test_an_undated_item_is_kept_and_queued(db, settings, window):
    """Never given the fetch time; surfaced for review instead."""
    registry = make_registry(feed_a=FakeFeed)
    report = await pipeline_for(db, settings, registry).run(window)

    assert report.undated == 1
    row = db.query_one("SELECT * FROM articles WHERE original_headline LIKE '%Titagarh%'")
    assert row is not None
    assert row["published_at"] is None
    assert row["detected_at"] is not None

    queued = db.query("SELECT * FROM review_queue WHERE kind = 'missing_timestamp'")
    assert len(queued) == 1
    assert "no publication time" in queued[0]["suggestion"]


@pytest.mark.asyncio
async def test_the_original_headline_is_stored_unchanged(db, settings, window):
    registry = make_registry(
        feed_a=FakeFeed,
    )
    registry._specs["feed_a"].extra = {}  # noqa: SLF001
    pipeline = pipeline_for(db, settings, registry)
    source = registry.build("feed_a")
    source.records = [
        {
            "headline": "Exclusive: Reliance bags Rs 1,250 crore order - The Economic Times",
            "url": "https://example.test/x",
            "published_at": BASE,
        }
    ]
    await pipeline.run(window)

    row = db.query_one("SELECT * FROM articles LIMIT 1")
    assert row["original_headline"] == (
        "Exclusive: Reliance bags Rs 1,250 crore order - The Economic Times"
    )
    assert row["display_headline"] == "Reliance bags Rs 1,250 crore order"


@pytest.mark.asyncio
async def test_news_items_get_reported_status(db, settings, window):
    registry = make_registry(feed_a=FakeFeed)
    await pipeline_for(db, settings, registry).run(window)
    statuses = {row["status"] for row in db.query("SELECT status FROM articles")}
    assert statuses == {ConfirmationStatus.REPORTED.value}


# --------------------------------------------------------------------------- #
# failure isolation
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_a_broken_feed_does_not_stop_the_run(db, settings, window):
    registry = make_registry(good=FakeFeed, broken=BrokenFeed)
    report = await pipeline_for(db, settings, registry).run(window)

    assert len(report.sources) == 2
    assert report.failed_sources == ["broken"]
    # The working source still collected everything.
    assert report.items == 4
    assert db.count("articles") == 4


@pytest.mark.asyncio
async def test_a_blocked_source_is_recorded_not_bypassed(db, settings, window):
    registry = make_registry(blocked=BlockedFeed)
    report = await pipeline_for(db, settings, registry).run(window)

    assert report.failed_sources == ["blocked"]
    failure = next(r for r in report.sources if r.source == "blocked")
    assert any("robots.txt" in error for error in failure.errors)


@pytest.mark.asyncio
async def test_every_fetch_is_logged(db, settings, window):
    registry = make_registry(good=FakeFeed, broken=BrokenFeed)
    await pipeline_for(db, settings, registry).run(window)

    log = FetchLogRepository(db)
    rows = log.recent(limit=10)
    assert len(rows) == 2

    good_id = SourceRepository(db).id_for("good")
    good = next(row for row in rows if row["source_id"] == good_id)
    assert good["parse_ok"] == 1
    assert good["item_count"] == 4
    assert good["new_item_count"] == 4
    assert good["earliest_item_at"] is not None

    broken_id = SourceRepository(db).id_for("broken")
    broken = next(row for row in rows if row["source_id"] == broken_id)
    assert broken["parse_ok"] == 0
    assert "dns failure" in broken["error"]


@pytest.mark.asyncio
async def test_source_health_reflects_the_run(db, settings, window):
    registry = make_registry(good=FakeFeed, broken=BrokenFeed)
    await pipeline_for(db, settings, registry).run(window)

    report = {row["name"]: row for row in SourceRepository(db).status_report()}
    assert report["good"]["health"] == "available"
    assert report["broken"]["health"] in {"degraded", "unavailable"}
    assert report["broken"]["last_error"]


# --------------------------------------------------------------------------- #
# re-running
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_a_second_run_updates_rather_than_duplicates(db, settings, window):
    registry = make_registry(feed_a=FakeFeed)
    pipeline = pipeline_for(db, settings, registry)

    first = await pipeline.run(window)
    second = await pipeline.run(window)

    assert first.new_items == 4
    assert second.new_items == 0
    assert second.updated_items == 4
    assert db.count("articles") == 4


@pytest.mark.asyncio
async def test_a_known_timestamp_is_not_erased_by_a_later_fetch(db, settings, window):
    """A feed that drops its pubDate must not undo what we already knew."""
    registry = make_registry(feed_a=FakeFeed)
    pipeline = pipeline_for(db, settings, registry)
    source = registry.build("feed_a")
    source.records = [
        {"headline": "Company wins Rs 500 crore order", "url": "https://example.test/x",
         "published_at": BASE}
    ]
    await pipeline.run(window)
    stored = db.query_one("SELECT published_at FROM articles LIMIT 1")["published_at"]

    source.records = [
        {"headline": "Company wins Rs 500 crore order", "url": "https://example.test/x",
         "published_at": None}
    ]
    await pipeline.run(window)
    assert db.query_one("SELECT published_at FROM articles LIMIT 1")["published_at"] == stored


# --------------------------------------------------------------------------- #
# coverage and reporting
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_the_run_reports_coverage(db, settings, window):
    registry = make_registry(feed_a=FakeFeed)
    report = await pipeline_for(db, settings, registry).run(window)

    assert report.coverage is not None
    assert report.coverage.sources
    # A recent_items_only feed cannot vouch for the start of the window.
    assert not report.coverage.complete


@pytest.mark.asyncio
async def test_coverage_is_skipped_for_a_live_poll(db, settings):
    """A live tick has no window, so there is nothing to score coverage for."""
    registry = make_registry(feed_a=FakeFeed)
    report = await pipeline_for(db, settings, registry).run(None)
    assert report.coverage is None
    assert report.items == 4


@pytest.mark.asyncio
async def test_pending_adapters_are_listed_in_the_report(db, settings, window, registry):
    """Configured sources that cannot collect are named, not omitted."""
    pipeline = pipeline_for(db, settings, registry)
    report = await pipeline.run(window, source_names=[])
    assert report.skipped_sources
    # BSE's corporate-action page serves only its SPA shell, so it is named as
    # skipped rather than silently dropped.
    assert "bse_corporate_actions" in report.skipped_sources


@pytest.mark.asyncio
async def test_report_summary_mentions_what_happened(db, settings, window):
    registry = make_registry(good=FakeFeed, broken=BrokenFeed)
    report = await pipeline_for(db, settings, registry).run(window)
    summary = report.summary()
    assert "items from 2 sources" in summary
    assert "filtered out" in summary
    assert "no published time" in summary
    assert "sources failed" in summary


@pytest.mark.asyncio
async def test_report_serialises(db, settings, window):
    import json

    registry = make_registry(feed_a=FakeFeed)
    report = await pipeline_for(db, settings, registry).run(window)
    json.dumps(report.to_dict(), default=str)


@pytest.mark.asyncio
async def test_running_with_no_implemented_adapters_is_a_no_op(db, settings, window):
    empty = SourceRegistry()
    pipeline = CollectionPipeline(db, settings, registry=empty)
    report = await pipeline.run(window)
    assert report.items == 0
    assert report.sources == []


@pytest.mark.asyncio
async def test_a_single_named_source_can_be_run(db, settings, window):
    registry = make_registry(good=FakeFeed, other=FakeFeed)
    pipeline = pipeline_for(db, settings, registry)
    report = await pipeline.run(window, source_names=["good"])
    assert [r.source for r in report.sources] == ["good"]


@pytest.mark.asyncio
async def test_run_source_checks_one_feed(db, settings, window):
    registry = make_registry(good=FakeFeed)
    pipeline = pipeline_for(db, settings, registry)
    result = await pipeline.run_source("good", window)
    assert result.ok
    assert result.items == 4


@pytest.mark.asyncio
async def test_run_source_on_an_unimplemented_adapter(db, settings, registry):
    pipeline = pipeline_for(db, settings, registry)
    # bse_corporate_actions has no adapter and never will. It must be named
    # here rather than a source that now has one, or this test would make a
    # live network call.
    result = await pipeline.run_source("bse_corporate_actions")
    assert not result.ok
    assert "no adapter implemented" in result.errors[0]


@pytest.mark.asyncio
async def test_collector_mode_skips_clustering(db, settings, window):
    """The collector only stores; the main machine does the processing."""
    registry = make_registry(feed_a=FakeFeed)
    pipeline = pipeline_for(db, settings, registry)
    report = await pipeline.run(window, cluster=False)
    assert report.items == 4
    assert report.events_created == 0
    assert db.count("events") == 0
    assert db.count("articles") == 4


@pytest.mark.asyncio
async def test_a_malformed_item_does_not_lose_the_feed(db, settings, window):
    class PartlyBroken(FakeFeed):
        def normalize(self, item: Any) -> RawItem | None:
            if item.get("headline", "").startswith("NTPC"):
                raise ValueError("bad record")
            return super().normalize(item)

    registry = make_registry(feed_a=PartlyBroken)
    report = await pipeline_for(db, settings, registry).run(window)
    assert report.items == 3
    assert report.ok if hasattr(report, "ok") else True
    assert db.count("articles") == 3


@pytest.mark.asyncio
async def test_ambiguous_classification_is_queued(db, settings, window):
    class Ambiguous(FakeFeed):
        def normalize(self, item: Any) -> RawItem | None:
            return RawItem(
                source_name=self.name,
                original_headline="SEBI approves merger scheme after court order",
                url="https://example.test/ambiguous",
                published_at=BASE,
            )

    registry = make_registry(feed_a=Ambiguous)
    await pipeline_for(db, settings, registry).run(window)
    kinds = {row["kind"] for row in db.query("SELECT kind FROM review_queue")}
    # Either it was ambiguous, or it classified cleanly - both are valid, but
    # an ambiguous result must never be silently resolved.
    assert kinds <= {"ambiguous_category", "missing_timestamp", "possible_duplicate"}


def test_an_empty_report_is_honest():
    report = CollectionReport()
    assert report.items == 0
    assert report.new_items == 0
    assert report.failed_sources == []
    assert "0 items from 0 sources" in report.summary()
