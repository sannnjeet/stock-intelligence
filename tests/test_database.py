"""Database, migration and repository tests."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from backend.database.base import DatabaseError
from backend.database.connection import build_database, init_database
from backend.database.migrations import MIGRATIONS, applied_versions, current_version, migrate
from backend.database.repositories.jobs import JobRepository, SettingsRepository
from backend.database.repositories.sources import (
    CoverageRepository,
    FetchLogRepository,
    SourceRepository,
)
from backend.models.enums import (
    BackfillCapability,
    JobStatus,
    SourceHealth,
    SourceTier,
)
from backend.utils.timeutils import IST, TimeWindow, now_utc, to_db


# --------------------------------------------------------------------------- #
# schema and migrations
# --------------------------------------------------------------------------- #

EXPECTED_TABLES = {
    "sources", "source_fetch_log", "source_coverage",
    "sectors", "securities", "security_aliases", "symbol_history",
    "categories", "articles", "events", "article_events",
    "event_securities", "event_sectors", "status_history",
    "entities", "article_entities", "announcements", "corporate_actions",
    "market_ticks", "market_bars", "daily_quotes",
    "movement_alerts", "investigations", "investigation_events", "event_reactions",
    "watchlist", "alerts_sent", "pre_market_reports",
    "jobs", "review_queue", "settings", "schema_migrations",
}


def test_every_expected_table_exists(db):
    assert EXPECTED_TABLES <= set(db.table_names())


def test_schema_is_at_the_latest_version(db):
    assert current_version(db) == max(m.version for m in MIGRATIONS)
    assert applied_versions(db) == {m.version for m in MIGRATIONS}


def test_migrations_are_idempotent(db):
    before = current_version(db)
    assert migrate(db) == []
    assert current_version(db) == before


def test_linking_reads_filings_by_article_through_an_index(db):
    """Event linking looks up an event's filings by article three times per
    event; without this index each lookup scanned every announcement and one
    linking pass on real data took about 13 minutes instead of 6 seconds."""
    plan = " ".join(
        str(row["detail"])
        for row in db.query(
            "EXPLAIN QUERY PLAN "
            "SELECT a.security_id FROM article_events ae "
            "JOIN announcements a ON a.article_id = ae.article_id WHERE ae.event_id = ?",
            [1],
        )
    )
    assert "idx_announcements_article" in plan


def test_foreign_keys_are_enforced(db):
    """SQLite defaults foreign keys off; leaving it off would allow orphans."""
    with pytest.raises(DatabaseError):
        db.insert(
            "source_fetch_log",
            {"source_id": 99999, "fetch_started_at": to_db(now_utc())},
        )


def test_event_type_catalogue_is_seeded(db):
    assert db.count("categories") > 50
    row = db.query_one("SELECT * FROM categories WHERE code = ?", ["big_order"])
    assert row is not None
    assert row["default_sentiment"] == "Positive"
    row = db.query_one("SELECT * FROM categories WHERE code = ?", ["order_loss"])
    assert row["default_sentiment"] == "Negative"
    row = db.query_one("SELECT * FROM categories WHERE code = ?", ["board_meeting"])
    assert row["default_sentiment"] == "Neutral"
    # Direction-dependent types must not carry a fixed sentiment.
    row = db.query_one("SELECT * FROM categories WHERE code = ?", ["results"])
    assert row["default_sentiment"] is None


def test_integrity_check_passes(db):
    assert db.integrity_check() == "ok"


def test_database_file_is_created_on_disk(tmp_path, settings):
    path = tmp_path / "nested" / "test.db"
    database = init_database(settings.database, path=path, set_global=False)
    try:
        assert path.exists()
        assert current_version(database) == max(m.version for m in MIGRATIONS)
    finally:
        database.close()


# --------------------------------------------------------------------------- #
# core database operations
# --------------------------------------------------------------------------- #

def test_insert_returns_primary_key(db):
    stamp = to_db(now_utc())
    row_id = db.insert(
        "settings", {"key": "k", "value": "v", "value_type": "str", "updated_at": stamp}
    )
    assert isinstance(row_id, int)


def test_upsert_updates_the_conflicting_row(db):
    stamp = to_db(now_utc())
    values = {"key": "x", "value": "1", "value_type": "int", "updated_at": stamp}
    db.upsert("settings", values, conflict_columns=["key"])
    db.upsert("settings", {**values, "value": "2"}, conflict_columns=["key"])
    assert db.count("settings", where="key = ?", params=["x"]) == 1
    assert db.scalar("SELECT value FROM settings WHERE key = ?", ["x"]) == "2"


def test_transaction_rolls_back_on_error(db):
    stamp = to_db(now_utc())
    before = db.count("settings")
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.insert(
                "settings",
                {"key": "rollback", "value": "1", "value_type": "str", "updated_at": stamp},
            )
            raise RuntimeError("boom")
    assert db.count("settings") == before


def test_transaction_commits_on_success(db):
    stamp = to_db(now_utc())
    with db.transaction():
        db.insert(
            "settings", {"key": "kept", "value": "1", "value_type": "str", "updated_at": stamp}
        )
    assert db.count("settings", where="key = ?", params=["kept"]) == 1


def test_nested_transactions_reuse_the_outermost(db):
    stamp = to_db(now_utc())
    before = db.count("settings")
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.insert(
                "settings", {"key": "outer", "value": "1", "value_type": "str", "updated_at": stamp}
            )
            with db.transaction():
                db.insert(
                    "settings",
                    {"key": "inner", "value": "1", "value_type": "str", "updated_at": stamp},
                )
            raise RuntimeError("boom")
    assert db.count("settings") == before


def test_column_names_match_the_schema(db):
    columns = set(db.column_names("articles"))
    # The fields the spec calls out explicitly must all be present.
    assert {
        "original_headline", "display_headline", "published_at", "announcement_at",
        "detected_at", "source_updated_at", "exchange_received_at",
        "exchange_disseminated_at", "status", "sentiment", "category", "sector",
        "raw_metadata_json", "created_at",
    } <= columns


def test_movement_alert_columns_record_all_reference_points(db):
    columns = set(db.column_names("movement_alerts"))
    assert {
        "trigger_type", "direction", "reference_type", "start_time", "trigger_time",
        "price_start", "price_trigger", "change_pct", "change_from_prev_close_pct",
        "change_from_open_pct", "volume_ratio", "investigation_id",
    } <= columns


def test_watchlist_columns_match_the_spec(db):
    columns = set(db.column_names("watchlist"))
    assert {
        "security_id", "added_at", "removed_at", "note", "tags_json", "pinned",
        "expires_at", "alert_settings_json",
    } <= columns


# --------------------------------------------------------------------------- #
# source repository
# --------------------------------------------------------------------------- #

def _register(db, name="test_source", **overrides):
    repo = SourceRepository(db)
    payload = dict(
        name=name,
        adapter="rss",
        source_group="news",
        tier=SourceTier.CREDIBLE_NEWS,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        url="https://example.test/feed",
    )
    payload.update(overrides)
    return repo, repo.register(**payload)


def test_register_source_then_look_it_up(db):
    repo, source_id = _register(db)
    assert source_id > 0
    row = repo.by_name("test_source")
    assert row["tier"] == SourceTier.CREDIBLE_NEWS.value
    assert row["backfill_capability"] == BackfillCapability.RECENT_ITEMS_ONLY.value
    assert row["health"] == SourceHealth.UNKNOWN.value


def test_re_registering_preserves_failure_history(db):
    """A restart must not erase "unavailable since 07:18"."""
    repo, source_id = _register(db)
    repo.record_failure(source_id, error="timeout", failure_threshold=3)
    repo.record_failure(source_id, error="timeout", failure_threshold=3)

    _register(db)  # same name, as on restart
    row = repo.by_name("test_source")
    assert row["consecutive_failures"] == 2
    assert row["last_error"] == "timeout"


def test_failure_escalates_to_unavailable_at_the_threshold(db):
    repo, source_id = _register(db)
    assert repo.record_failure(source_id, error="e", failure_threshold=3) == SourceHealth.DEGRADED.value
    assert repo.record_failure(source_id, error="e", failure_threshold=3) == SourceHealth.DEGRADED.value
    assert repo.record_failure(source_id, error="e", failure_threshold=3) == SourceHealth.UNAVAILABLE.value


def test_success_clears_the_failure_state(db):
    repo, source_id = _register(db)
    repo.record_failure(source_id, error="e", failure_threshold=1)
    repo.record_success(source_id)
    row = repo.get(source_id)
    assert row["health"] == SourceHealth.AVAILABLE.value
    assert row["consecutive_failures"] == 0
    assert row["last_error"] is None


def test_status_report_never_calls_a_never_successful_source_available(db):
    repo, _ = _register(db)
    report = {row["name"]: row for row in repo.status_report()}
    assert report["test_source"]["health"] == SourceHealth.UNKNOWN.value


def test_status_report_ages_out_a_stale_source(db):
    repo, source_id = _register(db)
    repo.record_success(source_id, at=now_utc() - timedelta(hours=3))
    report = {row["name"]: row for row in repo.status_report(unavailable_after_minutes=45)}
    assert report["test_source"]["health"] == SourceHealth.UNAVAILABLE.value


def test_disabled_source_is_reported_disabled(db):
    repo, source_id = _register(db, enabled=False)
    repo.record_success(source_id)
    report = {row["name"]: row for row in repo.status_report()}
    assert report["test_source"]["health"] == SourceHealth.DISABLED.value


# --------------------------------------------------------------------------- #
# fetch log
# --------------------------------------------------------------------------- #

def test_fetch_log_records_the_full_outcome(db):
    _, source_id = _register(db)
    log = FetchLogRepository(db)
    window = TimeWindow(now_utc() - timedelta(hours=17), now_utc())
    log_id = log.start(source_id, window=window)
    log.finish(
        log_id,
        http_status=200,
        parse_ok=True,
        item_count=42,
        new_item_count=7,
        earliest_item_at=now_utc() - timedelta(hours=5),
        latest_item_at=now_utc(),
    )
    row = log.get(log_id)
    assert row["http_status"] == 200
    assert row["parse_ok"] == 1
    assert row["item_count"] == 42
    assert row["new_item_count"] == 7
    assert row["duration_ms"] is not None
    assert row["window_start"] is not None


def test_fetch_log_records_a_failure(db):
    _, source_id = _register(db)
    log = FetchLogRepository(db)
    log_id = log.start(source_id)
    log.finish(log_id, http_status=503, parse_ok=False, error="server error")
    row = log.get(log_id)
    assert row["parse_ok"] == 0
    assert row["error"] == "server error"


# --------------------------------------------------------------------------- #
# coverage repository
# --------------------------------------------------------------------------- #

def _window():
    start = datetime(2025, 8, 8, 15, 0, tzinfo=IST)
    end = datetime(2025, 8, 11, 8, 30, tzinfo=IST)
    return TimeWindow(start, end)


def test_full_coverage_is_recorded_as_complete(db):
    _, source_id = _register(db)
    repo = CoverageRepository(db)
    window = _window()
    repo.record(
        source_id=source_id,
        window=window,
        backfill_capability=BackfillCapability.DATE_RANGE,
        covered_from=window.start,
        covered_to=window.end,
        item_count=12,
        trading_date=date(2025, 8, 11),
    )
    rows = repo.for_window(window, date(2025, 8, 11))
    assert len(rows) == 1
    assert rows[0]["complete"] == 1
    assert rows[0]["gap_reason"] is None
    assert repo.window_is_complete(window, date(2025, 8, 11))


def test_partial_coverage_is_recorded_as_a_gap(db):
    """The spec's own example: an RSS feed that only reaches back to Sunday."""
    _, source_id = _register(db)
    repo = CoverageRepository(db)
    window = _window()
    covered_from = datetime(2025, 8, 10, 22, 40, tzinfo=IST)
    repo.record(
        source_id=source_id,
        window=window,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        covered_from=covered_from,
        covered_to=window.end,
        item_count=30,
        trading_date=date(2025, 8, 11),
    )
    row = repo.for_window(window, date(2025, 8, 11))[0]
    assert row["complete"] == 0
    assert "GAP" in row["gap_reason"]
    assert not repo.window_is_complete(window, date(2025, 8, 11))


def test_no_items_means_coverage_cannot_be_established(db):
    _, source_id = _register(db)
    repo = CoverageRepository(db)
    window = _window()
    repo.record(
        source_id=source_id,
        window=window,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        covered_from=None,
        covered_to=None,
        trading_date=date(2025, 8, 11),
    )
    row = repo.for_window(window, date(2025, 8, 11))[0]
    assert row["complete"] == 0
    assert "no items collected" in row["gap_reason"]


def test_a_window_with_no_coverage_rows_is_never_complete(db):
    repo = CoverageRepository(db)
    assert not repo.window_is_complete(_window(), date(2025, 8, 11))


def test_recording_coverage_twice_updates_rather_than_duplicates(db):
    _, source_id = _register(db)
    repo = CoverageRepository(db)
    window = _window()
    for count in (5, 11):
        repo.record(
            source_id=source_id,
            window=window,
            backfill_capability=BackfillCapability.DATE_RANGE,
            covered_from=window.start,
            covered_to=window.end,
            item_count=count,
            trading_date=date(2025, 8, 11),
        )
    rows = repo.for_window(window, date(2025, 8, 11))
    assert len(rows) == 1
    assert rows[0]["item_count"] == 11


def test_coverage_report_joins_the_source_name(db):
    _, source_id = _register(db, name="economic_times_markets")
    repo = CoverageRepository(db)
    window = _window()
    repo.record(
        source_id=source_id,
        window=window,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        covered_from=datetime(2025, 8, 10, 22, 40, tzinfo=IST),
        covered_to=window.end,
        trading_date=date(2025, 8, 11),
    )
    report = repo.report(window, date(2025, 8, 11))
    assert report[0]["source"] == "economic_times_markets"
    assert report[0]["complete"] is False
    assert "GAP" in report[0]["gap_reason"]


# --------------------------------------------------------------------------- #
# job and settings repositories
# --------------------------------------------------------------------------- #

def test_job_run_is_recorded_start_to_finish(db):
    repo = JobRepository(db)
    job_id = repo.start("test_job", "handler")
    repo.finish(job_id, status=JobStatus.SUCCESS, items=5, detail={"note": "ok"})
    row = repo.get(job_id)
    assert row["status"] == JobStatus.SUCCESS.value
    assert row["items"] == 5
    assert row["duration_ms"] is not None
    assert repo.last_success("test_job") is not None


def test_failed_job_keeps_its_error(db):
    repo = JobRepository(db)
    job_id = repo.start("bad_job")
    repo.finish(job_id, status=JobStatus.FAILED, error="exploded")
    row = repo.get(job_id)
    assert row["status"] == JobStatus.FAILED.value
    assert row["error"] == "exploded"
    assert repo.last_success("bad_job") is None


def test_skipped_job_records_its_reason(db):
    """A skip must be visible, so "no report today" always has a reason."""
    repo = JobRepository(db)
    repo.record_skipped("premarket", "2025-08-16 is not a trading day (weekend)")
    row = repo.last_run("premarket")
    assert row["status"] == JobStatus.SKIPPED.value
    assert "not a trading day" in row["detail_json"]


def test_job_summary_returns_the_latest_run_per_name(db):
    repo = JobRepository(db)
    first = repo.start("repeat", at=now_utc() - timedelta(minutes=10))
    repo.finish(first, status=JobStatus.FAILED, error="old")
    second = repo.start("repeat")
    repo.finish(second, status=JobStatus.SUCCESS, items=3)
    summary = {row["name"]: row for row in repo.summary()}
    assert summary["repeat"]["status"] == JobStatus.SUCCESS.value


@pytest.mark.parametrize(
    "value",
    [True, False, 42, 3.5, "text", None, {"a": 1}, [1, 2, 3]],
)
def test_settings_roundtrip_preserves_type(db, value):
    repo = SettingsRepository(db)
    repo.set("k", value)
    assert repo.get_value("k") == value


def test_settings_roundtrip_preserves_datetime(db):
    repo = SettingsRepository(db)
    moment = now_utc().replace(microsecond=0)
    repo.set("when", moment)
    assert repo.get_value("when") == moment


def test_settings_default_for_missing_key(db):
    repo = SettingsRepository(db)
    assert repo.get_value("absent", "fallback") == "fallback"


def test_build_database_does_not_connect(settings):
    database = build_database(settings.database, path=":memory:")
    assert not database.is_connected
    database.connect()
    assert database.is_connected
    database.close()
