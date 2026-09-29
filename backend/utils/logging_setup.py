"""Logging configuration.

Three sinks, all optional via config:

* console  - human readable, IST timestamps
* file     - rotating ``data/logs/stock_intelligence.log``
* jsonl    - rotating ``data/logs/stock_intelligence.jsonl``, one JSON object
             per line, so failed fetches and job runs can be analysed later

Source failures and missing market data must always be logged (spec section
23), so the helpers at the bottom give them a consistent shape.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from datetime import datetime
from typing import Any

from backend.config import paths
from backend.utils.timeutils import IST

LOGGER_NAME = "stock_intel"

#: Attributes present on every LogRecord; anything else was passed via `extra`
#: and is therefore structured context worth emitting in the JSONL sink.
_RESERVED = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "taskName", "message", "asctime",
}

_configured = False


class ISTFormatter(logging.Formatter):
    """Formatter whose timestamps are IST, matching every other timestamp."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        moment = datetime.fromtimestamp(record.created, tz=IST)
        if datefmt:
            return moment.strftime(datefmt)
        return moment.strftime("%Y-%m-%d %H:%M:%S") + f".{int(record.msecs):03d} IST"


class JsonlFormatter(logging.Formatter):
    """One JSON object per line, including any ``extra=`` context."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=IST).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "line": record.lineno,
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_"):
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = repr(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(config=None, *, level_override: str | None = None) -> logging.Logger:
    """Configure the root logger. Safe to call more than once."""
    global _configured

    if config is None:
        from backend.config.settings import get_settings

        config = get_settings().logging

    level = getattr(logging, (level_override or config.level).upper(), logging.INFO)

    root = logging.getLogger()
    if _configured:
        root.setLevel(level)
        return logging.getLogger(LOGGER_NAME)

    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    text_format = "%(asctime)s | %(levelname)-7s | %(name)-28s | %(message)s"

    if config.console:
        console = logging.StreamHandler(stream=sys.stdout)
        console.setLevel(level)
        console.setFormatter(ISTFormatter(text_format))
        root.addHandler(console)

    if config.file or config.jsonl:
        log_dir = paths.ensure_dir(config.dir)

        if config.file:
            handler = logging.handlers.RotatingFileHandler(
                log_dir / "stock_intelligence.log",
                maxBytes=config.max_bytes,
                backupCount=config.backup_count,
                encoding="utf-8",
            )
            handler.setLevel(level)
            handler.setFormatter(ISTFormatter(text_format))
            root.addHandler(handler)

        if config.jsonl:
            handler = logging.handlers.RotatingFileHandler(
                log_dir / "stock_intelligence.jsonl",
                maxBytes=config.max_bytes,
                backupCount=config.backup_count,
                encoding="utf-8",
            )
            handler.setLevel(level)
            handler.setFormatter(JsonlFormatter())
            root.addHandler(handler)

    for module, module_level in (config.module_levels or {}).items():
        logging.getLogger(module).setLevel(
            getattr(logging, str(module_level).upper(), logging.WARNING)
        )

    _configured = True
    return logging.getLogger(LOGGER_NAME)


def reset_logging() -> None:
    """Drop all handlers. Used by tests so sinks do not accumulate."""
    global _configured
    root = logging.getLogger()
    for handler in list(root.handlers):
        handler.close()
        root.removeHandler(handler)
    _configured = False


def get_logger(name: str) -> logging.Logger:
    """Child logger under the application namespace.

    ``get_logger(__name__)`` from ``backend.sources.news.rss`` becomes
    ``stock_intel.sources.news.rss``.
    """
    clean = name
    if clean.startswith("backend."):
        clean = clean[len("backend."):]
    elif clean == "backend":
        clean = "core"
    return logging.getLogger(f"{LOGGER_NAME}.{clean}")


# --- Consistent shapes for the things the spec insists must be logged ------

def log_source_failure(
    logger: logging.Logger,
    source: str,
    *,
    stage: str,
    error: str,
    http_status: int | None = None,
    url: str | None = None,
) -> None:
    """A source failed. The pipeline continues; the failure is never silent."""
    logger.warning(
        "source failure: %s (%s) - %s",
        source,
        stage,
        error,
        extra={
            "event": "source_failure",
            "source": source,
            "stage": stage,
            "error": error,
            "http_status": http_status,
            "url": url,
        },
    )


def log_missing_market_data(
    logger: logging.Logger,
    symbol: str,
    *,
    reason: str,
    provider: str | None = None,
) -> None:
    """Market data was unavailable. Nothing is invented to fill the hole."""
    logger.warning(
        "missing market data: %s - %s",
        symbol,
        reason,
        extra={
            "event": "missing_market_data",
            "symbol": symbol,
            "reason": reason,
            "provider": provider,
        },
    )


def log_job(
    logger: logging.Logger,
    job: str,
    *,
    status: str,
    duration_ms: int | None = None,
    items: int | None = None,
    error: str | None = None,
) -> None:
    """Scheduler job outcome."""
    level = logging.ERROR if status == "failed" else logging.INFO
    logger.log(
        level,
        "job %s: %s%s",
        job,
        status,
        f" ({items} items)" if items is not None else "",
        extra={
            "event": "job",
            "job": job,
            "status": status,
            "duration_ms": duration_ms,
            "items": items,
            "error": error,
        },
    )


__all__ = [
    "LOGGER_NAME",
    "ISTFormatter",
    "JsonlFormatter",
    "setup_logging",
    "reset_logging",
    "get_logger",
    "log_source_failure",
    "log_missing_market_data",
    "log_job",
]
