"""Configuration loading and validation.

Layers, lowest precedence first:

1. Defaults declared on the models below.
2. ``config/config.yaml`` (user-editable, never rewritten by the code).
3. Environment variables, including ``.env``:
   * ``STOCK_INTEL__<SECTION>__<KEY>`` overrides any config value, e.g.
     ``STOCK_INTEL__APP__PORT=9000`` or
     ``STOCK_INTEL__MOVEMENT_ALERTS__DIRECTION=both``.
   * Secrets are read only from the environment, never from YAML.
4. Command-line flags (applied by ``run.py`` after loading).

Validation is strict: an unknown key in the YAML is an error rather than a
silently ignored typo, because a typo in a threshold would quietly change what
the system alerts on.
"""

from __future__ import annotations

import json
import os
from datetime import time
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.config import paths
from backend.models.enums import MovementDirection, ReferenceType
from backend.utils.timeutils import parse_hhmm

ENV_PREFIX = "STOCK_INTEL__"


class _Base(BaseModel):
    """Strict base model: unknown YAML keys are rejected, not ignored."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


# --------------------------------------------------------------------------- #
# app / infrastructure
# --------------------------------------------------------------------------- #

class AppConfig(_Base):
    name: str = "Indian Stock Market Intelligence"
    timezone: str = "Asia/Kolkata"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    open_browser: bool = False
    #: Listen on the network too, so a phone or another PC can open the
    #: dashboard. Other devices must sign in; see run.py --set-password.
    remote_access: bool = False
    #: Ask for the password even on the machine running the dashboard. Set
    #: on a server reached through a tunnel (Tailscale Funnel), where every
    #: visitor's connection comes from this machine.
    require_login_on_this_machine: bool = False


class DatabaseConfig(_Base):
    path: str = "data/stock_intelligence.db"
    journal_mode: Literal["WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF"] = "WAL"
    synchronous: Literal["OFF", "NORMAL", "FULL", "EXTRA"] = "NORMAL"
    busy_timeout_ms: int = Field(default=10000, ge=0)
    echo_sql: bool = False

    @property
    def resolved_path(self):
        return paths.resolve(self.path)


class LoggingConfig(_Base):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    console: bool = True
    file: bool = True
    dir: str = "data/logs"
    max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    backup_count: int = Field(default=10, ge=0)
    jsonl: bool = True
    module_levels: dict[str, str] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# market sessions and pre-market window
# --------------------------------------------------------------------------- #

class PreMarketConfig(_Base):
    collection_start: str = "15:00"
    cutoff: str = "08:30"
    special_session_start_at_close: bool = True

    @field_validator("collection_start", "cutoff")
    @classmethod
    def _valid_clock(cls, value: str) -> str:
        parse_hhmm(value)  # raises ValueError with a clear message
        return value

    @property
    def collection_start_time(self) -> time:
        return parse_hhmm(self.collection_start)

    @property
    def cutoff_time(self) -> time:
        return parse_hhmm(self.cutoff)


class MarketConfig(_Base):
    session_open: str = "09:15"
    session_close: str = "15:30"
    pre_open_start: str = "09:00"
    pre_open_end: str = "09:08"
    premarket: PreMarketConfig = Field(default_factory=PreMarketConfig)
    holidays_file: str = "config/holidays.yaml"

    @field_validator("session_open", "session_close", "pre_open_start", "pre_open_end")
    @classmethod
    def _valid_clock(cls, value: str) -> str:
        parse_hhmm(value)
        return value

    @model_validator(mode="after")
    def _ordered(self) -> "MarketConfig":
        if parse_hhmm(self.session_close) <= parse_hhmm(self.session_open):
            raise ValueError("market.session_close must be after market.session_open")
        return self

    @property
    def session_open_time(self) -> time:
        return parse_hhmm(self.session_open)

    @property
    def session_close_time(self) -> time:
        return parse_hhmm(self.session_close)

    @property
    def holidays_path(self):
        return paths.resolve(self.holidays_file)


# --------------------------------------------------------------------------- #
# movement scanner
# --------------------------------------------------------------------------- #

class MovementWindow(_Base):
    minutes: int = Field(ge=1, le=390)
    price_change_pct: float = Field(gt=0)


class VolumeMultiplierConfig(_Base):
    enabled: bool = True
    threshold: float = Field(default=3.0, gt=1.0)


class VolatilityExpansionConfig(_Base):
    enabled: bool = True
    threshold: float = Field(default=2.5, gt=1.0)
    #: Only with a real move behind it: the price this far (%) from where the recent stretch began.
    min_move_pct: float = Field(default=1.0, ge=0)


class PriceBandConfig(_Base):
    enabled: bool = True
    near_circuit_distance_pct: float = Field(default=0.5, ge=0)
    skip_thresholds_above_band: bool = True


class UniverseConfig(_Base):
    include: list[str] = Field(default_factory=lambda: ["NIFTY500", "FNO"])
    exclude: list[str] = Field(default_factory=list)
    max_symbols: int = Field(default=0, ge=0)


class MovementAlertsConfig(_Base):
    enabled: bool = True
    reference: ReferenceType = ReferenceType.ROLLING_LOW
    direction: MovementDirection = MovementDirection.UP
    windows: list[MovementWindow] = Field(default_factory=list)
    volume_multiplier: VolumeMultiplierConfig = Field(default_factory=VolumeMultiplierConfig)
    volatility_expansion: VolatilityExpansionConfig = Field(
        default_factory=VolatilityExpansionConfig
    )
    price_bands: PriceBandConfig = Field(default_factory=PriceBandConfig)
    cooldown_minutes: int = Field(default=30, ge=0)
    #: The day's move from the previous close: an alert as it crosses each step, once a step a day.
    day_move_steps: list[float] = Field(default_factory=lambda: [5.0, 7.0, 10.0, 15.0, 20.0])
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    poll_seconds: int = Field(default=30, ge=1)

    @field_validator("windows")
    @classmethod
    def _at_least_one(cls, value: list[MovementWindow]) -> list[MovementWindow]:
        if not value:
            raise ValueError("movement_alerts.windows must declare at least one window")
        return sorted(value, key=lambda w: w.minutes)


# --------------------------------------------------------------------------- #
# hot stocks watchlist
# --------------------------------------------------------------------------- #

class ExpiryConfig(_Base):
    enabled: bool = False
    days: int = Field(default=30, ge=1)


class HotStockThresholds(_Base):
    windows: list[MovementWindow] = Field(default_factory=list)
    volume_multiplier: float | None = Field(default=None, gt=0)
    price_above: float | None = Field(default=None, gt=0)
    price_below: float | None = Field(default=None, gt=0)


class HotStocksConfig(_Base):
    always_monitor: bool = True
    alert_on_every_item: bool = True
    expiry: ExpiryConfig = Field(default_factory=ExpiryConfig)
    defaults: HotStockThresholds = Field(default_factory=HotStockThresholds)
    #: keyed by NSE symbol
    overrides: dict[str, HotStockThresholds] = Field(default_factory=dict)

    def thresholds_for(self, symbol: str) -> HotStockThresholds:
        """Per-stock settings, falling back to the watchlist defaults."""
        override = self.overrides.get(symbol.upper())
        if override is None:
            return self.defaults
        return HotStockThresholds(
            windows=override.windows or self.defaults.windows,
            volume_multiplier=(
                override.volume_multiplier
                if override.volume_multiplier is not None
                else self.defaults.volume_multiplier
            ),
            price_above=override.price_above,
            price_below=override.price_below,
        )


# --------------------------------------------------------------------------- #
# ranking / alerts / collection
# --------------------------------------------------------------------------- #

class RankingConfig(_Base):
    weights: dict[str, float] = Field(default_factory=dict)
    display_threshold: float = Field(default=20, ge=0)


class ChannelToggle(_Base):
    enabled: bool = False


class AlertChannels(_Base):
    desktop: ChannelToggle = Field(default_factory=lambda: ChannelToggle(enabled=True))
    console: ChannelToggle = Field(default_factory=lambda: ChannelToggle(enabled=True))
    telegram: ChannelToggle = Field(default_factory=ChannelToggle)
    email: ChannelToggle = Field(default_factory=ChannelToggle)


class QuietHoursConfig(_Base):
    enabled: bool = False
    start: str = "22:00"
    end: str = "07:00"

    @field_validator("start", "end")
    @classmethod
    def _valid_clock(cls, value: str) -> str:
        parse_hhmm(value)
        return value


class AlertsConfig(_Base):
    enabled: bool = True
    channels: AlertChannels = Field(default_factory=AlertChannels)
    min_importance: float = Field(default=40, ge=0)
    quiet_hours: QuietHoursConfig = Field(default_factory=QuietHoursConfig)


class StartupBackfillConfig(_Base):
    enabled: bool = True
    max_lookback_days: int = Field(default=7, ge=0)


class EnrichTimestampsConfig(_Base):
    """Recovering a missing publication time from the article page."""

    enabled: bool = True
    max_per_run: int = Field(default=25, ge=0)


class CollectionConfig(_Base):
    user_agent: str = "StockIntelligence/0.1 (personal research tool; +local)"
    request_timeout_seconds: float = Field(default=20, gt=0)
    max_retries: int = Field(default=2, ge=0)
    retry_backoff_seconds: float = Field(default=3, ge=0)
    respect_robots_txt: bool = True
    default_rate_limit_seconds: float = Field(default=2.0, ge=0)
    store_raw_payloads: bool = True
    raw_dir: str = "data/raw"
    raw_retention_days: int = Field(default=30, ge=0)
    unavailable_after_minutes: int = Field(default=45, ge=1)
    startup_backfill: StartupBackfillConfig = Field(default_factory=StartupBackfillConfig)
    enrich_missing_timestamps: EnrichTimestampsConfig = Field(
        default_factory=EnrichTimestampsConfig
    )
    concurrency: int = Field(default=6, ge=1, le=32)

    @model_validator(mode="after")
    def _robots_must_stay_on(self) -> "CollectionConfig":
        # Deliberately loud: turning this off would put the system in conflict
        # with its own non-negotiable rules.
        if not self.respect_robots_txt:
            raise ValueError(
                "collection.respect_robots_txt must remain true - the system "
                "must not bypass robots.txt, paywalls, logins or anti-bot "
                "protections."
            )
        return self


class MarketDataConfig(_Base):
    provider_priority: list[str] = Field(default_factory=lambda: ["dhan", "broker", "delayed_fallback"])
    stale_after_seconds: int = Field(default=120, ge=1)
    intraday_bar_seconds: int = Field(default=60, ge=1)
    store_ticks: bool = False
    store_bars: bool = True


class DeduplicationConfig(_Base):
    similarity_backend: Literal["auto", "sentence_transformers", "tfidf", "rapidfuzz"] = "auto"
    similarity_threshold: float = Field(default=0.78, gt=0, le=1)
    time_proximity_hours: int = Field(default=36, ge=1)
    require_entity_overlap: bool = True

    #: Articles clustered per query batch. Only a memory/latency knob - the
    #: run keeps fetching batches until the backlog is empty.
    cluster_batch_size: int = Field(default=500, ge=1)
    #: Hard ceiling on one clustering run, so a single pass cannot spin for
    #: hours on a first-ever collection. Anything left over is reported as an
    #: explicit backlog rather than silently dropped.
    cluster_max_per_run: int = Field(default=20_000, ge=1)


class LocalAiTasks(_Base):
    """Spec section 25. Each flag drives one task in backend/local_ai."""

    ambiguous_categorization: bool = True
    entity_normalization: bool = False
    headline_shortening: bool = False
    event_summarization: bool = False
    conflict_detection: bool = False
    similar_event_review: bool = False


class LocalAiConfig(_Base):
    enabled: bool = False
    provider: Literal["ollama"] = "ollama"
    base_url: str = "http://localhost:11434"
    model: str = "llama3.1:8b"
    max_calls_per_run: int = Field(default=50, ge=0)
    #: When false every answer is recorded as a suggestion and nothing in the
    #: stored data changes - a way to see what the model would do first.
    apply_changes: bool = True
    timeout_seconds: float = Field(default=60.0, gt=0)
    tasks: LocalAiTasks = Field(default_factory=LocalAiTasks)


# --------------------------------------------------------------------------- #
# scheduler
# --------------------------------------------------------------------------- #

class JobConfig(_Base):
    name: str
    handler: str
    trigger: Literal["cron", "interval", "startup"]
    description: str = ""
    enabled: bool = True

    # cron fields
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int | None = Field(default=None, ge=0, le=59)
    second: int | None = Field(default=None, ge=0, le=59)
    day_of_week: str | None = None

    # interval fields
    hours: int | None = Field(default=None, ge=0)
    minutes: int | None = Field(default=None, ge=0)
    seconds: int | None = Field(default=None, ge=0)

    # gating
    trading_days_only: bool = False
    market_hours_only: bool = False

    @model_validator(mode="after")
    def _trigger_fields_present(self) -> "JobConfig":
        if self.trigger == "interval":
            if not any(v for v in (self.hours, self.minutes, self.seconds)):
                raise ValueError(
                    f"job {self.name!r}: interval trigger needs hours, minutes or seconds"
                )
        elif self.trigger == "cron":
            if self.hour is None and self.minute is None and self.second is None:
                raise ValueError(
                    f"job {self.name!r}: cron trigger needs at least hour/minute/second"
                )
        return self


class SchedulerConfig(_Base):
    enabled: bool = True
    max_instances: int = Field(default=1, ge=1)
    misfire_grace_seconds: int = Field(default=300, ge=1)
    jobs: list[JobConfig] = Field(default_factory=list)

    @field_validator("jobs")
    @classmethod
    def _unique_names(cls, value: list[JobConfig]) -> list[JobConfig]:
        seen: set[str] = set()
        for job in value:
            if job.name in seen:
                raise ValueError(f"duplicate scheduler job name: {job.name!r}")
            seen.add(job.name)
        return value

    def job(self, name: str) -> JobConfig | None:
        return next((j for j in self.jobs if j.name == name), None)


# --------------------------------------------------------------------------- #
# dashboard / reports / collector mode
# --------------------------------------------------------------------------- #

class DashboardConfig(_Base):
    refresh_seconds: int = Field(default=15, ge=0)
    #: While Upstox's live feed is connected, the open live-price tab (Live Market,
    #: Commodities, Top Gainers, Watchlist) and the ticker refresh this often. 0: off.
    live_refresh_seconds: int = Field(default=5, ge=0)
    separate_rumour_section: bool = True
    show_source_status_panel: bool = True
    show_coverage_panel: bool = True
    default_tab: str = "premarket"
    #: Tabs taken off the dashboard for now - for example the ones that need
    #: live prices while no broker API is set up. Their data is kept.
    paused_sections: list[str] = Field(default_factory=list)


class AccountsConfig(_Base):
    """Personal accounts: each person signs in with their own username and
    password and has their own Hot Stocks list.

    The master account is the dashboard's owner. Its password is the one set
    with ``python run.py --set-password``; it can see how many accounts exist
    and reset a forgotten password, but never another person's Hot Stocks.
    """

    #: Let visitors create their own account from the sign-in page.
    allow_signup: bool = True
    master_username: str = Field(default="admin", pattern=r"^[A-Za-z0-9]{3,20}$")
    #: A ceiling, so a script cannot fill the database with accounts.
    max_users: int = Field(default=500, ge=1)
    #: Accounts one address may create per hour.
    signups_per_hour: int = Field(default=3, ge=1, le=100)
    min_password_length: int = Field(default=8, ge=6, le=64)


class TelegramAlertsConfig(_Base):
    """Personal Telegram alerts for each person's own Hot Stocks.

    Uses the bot in ``TELEGRAM_BOT_TOKEN`` - the one that already sends the
    owner the dashboard link. Each person links their own Telegram from their
    account menu with a one-time code; nobody types a phone number or chat id.
    """

    enabled: bool = True
    #: How long a "Connect Telegram" link stays valid.
    link_code_minutes: int = Field(default=15, ge=1, le=120)
    #: How often new items are looked for and sent.
    sweep_seconds: int = Field(default=60, ge=15, le=3600)
    #: Never alert on an event older than this - a stock added today must not
    #: bring a flood of last week's news.
    lookback_hours: int = Field(default=12, ge=1, le=72)
    #: Items per message; more become more messages.
    max_items_per_message: int = Field(default=8, ge=1, le=20)
    #: Leave out compliance paperwork (trading-window closures, certificates).
    skip_procedural: bool = True


class PriceAlertsConfig(_Base):
    """Price alerts, sent through the same Telegram bot as the news alerts.

    Each person sets their own levels for a stock or ETF, an index or an MCX
    commodity. While that market is open, the server checks live prices from
    Dhan (``DHAN_CLIENT_ID`` / ``DHAN_ACCESS_TOKEN``) every ``check_seconds``
    and messages the person's connected chat when a level is reached.
    """

    enabled: bool = True
    #: How often levels are checked while a market is open.
    check_seconds: int = Field(default=15, ge=5, le=600)
    #: Alerts switched on at once, per person (each costs a quote per check).
    max_active_per_user: int = Field(default=50, ge=1, le=500)
    #: Alerts kept per person, on or off.
    max_per_user: int = Field(default=200, ge=1, le=2000)


class AssistantConfig(_Base):
    """The dashboard's help assistant (the chat button on every page).

    Without a key it answers from the built-in guide to the dashboard. With
    ``GEMINI_API_KEY`` in ``.env`` it asks Google's Gemini - sending only that
    guide, the name of the open tab and the conversation, never collected
    news, prices or anything else stored. The Stock Analysis tab's AI
    outlook (same key and model) is the one exception: it sends the analysed
    stock's price figures and the headlines of its last week's news, filings
    and brokers' calls - public market information, never the account or its
    watchlist.
    """

    enabled: bool = True
    model: str = "gemini-flash-latest"
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    #: Earlier turns sent with each question, to keep a conversation going.
    max_turns: int = Field(default=10, ge=1, le=40)
    max_question_chars: int = Field(default=1500, ge=100, le=8000)
    #: Across everyone using the dashboard; protects the free Gemini quota.
    requests_per_minute: int = Field(default=20, ge=1, le=600)


class HistoryConfig(_Base):
    """Historical analytics (spec section 11, Phase 9).

    Every statistic the History tab shows is computed from stored data only,
    and these are the rules it is computed by.
    """

    #: Below this many events a group gets no statistics at all - only its
    #: count. A mean of three reactions is a coincidence, not a finding.
    min_sample: int = Field(default=5, ge=2)
    #: Below this many, statistics are shown with a small-sample warning.
    small_sample: int = Field(default=20, ge=2)
    #: Volume at or above this multiple of the stock's own 20-session average
    #: counts as "unusual volume".
    unusual_volume_ratio: float = Field(default=2.0, gt=1.0)
    #: A reaction whose return beyond the market is at least this large (in
    #: percent, either direction) counts as a "major move".
    major_move_pct: float = Field(default=5.0, gt=0)
    #: The session before the news counts as having "already moved" when its
    #: return was at least this large in the same direction as the reaction...
    pre_move_pct: float = Field(default=3.0, gt=0)
    #: ...or its volume was at least this multiple of normal.
    pre_move_volume_ratio: float = Field(default=2.0, gt=1.0)

    @model_validator(mode="after")
    def _ordered(self) -> "HistoryConfig":
        if self.small_sample < self.min_sample:
            raise ValueError("history.small_sample must be >= history.min_sample")
        return self


class DaybookConfig(_Base):
    target_min_stocks: int = Field(default=25, ge=0)
    target_max_stocks: int = Field(default=50, ge=1)
    include_rumours: bool = False
    tag_non_confirmed: bool = True

    @model_validator(mode="after")
    def _ordered(self) -> "DaybookConfig":
        if self.target_max_stocks < self.target_min_stocks:
            raise ValueError("reports.daybook.target_max_stocks must be >= target_min_stocks")
        return self


class ReportsConfig(_Base):
    output_dir: str = "data/reports"
    daybook: DaybookConfig = Field(default_factory=DaybookConfig)
    save_html: bool = True
    save_markdown: bool = True


class CollectorModeConfig(_Base):
    jobs: list[str] = Field(default_factory=list)
    sync_url: str = ""


# --------------------------------------------------------------------------- #
# secrets (environment only)
# --------------------------------------------------------------------------- #

class Secrets(_Base):
    """Credentials, read only from the environment / ``.env``.

    Nothing here is ever written to YAML, logged, or returned by the API. The
    system never asks for or stores a password - only API keys and session
    tokens the user obtains through the provider's own login flow.
    """

    broker_name: str | None = None
    broker_api_key: str | None = None
    broker_api_secret: str | None = None
    broker_access_token: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_to: str | None = None

    @classmethod
    def from_env(cls) -> "Secrets":
        def get(key: str) -> str | None:
            value = os.environ.get(key)
            return value.strip() if value and value.strip() else None

        port = get("SMTP_PORT")
        return cls(
            broker_name=get("BROKER_NAME"),
            broker_api_key=get("BROKER_API_KEY"),
            broker_api_secret=get("BROKER_API_SECRET"),
            broker_access_token=get("BROKER_ACCESS_TOKEN"),
            telegram_bot_token=get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=get("TELEGRAM_CHAT_ID"),
            smtp_host=get("SMTP_HOST"),
            smtp_port=int(port) if port and port.isdigit() else None,
            smtp_user=get("SMTP_USER"),
            smtp_password=get("SMTP_PASSWORD"),
            smtp_to=get("SMTP_TO"),
        )

    @property
    def broker_configured(self) -> bool:
        return bool(self.broker_api_key and self.broker_access_token)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def email_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_to)

    def redacted(self) -> dict[str, str]:
        """Safe-to-display summary: which credentials exist, never their values."""
        return {
            "broker": "configured" if self.broker_configured else "not configured",
            "broker_name": self.broker_name or "-",
            "telegram": "configured" if self.telegram_configured else "not configured",
            "email": "configured" if self.email_configured else "not configured",
        }


class AiWorkerConfig(_Base):
    """One more free AI for the analyst report (``backend/ai/workers.py``): any service that
    answers in OpenAI's chat-completions shape, used only when its key is in ``.env``."""

    label: str
    base_url: str
    #: The .env name of its key - never the key itself.
    key_env: str
    #: Tried in order. "auto:free" (OpenRouter): its free models that answer in JSON, the largest first.
    models: list[str]
    #: What one request may carry, in tokens (the free tier's per-minute limit bounds it).
    max_input_tokens: int = Field(default=24000, ge=2000)
    max_output_tokens: int = Field(default=4096, ge=1000)
    #: Ask for a JSON reply (response_format json_object) - off for a model that refuses it.
    json_mode: bool = True
    #: Where the free key comes from, for the page.
    signup: str = ""


def _ai_workers() -> dict[str, AiWorkerConfig]:
    return {
        "groq": AiWorkerConfig(label="Groq", base_url="https://api.groq.com/openai/v1", key_env="GROQ_API_KEY",
                               models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
                               max_input_tokens=4500, max_output_tokens=3000, signup="console.groq.com/keys"),
        "openrouter": AiWorkerConfig(label="OpenRouter", base_url="https://openrouter.ai/api/v1",
                                     key_env="OPENROUTER_API_KEY",
                                     models=["nvidia/nemotron-3-super-120b-a12b:free", "google/gemma-4-31b-it:free",
                                             "auto:free"],
                                     max_input_tokens=40000, max_output_tokens=6000, signup="openrouter.ai/settings/keys"),
        # Optional: a free trial key (no card) - 20 requests a minute, 1,000 a month.
        "cohere": AiWorkerConfig(label="Cohere", base_url="https://api.cohere.ai/compatibility/v1",
                                 key_env="COHERE_API_KEY", models=["command-a-plus-05-2026", "command-a-03-2025"],
                                 max_input_tokens=40000, max_output_tokens=6000, signup="dashboard.cohere.com/api-keys"),
    }


def _ai_team() -> dict[str, list[str]]:
    # "gemini_lite": Gemini Flash-Lite on the same GEMINI_API_KEY - a model with its own free quota.
    return {
        "documents": ["gemini", "gemini_lite", "openrouter", "cohere", "groq"],
        "management": ["gemini", "openrouter", "cohere", "gemini_lite", "groq"],
        "fundamentals": ["groq", "cohere", "openrouter", "gemini_lite", "gemini"],
        "valuation": ["cohere", "openrouter", "gemini_lite", "groq", "gemini"],
        "technical": ["openrouter", "gemini_lite", "groq", "cohere", "gemini"],
        "verdict": ["gemini", "gemini_lite", "openrouter", "cohere", "groq"],
    }


class AiConfig(_Base):
    """The Stock Analysis tab's AI (``backend/ai/llm.py``): Gemini (``GEMINI_API_KEY``,
    free); Claude (``ANTHROPIC_API_KEY``, paid per use) first only with
    ``provider: claude``; Groq, OpenRouter and Cohere (free keys) and Gemini Flash-Lite each take a part of
    the analyst report when their keys are set (``backend/analysis/research_team.py``)."""

    #: gemini (free) | claude (Claude first, Gemini when it does not answer).
    provider: Literal["gemini", "claude"] = "gemini"
    #: The analyst report's Gemini models, tried in order (Flash-Lite when Flash is busy). Gemini Pro
    #: is not in the free tier - a paid key could put "gemini-pro-latest" first.
    gemini_report_models: list[str] = Field(
        default_factory=lambda: ["gemini-flash-latest", "gemini-flash-lite-latest"])
    #: A busy model (overloaded, the per-minute limit) is asked again this many times before the next.
    gemini_retries: int = Field(default=2, ge=0, le=5)
    gemini_report_max_tokens: int = Field(default=32768, ge=4000, le=65536)
    #: The Claude model: claude-opus-5-5 (best), claude-sonnet-5-5 (half the price).
    claude_model: str = "claude-opus-5-5"
    #: How hard Claude thinks: low | medium | high | xhigh | max.
    report_effort: str = "high"
    outlook_effort: str = "low"
    report_max_tokens: int = Field(default=32000, ge=4000, le=128000)
    #: A report can take minutes with long documents.
    timeout_seconds: int = Field(default=600, ge=60, le=1800)
    #: Analyst reports written a day, by everyone together (each costs money).
    reports_per_day: int = Field(default=20, ge=0)
    max_documents: int = Field(default=10, ge=0, le=20)
    #: All documents of one report together, in MB (they travel as one upload: Cloudflare's
    #: quick tunnel takes 100 MB a request, and base64 makes 50 MB about 67).
    max_document_mb: float = Field(default=50.0, gt=0, le=70)
    #: Sector peers whose ratios are fetched from BharatStock for a report (each one request).
    peers_to_fetch: int = Field(default=3, ge=0, le=8)
    #: The analyst report split into parts, each written by a different AI (team), or one
    #: request to one AI: auto = a team when two or more AIs have keys, or when the documents
    #: are too many for one request; always; never.
    team_mode: Literal["auto", "always", "never"] = "auto"
    #: The free AIs besides Gemini - each used only when its key is in .env.
    workers: dict[str, AiWorkerConfig] = Field(default_factory=_ai_workers)
    #: Who takes each part, in order of preference: the first free one with a key takes it (one
    #: part each while there are enough), the rest stand in when it does not answer.
    team: dict[str, list[str]] = Field(default_factory=_ai_team)
    #: Gemini's share of one request, in tokens (its free tier allows about 250,000 a minute).
    gemini_max_input_tokens: int = Field(default=200000, ge=10000)
    #: In a team, Gemini Flash-Lite (same key, its own free quota) takes a part of its own beside Flash.
    gemini_lite_member: bool = True
    #: Documents read at once.
    documents_at_once: int = Field(default=2, ge=1, le=10)


class EtfConfig(_Base):
    """The ETFs tab (``backend/analysis/etf.py``): NAVs from AMFI's public file, the screener,
    one ETF's analysis and premium / discount alerts."""

    #: Read AMFI's NAV file (personal, non-commercial use, as its terms allow). Off: no NAVs.
    amfi_nav: bool = True
    #: NAVs kept, in days (only the ETFs' rows of AMFI's file).
    nav_keep_days: int = Field(default=400, ge=30, le=800)
    #: ETF reports written a day, by everyone together.
    reports_per_day: int = Field(default=30, ge=0)
    #: The screener's "liquid" line: average traded value a day, in Rs crore.
    liquid_crore: float = Field(default=1.0, ge=0)


class TickRecorderConfig(_Base):
    """Tick-by-tick option prices recorded from Upstox's live feed
    (``backend/market_data/tick_recorder.py``) - free, from the day it starts."""

    enabled: bool = True
    path: str = "data/ticks.db"
    #: Calls and puts this many strikes either side of the underlying (more added as it moves).
    strikes_each_side: int = Field(default=5, ge=1, le=20)
    #: underlying: [weekly | monthly, how many expiries - the nearest first].
    expiries: dict[str, tuple[Literal["weekly", "monthly"], int]] = Field(default_factory=lambda: {
        "NIFTY": ("weekly", 2), "SENSEX": ("weekly", 2), "BANKNIFTY": ("monthly", 2), "CRUDEOIL": ("monthly", 2)})
    #: Recording pauses when the drive has less than this free, in GB.
    min_free_gb: float = Field(default=3.0, ge=0)
    #: The feed queues every update; this many minutes of a very busy market fit before the oldest go.
    queue_minutes: float = Field(default=2.0, ge=0.5, le=15)
    #: Keep a change of only the best bid or offer too (several times the size); else trades, volume, OI.
    with_quotes: bool = False
    #: A second Upstox feed connection for the recorded instruments: a drop of either is covered by
    #: the other (Upstox allows two an account; run.py --upstox-check's own may then be refused).
    backup_connection: bool = True


class BreezeSecondsConfig(_Base):
    """Whole days of option prices at 1 second from ICICI Breeze (``backend/market_data/breeze_backfill.py``):
    each run (the ``breeze_backfill`` job, ``run.py --breeze-backfill``) carries on from where the last
    stopped, newest day first, until the day's Breeze requests are used."""

    enabled: bool = True
    underlying: str = "NIFTY"
    start: str = "2021-01-01"
    end: str = "2023-12-31"
    #: Strikes beyond the day's range, each side (the index's low to high is always covered).
    strikes: int = Field(default=5, ge=0, le=20)
    #: The next weekly expiry's options too (twice the requests).
    next_week: bool = False


class BacktestConfig(_Base):
    """Backtest runs (``backend/backtest/``)."""

    #: How many of a basket's strategies run at once, each in its own process. 0: half
    #: the computer's cores, at most 4 (the server is shared); 1: one at a time.
    workers: int = Field(default=0, ge=0, le=16)
    #: The daily top-up also stores the last days' next weekly prices (NIFTY, SENSEX) - for a
    #: leg in the next weekly expiry; the years before: run.py --next-week-history.
    next_week_daily: bool = True
    breeze_seconds: BreezeSecondsConfig = Field(default_factory=BreezeSecondsConfig)


# --------------------------------------------------------------------------- #
# root
# --------------------------------------------------------------------------- #

class Settings(_Base):
    app: AppConfig = Field(default_factory=AppConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    market: MarketConfig = Field(default_factory=MarketConfig)
    movement_alerts: MovementAlertsConfig = Field(default_factory=MovementAlertsConfig)
    hot_stocks: HotStocksConfig = Field(default_factory=HotStocksConfig)
    ranking: RankingConfig = Field(default_factory=RankingConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    collection: CollectionConfig = Field(default_factory=CollectionConfig)
    market_data: MarketDataConfig = Field(default_factory=MarketDataConfig)
    deduplication: DeduplicationConfig = Field(default_factory=DeduplicationConfig)
    local_ai: LocalAiConfig = Field(default_factory=LocalAiConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    accounts: AccountsConfig = Field(default_factory=AccountsConfig)
    telegram_alerts: TelegramAlertsConfig = Field(default_factory=TelegramAlertsConfig)
    price_alerts: PriceAlertsConfig = Field(default_factory=PriceAlertsConfig)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    ai: AiConfig = Field(default_factory=AiConfig)
    etf: EtfConfig = Field(default_factory=EtfConfig)
    tick_recorder: TickRecorderConfig = Field(default_factory=TickRecorderConfig)
    history: HistoryConfig = Field(default_factory=HistoryConfig)
    reports: ReportsConfig = Field(default_factory=ReportsConfig)
    collector_mode: CollectorModeConfig = Field(default_factory=CollectorModeConfig)

    #: Populated from the environment, excluded from any serialisation.
    secrets: Secrets = Field(default_factory=Secrets, exclude=True)

    def public_dict(self) -> dict[str, Any]:
        """Config as JSON, with secrets replaced by a presence summary."""
        data = json.loads(self.model_dump_json())
        data["secrets"] = self.secrets.redacted()
        return data


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #

def _coerce(raw: str) -> Any:
    """Turn an environment string into a bool/int/float/JSON value if it looks
    like one, so ``...__ENABLED=false`` does not become the string "false"."""
    text = raw.strip()
    lowered = text.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "none", ""}:
        return None
    if text.startswith(("[", "{")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _set_nested(tree: dict[str, Any], keys: list[str], value: Any) -> None:
    node = tree
    for key in keys[:-1]:
        nxt = node.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            node[key] = nxt
        node = nxt
    node[keys[-1]] = value


def apply_env_overrides(tree: dict[str, Any], environ: dict[str, str] | None = None) -> list[str]:
    """Apply ``STOCK_INTEL__SECTION__KEY`` overrides in place.

    Returns the list of config paths that were overridden, so startup can log
    exactly what the environment changed.
    """
    env = os.environ if environ is None else environ
    applied: list[str] = []
    for name, raw in sorted(env.items()):
        if not name.startswith(ENV_PREFIX):
            continue
        path = name[len(ENV_PREFIX):]
        if not path:
            continue
        keys = [part.lower() for part in path.split("__") if part]
        if not keys:
            continue
        _set_nested(tree, keys, _coerce(raw))
        applied.append(".".join(keys))
    return applied


def load_yaml(path) -> dict[str, Any]:
    """Read a YAML mapping, returning ``{}`` for a missing or empty file."""
    path = paths.resolve(path)
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping at the top level")
    return data


def load_dotenv(path=None) -> None:
    """Load ``.env`` into the environment without overwriting real env vars."""
    try:
        from dotenv import load_dotenv as _load
    except ImportError:  # pragma: no cover - python-dotenv is a listed dep
        return
    env_path = paths.resolve(path or paths.ENV_FILE)
    if env_path.exists():
        _load(env_path, override=False)


def load_settings(config_path=None, *, use_env: bool = True) -> Settings:
    """Build a validated :class:`Settings` from YAML plus environment."""
    if use_env:
        load_dotenv()
    tree = load_yaml(config_path or paths.CONFIG_FILE)
    if use_env:
        apply_env_overrides(tree)
    settings = Settings.model_validate(tree)
    if use_env:
        settings.secrets = Secrets.from_env()
    return settings


_settings: Settings | None = None


def get_settings() -> Settings:
    """Process-wide settings, loaded from config on first use."""
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings


def set_settings(settings: Settings | None) -> None:
    """Install a specific Settings instance (``run.py --config``, tests)."""
    global _settings
    _settings = settings


def reset_settings() -> None:
    """Forget the loaded settings so the next call re-reads config."""
    set_settings(None)


__all__ = [
    "ENV_PREFIX",
    "Settings",
    "Secrets",
    "AppConfig",
    "DatabaseConfig",
    "LoggingConfig",
    "MarketConfig",
    "PreMarketConfig",
    "MovementAlertsConfig",
    "MovementWindow",
    "HotStocksConfig",
    "HotStockThresholds",
    "RankingConfig",
    "AlertsConfig",
    "CollectionConfig",
    "MarketDataConfig",
    "DeduplicationConfig",
    "LocalAiConfig",
    "SchedulerConfig",
    "JobConfig",
    "DashboardConfig",
    "AccountsConfig",
    "TelegramAlertsConfig",
    "ReportsConfig",
    "CollectorModeConfig",
    "load_settings",
    "load_yaml",
    "load_dotenv",
    "apply_env_overrides",
    "get_settings",
    "set_settings",
    "reset_settings",
]
