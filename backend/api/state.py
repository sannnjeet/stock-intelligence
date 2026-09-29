"""Shared application state.

Holds the objects the API routes need. Constructed once by ``run.py`` (or by
the FastAPI lifespan) and read by the routes, so nothing reaches for a global
mid-request.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.config.settings import Settings
from backend.database.base import Database
from backend.market_calendar.trading_calendar import CalendarValidation, TradingCalendar
from backend.scheduler.scheduler import JobScheduler
from backend.sources.registry import SourceRegistry
from backend.utils.timeutils import now_utc


@dataclass
class AppState:
    settings: Settings
    db: Database
    calendar: TradingCalendar
    registry: SourceRegistry
    scheduler: JobScheduler | None = None
    calendar_validation: CalendarValidation | None = None
    started_at: datetime = field(default_factory=now_utc)
    collector_mode: bool = False
    #: Whether the FastAPI lifespan should fire the ``trigger: startup`` jobs.
    #: ``run.py`` leaves this on; tests and any other embedder turn it off, so
    #: building the app never performs network collection as a side effect.
    run_startup_jobs: bool = True
    #: Warnings raised at startup that the user should see in the dashboard,
    #: e.g. an unverified holiday calendar or unimplemented adapters.
    startup_warnings: list[str] = field(default_factory=list)
    #: The background catch-up collection, while it is running. The dashboard
    #: shows its state so an empty news panel is never mistaken for "no news".
    startup_task: Any = None
    #: One market-data manager for the process. Built on first use rather than
    #: at startup, so importing the app never touches the network; cached
    #: because its providers hold the day's end-of-day file, and rebuilding it
    #: per request re-downloaded that file every time.
    _market_data: Any = None

    @property
    def market_data(self) -> Any:
        if self._market_data is None:
            from backend.market_data import MarketDataManager

            self._market_data = MarketDataManager(self.settings)
        return self._market_data

    @property
    def startup_state(self) -> str:
        """``not_started`` | ``running`` | ``finished`` | ``failed``."""
        task = self.startup_task
        if task is None:
            return "not_started"
        if not task.done():
            return "running"
        if task.cancelled():
            return "cancelled"
        return "failed" if task.exception() is not None else "finished"

    def uptime_seconds(self) -> int:
        return int((now_utc() - self.started_at).total_seconds())

    def warn(self, message: str) -> None:
        if message not in self.startup_warnings:
            self.startup_warnings.append(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "collector_mode": self.collector_mode,
            "uptime_seconds": self.uptime_seconds(),
            "startup_warnings": self.startup_warnings,
            "startup_collection": self.startup_state,
        }


_state: AppState | None = None


def set_state(state: AppState | None) -> None:
    global _state
    _state = state


def get_state() -> AppState:
    if _state is None:
        raise RuntimeError("application state not initialised")
    return _state


def has_state() -> bool:
    return _state is not None


__all__ = ["AppState", "get_state", "set_state", "has_state"]
