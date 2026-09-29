"""Application bootstrap.

One place that brings the system up in the right order, used by both
``run.py`` and the FastAPI lifespan:

    logging -> config -> database + migrations -> trading calendar
    -> source registry -> scheduler

Startup deliberately surfaces problems rather than starting quietly: an
unverified holiday calendar, sources without adapters and a market-data
provider that is not configured are all collected into
:attr:`AppState.startup_warnings` and shown on the dashboard.
"""

from __future__ import annotations

from backend.api.state import AppState
from backend.config.settings import Settings, get_settings
from backend.database.connection import init_database
from backend.market_calendar.trading_calendar import get_calendar
from backend.scheduler.scheduler import JobScheduler
from backend.sources.registry import get_registry
from backend.utils.logging_setup import get_logger, setup_logging

logger = get_logger(__name__)


def bootstrap(
    *,
    settings: Settings | None = None,
    collector_mode: bool = False,
    db_path: str | None = None,
    start_scheduler: bool = True,
    log_level: str | None = None,
) -> AppState:
    """Bring the system up and return its state."""
    settings = settings or get_settings()
    setup_logging(settings.logging, level_override=log_level)

    logger.info("=" * 72)
    logger.info("%s - starting%s", settings.app.name, " (collector mode)" if collector_mode else "")
    logger.info("=" * 72)

    db = init_database(settings.database, path=db_path)

    calendar = get_calendar(reload=True)
    validation = calendar.log_validation()

    registry = get_registry(reload=True)
    sync = registry.sync_to_database(db)

    state = AppState(
        settings=settings,
        db=db,
        calendar=calendar,
        registry=registry,
        calendar_validation=validation,
        collector_mode=collector_mode,
    )

    for error in validation.errors:
        state.warn(f"trading calendar: {error}")
    for warning in validation.warnings:
        state.warn(f"trading calendar: {warning}")

    if sync["pending_adapter"]:
        state.warn(
            f"{sync['pending_adapter']} of {sync['registered']} configured sources have no "
            "adapter implemented yet, so they are not collecting"
        )
    if not settings.secrets.broker_configured:
        state.warn(
            "no market-data provider is configured, so there are no live prices "
            "(see README: broker API setup)"
        )

    if settings.local_ai.enabled:
        # Only probed when switched on: with it off nothing calls a model.
        from backend.local_ai.client import OllamaClient

        client = OllamaClient.from_settings(settings)
        server = client.status()
        if not (server["reachable"] and server["model_available"]):
            state.warn(
                f"local AI is enabled but not usable ({server['error']}); the system "
                "runs without it"
            )
        if not client.is_local:
            state.warn(
                f"local AI points at {client.base_url}, which is not this machine: "
                "article text is sent there"
            )

    if start_scheduler:
        scheduler = JobScheduler(
            db, settings=settings, calendar=calendar, collector_mode=collector_mode
        )
        scheduler.register_jobs()
        state.scheduler = scheduler

    logger.info(
        "sources registered: %d (%d with adapters, %d pending)",
        sync["registered"],
        sync["with_adapter"],
        sync["pending_adapter"],
    )
    if state.startup_warnings:
        logger.warning("%d startup warning(s) - see the dashboard", len(state.startup_warnings))

    return state


__all__ = ["bootstrap"]
