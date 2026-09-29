"""APScheduler wrapper.

Responsibilities beyond "run function at time":

* Everything is scheduled in **IST**, so an 08:30 cutoff means 08:30 IST
  regardless of the machine's timezone.
* **Trading-day and market-hours gating** - a job marked
  ``trading_days_only`` does not run on a Sunday or an exchange holiday, and
  the skip is recorded with its reason rather than passing silently.
* **Every run is recorded** in the ``jobs`` table, so the dashboard can show
  when the pre-market chain last completed and whether it failed.
* A job whose handler belongs to a later phase is reported as *pending*, not
  scheduled and not faked.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from backend.config.settings import JobConfig, Settings, get_settings
from backend.database.base import Database
from backend.database.repositories.jobs import JobRepository
from backend.market_calendar.trading_calendar import TradingCalendar, get_calendar
from backend.models.enums import JobStatus
from backend.scheduler.jobs import (
    PENDING_HANDLERS,
    JobContext,
    JobResult,
    get_handler,
    handler_state,
)
from backend.utils.logging_setup import get_logger, log_job
from backend.utils.timeutils import IST, now_ist, now_utc, to_db

logger = get_logger(__name__)


@dataclass(slots=True)
class ScheduledJobInfo:
    """A job's configured state, for the dashboard."""

    name: str
    handler: str
    trigger: str
    description: str
    enabled: bool
    #: scheduled | pending | disabled | unknown_handler
    state: str
    pending_phase: str | None = None
    trading_days_only: bool = False
    market_hours_only: bool = False
    next_run_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "handler": self.handler,
            "trigger": self.trigger,
            "description": self.description,
            "enabled": self.enabled,
            "state": self.state,
            "pending_phase": self.pending_phase,
            "trading_days_only": self.trading_days_only,
            "market_hours_only": self.market_hours_only,
            "next_run_at": self.next_run_at,
        }


class JobScheduler:
    """Owns the APScheduler instance and the job wiring."""

    def __init__(
        self,
        db: Database,
        *,
        settings: Settings | None = None,
        calendar: TradingCalendar | None = None,
        collector_mode: bool = False,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.calendar = calendar or get_calendar()
        self.collector_mode = collector_mode
        self.jobs_repo = JobRepository(db)
        self._scheduler = AsyncIOScheduler(timezone=IST)
        self._info: dict[str, ScheduledJobInfo] = {}
        self._startup_jobs: list[JobConfig] = []
        self._running = False

    # --- setup ------------------------------------------------------------

    def _allowed_in_mode(self, job: JobConfig) -> bool:
        """In collector mode only the configured collector jobs run."""
        if not self.collector_mode:
            return True
        return job.name in set(self.settings.collector_mode.jobs)

    def register_jobs(self) -> list[ScheduledJobInfo]:
        """Wire every configured job. Returns what happened to each."""
        self._info.clear()
        self._startup_jobs.clear()

        for job in self.settings.scheduler.jobs:
            info = ScheduledJobInfo(
                name=job.name,
                handler=job.handler,
                trigger=job.trigger,
                description=job.description,
                enabled=job.enabled,
                state="disabled",
                trading_days_only=job.trading_days_only,
                market_hours_only=job.market_hours_only,
            )

            state = handler_state(job.handler)
            if state == "unknown":
                info.state = "unknown_handler"
                logger.error(
                    "job %r names handler %r which does not exist - check "
                    "scheduler.jobs in config.yaml",
                    job.name,
                    job.handler,
                )
                self._info[job.name] = info
                continue

            if state == "pending":
                info.state = "pending"
                info.pending_phase = PENDING_HANDLERS.get(job.handler)
                logger.info(
                    "job %r is pending: handler %r arrives in %s",
                    job.name,
                    job.handler,
                    info.pending_phase,
                )
                self._info[job.name] = info
                continue

            if not job.enabled:
                logger.info("job %r disabled in config", job.name)
                self._info[job.name] = info
                continue

            if not self._allowed_in_mode(job):
                info.state = "skipped_collector_mode"
                logger.debug("job %r not part of collector mode", job.name)
                self._info[job.name] = info
                continue

            if job.trigger == "startup":
                self._startup_jobs.append(job)
                info.state = "startup"
                self._info[job.name] = info
                continue

            trigger = self._build_trigger(job)
            if trigger is None:
                info.state = "unknown_handler"
                self._info[job.name] = info
                continue

            self._scheduler.add_job(
                self._run_job,
                trigger=trigger,
                args=[job],
                id=job.name,
                name=job.name,
                max_instances=self.settings.scheduler.max_instances,
                misfire_grace_time=self.settings.scheduler.misfire_grace_seconds,
                coalesce=True,
                replace_existing=True,
            )
            info.state = "scheduled"
            self._info[job.name] = info

        summary = {}
        for info in self._info.values():
            summary[info.state] = summary.get(info.state, 0) + 1
        logger.info(
            "scheduler: %s",
            ", ".join(f"{count} {state}" for state, count in sorted(summary.items())),
        )
        return list(self._info.values())

    def _build_trigger(self, job: JobConfig) -> CronTrigger | IntervalTrigger | None:
        if job.trigger == "cron":
            return CronTrigger(
                hour=job.hour if job.hour is not None else "*",
                minute=job.minute if job.minute is not None else 0,
                second=job.second if job.second is not None else 0,
                day_of_week=job.day_of_week or "*",
                timezone=IST,
            )
        if job.trigger == "interval":
            return IntervalTrigger(
                hours=job.hours or 0,
                minutes=job.minutes or 0,
                seconds=job.seconds or 0,
                timezone=IST,
            )
        logger.error("job %r has unsupported trigger %r", job.name, job.trigger)
        return None

    # --- gating -----------------------------------------------------------

    def gate_reason(self, job: JobConfig, *, at: datetime | None = None) -> str | None:
        """Why this job must not run now, or ``None`` when it may.

        Kept separate from execution so it can be tested directly and so the
        reason can be stored on the skipped run.
        """
        moment = at or now_ist()
        if job.trading_days_only:
            day = moment.astimezone(IST).date()
            try:
                if not self.calendar.is_trading_day(day):
                    session = self.calendar.session(day)
                    return f"{day} is not a trading day ({session.name or 'non-trading'})"
            except Exception as exc:
                # An unusable calendar must not silently let the job run on a
                # holiday; it is reported and the job is skipped.
                return f"trading calendar unavailable: {exc}"
        if job.market_hours_only and not self.calendar.is_market_open_at(moment):
            return "market is not open"
        return None

    # --- execution --------------------------------------------------------

    async def _run_job(self, job: JobConfig) -> JobResult | None:
        reason = self.gate_reason(job)
        if reason is not None:
            self.jobs_repo.record_skipped(job.name, reason, handler=job.handler)
            logger.debug("job %s skipped: %s", job.name, reason)
            return None

        handler = get_handler(job.handler)
        if handler is None:  # pragma: no cover - guarded at registration
            return None

        job_id = self.jobs_repo.start(job.name, job.handler)
        ctx = JobContext(
            db=self.db,
            settings=self.settings,
            calendar=self.calendar,
            job_name=job.name,
            collector_mode=self.collector_mode,
        )
        try:
            result = await handler(ctx)
        except Exception as exc:
            duration = self.jobs_repo.finish(
                job_id, status=JobStatus.FAILED, error=f"{type(exc).__name__}: {exc}"
            )
            log_job(logger, job.name, status="failed", duration_ms=duration, error=str(exc))
            logger.exception("job %s failed", job.name)
            return None

        result = result or JobResult()
        duration = self.jobs_repo.finish(
            job_id,
            status=JobStatus.SUCCESS,
            items=result.items,
            new_items=result.new_items,
            detail={"message": result.message, **result.detail} if result.message else result.detail,
        )
        log_job(
            logger, job.name, status="success", duration_ms=duration, items=result.items
        )
        if result.message:
            logger.info("job %s: %s", job.name, result.message)
        return result

    async def run_now(self, job_name: str, *, ignore_gating: bool = False) -> JobResult | None:
        """Run one configured job immediately (``run.py --once <job>``)."""
        job = self.settings.scheduler.job(job_name)
        if job is None:
            logger.error("no job named %r in config", job_name)
            return None
        if handler_state(job.handler) == "pending":
            logger.warning(
                "job %r cannot run yet: handler %r arrives in %s",
                job_name,
                job.handler,
                PENDING_HANDLERS.get(job.handler),
            )
            return None
        if ignore_gating:
            handler = get_handler(job.handler)
            if handler is None:
                logger.error("job %r has no handler implementation", job_name)
                return None
            job_id = self.jobs_repo.start(job.name, job.handler)
            ctx = JobContext(
                db=self.db,
                settings=self.settings,
                calendar=self.calendar,
                job_name=job.name,
                collector_mode=self.collector_mode,
            )
            try:
                result = await handler(ctx)
            except Exception as exc:
                self.jobs_repo.finish(job_id, status=JobStatus.FAILED, error=str(exc))
                logger.exception("job %s failed", job_name)
                return None
            result = result or JobResult()
            self.jobs_repo.finish(
                job_id,
                status=JobStatus.SUCCESS,
                items=result.items,
                new_items=result.new_items,
                detail=result.detail,
            )
            if result.message:
                logger.info("job %s: %s", job_name, result.message)
            return result
        return await self._run_job(job)

    async def run_startup_jobs(self) -> None:
        """Run the ``trigger: startup`` jobs once, concurrently.

        Not when the scheduler is disabled in config: "no jobs will run"
        includes these - the startup catch-up is a network collection.
        """
        if not self.settings.scheduler.enabled or not self._startup_jobs:
            return
        logger.info(
            "running startup jobs: %s", ", ".join(j.name for j in self._startup_jobs)
        )
        await asyncio.gather(
            *(self._run_job(job) for job in self._startup_jobs), return_exceptions=True
        )

    # --- lifecycle --------------------------------------------------------

    def start(self) -> None:
        if not self.settings.scheduler.enabled:
            logger.warning("scheduler disabled in config - no jobs will run")
            return
        if self._running:
            return
        self._scheduler.start()
        self._running = True
        logger.info(
            "scheduler started (%d jobs, timezone %s)",
            len(self._scheduler.get_jobs()),
            IST.key,
        )

    def shutdown(self, *, wait: bool = True) -> None:
        if not self._running:
            return
        try:
            self._scheduler.shutdown(wait=wait)
        except RuntimeError as exc:
            # The event loop has already closed, which also means no job can
            # still be running on it. Nothing is left to stop.
            logger.debug("scheduler shutdown after its event loop closed: %s", exc)
        self._running = False
        logger.info("scheduler stopped")

    @property
    def running(self) -> bool:
        return self._running

    # --- introspection ----------------------------------------------------

    def job_info(self) -> list[dict[str, Any]]:
        """Configured jobs with their state and next run time."""
        next_runs: dict[str, datetime] = {}
        if self._running:
            for job in self._scheduler.get_jobs():
                if job.next_run_time:
                    next_runs[job.id] = job.next_run_time

        out: list[dict[str, Any]] = []
        for info in self._info.values():
            payload = info.to_dict()
            run_at = next_runs.get(info.name)
            payload["next_run_at"] = to_db(run_at) if run_at else None
            payload["next_run_ist"] = (
                run_at.astimezone(IST).strftime("%a %d %b %H:%M:%S IST") if run_at else None
            )
            out.append(payload)
        return out

    def status(self) -> dict[str, Any]:
        last_runs = {row["name"]: row for row in self.jobs_repo.summary()}
        jobs = self.job_info()
        for job in jobs:
            last = last_runs.get(job["name"])
            job["last_run"] = (
                {
                    "status": last["status"],
                    "started_at": last["started_at"],
                    "finished_at": last["finished_at"],
                    "duration_ms": last["duration_ms"],
                    "items": last["items"],
                    "error": last["error"],
                }
                if last
                else None
            )
        market_state, market_reason = self.calendar.market_state(now_utc())
        return {
            "running": self._running,
            "enabled": self.settings.scheduler.enabled,
            "collector_mode": self.collector_mode,
            "timezone": IST.key,
            "now_ist": now_ist().strftime("%a %d %b %Y %H:%M:%S IST"),
            "market_state": market_state,
            "market_state_reason": market_reason,
            "market_open": market_state == "open",
            "jobs": jobs,
        }


__all__ = ["JobScheduler", "ScheduledJobInfo"]
