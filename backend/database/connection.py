"""Database construction and the process-wide instance.

``init_database()`` is the single entry point: it builds the backend from
config, applies pending migrations, and returns a ready
:class:`~backend.database.base.Database`.
"""

from __future__ import annotations

from pathlib import Path

from backend.config.settings import DatabaseConfig, get_settings
from backend.database.base import Database
from backend.database.migrations import current_version, migrate
from backend.database.sqlite_backend import SQLiteDatabase
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

_instance: Database | None = None


def build_database(config: DatabaseConfig | None = None, *, path: str | Path | None = None) -> Database:
    """Create a database backend from config without connecting it.

    Adding PostgreSQL later means branching here on a config value; nothing
    else in the codebase needs to change.
    """
    if config is None:
        config = get_settings().database
    return SQLiteDatabase(
        path if path is not None else config.resolved_path,
        journal_mode=config.journal_mode,
        synchronous=config.synchronous,
        busy_timeout_ms=config.busy_timeout_ms,
        echo_sql=config.echo_sql,
    )


def init_database(
    config: DatabaseConfig | None = None,
    *,
    path: str | Path | None = None,
    set_global: bool = True,
) -> Database:
    """Build, connect and migrate a database."""
    global _instance

    db = build_database(config, path=path)
    db.connect()
    applied = migrate(db)
    if applied:
        logger.info("applied migrations: %s", ", ".join(f"{v:03d}" for v in applied))
    logger.info(
        "database ready: %s (schema v%d, %d tables)",
        getattr(db, "path", "?"),
        current_version(db),
        len(db.table_names()),
    )
    if set_global:
        _instance = db
    return db


def get_database() -> Database:
    """The process-wide database. Initialises it on first use."""
    global _instance
    if _instance is None:
        _instance = init_database()
    return _instance


def set_database(db: Database | None) -> None:
    """Replace the process-wide database (used by tests and ``run.py``)."""
    global _instance
    _instance = db


def close_database() -> None:
    """Persist everything and close. Called on shutdown so nothing collected
    is lost when the machine is switched off."""
    global _instance
    if _instance is None:
        return
    checkpoint = getattr(_instance, "checkpoint", None)
    if callable(checkpoint):
        checkpoint()
    _instance.close()
    logger.info("database closed cleanly")
    _instance = None


__all__ = [
    "build_database",
    "init_database",
    "get_database",
    "set_database",
    "close_database",
]
