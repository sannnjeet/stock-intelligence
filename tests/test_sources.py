"""Source interface tests.

The behaviour that matters in Phase 1:

* a failing adapter yields a failed :class:`FetchResult` instead of stopping
  the pipeline;
* an item with no timestamp is kept and flagged, never given an invented time;
* coverage of a window is reported honestly per backfill capability.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.sources.base import (
    TIER_DEFAULT_STATUS,
    FetchResult,
    NewsSource,
    RawItem,
    SourceUnavailable,
)
from backend.sources.registry import SourceRegistry
from backend.utils.timeutils import (
    IST,
    PRECISION_DAY,
    PRECISION_EXACT,
    PRECISION_MINUTE,
    PRECISION_UNKNOWN,
    TimeWindow,
    now_utc,
)


# --------------------------------------------------------------------------- #
# fake adapters
# --------------------------------------------------------------------------- #

class FakeSource(NewsSource):
    """A working adapter that returns whatever it is handed."""

    def __init__(self, records: list[dict[str, Any]], **kwargs: Any) -> None:
        super().__init__({"name": "fake", **kwargs})
        self.records = records
        self.fetch_calls = 0
        self.received_window: TimeWindow | None = None

    async def fetch(self, window: TimeWindow | None = None) -> Any:
        self.fetch_calls += 1
        self.received_window = window
        return {"status_code": 200, "records": self.records}

    def parse(self, response: Any) -> list[Any]:
        return list(response["records"])

    def normalize(self, item: Any) -> RawItem | None:
        if item.get("skip"):
            return None
        if item.get("explode"):
            raise ValueError("bad record")
        return RawItem(
            source_name=self.name,
            original_headline=item["headline"],
            url=item.get("url"),
            published_at=item.get("published_at"),
            published_precision=item.get("precision", PRECISION_UNKNOWN),
        )


class BrokenFetchSource(FakeSource):
    async def fetch(self, window: TimeWindow | None = None) -> Any:
        raise ConnectionError("network down")


class BlockedSource(FakeSource):
    async def fetch(self, window: TimeWindow | None = None) -> Any:
        raise SourceUnavailable("fake", "robots.txt disallows /feed")


class BrokenParseSource(FakeSource):
    def parse(self, response: Any) -> list[Any]:
        raise ValueError("malformed xml")


def window_of(hours: int = 17) -> TimeWindow:
    end = now_utc()
    return TimeWindow(end - timedelta(hours=hours), end)


# --------------------------------------------------------------------------- #
# RawItem
# --------------------------------------------------------------------------- #

def test_raw_item_prefers_the_most_authoritative_time():
    published = datetime(2025, 8, 12, 10, 0, tzinfo=IST)
    announced = datetime(2025, 8, 12, 10, 30, tzinfo=IST)
    disseminated = datetime(2025, 8, 12, 10, 41, tzinfo=IST)

    item = RawItem(
        source_name="s",
        original_headline="h",
        published_at=published,
        announcement_at=announced,
        exchange_disseminated_at=disseminated,
    )
    # Dissemination beats announcement beats publication.
    assert item.best_time == disseminated

    item.exchange_disseminated_at = None
    assert item.best_time == announced

    item.announcement_at = None
    assert item.best_time == published


def test_raw_item_without_a_time_is_not_given_one():
    item = RawItem(source_name="s", original_headline="h")
    assert item.best_time is None
    assert not item.has_known_time
    assert item.published_precision == PRECISION_UNKNOWN
    assert "time unknown" in item.describe()


def test_detection_time_is_not_used_as_the_event_time():
    """detected_at always exists; it must never stand in for publication."""
    item = RawItem(source_name="s", original_headline="h")
    assert item.detected_at is not None
    assert item.best_time is None


def test_precision_follows_whether_the_source_stated_seconds():
    """A time with no seconds is minute precision, not exact.

    Phase 3 needs this distinction: an exchange filing carries a
    second-accurate dissemination time, while an RSS pubDate rounded to the
    minute does not. Claiming "exact" for the latter would overstate what the
    source published, so precision under-claims rather than over-claims -
    a source that really did state 10:00:00 is reported as minute precision.
    """
    rounded = RawItem(
        source_name="s",
        original_headline="h",
        published_at=datetime(2025, 8, 12, 10, 0, tzinfo=IST),
    )
    assert rounded.published_precision == PRECISION_MINUTE

    with_seconds = RawItem(
        source_name="s",
        original_headline="h",
        published_at=datetime(2025, 8, 12, 10, 0, 42, tzinfo=IST),
    )
    assert with_seconds.published_precision == PRECISION_EXACT


def test_day_precision_is_rendered_without_a_fake_clock_time():
    item = RawItem(
        source_name="s",
        original_headline="h",
        published_at=datetime(2025, 8, 12, 0, 0, tzinfo=IST),
        published_precision=PRECISION_DAY,
    )
    assert "time not published" in item.describe()


def test_content_hash_is_stable_across_refetches():
    kwargs = dict(
        source_name="s",
        original_headline="Company wins order",
        url="https://example.test/a",
        published_at=datetime(2025, 8, 12, 10, 0, tzinfo=IST),
    )
    first = RawItem(**kwargs)
    second = RawItem(**kwargs)
    assert first.content_hash() == second.content_hash()
    assert first.url_hash() == second.url_hash()


def test_content_hash_differs_for_different_headlines():
    base = dict(source_name="s", url="https://example.test/a")
    assert RawItem(**base, original_headline="A").content_hash() != RawItem(
        **base, original_headline="B"
    ).content_hash()


def test_item_with_unknown_time_is_not_assumed_to_be_in_the_window():
    window = window_of()
    item = RawItem(source_name="s", original_headline="h")
    assert not item.in_window(window)


# --------------------------------------------------------------------------- #
# collect()
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_successful_collect_returns_items():
    source = FakeSource(
        [
            {"headline": "A", "published_at": now_utc() - timedelta(hours=2)},
            {"headline": "B", "published_at": now_utc() - timedelta(hours=1)},
        ]
    )
    result = await source.collect(window_of())
    assert result.ok
    assert result.item_count == 2
    assert result.http_status == 200
    assert result.duration_ms is not None


@pytest.mark.asyncio
async def test_fetch_failure_does_not_raise():
    result = await BrokenFetchSource([]).collect(window_of())
    assert not result.ok
    assert not result.parse_ok
    assert any("network down" in e for e in result.errors)


@pytest.mark.asyncio
async def test_blocked_source_is_reported_unavailable_not_bypassed():
    result = await BlockedSource([]).collect(window_of())
    assert not result.ok
    assert any("robots.txt" in e for e in result.errors)


@pytest.mark.asyncio
async def test_parse_failure_does_not_raise():
    result = await BrokenParseSource([{"headline": "A"}]).collect(window_of())
    assert not result.ok
    assert any("parse failed" in e for e in result.errors)


@pytest.mark.asyncio
async def test_one_bad_record_does_not_discard_the_feed():
    source = FakeSource(
        [{"headline": "good1"}, {"explode": True}, {"headline": "good2"}]
    )
    result = await source.collect(window_of())
    assert result.parse_ok
    assert result.item_count == 2
    # A per-item problem is reported but does not fail the fetch, otherwise one
    # malformed record would throw away the whole feed.
    assert len(result.item_errors) == 1
    assert result.errors == []
    assert result.ok


@pytest.mark.asyncio
async def test_normalize_can_drop_non_articles():
    source = FakeSource([{"headline": "keep"}, {"skip": True}])
    result = await source.collect(window_of())
    assert result.item_count == 1


@pytest.mark.asyncio
async def test_undated_items_are_kept_and_counted_separately():
    source = FakeSource(
        [{"headline": "dated", "published_at": now_utc()}, {"headline": "undated"}]
    )
    result = await source.collect(window_of())
    assert result.item_count == 2
    assert len(result.timed_items) == 1
    assert len(result.undated_items) == 1


@pytest.mark.asyncio
async def test_date_range_source_receives_the_window():
    source = FakeSource([], backfill_capability=BackfillCapability.DATE_RANGE)
    source.backfill_capability = BackfillCapability.DATE_RANGE
    window = window_of()
    result = await source.collect(window)
    assert source.received_window == window
    assert result.covers_full_window


# --------------------------------------------------------------------------- #
# coverage
# --------------------------------------------------------------------------- #

def test_failed_fetch_covers_nothing():
    window = window_of()
    result = FetchResult(source_name="s", parse_ok=False, errors=["boom"])
    covered_from, covered_to, gap = result.coverage(window)
    assert covered_from is None and covered_to is None
    assert "fetch failed" in gap


def test_date_range_source_covers_the_whole_window_even_when_empty():
    """An archive that returned nothing means "no news", which is real."""
    window = window_of()
    result = FetchResult(
        source_name="nse",
        parse_ok=True,
        finished_at=now_utc(),
        covers_full_window=True,
        backfill_capability=BackfillCapability.DATE_RANGE,
    )
    covered_from, covered_to, gap = result.coverage(window)
    assert covered_from == window.start
    assert covered_to == window.end
    assert gap is None


def test_recent_only_source_reports_a_gap_before_its_oldest_item():
    """The spec's example: a feed reaching back only to Sunday 22:40."""
    window = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST),
        datetime(2025, 8, 11, 8, 30, tzinfo=IST),
    )
    oldest = datetime(2025, 8, 10, 22, 40, tzinfo=IST)
    result = FetchResult(
        source_name="et_rss",
        parse_ok=True,
        finished_at=datetime(2025, 8, 11, 8, 29, tzinfo=IST),
        truncated=True,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        items=[
            RawItem(source_name="et_rss", original_headline="old", published_at=oldest),
            RawItem(
                source_name="et_rss",
                original_headline="new",
                published_at=datetime(2025, 8, 11, 7, 15, tzinfo=IST),
            ),
        ],
    )
    covered_from, covered_to, gap = result.coverage(window)
    assert covered_from == oldest
    assert covered_to >= datetime(2025, 8, 11, 7, 15, tzinfo=IST)
    assert "GAP" in gap
    assert "feed holds only recent items" in gap


def test_recent_only_source_with_no_items_cannot_prove_coverage():
    window = window_of()
    result = FetchResult(
        source_name="rss",
        parse_ok=True,
        finished_at=now_utc(),
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )
    covered_from, covered_to, gap = result.coverage(window)
    assert covered_from is None
    assert "cannot be established" in gap


def test_source_reaching_before_the_window_has_no_gap():
    window = window_of(hours=5)
    result = FetchResult(
        source_name="rss",
        parse_ok=True,
        finished_at=now_utc(),
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        items=[
            RawItem(
                source_name="rss",
                original_headline="older than the window",
                published_at=window.start - timedelta(hours=2),
            )
        ],
    )
    covered_from, _, gap = result.coverage(window)
    assert covered_from == window.start
    assert gap is None


def test_items_in_window_filters_correctly():
    window = TimeWindow(
        datetime(2025, 8, 8, 15, 0, tzinfo=IST),
        datetime(2025, 8, 11, 8, 30, tzinfo=IST),
    )
    result = FetchResult(
        source_name="s",
        parse_ok=True,
        items=[
            RawItem(source_name="s", original_headline="before",
                    published_at=datetime(2025, 8, 8, 14, 0, tzinfo=IST)),
            RawItem(source_name="s", original_headline="inside",
                    published_at=datetime(2025, 8, 9, 12, 0, tzinfo=IST)),
            RawItem(source_name="s", original_headline="after",
                    published_at=datetime(2025, 8, 11, 9, 0, tzinfo=IST)),
            RawItem(source_name="s", original_headline="undated"),
        ],
    )
    inside = result.items_in(window)
    assert [i.original_headline for i in inside] == ["inside"]


# --------------------------------------------------------------------------- #
# tiers and status
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "tier,status",
    [
        (SourceTier.OFFICIAL_EXCHANGE, ConfirmationStatus.CONFIRMED),
        (SourceTier.OFFICIAL_COMPANY, ConfirmationStatus.CONFIRMED),
        (SourceTier.OFFICIAL_REGULATOR, ConfirmationStatus.CONFIRMED),
        (SourceTier.CREDIBLE_NEWS, ConfirmationStatus.REPORTED),
        (SourceTier.OTHER_NEWS, ConfirmationStatus.UNCONFIRMED),
        (SourceTier.PUBLIC_UNOFFICIAL, ConfirmationStatus.RUMOUR),
    ],
)
def test_tier_implies_the_right_default_status(tier, status):
    assert TIER_DEFAULT_STATUS[tier] is status


def test_credible_news_never_defaults_to_confirmed():
    """More credible outlets raise importance, never confirmation."""
    assert TIER_DEFAULT_STATUS[SourceTier.CREDIBLE_NEWS] is not ConfirmationStatus.CONFIRMED


def test_is_official_flag():
    source = FakeSource([])
    source.tier = SourceTier.OFFICIAL_EXCHANGE
    assert source.is_official
    source.tier = SourceTier.CREDIBLE_NEWS
    assert not source.is_official


def test_supports_window_by_capability():
    source = FakeSource([])
    source.backfill_capability = BackfillCapability.DATE_RANGE
    assert source.supports_window(window_of(hours=90))

    source.backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY
    assert not source.supports_window(window_of(hours=17))

    source.backfill_capability = BackfillCapability.SITEMAP
    assert source.supports_window(window_of(hours=20))
    assert not source.supports_window(window_of(hours=90))


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #

def test_registry_loads_the_shipped_sources(registry: SourceRegistry):
    assert registry.spec("nse_announcements") is not None
    assert registry.spec("economic_times_markets") is not None


def test_registry_reports_pending_adapters(registry: SourceRegistry):
    """Sources whose adapter is not written yet must report as pending."""
    pending_names = {spec.name for spec in registry.pending_adapters()}

    # BSE's corporate-action page serves only its single-page-app shell, so it
    # is disabled with that reason recorded and has no adapter.
    assert "bse_corporate_actions" in pending_names
    assert registry.build("bse_corporate_actions") is None

    # Phase 2 delivered the news adapters and Phase 3 the official ones.
    for name in ("economic_times_markets", "nse_announcements", "bse_announcements"):
        assert name not in pending_names
        assert registry.build(name) is not None


def test_reference_files_are_not_pending_adapters(registry: SourceRegistry):
    """A security-master file is not waiting for a news adapter.

    Phase 4 syncs these through `backend.entities.master`, not the collection
    pipeline, so reporting them as "pending" would claim work that is done -
    and building them would report a feed that collected no articles.
    """
    pending_names = {spec.name for spec in registry.pending_adapters()}
    reference_names = {spec.name for spec in registry.specs(group="reference")}

    assert reference_names, "the reference group should not be empty"
    assert "nse_equity_list" in reference_names
    assert not (reference_names & pending_names)

    # And the collection pipeline must not try to fetch them.
    collected = {source.name for source in registry.build_all()}
    assert not (reference_names & collected)


def test_registry_builds_every_news_source(registry: SourceRegistry):
    """A configured news feed that cannot be built would collect nothing."""
    for spec in registry.specs(group="news", enabled_only=True):
        assert registry.build(spec.name) is not None, spec.name


def test_bare_registry_has_no_adapters(bare_registry: SourceRegistry):
    """The adapter-less registry is what the pending path is tested against.

    Reference files are excluded from the count: they never have a news
    adapter, so they are not pending one.
    """
    from backend.sources.registry import NON_COLLECTED_GROUPS

    collected = [
        spec
        for spec in bare_registry.specs()
        if spec.source_group not in NON_COLLECTED_GROUPS
    ]
    assert len(bare_registry.pending_adapters()) == len(collected)
    assert bare_registry.build("economic_times_markets") is None


def test_registry_builds_a_registered_adapter():
    reg = SourceRegistry()
    reg.register_adapter("fake", lambda config: FakeSource([], **config))
    reg._specs["s1"] = __import__(
        "backend.sources.registry", fromlist=["SourceSpec"]
    ).SourceSpec(
        name="s1",
        adapter="fake",
        source_group="news",
        tier=SourceTier.CREDIBLE_NEWS,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )
    instance = reg.build("s1")
    assert instance is not None
    assert reg.build("s1") is instance  # cached
    assert reg.pending_adapters() == []


def test_registry_skips_a_source_with_an_unknown_tier(tmp_path):
    import yaml as _yaml

    path = tmp_path / "sources.yaml"
    path.write_text(
        _yaml.safe_dump(
            {
                "news": [
                    {"name": "good", "adapter": "rss", "tier": "credible_news",
                     "backfill": "recent_items_only"},
                    {"name": "bad", "adapter": "rss", "tier": "totally_made_up",
                     "backfill": "recent_items_only"},
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = SourceRegistry()
    specs = reg.load_config(str(path))
    # The unknown tier is dropped rather than defaulted, because guessing how
    # much to trust a source would corrupt the confirmation status.
    assert [s.name for s in specs] == ["good"]


def test_registry_syncs_to_the_database(db, registry: SourceRegistry):
    result = registry.sync_to_database(db)
    assert result["registered"] == len(registry.specs())
    assert db.count("sources") == result["registered"]
    # The counts must add up, so the dashboard's "N not collecting" is right.
    assert result["with_adapter"] + result["pending_adapter"] == result["registered"]
    assert result["pending_adapter"] == len(registry.pending_adapters())
    assert result["with_adapter"] > 0


def test_registry_sync_is_idempotent(db, registry: SourceRegistry):
    registry.sync_to_database(db)
    first = db.count("sources")
    registry.sync_to_database(db)
    assert db.count("sources") == first
