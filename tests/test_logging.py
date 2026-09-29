"""Logging tests.

Source failures and missing market data must always be logged (spec section
23), so their shape is asserted here rather than left to chance.
"""

from __future__ import annotations

import json
import logging

import pytest

from backend.config.settings import LoggingConfig
from backend.utils.logging_setup import (
    get_logger,
    log_job,
    log_missing_market_data,
    log_source_failure,
    reset_logging,
    setup_logging,
)


@pytest.fixture
def log_dir(tmp_path):
    reset_logging()
    config = LoggingConfig(
        level="DEBUG",
        console=False,
        file=True,
        jsonl=True,
        dir=str(tmp_path),
        max_bytes=1024 * 1024,
        backup_count=1,
    )
    setup_logging(config)
    yield tmp_path
    reset_logging()


def read_jsonl(log_dir) -> list[dict]:
    path = log_dir / "stock_intelligence.jsonl"
    logging.shutdown()
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines if line]


def test_logger_namespacing():
    assert get_logger("backend.sources.news.rss").name == "stock_intel.sources.news.rss"
    assert get_logger("backend").name == "stock_intel.core"


def test_both_sinks_are_written(log_dir):
    get_logger("backend.test").info("hello")
    logging.shutdown()
    assert (log_dir / "stock_intelligence.log").exists()
    assert (log_dir / "stock_intelligence.jsonl").exists()


def test_text_log_uses_ist_timestamps(log_dir):
    get_logger("backend.test").info("hello")
    logging.shutdown()
    text = (log_dir / "stock_intelligence.log").read_text(encoding="utf-8")
    assert "IST" in text
    assert "hello" in text


def test_source_failure_is_logged_with_structured_context(log_dir):
    logger = get_logger("backend.test")
    log_source_failure(
        logger,
        "economic_times_markets",
        stage="fetch",
        error="HTTP 503",
        http_status=503,
        url="https://example.test/feed",
    )
    entry = next(e for e in read_jsonl(log_dir) if e.get("event") == "source_failure")
    assert entry["source"] == "economic_times_markets"
    assert entry["stage"] == "fetch"
    assert entry["http_status"] == 503
    assert entry["level"] == "WARNING"


def test_missing_market_data_is_logged(log_dir):
    """Nothing is invented to fill the hole, so the hole is recorded."""
    log_missing_market_data(
        get_logger("backend.test"), "RELIANCE", reason="provider not configured"
    )
    entry = next(e for e in read_jsonl(log_dir) if e.get("event") == "missing_market_data")
    assert entry["symbol"] == "RELIANCE"
    assert entry["reason"] == "provider not configured"


def test_job_outcome_is_logged(log_dir):
    logger = get_logger("backend.test")
    log_job(logger, "heartbeat", status="success", duration_ms=12, items=5)
    log_job(logger, "premarket", status="failed", error="boom")
    entries = {e["job"]: e for e in read_jsonl(log_dir) if e.get("event") == "job"}
    assert entries["heartbeat"]["status"] == "success"
    assert entries["heartbeat"]["items"] == 5
    assert entries["premarket"]["level"] == "ERROR"


def test_jsonl_survives_an_unserialisable_extra(log_dir):
    """A bad context value must not lose the log line."""

    class Opaque:
        def __repr__(self) -> str:
            return "<opaque>"

    get_logger("backend.test").info("odd", extra={"thing": Opaque()})
    entry = next(e for e in read_jsonl(log_dir) if e["message"] == "odd")
    assert entry["thing"] == "<opaque>"


def test_exceptions_are_captured(log_dir):
    logger = get_logger("backend.test")
    try:
        raise ValueError("kaboom")
    except ValueError:
        logger.exception("failed")
    entry = next(e for e in read_jsonl(log_dir) if e["message"] == "failed")
    assert "kaboom" in entry["exception"]


def test_module_levels_are_applied(tmp_path):
    reset_logging()
    setup_logging(
        LoggingConfig(
            level="DEBUG",
            console=False,
            file=False,
            jsonl=False,
            dir=str(tmp_path),
            module_levels={"apscheduler": "ERROR"},
        )
    )
    assert logging.getLogger("apscheduler").level == logging.ERROR
    reset_logging()


def test_setup_is_idempotent(tmp_path):
    reset_logging()
    config = LoggingConfig(level="INFO", console=False, file=True, jsonl=False, dir=str(tmp_path))
    setup_logging(config)
    count = len(logging.getLogger().handlers)
    setup_logging(config)
    assert len(logging.getLogger().handlers) == count
    reset_logging()
