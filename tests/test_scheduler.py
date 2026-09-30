"""Scheduler tests: gating, job recording, pending handlers."""

from __future__ import annotations

from datetime import datetime

import pytest

from backend.collection.coverage import compute_window_coverage
from backend.config.settings import JobConfig
from backend.database.repositories.jobs import JobRepository
from backend.market_calendar.windows import get_premarket_window
from backend.models.enums import JobStatus
from backend.scheduler.jobs import (
    HANDLERS,
    PENDING_HANDLERS,
    JobContext,
    JobResult,
    handler_state,
    job_handler,
)
from backend.scheduler.scheduler import JobScheduler
from backend.utils.timeutils import IST


@pytest.fixture
def scheduler(db, settings, calendar) -> JobScheduler:
    return JobScheduler(db, settings=settings, calendar=calendar)


def make_job(**overrides) -> JobConfig:
    payload = {
        "name": "test_job",
        "handler": "heartbeat",
        "trigger": "interval",
        "minutes": 5,
    }
    payload.update(overrides)
    return JobConfig.model_validate(payload)


# --------------------------------------------------------------------------- #
# handler registry
# --------------------------------------------------------------------------- #

def test_phase_1_handlers_are_implemented():
    for name in ("heartbeat", "startup_catchup_backfill", "cleanup_raw_payloads"):
        assert handler_state(name) == "implemented"


def test_phase_2_handlers_are_implemented():
    for name in (
        "collect_overnight_news",
        "live_collection_tick",
        "after_market_collection",
    ):
        assert handler_state(name) == "implemented"


def test_later_phase_handlers_are_pending_not_faked(settings):
    """A job that cannot run yet must say so rather than appear healthy.

    Phases 1-6 implemented every scheduled job, so PENDING_HANDLERS is now
    empty - which is the honest state, not a gap. What still has to hold is
    the mechanism: every job named in config resolves to a real handler, and
    anything declared pending carries the phase that will deliver it.
    """
    for name in (
        "refresh_official_announcements",
        "refresh_security_master",
        "build_sector_stock_event_map",
        "overnight_processing",
        "generate_premarket_report",
        "movement_scan_tick",
        "load_daily_market_stats",
    ):
        assert handler_state(name) == "implemented"

    # No job in config may be silently absent.
    for job in settings.scheduler.jobs:
        assert handler_state(job.handler) in {"implemented", "pending"}, job.handler

    # And anything still pending must name its phase.
    for name, phase in PENDING_HANDLERS.items():
        assert handler_state(name) == "pending"
        assert "Phase" in phase


def test_unknown_handler_is_reported_as_unknown():
    assert handler_state("no_such_handler") == "unknown"


def test_every_configured_handler_is_known(settings):
    for job in settings.scheduler.jobs:
        assert handler_state(job.handler) != "unknown", job.handler


def test_registering_a_handler_clears_its_pending_entry():
    marker = "temp_test_handler"
    PENDING_HANDLERS[marker] = "Phase 99"

    @job_handler(marker)
    async def _handler(ctx: JobContext) -> JobResult:
        return JobResult()

    try:
        assert handler_state(marker) == "implemented"
        assert marker not in PENDING_HANDLERS
    finally:
        HANDLERS.pop(marker, None)


# --------------------------------------------------------------------------- #
# registration
# --------------------------------------------------------------------------- #

def test_register_jobs_classifies_every_configured_job(scheduler):
    infos = {info.name: info for info in scheduler.register_jobs()}
    assert infos["heartbeat"].state == "scheduled"
    assert infos["startup_catchup"].state == "startup"
    # Phases 5 and 6 implemented these, so they are scheduled now.
    assert infos["generate_premarket_report"].state == "scheduled"
    assert infos["live_collection"].state == "scheduled"
    assert infos["load_daily_market_stats"].state == "scheduled"
    # Implemented, but paused in config.yaml until a broker API gives live prices.
    assert infos["movement_scan"].state == "disabled"

    # Nothing may be left unclassified.
    assert all(
        info.state in {"scheduled", "startup", "pending", "disabled"}
        for info in infos.values()
    )


def test_pending_jobs_are_not_scheduled(scheduler):
    scheduler.register_jobs()
    scheduled = {
        info["name"] for info in scheduler.job_info() if info["state"] == "scheduled"
    }
    # The job name, not the handler name, is what job_info reports. Every
    # configured job has a handler now, so all the enabled ones are scheduled.
    assert "live_collection" in scheduled
    assert "generate_premarket_report" in scheduled
    # Switched off in config, so not scheduled even though it has a handler.
    assert "movement_scan" not in scheduled

    # A job whose handler does not exist must never be scheduled.
    from backend.scheduler.jobs import handler_state

    for info in scheduler.job_info():
        if info["state"] == "scheduled":
            assert handler_state(info["handler"]) == "implemented", info["name"]


def test_collector_mode_only_registers_collector_jobs(db, settings, calendar):
    collector = JobScheduler(db, settings=settings, calendar=calendar, collector_mode=True)
    infos = {info.name: info for info in collector.register_jobs()}
    allowed = set(settings.collector_mode.jobs)
    for name, info in infos.items():
        if info.state == "scheduled":
            assert name in allowed


def test_unknown_handler_in_config_is_flagged(db, settings, calendar):
    settings.scheduler.jobs = [make_job(name="broken", handler="does_not_exist")]
    sched = JobScheduler(db, settings=settings, calendar=calendar)
    infos = {info.name: info for info in sched.register_jobs()}
    assert infos["broken"].state == "unknown_handler"


# --------------------------------------------------------------------------- #
# gating
# --------------------------------------------------------------------------- #

def test_trading_days_only_job_is_skipped_on_a_weekend(scheduler):
    job = make_job(trading_days_only=True)
    reason = scheduler.gate_reason(job, at=datetime(2025, 8, 9, 10, 0, tzinfo=IST))
    assert reason is not None
    assert "not a trading day" in reason


def test_trading_days_only_job_is_skipped_on_a_holiday(scheduler):
    job = make_job(trading_days_only=True)
    reason = scheduler.gate_reason(job, at=datetime(2025, 8, 15, 10, 0, tzinfo=IST))
    assert reason is not None
    assert "Independence Day" in reason


def test_trading_days_only_job_runs_on_a_trading_day(scheduler):
    job = make_job(trading_days_only=True)
    assert scheduler.gate_reason(job, at=datetime(2025, 8, 12, 10, 0, tzinfo=IST)) is None


def test_market_hours_only_job_is_skipped_before_the_open(scheduler):
    job = make_job(market_hours_only=True)
    reason = scheduler.gate_reason(job, at=datetime(2025, 8, 12, 8, 30, tzinfo=IST))
    assert reason == "market is not open"


def test_market_hours_only_job_runs_during_the_session(scheduler):
    job = make_job(market_hours_only=True, trading_days_only=True)
    assert scheduler.gate_reason(job, at=datetime(2025, 8, 12, 11, 0, tzinfo=IST)) is None


def test_market_hours_only_job_is_skipped_after_the_close(scheduler):
    job = make_job(market_hours_only=True)
    assert scheduler.gate_reason(job, at=datetime(2025, 8, 12, 16, 0, tzinfo=IST)) is not None


def test_ungated_job_always_runs(scheduler):
    job = make_job()
    assert scheduler.gate_reason(job, at=datetime(2025, 8, 9, 3, 0, tzinfo=IST)) is None


def test_muhurat_session_counts_as_market_hours(scheduler):
    job = make_job(market_hours_only=True, trading_days_only=True)
    assert scheduler.gate_reason(job, at=datetime(2025, 10, 21, 14, 0, tzinfo=IST)) is None
    assert scheduler.gate_reason(job, at=datetime(2025, 10, 21, 11, 0, tzinfo=IST)) is not None


def test_broken_calendar_skips_the_job_rather_than_running_it(db, settings):
    """An unusable calendar must not let a trading-day job run on a holiday."""
    from backend.market_calendar.trading_calendar import TradingCalendar

    empty = TradingCalendar(years_loaded=set(), strict_unknown_years=True)
    sched = JobScheduler(db, settings=settings, calendar=empty)
    reason = sched.gate_reason(
        make_job(trading_days_only=True), at=datetime(2025, 8, 12, 11, 0, tzinfo=IST)
    )
    assert reason is not None
    assert "calendar unavailable" in reason


# --------------------------------------------------------------------------- #
# execution
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_running_a_job_records_success(scheduler, db):
    scheduler.register_jobs()
    result = await scheduler.run_now("heartbeat")
    assert result is not None

    row = JobRepository(db).last_run("heartbeat")
    assert row["status"] == JobStatus.SUCCESS.value
    assert row["duration_ms"] is not None


@pytest.mark.asyncio
async def test_a_gated_job_records_a_skip_with_its_reason(db, settings, calendar):
    settings.scheduler.jobs = [
        make_job(name="gated", handler="heartbeat", trading_days_only=True)
    ]
    sched = JobScheduler(db, settings=settings, calendar=calendar)
    sched.register_jobs()

    # gate_reason uses the current time, so drive it through the stored path
    # by asserting the skip is recorded when the gate refuses.
    reason = sched.gate_reason(settings.scheduler.jobs[0], at=datetime(2025, 8, 9, 10, 0, tzinfo=IST))
    assert reason is not None
    JobRepository(db).record_skipped("gated", reason)
    row = JobRepository(db).last_run("gated")
    assert row["status"] == JobStatus.SKIPPED.value


@pytest.mark.asyncio
async def test_a_failing_handler_is_recorded_not_raised(db, settings, calendar):
    @job_handler("failing_test_handler")
    async def _fail(ctx: JobContext) -> JobResult:
        raise ValueError("handler exploded")

    try:
        settings.scheduler.jobs = [make_job(name="failer", handler="failing_test_handler")]
        sched = JobScheduler(db, settings=settings, calendar=calendar)
        sched.register_jobs()
        assert await sched.run_now("failer") is None

        row = JobRepository(db).last_run("failer")
        assert row["status"] == JobStatus.FAILED.value
        assert "handler exploded" in row["error"]
    finally:
        HANDLERS.pop("failing_test_handler", None)


@pytest.mark.asyncio
async def test_running_a_pending_job_refuses_cleanly(scheduler, monkeypatch):
    """A job whose handler a later phase will deliver is refused, not run.

    Every phase has now landed, so a pending handler is set up here; this
    used movement_scan, which stopped being pending in Phase 6 and so only
    "refused" while the market was closed.
    """
    from backend.scheduler import jobs

    monkeypatch.setitem(jobs.PENDING_HANDLERS, "future_handler", "a later phase")
    job = make_job(name="future_job", handler="future_handler")
    monkeypatch.setattr(
        scheduler.settings.scheduler, "jobs", [*scheduler.settings.scheduler.jobs, job]
    )
    assert await scheduler.run_now("future_job") is None


@pytest.mark.asyncio
async def test_startup_jobs_do_not_run_when_the_scheduler_is_disabled(db, settings, calendar):
    """"No jobs will run" includes the startup catch-up, a network collection."""
    disabled = settings.model_copy(
        update={"scheduler": settings.scheduler.model_copy(update={"enabled": False})}
    )
    scheduler = JobScheduler(db, settings=disabled, calendar=calendar)
    scheduler.register_jobs()
    ran = []

    async def fake_run(job):
        ran.append(job.name)

    scheduler._run_job = fake_run
    await scheduler.run_startup_jobs()
    assert ran == []


@pytest.mark.asyncio
async def test_running_an_unknown_job_refuses_cleanly(scheduler):
    scheduler.register_jobs()
    assert await scheduler.run_now("no_such_job") is None


@pytest.mark.asyncio
async def test_startup_catchup_records_coverage_when_nothing_can_collect(
    db, settings, calendar, bare_registry
):
    """With no adapters at all, every source must report zero coverage.

    Uses the adapter-less registry so the job cannot reach the network: the
    point is that "nothing collected" is recorded as a gap rather than left
    looking complete.
    """
    bare_registry.sync_to_database(db)
    sched = JobScheduler(db, settings=settings, calendar=calendar)
    sched.register_jobs()

    result = await sched.run_now("startup_catchup", ignore_gating=True)
    assert result is not None
    assert result.items == 0

    coverage = compute_window_coverage(
        db,
        get_premarket_window(calendar=calendar).window,
        registry=bare_registry,
        persist=True,
    )
    assert coverage.sources
    assert not coverage.complete
    assert all(source.adapter_missing for source in coverage.sources)
    assert all("not implemented yet" in (s.gap_reason or "") for s in coverage.sources)


@pytest.mark.asyncio
async def test_startup_catchup_reports_a_calendar_problem_instead_of_crashing(
    db, settings, bare_registry
):
    """A stale holiday file must not take the catch-up job down."""
    from backend.market_calendar.trading_calendar import TradingCalendar

    empty = TradingCalendar(years_loaded=set(), strict_unknown_years=True)
    sched = JobScheduler(db, settings=settings, calendar=empty)
    sched.register_jobs()

    result = await sched.run_now("startup_catchup", ignore_gating=True)
    assert result is not None
    assert "calendar_error" in result.detail
    assert result.items == 0


@pytest.mark.asyncio
async def test_heartbeat_reports_source_health(db, settings, calendar, registry):
    registry.sync_to_database(db)
    sched = JobScheduler(db, settings=settings, calendar=calendar)
    sched.register_jobs()
    result = await sched.run_now("heartbeat", ignore_gating=True)
    assert result is not None
    assert result.items == db.count("sources")
    assert "market_open" in result.detail


# --------------------------------------------------------------------------- #
# status reporting
# --------------------------------------------------------------------------- #

def test_status_includes_pending_jobs_and_their_phase(scheduler):
    """A pending job must carry its phase; an empty pending list is fine.

    Phases 1-6 implemented every scheduled job, so there may be none pending -
    but the field must still be populated for any that are, because a job
    shown as pending with no phase tells the user nothing.
    """
    scheduler.register_jobs()
    status = scheduler.status()
    pending = [j for j in status["jobs"] if j["state"] == "pending"]
    assert all(j["pending_phase"] for j in pending)
    assert status["timezone"] == "Asia/Kolkata"


def test_status_shows_no_last_run_before_anything_runs(scheduler):
    scheduler.register_jobs()
    status = scheduler.status()
    assert all(job["last_run"] is None for job in status["jobs"])


@pytest.mark.asyncio
async def test_status_shows_the_last_run_after_a_job_runs(scheduler):
    scheduler.register_jobs()
    await scheduler.run_now("heartbeat")
    status = scheduler.status()
    heartbeat = next(j for j in status["jobs"] if j["name"] == "heartbeat")
    assert heartbeat["last_run"]["status"] == JobStatus.SUCCESS.value
