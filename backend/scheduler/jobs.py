"""Job handlers and the handler registry.

A scheduled job in ``config.yaml`` names a ``handler``. Handlers live here and
register themselves with :func:`job_handler`.

Handlers belonging to later phases are listed in :data:`PENDING_HANDLERS`
rather than stubbed out with a fake implementation. The scheduler does not
schedule them; it reports them as pending with the phase that will deliver
them, so the dashboard never shows a job as healthy when nothing is running.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.config.settings import Settings
from backend.database.base import Database
from backend.market_calendar.trading_calendar import CalendarError, TradingCalendar
from backend.market_calendar.windows import get_premarket_window
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc, today_ist

logger = get_logger(__name__)


@dataclass(slots=True)
class JobContext:
    """Everything a handler needs, passed in rather than reached for globally."""

    db: Database
    settings: Settings
    calendar: TradingCalendar
    job_name: str
    started_at: datetime = field(default_factory=now_utc)
    collector_mode: bool = False


@dataclass(slots=True)
class JobResult:
    """What a handler did, recorded in the ``jobs`` table."""

    items: int = 0
    new_items: int = 0
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


JobHandler = Callable[[JobContext], Awaitable[JobResult]]

#: handler name -> implementation
HANDLERS: dict[str, JobHandler] = {}

#: handler name -> the phase that implements it. Kept explicit so a job that
#: does not exist yet is visibly pending instead of quietly absent.
PENDING_HANDLERS: dict[str, str] = {}

#: The scan runner holds each security's trailing price series in memory
#: between ticks, so it must outlive one job run. Keyed by the database it
#: belongs to, so tests with their own database get their own runner.
_SCAN_RUNNERS: dict[int, Any] = {}


def _scan_runner(ctx: "JobContext"):
    from backend.movement_scanner import ScanRunner

    key = id(ctx.db)
    runner = _SCAN_RUNNERS.get(key)
    if runner is None:
        runner = ScanRunner(ctx.db, ctx.settings, calendar=ctx.calendar)
        _SCAN_RUNNERS[key] = runner
    return runner


def job_handler(name: str) -> Callable[[JobHandler], JobHandler]:
    """Register a handler under ``name``."""

    def decorator(func: JobHandler) -> JobHandler:
        if name in HANDLERS:
            logger.debug("job handler %s re-registered", name)
        HANDLERS[name] = func
        PENDING_HANDLERS.pop(name, None)
        return func

    return decorator


def get_handler(name: str) -> JobHandler | None:
    return HANDLERS.get(name)


def handler_state(name: str) -> str:
    """``implemented`` | ``pending`` | ``unknown``.

    ``unknown`` means config names a handler that does not exist anywhere -
    almost always a typo, and reported as an error.
    """
    if name in HANDLERS:
        return "implemented"
    if name in PENDING_HANDLERS:
        return "pending"
    return "unknown"


@job_handler("heartbeat")
async def heartbeat(ctx: JobContext) -> JobResult:
    """Liveness marker plus a source-health refresh.

    Also downgrades sources that have not succeeded recently, so the SOURCE
    STATUS panel ages out on its own rather than showing a stale "Available".
    """
    from backend.database.repositories.sources import SourceRepository
    from backend.database.repositories.jobs import SettingsRepository

    settings_repo = SettingsRepository(ctx.db)
    settings_repo.set("last_heartbeat_at", now_utc())

    source_repo = SourceRepository(ctx.db)
    status = source_repo.status_report(
        unavailable_after_minutes=ctx.settings.collection.unavailable_after_minutes
    )
    unavailable = [s["name"] for s in status if s["health"] == "unavailable"]

    detail: dict[str, Any] = {
        "unavailable": unavailable,
        "market_open": ctx.calendar.is_market_open_at(now_utc()),
    }
    try:
        detail["session"] = ctx.calendar.session(today_ist()).describe()
    except CalendarError as exc:
        detail["session"] = None
        detail["calendar_error"] = str(exc)

    return JobResult(
        items=len(status),
        message=f"{len(status)} sources, {len(unavailable)} unavailable",
        detail=detail,
    )


@job_handler("startup_catchup_backfill")
async def startup_catchup_backfill(ctx: JobContext) -> JobResult:
    """Backfill every source as far into the pre-market window as it allows.

    Nothing is collected while the machine is off, so on startup each source is
    asked for as much of the current window as its declared backfill capability
    permits. Sources that can only serve recent items leave a gap, which the
    coverage layer records and the pre-market report prints.
    """
    if not ctx.settings.collection.startup_backfill.enabled:
        return JobResult(message="startup backfill disabled in config")

    try:
        window = get_premarket_window(calendar=ctx.calendar)
    except CalendarError as exc:
        logger.error("cannot run catch-up backfill: %s", exc)
        return JobResult(
            message=f"no catch-up run: {exc}",
            detail={"calendar_error": str(exc)},
        )

    report = await _run_collection(
        ctx,
        window=window,
        trading_date=window.trading_date,
        label="catch-up",
    )
    detail = report.to_dict()
    detail["window"] = window.to_dict()
    return JobResult(
        items=report.items,
        new_items=report.new_items,
        message=f"catch-up for {window.short()}: {report.summary()}",
        detail=detail,
    )


@job_handler("collect_overnight_news")
async def collect_overnight_news(ctx: JobContext) -> JobResult:
    """Collect and process the overnight window before the 08:30 cutoff."""
    try:
        window = get_premarket_window(calendar=ctx.calendar)
    except CalendarError as exc:
        logger.error("cannot collect overnight news: %s", exc)
        return JobResult(
            message=f"no collection: {exc}",
            detail={"calendar_error": str(exc)},
        )

    report = await _run_collection(
        ctx,
        window=window,
        trading_date=window.trading_date,
        label="overnight",
    )

    coverage = report.coverage
    message = f"overnight {window.short()}: {report.summary()}"
    if coverage and not coverage.complete:
        # Said in the job's own message, not only in the report: an incomplete
        # window is the thing a reader most needs to know.
        message += (
            f" - WINDOW INCOMPLETE ({len(coverage.gaps)} of "
            f"{len(coverage.sources)} sources have gaps)"
        )

    detail = report.to_dict()
    detail["window"] = window.to_dict()
    return JobResult(
        items=report.items,
        new_items=report.new_items,
        message=message,
        detail=detail,
    )


@job_handler("live_collection_tick")
async def live_collection_tick(ctx: JobContext) -> JobResult:
    """Collect news during the session.

    No window is passed: this is a live poll for whatever is new, and coverage
    for the day is scored by the after-market and overnight jobs.
    """
    report = await _run_collection(ctx, window=None, label="live")
    return JobResult(
        items=report.items,
        new_items=report.new_items,
        message=report.summary(),
        detail=report.to_dict(),
    )


@job_handler("after_market_collection")
async def after_market_collection(ctx: JobContext) -> JobResult:
    """Keep collecting after 15:00 so the overnight window is covered while the
    machine is still on.

    This is what turns a would-be gap into real coverage: items collected now
    are already stored when the pre-market report is built tomorrow morning.
    """
    from backend.market_calendar.windows import get_after_market_window

    try:
        window = get_after_market_window(calendar=ctx.calendar)
    except CalendarError as exc:
        logger.error("cannot run after-market collection: %s", exc)
        return JobResult(
            message=f"no collection: {exc}",
            detail={"calendar_error": str(exc)},
        )

    report = await _run_collection(ctx, window=window, label="after-market")
    return JobResult(
        items=report.items,
        new_items=report.new_items,
        message=f"after-market {window.describe()}: {report.summary()}",
        detail=report.to_dict(),
    )


@job_handler("refresh_official_announcements")
async def refresh_official_announcements(ctx: JobContext) -> JobResult:
    """Refresh NSE, BSE, regulator and company filings for the window.

    Run close to the 08:30 cutoff so the pre-market report has the official
    record, not just what the papers said. Official sources are collected on
    their own rather than as part of the general pass, because the exchange
    archives are the only sources that can cover a whole window and it is
    worth asking them again as late as possible.
    """
    try:
        window = get_premarket_window(calendar=ctx.calendar)
    except CalendarError as exc:
        logger.error("cannot refresh official announcements: %s", exc)
        return JobResult(message=f"no refresh: {exc}", detail={"calendar_error": str(exc)})

    from backend.sources.registry import get_registry

    registry = get_registry()
    official_groups = ("exchange", "regulator", "company")
    names = [
        spec.name
        for spec in registry.specs(enabled_only=True)
        if spec.source_group in official_groups and registry.has_adapter(spec.adapter)
    ]
    if not names:
        return JobResult(message="no official source has an implemented adapter")

    report = await _run_collection(
        ctx,
        window=window,
        trading_date=window.trading_date,
        label="official",
        source_names=names,
    )

    message = (
        f"official refresh for {window.short()}: {report.summary()}"
    )
    detail = report.to_dict()
    detail["window"] = window.to_dict()
    detail["sources_requested"] = names
    return JobResult(
        items=report.items,
        new_items=report.new_items,
        message=message,
        detail=detail,
    )


@job_handler("refresh_security_master")
async def refresh_security_master(ctx: JobContext) -> JobResult:
    """Re-read NSE's published equity, index and F&O lists.

    Daily rather than per-run: these files change when a company lists,
    renames or leaves, which does not happen between collections. A failure
    leaves the existing master in place - a stale security master is far
    better than an empty one - and names the file that could not be read.
    """
    from backend.entities.master import SecurityMaster

    report = await SecurityMaster(ctx.db).sync()
    if not report.ok:
        return JobResult(
            message=(
                "security master NOT refreshed - the NSE equity list could not "
                "be read; the existing master is unchanged"
            ),
            detail=report.to_dict(),
        )

    return JobResult(
        items=report.securities_seen,
        new_items=report.created,
        message=f"security master: {report.summary()}",
        detail=report.to_dict(),
    )


@job_handler("build_sector_stock_event_map")
async def build_sector_stock_event_map(ctx: JobContext) -> JobResult:
    """Attach filings, corporate actions and events to their securities.

    This is what turns a pile of headlines into "which stock, in which
    sector". Everything it cannot identify is counted rather than guessed, so
    the numbers in the result are the honest coverage of the entity layer.
    """
    from backend.entities.linker import EntityLinker

    # CPU and SQLite work: off the event loop, so the dashboard stays live.
    report = await asyncio.to_thread(lambda: EntityLinker(ctx.db).run())
    return JobResult(
        items=report.announcements_linked + report.events_linked,
        new_items=report.events_linked,
        message=f"entity linking: {report.summary()}",
        detail=report.to_dict(),
    )


@job_handler("overnight_processing")
async def overnight_processing(ctx: JobContext) -> JobResult:
    """Prepare the overnight window before the report is built.

    Runs at 07:00, ahead of the 07:30 collection and the 08:25 report, and
    does the work that has to be finished before a report can be trusted:
    drain any clustering backlog, re-derive confirmation statuses, and attach
    events to their securities. None of it fetches anything - it is the
    processing pass over what is already stored.
    """
    from backend.deduplication.clustering import EventClusterer
    from backend.entities.linker import EntityLinker
    from backend.event_engine.status import StatusEngine

    def work() -> tuple[list[Any], int, dict[str, Any]]:
        detail: dict[str, Any] = {}

        clusterer = EventClusterer.from_settings(ctx.db, ctx.settings)
        results = clusterer.cluster_pending()
        created = sum(1 for result in results if result.created_event)
        detail["clustered"] = len(results)
        detail["events_created"] = created
        detail["events_joined"] = len(results) - created

        engine = StatusEngine(ctx.db)
        try:
            detail["clarifications_resolved"] = engine.resolve_pending_clarifications()
            detail["status_changes"] = engine.refresh_recent()
        except Exception as exc:
            # A status-engine failure must not stop the report being built from
            # what is already stored.
            logger.exception("status refresh failed during overnight processing: %s", exc)
            detail["status_error"] = f"{type(exc).__name__}: {exc}"

        detail["entity_links"] = EntityLinker(ctx.db).run().to_dict()
        return results, created, detail

    # CPU and SQLite work: off the event loop, so the dashboard stays live.
    results, created, detail = await asyncio.to_thread(work)

    message = (
        f"overnight processing: {len(results)} articles clustered "
        f"({created} new events), "
        f"{detail['entity_links'].get('events_linked', 0)} events linked to a security"
    )
    return JobResult(items=len(results), new_items=created, message=message, detail=detail)


@job_handler("generate_premarket_report")
async def generate_premarket_report(ctx: JobContext) -> JobResult:
    """Build, render and store the pre-market report and the Daybook.

    Runs at 08:25, just before the 08:30 cutoff, so the window it reports is
    the one the spec defines: previous trading day 15:00 to today 08:30.
    """
    from backend.premarket import PreMarketService
    from backend.sources.registry import get_registry

    try:
        service = PreMarketService(ctx.db, ctx.settings, registry=get_registry())
        # Off the event loop, so the dashboard stays live while it is built.
        generated = await asyncio.to_thread(service.generate, calendar=ctx.calendar)
    except CalendarError as exc:
        logger.error("cannot generate the pre-market report: %s", exc)
        return JobResult(
            message=f"no report: {exc}", detail={"calendar_error": str(exc)}
        )

    report = generated.report
    detail = {
        "report_id": generated.report_id,
        "files": generated.files,
        "window": report.window.window.to_dict(),
        "event_count": report.event_count,
        "stock_count": report.stock_count,
        "sector_count": len(report.sectors),
        "procedural_filings": report.procedural_filings,
        "hot_stocks_with_news": len(report.hot_stocks),
        "hot_stocks_quiet": report.hot_stocks_quiet,
        "status_counts": report.status_counts,
        "complete": report.complete,
        "notes": report.notes,
    }
    return JobResult(
        items=report.event_count,
        new_items=report.stock_count,
        message=f"pre-market report for {report.window.trading_date}: {generated.summary()}",
        detail=detail,
    )


@job_handler("movement_scan_tick")
async def movement_scan_tick(ctx: JobContext) -> JobResult:
    """One movement-scan tick (spec section 7).

    Gated on market hours by the scheduler, and gated again here: outside
    market hours it returns without scanning rather than evaluating stale
    prices. Without a live feed it reports that it cannot detect intraday
    movement, which is different from finding nothing.
    """
    if not ctx.settings.movement_alerts.enabled:
        return JobResult(message="movement alerts are disabled in config")

    runner = _scan_runner(ctx)
    report = await runner.tick()
    return JobResult(
        items=report.quoted,
        new_items=report.alerts_sent,
        message=f"movement scan: {report.summary()}",
        detail=report.to_dict(),
    )


@job_handler("load_daily_market_stats")
async def load_daily_market_stats(ctx: JobContext) -> JobResult:
    """Load NSE's published end-of-day file into ``daily_quotes``.

    This is what gives the scanner a baseline: the previous close every
    percentage is measured from, and the 20-day average volume a "3x normal
    volume" trigger needs. Runs after the exchange publishes the file.
    """
    from backend.market_data.daily_loader import DailyStatsLoader

    report = await DailyStatsLoader(ctx.db).load()
    return JobResult(
        items=report.stored,
        new_items=report.baselines_written,
        message=f"daily market stats: {report.summary()}",
        detail=report.to_dict(),
    )


@job_handler("dhan_history_topup")
async def dhan_history_topup(ctx: JobContext) -> JobResult:
    """After the close: store the day's minute option prices and index candles.

    From Dhan while its token is in ``.env``; from Upstox (free, the analytics
    token) when Dhan is not set up or refuses the token or the plan. A rejected
    token or a full drive fails the job (once a day, visibly); without either
    token it does nothing.
    """
    from backend.market_data import dhan_daily
    from backend.market_data.dhan_history import LowDiskSpace

    try:
        result = await dhan_daily.topup()
    except LowDiskSpace as exc:
        raise RuntimeError(f"Dhan history not stored: {exc}") from None
    if "skipped" in result:
        return JobResult(message=result["skipped"])
    equities = result.get("etfs_and_stocks") or {}
    crude = result.get("crude_futures")
    return JobResult(
        items=result["fetched"],
        new_items=result["rows"],
        message=f"{result.get('source', 'Dhan')} history: {result['fetched']} pieces fetched, {result['rows']:,} data points stored"
        + (f", {result['failed']} failed" if result["failed"] else "")
        + (f"; {equities.get('symbols', 0)} ETFs/stocks: {equities.get('minute_rows', 0):,} new minute candles"
           if equities else "")
        + (f"; crude futures: {crude['rows']:,} new minute candles" if crude else ""),
        detail=result,
    )


@job_handler("breeze_backfill")
async def breeze_backfill(ctx: JobContext) -> JobResult:
    """With today's ICICI Breeze session key in ``.env``: more past option days at 1 second
    (``backtest.breeze_seconds``), at most 25 minutes a run, until today's Breeze requests are
    used. Without the keys, or with yesterday's session key, it does nothing."""
    from backend.market_data import breeze_backfill as backfill
    from backend.market_data.history_store import history_store

    config = ctx.settings.backtest.breeze_seconds
    if not config.enabled:
        return JobResult(message="Breeze 1-second history is off (backtest.breeze_seconds.enabled)")
    report = await backfill.from_settings(history_store(), config, calendar=ctx.calendar, max_minutes=25)
    return JobResult(
        items=report["requests"],
        new_items=report["options"],
        message=(f"Breeze 1-second history: {report['options']} option-days ({report['seconds']:,} seconds) kept, "
                 f"{report['requests']} requests" + (f", back to {report['oldest']}" if report["oldest"] else "")
                 + f" - {report['stopped']}"),
        detail=report,
    )


@job_handler("option_chain_snapshot")
async def option_chain_snapshot(ctx: JobContext) -> JobResult:
    """In market hours: store the full live option chain of the main indices.

    Only while a Dhan or Upstox token is in ``.env`` (Dhan first). Runs every few
    minutes, so a rejected token is reported in the result rather than failing
    every run.
    """
    from backend.market_data import dhan_daily

    result = await dhan_daily.snapshot()
    if "skipped" in result:
        return JobResult(message=result["skipped"])
    stored = result.get("stored") or []
    if "stopped" in result:
        return JobResult(items=len(stored), message=f"option chain snapshot stopped: {result['stopped']}", detail=result)
    names = ", ".join(f"{s['underlying']} {s['expiry']} ({s['strikes']} strikes)" for s in stored) or "nothing"
    problems = f"; problems: {'; '.join(result['errors'])}" if result.get("errors") else ""
    return JobResult(items=len(stored), new_items=len(stored),
                     message=f"option chain snapshot {result['time']}: {names}{problems}", detail=result)


@job_handler("crude_chain_snapshot")
async def crude_chain_snapshot(ctx: JobContext) -> JobResult:
    """In MCX hours (09:00-23:30, weekdays): store crude oil's full live option chain."""
    from backend.market_data import dhan_daily

    result = await dhan_daily.crude_snapshot()
    if "skipped" in result:
        return JobResult(message=result["skipped"])
    stored = result.get("stored") or []
    if "stopped" in result:
        return JobResult(items=len(stored), message=f"crude chain snapshot stopped: {result['stopped']}", detail=result)
    names = ", ".join(f"{s['underlying']} {s['expiry']} ({s['strikes']} strikes)" for s in stored) or "nothing"
    problems = f"; problems: {'; '.join(result['errors'])}" if result.get("errors") else ""
    return JobResult(items=len(stored), new_items=len(stored),
                     message=f"crude chain snapshot {result['time']}: {names}{problems}", detail=result)


@job_handler("etf_daily_update")
async def etf_daily_update(ctx: JobContext) -> JobResult:
    """In the evening: the ETFs' NAVs from AMFI's public file (only the ETFs' rows are
    kept), and the daily candles of every ETF with prices stored brought up to date."""
    from backend.analysis import etf_service

    result = await etf_service.daily_update(ctx.db, ctx.settings)
    prices = result.get("prices") or {}
    return JobResult(
        items=prices.get("symbols", 0),
        new_items=prices.get("rows", 0),
        message=f"ETFs: NAVs {result['nav']} (latest {result.get('nav_date') or 'none'}); "
                f"{prices.get('fetched', 0)} of {prices.get('symbols', 0)} ETFs' prices brought up to date"
                + (f", {prices['failed_count']} failed" if prices.get("failed_count") else ""),
        detail=result,
    )


@job_handler("compute_event_reactions")
async def compute_event_reactions(ctx: JobContext) -> JobResult:
    """Measure how each stock moved after its news (Phase 9).

    Rebuilds ``event_reactions`` from stored events and NSE's end-of-day
    files. A full rebuild rather than an incremental one: it takes about a
    second, and it means a relinked event, a backfilled price file or a
    changed status can never leave a stale row behind.
    """
    import asyncio

    from backend.history.service import rebuild_reactions

    # CPU and SQLite work: off the event loop, so the dashboard stays live.
    report = await asyncio.to_thread(
        rebuild_reactions, ctx.db, ctx.settings, ctx.calendar
    )
    return JobResult(
        items=report.events,
        new_items=report.measured,
        message=f"event reactions: {report.summary()}",
        detail=report.to_dict(),
    )


@job_handler("local_ai_review")
async def local_ai_review(ctx: JobContext) -> JobResult:
    """Let the optional local model work the cases the pipeline could not settle.

    Returns at once when ``local_ai.enabled`` is false - the default - so the
    core system never depends on a model being present.
    """
    import asyncio

    from backend.local_ai.service import LocalAiService

    service = LocalAiService(ctx.db, ctx.settings)
    report = await asyncio.to_thread(service.run)
    return JobResult(
        items=report.calls,
        new_items=sum(
            counts.get("applied", 0) for counts in report.by_task.values()
        ),
        message=report.summary(),
        detail=report.to_dict(),
    )


async def _run_collection(
    ctx: JobContext,
    *,
    window: Any,
    trading_date: Any = None,
    label: str = "collection",
    source_names: list[str] | None = None,
):
    """Shared body for every collection job."""
    from backend.collection.pipeline import CollectionPipeline

    pipeline = CollectionPipeline(
        ctx.db,
        ctx.settings,
        concurrency=ctx.settings.collection.concurrency,
    )
    time_window = getattr(window, "window", window)
    report = await pipeline.run(
        time_window,
        source_names=source_names,
        cluster=not ctx.collector_mode,
        # Coverage is only meaningful for a full pass over a real window: a
        # narrowed run would score every source it did not ask for as a gap.
        coverage=time_window is not None and source_names is None,
        trading_date=trading_date,
    )
    if report.failed_sources:
        logger.warning(
            "%s: %d source(s) failed: %s",
            label,
            len(report.failed_sources),
            ", ".join(report.failed_sources),
        )
    return report


@job_handler("cleanup_raw_payloads")
async def cleanup_raw_payloads(ctx: JobContext) -> JobResult:
    """Delete stored raw payloads past the retention period."""
    from backend.sources.http import HttpFetcher

    retention = ctx.settings.collection.raw_retention_days
    if not retention:
        return JobResult(message="raw payload retention disabled (keeping everything)")

    fetcher = HttpFetcher()
    removed = fetcher.cleanup_raw(retention)
    return JobResult(
        items=removed,
        message=f"removed {removed} raw payload files older than {retention} days",
    )


def registry_summary() -> dict[str, Any]:
    """Handler inventory for the dashboard's system panel."""
    return {
        "implemented": sorted(HANDLERS),
        "pending": dict(sorted(PENDING_HANDLERS.items())),
    }


__all__ = [
    "JobContext",
    "JobResult",
    "JobHandler",
    "heartbeat",
    "startup_catchup_backfill",
    "collect_overnight_news",
    "refresh_official_announcements",
    "refresh_security_master",
    "build_sector_stock_event_map",
    "overnight_processing",
    "generate_premarket_report",
    "movement_scan_tick",
    "load_daily_market_stats",
    "live_collection_tick",
    "after_market_collection",
    "cleanup_raw_payloads",
    "HANDLERS",
    "PENDING_HANDLERS",
    "job_handler",
    "get_handler",
    "handler_state",
    "registry_summary",
]
