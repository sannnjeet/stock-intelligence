"""Shared test fixtures.

Tests never touch the real database, the real config singleton or the real
holiday file unless they ask for it: every fixture builds its own, so a test
run cannot corrupt collected data.
"""

from __future__ import annotations

import sys
from datetime import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import paths  # noqa: E402
from backend.config.settings import Settings, load_settings, reset_settings, set_settings  # noqa: E402
from backend.database.base import Database  # noqa: E402
from backend.database.connection import init_database, set_database  # noqa: E402
from backend.market_calendar.trading_calendar import TradingCalendar, set_calendar  # noqa: E402
from backend.sources.registry import SourceRegistry, set_registry  # noqa: E402
from backend.utils.logging_setup import reset_logging  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_dhan(monkeypatch, tmp_path_factory):
    """Tests never use real Dhan, Upstox or Anthropic credentials, even when ``.env`` has them.

    The server runs the whole suite before every update, with its own ``.env``
    - a test reaching the real Dhan or Upstox API there would depend on the
    network and on a live token. Tests that need either supply a fake client.
    """
    from backend.ai import llm
    from backend.market_data import breeze_client, breeze_backfill, dhan_client, live, upstox_client

    monkeypatch.setattr(dhan_client, "credentials", lambda: None)
    monkeypatch.setattr(upstox_client, "token", lambda: None)
    # Nor ICICI Breeze's (the server's .env has them): tests that need them give fake ones.
    monkeypatch.setattr(breeze_client, "keys", lambda: (None, None))
    monkeypatch.setattr(breeze_backfill, "_rejected_session", None)
    monkeypatch.setattr(breeze_client, "_next_turn", 0.0)       # the pacing never carries from test to test
    # Nor the dashboard's big-run results (data/tmp/backtest-runs): the server runs these tests beside it.
    from backend.api.routes import backtest as backtest_route

    runs = tmp_path_factory.mktemp("backtest-runs")
    monkeypatch.setattr(backtest_route, "runs_dir", lambda: runs)
    # Nor a real Anthropic key (Claude is paid per use): tests that need it give a fake one.
    monkeypatch.setattr(llm, "anthropic_key", lambda: None)
    # Nor the free AIs' keys (Groq, OpenRouter, Cohere): with one set, a report would be a team's.
    monkeypatch.setattr(llm, "_env", lambda name: None)
    # Gemini models set aside after a refusal are each test's own.
    monkeypatch.setattr(llm, "_RESTING", {})
    monkeypatch.setattr(live, "_dhan_failed_at", float("-inf"))
    live.cache.clear()


@pytest.fixture(autouse=True)
def _no_real_history(monkeypatch, tmp_path):
    """The shared price history (``history_store()``) is an empty file of the test's own, never
    ``data/market_history.db``; a test that needs prices gives its own store."""
    from backend.api.routes import stock_analysis
    from backend.market_data import history_store as module

    monkeypatch.setenv("STOCK_INTEL_HISTORY_DB", str(tmp_path / "history-shared.db"))
    monkeypatch.setattr(module, "_shared", None)
    # When each stock's prices were last fetched is per test too.
    monkeypatch.setattr(stock_analysis, "_FETCHED", {})
    yield
    if module._shared is not None:
        module._shared.close()


@pytest.fixture(autouse=True)
def _isolate_globals():
    """Reset every process-wide singleton around each test."""
    yield
    reset_settings()
    set_database(None)
    set_calendar(None)
    set_registry(None)
    reset_logging()


@pytest.fixture
def settings() -> Settings:
    """The real ``config/config.yaml``, without environment overrides.

    Loading the shipped config in tests is deliberate: it catches a config
    file that no longer validates against the models.
    """
    loaded = load_settings(paths.CONFIG_FILE, use_env=False)
    set_settings(loaded)
    return loaded


@pytest.fixture
def db(settings: Settings) -> Database:
    """A migrated in-memory database."""
    database = init_database(settings.database, path=":memory:", set_global=True)
    yield database
    database.close()


@pytest.fixture
def calendar() -> TradingCalendar:
    """A calendar with a known, self-contained holiday set.

    Fixed rather than loaded from ``config/holidays.yaml`` so the window tests
    keep asserting the same thing after the user edits their holiday file.

    2025 dates used by the tests:
      Fri 15 Aug  Independence Day  -> long weekend before Mon 18 Aug
      Thu 02 Oct  Gandhi Jayanti    -> gap on a Thursday
      Tue 21 Oct  Muhurat session   -> trading day with a 13:45-14:45 session
      Wed 22 Oct  Balipratipada     -> holiday straight after the Muhurat day
    """
    from datetime import date

    from backend.market_calendar.trading_calendar import Holiday, SpecialSession
    from backend.models.enums import SessionType

    holidays = {
        date(2025, 2, 26): Holiday(date(2025, 2, 26), "Mahashivratri"),
        date(2025, 3, 14): Holiday(date(2025, 3, 14), "Holi"),
        date(2025, 3, 31): Holiday(date(2025, 3, 31), "Id-Ul-Fitr"),
        date(2025, 4, 10): Holiday(date(2025, 4, 10), "Mahavir Jayanti"),
        date(2025, 4, 14): Holiday(date(2025, 4, 14), "Ambedkar Jayanti"),
        date(2025, 4, 18): Holiday(date(2025, 4, 18), "Good Friday"),
        date(2025, 5, 1): Holiday(date(2025, 5, 1), "Maharashtra Day"),
        date(2025, 8, 15): Holiday(date(2025, 8, 15), "Independence Day"),
        date(2025, 8, 27): Holiday(date(2025, 8, 27), "Ganesh Chaturthi"),
        date(2025, 10, 2): Holiday(date(2025, 10, 2), "Gandhi Jayanti"),
        date(2025, 10, 21): Holiday(date(2025, 10, 21), "Diwali Laxmi Pujan"),
        date(2025, 10, 22): Holiday(date(2025, 10, 22), "Balipratipada"),
        date(2025, 11, 5): Holiday(date(2025, 11, 5), "Guru Nanak Jayanti"),
        date(2025, 12, 25): Holiday(date(2025, 12, 25), "Christmas"),
    }
    special = {
        date(2025, 10, 21): SpecialSession(
            day=date(2025, 10, 21),
            name="Diwali Muhurat Trading",
            session_type=SessionType.MUHURAT,
            open_time=time(13, 45),
            close_time=time(14, 45),
            verified=True,
        )
    }
    # Jobs and routes that ask about "today" must work whatever the real date
    # is, so the current and next year are covered too. Only the fixed-date
    # national holidays are used - the tests assert against 2025.
    year_meta = {2025: {"verified": True, "complete": True}}
    years = {2025}
    today = date.today()
    for year in {today.year, today.year + 1} - {2025}:
        years.add(year)
        year_meta[year] = {"verified": True, "complete": True}
        for month, day_of_month, name in (
            (1, 26, "Republic Day"),
            (5, 1, "Maharashtra Day"),
            (8, 15, "Independence Day"),
            (10, 2, "Gandhi Jayanti"),
            (12, 25, "Christmas"),
        ):
            stamp = date(year, month, day_of_month)
            holidays[stamp] = Holiday(stamp, name)

    cal = TradingCalendar(
        holidays=holidays,
        special_sessions=special,
        years_loaded=years,
        weekend_days=(5, 6),
        min_holidays_per_year=5,
        strict_unknown_years=True,
        session_open=time(9, 15),
        session_close=time(15, 30),
        year_meta=year_meta,
    )
    set_calendar(cal)
    return cal


@pytest.fixture
def registry() -> SourceRegistry:
    """The real ``config/sources.yaml``, so a broken source file fails tests.

    Built-in adapters are registered exactly as ``get_registry()`` does, so
    tests see the same implemented/pending split as a real run.
    """
    from backend.sources.registry import register_builtin_adapters

    reg = SourceRegistry()
    register_builtin_adapters(reg)
    reg.load_config(str(paths.SOURCES_FILE))
    set_registry(reg)
    return reg


@pytest.fixture
def bare_registry() -> SourceRegistry:
    """A registry with no adapters, for testing the pending-adapter path."""
    reg = SourceRegistry()
    reg.load_config(str(paths.SOURCES_FILE))
    set_registry(reg)
    return reg
