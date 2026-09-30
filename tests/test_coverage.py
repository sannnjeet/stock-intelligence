"""Window-coverage tests (spec sections 1C and 29 - "Coverage").

The spec's named case: *a Monday report flags a gap when an RSS source no
longer holds Friday-evening items.*

The rule being tested throughout: a report is never presented as complete when
a source has a gap, and "nothing was collected" is recorded as a gap rather
than left looking like "no news".
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from backend.collection.coverage import (
    compute_source_coverage,
    compute_window_coverage,
    successful_fetches_in,
)
from backend.database.repositories.sources import FetchLogRepository, SourceRepository
from backend.market_calendar.windows import get_premarket_window
from backend.models.enums import BackfillCapability, SourceTier
from backend.utils.timeutils import IST, TimeWindow

#: The spec's Monday window: Friday 15:00 -> Monday 08:30.
MONDAY_WINDOW = TimeWindow(
    datetime(2025, 8, 8, 15, 0, tzinfo=IST),
    datetime(2025, 8, 11, 8, 30, tzinfo=IST),
)


@pytest.fixture
def rss_source(db) -> dict:
    repo = SourceRepository(db)
    repo.register(
        name="economic_times_markets",
        adapter="rss",
        source_group="news",
        tier=SourceTier.CREDIBLE_NEWS,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        url="https://example.test/feed",
    )
    return repo.by_name("economic_times_markets")


@pytest.fixture
def archive_source(db) -> dict:
    repo = SourceRepository(db)
    repo.register(
        name="nse_announcements",
        adapter="nse_corporate_announcements",
        source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE,
        backfill_capability=BackfillCapability.DATE_RANGE,
    )
    return repo.by_name("nse_announcements")


def log_fetch(
    db,
    source_id: int,
    *,
    started: datetime,
    finished: datetime,
    earliest_item: datetime | None,
    latest_item: datetime | None = None,
    window: TimeWindow | None = None,
    ok: bool = True,
    items: int = 10,
) -> int:
    log = FetchLogRepository(db)
    log_id = log.start(source_id, window=window, at=started)
    log.finish(
        log_id,
        http_status=200 if ok else 503,
        parse_ok=ok,
        item_count=items if ok else 0,
        earliest_item_at=earliest_item,
        latest_item_at=latest_item or finished,
        error=None if ok else "server error",
        at=finished,
    )
    return log_id


# --------------------------------------------------------------------------- #
# the spec's Monday case
# --------------------------------------------------------------------------- #

def test_monday_report_flags_a_gap_when_rss_lost_friday_evening(db, rss_source):
    """The spec's own example.

    The collector was off over the weekend. Monday morning's fetch sees a feed
    that only reaches back to Sunday 22:40, so Friday 15:00 -> Sunday 22:40 is
    genuinely uncovered and must be reported as such.
    """
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 22, tzinfo=IST),
        earliest_item=datetime(2025, 8, 10, 22, 40, tzinfo=IST),
        latest_item=datetime(2025, 8, 11, 7, 55, tzinfo=IST),
    )

    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)

    assert not coverage.complete
    assert coverage.covered_from == datetime(2025, 8, 10, 22, 40, tzinfo=IST)
    assert coverage.gap_reason is not None
    assert "GAP" in coverage.gap_reason
    assert "Fri 15:00" in coverage.gap_reason
    assert "Sun 22:40" in coverage.gap_reason
    assert "feed holds only recent items" in coverage.gap_reason


def test_the_coverage_line_reads_like_the_spec(db, rss_source):
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 22, tzinfo=IST),
        earliest_item=datetime(2025, 8, 10, 22, 40, tzinfo=IST),
    )
    line = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW).describe()
    assert "economic_times_markets" in line
    assert "Sun 22:40" in line
    assert "GAP" in line


def test_a_collector_that_ran_all_weekend_has_no_gap(db, rss_source):
    """Coverage is what closes the gap: run the collector on an always-on box."""
    source_id = int(rss_source["id"])
    # The shipped schedule polls every 15 minutes, so the tail stays current.
    cursor = datetime(2025, 8, 8, 15, 5, tzinfo=IST)
    while cursor < datetime(2025, 8, 11, 8, 30, tzinfo=IST):
        log_fetch(
            db,
            source_id,
            started=cursor,
            finished=cursor + timedelta(minutes=1),
            earliest_item=cursor - timedelta(hours=2),
        )
        cursor += timedelta(minutes=15)

    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert coverage.complete
    assert coverage.gap_reason is None


def test_a_collector_that_stopped_early_still_reports_the_tail(db, rss_source):
    """A trailing shortfall beyond the grace period is a real gap."""
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 8, 15, 5, tzinfo=IST),
        finished=datetime(2025, 8, 8, 15, 6, tzinfo=IST),
        earliest_item=datetime(2025, 8, 8, 9, 0, tzinfo=IST),
    )
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert not coverage.complete
    assert "GAP" in coverage.gap_reason
    # The gap is the untouched rest of the window, not the start.
    assert coverage.covered_from == MONDAY_WINDOW.start


def test_the_tail_grace_is_small(db):
    """Large enough for the 08:25 job before an 08:30 cutoff, no larger."""
    from backend.collection.coverage import TAIL_GRACE

    assert timedelta(minutes=5) <= TAIL_GRACE <= timedelta(minutes=30)


# --------------------------------------------------------------------------- #
# a fetch after the window can still establish coverage
# --------------------------------------------------------------------------- #

def test_a_fetch_after_the_cutoff_still_counts(db, rss_source):
    """Collection normally happens after 08:30, which must not read as zero.

    Feeds roll off oldest-first, so a 10:30 fetch whose oldest item is from
    Sunday 19:05 proves everything from 19:05 onwards was captured.
    """
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 10, 30, tzinfo=IST),
        finished=datetime(2025, 8, 11, 10, 31, tzinfo=IST),
        earliest_item=datetime(2025, 8, 10, 19, 5, tzinfo=IST),
    )
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert coverage.covered_from == datetime(2025, 8, 10, 19, 5, tzinfo=IST)
    # Never claims coverage beyond the window itself.
    assert coverage.covered_to == MONDAY_WINDOW.end
    assert not coverage.complete


def test_a_fetch_that_finished_before_the_window_is_ignored(db, rss_source):
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 8, 10, 0, tzinfo=IST),
        finished=datetime(2025, 8, 8, 10, 1, tzinfo=IST),
        earliest_item=datetime(2025, 8, 7, 9, 0, tzinfo=IST),
    )
    assert successful_fetches_in(db, int(rss_source["id"]), MONDAY_WINDOW) == []
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert coverage.covered_from is None
    assert "no successful fetch" in coverage.gap_reason


def test_a_feed_reaching_before_the_window_is_complete(db, rss_source):
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 25, tzinfo=IST),
        earliest_item=datetime(2025, 8, 7, 9, 0, tzinfo=IST),
    )
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert coverage.complete
    assert coverage.covered_from == MONDAY_WINDOW.start


# --------------------------------------------------------------------------- #
# nothing collected
# --------------------------------------------------------------------------- #

def test_no_fetch_at_all_is_a_gap_not_silence(db, rss_source):
    """"The machine was off" must be visible, not look like "no news"."""
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert not coverage.complete
    assert coverage.covered_from is None
    assert "nothing is collected while the machine is off" in coverage.gap_reason


def test_a_failed_fetch_covers_nothing(db, rss_source):
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 21, tzinfo=IST),
        earliest_item=None,
        ok=False,
    )
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert not coverage.complete
    assert coverage.covered_from is None


def test_a_source_with_no_adapter_reports_that(db, rss_source):
    coverage = compute_source_coverage(
        db, source=rss_source, window=MONDAY_WINDOW, adapter_available=False
    )
    assert not coverage.complete
    assert coverage.adapter_missing
    assert "not implemented yet" in coverage.gap_reason


def test_a_fetch_with_no_dated_items_vouches_only_for_its_own_instant(db, rss_source):
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 21, tzinfo=IST),
        earliest_item=None,
        items=0,
    )
    coverage = compute_source_coverage(db, source=rss_source, window=MONDAY_WINDOW)
    assert not coverage.complete
    assert coverage.covered_from == datetime(2025, 8, 11, 8, 20, tzinfo=IST)


# --------------------------------------------------------------------------- #
# date_range sources
# --------------------------------------------------------------------------- #

def test_an_archive_queried_for_the_window_covers_all_of_it(db, archive_source):
    """An empty result from an archive means "no announcements" - real news."""
    log_fetch(
        db,
        int(archive_source["id"]),
        started=datetime(2025, 8, 11, 8, 0, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 2, tzinfo=IST),
        earliest_item=None,
        window=MONDAY_WINDOW,
        items=0,
    )
    coverage = compute_source_coverage(db, source=archive_source, window=MONDAY_WINDOW)
    assert coverage.complete
    assert coverage.covered_from == MONDAY_WINDOW.start
    assert coverage.covered_to == MONDAY_WINDOW.end
    assert coverage.gap_reason is None


def test_an_archive_not_asked_for_the_window_does_not_get_credit(db, archive_source):
    """Declaring date_range is not the same as having queried the range."""
    log_fetch(
        db,
        int(archive_source["id"]),
        started=datetime(2025, 8, 11, 8, 0, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 2, tzinfo=IST),
        earliest_item=datetime(2025, 8, 11, 7, 0, tzinfo=IST),
        window=None,
    )
    coverage = compute_source_coverage(db, source=archive_source, window=MONDAY_WINDOW)
    assert not coverage.complete


# --------------------------------------------------------------------------- #
# the whole window
# --------------------------------------------------------------------------- #

def test_window_is_incomplete_if_any_source_has_a_gap(db, rss_source, archive_source, registry):
    log_fetch(
        db,
        int(archive_source["id"]),
        started=datetime(2025, 8, 11, 8, 0, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 2, tzinfo=IST),
        earliest_item=None,
        window=MONDAY_WINDOW,
    )
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 22, tzinfo=IST),
        earliest_item=datetime(2025, 8, 10, 22, 40, tzinfo=IST),
    )

    result = compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry
    )
    assert not result.complete
    assert len(result.gaps) >= 1
    assert "INCOMPLETE" in result.block()
    assert "WINDOW COVERAGE" in result.block()


def test_window_with_no_sources_is_never_complete(db, registry):
    result = compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=False
    )
    assert not result.complete


def test_reference_lists_are_not_part_of_window_coverage(db, registry):
    """NSE's equity and index files are refreshed daily and publish nothing
    overnight; counting them made every window incomplete."""
    repo = SourceRepository(db)
    repo.register(
        name="nse_index_nifty50", adapter="nse_index_nifty50", source_group="reference",
        tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.NONE,
    )
    result = compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=False
    )
    assert "nse_index_nifty50" not in {source.source_name for source in result.sources}


def test_world_news_feeds_are_not_part_of_window_coverage(db, registry):
    """The Global News feeds do not feed the Pre-Market report, so a White
    House feed that published nothing overnight cannot make it incomplete."""
    repo = SourceRepository(db)
    repo.register(
        name="whitehouse_presidential_actions", adapter="rss", source_group="global",
        tier=SourceTier.OFFICIAL_REGULATOR, backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )
    result = compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=False
    )
    names = {source.source_name for source in result.sources}
    assert "whitehouse_presidential_actions" not in names
    assert not any(name.startswith("cnbc_") for name in names)


def test_a_news_source_without_an_adapter_is_still_a_gap(db, registry):
    repo = SourceRepository(db)
    repo.register(
        name="some_future_feed", adapter="no_such_adapter", source_group="news",
        tier=SourceTier.CREDIBLE_NEWS, backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )
    result = compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=False
    )
    gap = next(source for source in result.sources if source.source_name == "some_future_feed")
    assert not gap.complete and gap.adapter_missing
    assert not result.complete


def test_coverage_is_persisted_for_the_stored_report(db, rss_source, registry):
    log_fetch(
        db,
        int(rss_source["id"]),
        started=datetime(2025, 8, 11, 8, 20, tzinfo=IST),
        finished=datetime(2025, 8, 11, 8, 22, tzinfo=IST),
        earliest_item=datetime(2025, 8, 10, 22, 40, tzinfo=IST),
    )
    compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=True
    )
    rows = db.query("SELECT * FROM source_coverage WHERE trading_date = ?", ["2025-08-11"])
    assert rows
    stored = next(row for row in rows if row["source_id"] == rss_source["id"])
    assert stored["complete"] == 0
    assert "GAP" in stored["gap_reason"]


def test_coverage_can_be_computed_without_persisting(db, rss_source, registry):
    compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=False
    )
    assert db.count("source_coverage") == 0


def test_coverage_serialises_for_the_stored_report(db, rss_source, registry):
    import json

    result = compute_window_coverage(
        db, MONDAY_WINDOW, trading_date=date(2025, 8, 11), registry=registry, persist=False
    )
    payload = result.to_dict()
    json.dumps(payload)
    assert payload["complete"] is False
    assert payload["trading_date"] == "2025-08-11"
    assert "block" in payload


# --------------------------------------------------------------------------- #
# window derivation still holds
# --------------------------------------------------------------------------- #

def test_the_monday_window_used_here_is_the_real_one(calendar):
    window = get_premarket_window(date(2025, 8, 11), calendar=calendar)
    assert window.window.start == MONDAY_WINDOW.start
    assert window.window.end == MONDAY_WINDOW.end
