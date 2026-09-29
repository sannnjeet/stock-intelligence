"""Configuration tests.

The shipped ``config/config.yaml`` is validated here on purpose: strict models
mean a typo in the YAML is a test failure rather than a silently ignored key
that changes what the system alerts on.
"""

from __future__ import annotations

from datetime import time

import pytest
import yaml
from pydantic import ValidationError

from backend.config import paths
from backend.config.settings import (
    ENV_PREFIX,
    DaybookConfig,
    JobConfig,
    MovementAlertsConfig,
    SchedulerConfig,
    Secrets,
    Settings,
    apply_env_overrides,
    load_settings,
    load_yaml,
)
from backend.models.enums import MovementDirection, ReferenceType


# --------------------------------------------------------------------------- #
# the shipped config
# --------------------------------------------------------------------------- #

def test_shipped_config_validates(settings: Settings):
    assert settings.app.timezone == "Asia/Kolkata"
    assert settings.database.path.endswith(".db")


def test_shipped_config_has_no_unknown_keys():
    """Strict models: this fails if config.yaml and the models drift apart."""
    tree = load_yaml(paths.CONFIG_FILE)
    Settings.model_validate(tree)  # raises on an unknown key


def test_premarket_window_defaults_match_the_spec(settings: Settings):
    assert settings.market.premarket.collection_start_time == time(15, 0)
    assert settings.market.premarket.cutoff_time == time(8, 30)


def test_movement_windows_include_the_headline_trigger(settings: Settings):
    windows = {w.minutes: w.price_change_pct for w in settings.movement_alerts.windows}
    assert windows[30] == 3
    assert windows[60] == 5
    assert windows[120] == 7  # "+7% within 1-2 hours"


def test_movement_defaults_are_rolling_low_and_up(settings: Settings):
    assert settings.movement_alerts.reference is ReferenceType.ROLLING_LOW
    assert settings.movement_alerts.direction is MovementDirection.UP


def test_hot_stocks_defaults_are_tighter_than_the_global_ones(settings: Settings):
    watch = {w.minutes: w.price_change_pct for w in settings.hot_stocks.defaults.windows}
    assert watch[15] == 2
    assert watch[60] == 4
    global_60 = next(w for w in settings.movement_alerts.windows if w.minutes == 60)
    assert watch[60] < global_60.price_change_pct
    assert settings.hot_stocks.always_monitor
    assert settings.hot_stocks.alert_on_every_item


def test_local_ai_is_off_by_default(settings: Settings):
    """The core system must work without Ollama."""
    assert settings.local_ai.enabled is False


def test_daybook_excludes_rumours_by_default(settings: Settings):
    assert settings.reports.daybook.include_rumours is False
    assert settings.reports.daybook.tag_non_confirmed is True
    assert settings.reports.daybook.target_min_stocks == 25
    assert settings.reports.daybook.target_max_stocks == 50


def test_no_paid_service_is_required(settings: Settings):
    """Alerts must work with free channels only."""
    assert settings.alerts.channels.desktop.enabled or settings.alerts.channels.console.enabled
    assert settings.alerts.channels.telegram.enabled is False
    assert settings.alerts.channels.email.enabled is False


def test_every_configured_job_has_a_known_trigger(settings: Settings):
    for job in settings.scheduler.jobs:
        assert job.trigger in {"cron", "interval", "startup"}


def test_premarket_chain_finishes_before_the_cutoff(settings: Settings):
    """The 08:30 cutoff is hard, so report generation must precede it."""
    job = settings.scheduler.job("generate_premarket_report")
    assert job is not None
    cutoff = settings.market.premarket.cutoff_time
    assert (job.hour, job.minute) < (cutoff.hour, cutoff.minute)


def test_collector_mode_jobs_all_exist(settings: Settings):
    names = {job.name for job in settings.scheduler.jobs}
    for job_name in settings.collector_mode.jobs:
        assert job_name in names, f"collector_mode.jobs names unknown job {job_name!r}"


# --------------------------------------------------------------------------- #
# validation behaviour
# --------------------------------------------------------------------------- #

def test_unknown_key_is_rejected():
    with pytest.raises(ValidationError):
        Settings.model_validate({"app": {"nmae": "typo"}})


def test_robots_txt_cannot_be_switched_off():
    """Bypassing robots.txt would contradict the system's own rules."""
    with pytest.raises(ValidationError):
        Settings.model_validate({"collection": {"respect_robots_txt": False}})


def test_movement_alerts_require_at_least_one_window():
    with pytest.raises(ValidationError):
        MovementAlertsConfig.model_validate({"windows": []})


def test_movement_windows_are_sorted_by_duration():
    config = MovementAlertsConfig.model_validate(
        {"windows": [{"minutes": 120, "price_change_pct": 7},
                     {"minutes": 30, "price_change_pct": 3}]}
    )
    assert [w.minutes for w in config.windows] == [30, 120]


def test_duplicate_job_names_are_rejected():
    with pytest.raises(ValidationError):
        SchedulerConfig.model_validate(
            {
                "jobs": [
                    {"name": "dup", "handler": "heartbeat", "trigger": "interval", "minutes": 5},
                    {"name": "dup", "handler": "heartbeat", "trigger": "interval", "minutes": 5},
                ]
            }
        )


def test_interval_job_without_an_interval_is_rejected():
    with pytest.raises(ValidationError):
        JobConfig.model_validate({"name": "j", "handler": "h", "trigger": "interval"})


def test_cron_job_without_a_time_is_rejected():
    with pytest.raises(ValidationError):
        JobConfig.model_validate({"name": "j", "handler": "h", "trigger": "cron"})


def test_daybook_bounds_must_be_ordered():
    with pytest.raises(ValidationError):
        DaybookConfig.model_validate({"target_min_stocks": 50, "target_max_stocks": 25})


def test_session_close_must_follow_session_open():
    with pytest.raises(ValidationError):
        Settings.model_validate(
            {"market": {"session_open": "15:30", "session_close": "09:15"}}
        )


# --------------------------------------------------------------------------- #
# environment overrides
# --------------------------------------------------------------------------- #

def test_env_override_sets_a_nested_value():
    tree = {"app": {"port": 8000}}
    applied = apply_env_overrides(tree, {f"{ENV_PREFIX}APP__PORT": "9100"})
    assert tree["app"]["port"] == 9100
    assert applied == ["app.port"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("true", True), ("False", False), ("42", 42), ("3.5", 3.5),
        ("null", None), ("text", "text"), ('["a","b"]', ["a", "b"]),
    ],
)
def test_env_values_are_coerced(raw, expected):
    tree: dict = {}
    apply_env_overrides(tree, {f"{ENV_PREFIX}SECTION__KEY": raw})
    assert tree["section"]["key"] == expected


def test_env_override_creates_missing_sections():
    tree: dict = {}
    apply_env_overrides(tree, {f"{ENV_PREFIX}MOVEMENT_ALERTS__DIRECTION": "both"})
    assert tree["movement_alerts"]["direction"] == "both"


def test_unrelated_env_vars_are_ignored():
    tree = {"app": {"port": 8000}}
    apply_env_overrides(tree, {"PATH": "/usr/bin", "HOME": "/root"})
    assert tree == {"app": {"port": 8000}}


def test_env_override_reaches_the_loaded_settings(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "app": {"port": 8000},
                "movement_alerts": {"windows": [{"minutes": 30, "price_change_pct": 3}]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(f"{ENV_PREFIX}APP__PORT", "9999")
    loaded = load_settings(config)
    assert loaded.app.port == 9999


# --------------------------------------------------------------------------- #
# secrets
# --------------------------------------------------------------------------- #

def test_secrets_come_only_from_the_environment(monkeypatch):
    monkeypatch.setenv("BROKER_API_KEY", "key123")
    monkeypatch.setenv("BROKER_ACCESS_TOKEN", "tok456")
    monkeypatch.setenv("BROKER_NAME", "somebroker")
    secrets = Secrets.from_env()
    assert secrets.broker_configured
    assert secrets.broker_api_key == "key123"


def test_secrets_are_never_serialised(settings: Settings, monkeypatch):
    monkeypatch.setenv("BROKER_API_KEY", "supersecret")
    monkeypatch.setenv("BROKER_ACCESS_TOKEN", "alsosecret")
    settings.secrets = Secrets.from_env()
    payload = settings.public_dict()
    assert "supersecret" not in str(payload)
    assert payload["secrets"]["broker"] == "configured"


def test_redacted_summary_reports_presence_only():
    secrets = Secrets(telegram_bot_token="t", telegram_chat_id="c")
    summary = secrets.redacted()
    assert summary["telegram"] == "configured"
    assert "t" not in summary.values()


def test_blank_env_values_count_as_absent(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "   ")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    assert not Secrets.from_env().telegram_configured


# --------------------------------------------------------------------------- #
# per-stock thresholds
# --------------------------------------------------------------------------- #

def test_hot_stock_override_falls_back_to_defaults(settings: Settings):
    from backend.config.settings import HotStocksConfig

    config = HotStocksConfig.model_validate(
        {
            "defaults": {
                "windows": [{"minutes": 15, "price_change_pct": 2}],
                "volume_multiplier": 2.0,
            },
            "overrides": {"ABC": {"price_above": 1250, "price_below": 1100}},
        }
    )
    thresholds = config.thresholds_for("ABC")
    assert thresholds.price_above == 1250
    # Unset fields inherit the watchlist defaults.
    assert thresholds.volume_multiplier == 2.0
    assert [w.minutes for w in thresholds.windows] == [15]

    # An unwatched symbol just gets the defaults.
    assert config.thresholds_for("XYZ").price_above is None


def test_hot_stock_override_lookup_is_case_insensitive():
    from backend.config.settings import HotStocksConfig

    config = HotStocksConfig.model_validate({"overrides": {"ABC": {"price_above": 10}}})
    assert config.thresholds_for("abc").price_above == 10


# --------------------------------------------------------------------------- #
# sources.yaml
# --------------------------------------------------------------------------- #

def test_sources_yaml_parses_and_has_every_group(registry):
    summary = registry.summary()
    assert summary["total"] > 0
    assert summary["by_group"]["exchange"] > 0
    assert summary["by_group"]["news"] > 0


def test_official_sources_declare_date_range_backfill(registry):
    """At least one exchange source must be able to fill the whole window.

    Phase 3's live check found that only NSE's corporate-announcements API
    accepts from_date/to_date, which makes it the one source that can claim
    *complete* pre-market coverage. BSE publishes a flat announcements XML
    file with no date parameters, so it is recent-items-only and says so -
    declaring date_range there would manufacture coverage it cannot deliver.
    """
    by_name = {spec.name: spec for spec in registry.specs(group="exchange")}
    assert by_name["nse_announcements"].backfill_capability.value == "date_range"
    assert by_name["bse_announcements"].backfill_capability.value == "recent_items_only"

    for spec in registry.specs(group="exchange"):
        assert spec.backfill_capability.value in {
            "date_range", "recent_items_only", "sitemap", "none",
        }, spec.name


def test_news_sources_declare_recent_items_only(registry):
    """Being honest about this is what produces a truthful coverage gap."""
    for spec in registry.specs(group="news"):
        assert spec.backfill_capability.value in {"recent_items_only", "sitemap"}


def test_every_news_source_has_an_adapter(registry):
    """A configured news feed with no adapter would silently collect nothing."""
    for spec in registry.specs(group="news"):
        assert registry.has_adapter(spec.adapter), spec.name


def test_every_news_source_has_a_url(registry):
    for spec in registry.specs(group="news"):
        assert spec.url and spec.url.startswith("https://"), spec.name


def test_only_live_checked_sources_are_marked_verified(registry):
    """`verified: true` is a claim about a live check, not a default.

    The news feeds were confirmed in Phase 2 and the exchange and regulator
    feeds in Phase 3, both with `python run.py --check-sources`. A source with
    no adapter cannot have been checked, so it must never carry the flag -
    that would make the dashboard show it as healthy when nothing can read it.
    """
    by_group: dict[str, list] = {}
    for spec in registry.specs():
        by_group.setdefault(spec.source_group, []).append(spec)

    assert all(spec.verified for spec in by_group["news"]), (
        "every configured news feed should have been verified live"
    )

    from backend.sources.registry import NON_COLLECTED_GROUPS

    for spec in registry.specs():
        if not spec.verified:
            continue
        if spec.source_group in NON_COLLECTED_GROUPS:
            # A reference file is verified by fetching it in the security
            # master sync, which is not an adapter in the registry.
            assert spec.url, f"{spec.name} is verified but has no URL to fetch"
            continue
        assert registry.has_adapter(spec.adapter), (
            f"{spec.name} is marked verified but has no adapter to verify"
        )


def test_unofficial_sources_are_empty_by_default(registry):
    assert registry.specs(group="unofficial") == []
