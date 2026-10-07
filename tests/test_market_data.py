"""Market-data providers, the manager and alert dispatch (Phase 6).

Driven from recorded-shape payloads rather than the network, so the suite stays
offline. The live reachability check is a separate command.

The things pinned here are the honesty guarantees: an end-of-day quote is
always flagged delayed, an expired broker token produces an action the user can
act on rather than silence, a symbol nobody served is reported missing, the
watchlist is never trimmed to fit a provider cap, and a suppressed alert is
recorded with its reason.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from backend.alerts.channels import (
    AlertChannel,
    ConsoleChannel,
    DeliveryResult,
    Notification,
)
from backend.alerts.dispatcher import AlertDispatcher, AlertRepository
from backend.database.repositories.market import (
    MIN_BASELINE_DAYS,
    DailyQuoteRepository,
)
from backend.database.repositories.securities import SecurityRepository
from backend.market_data.base import (
    MarketDataProvider,
    ProviderCapabilities,
    ProviderNotConfigured,
    Quote,
)
from backend.market_data.manager import MarketDataManager
from backend.market_data.providers.bhavcopy import NseBhavcopyProvider
from backend.market_data.providers.broker import TOKEN_ACTION, BrokerProvider
from backend.sources.http import HttpResponse
from backend.utils.timeutils import IST, now_utc

# A trimmed copy of the real sec_bhavdata_full file, headers included.
BHAVCOPY_CSV = (
    "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, "
    "LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, "
    "NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
    "RELIANCE, EQ, 25-Sep-2026, 1219.20, 1210.50, 1230.00, 1208.00, 1226.00, "
    "1226.00, 1220.10, 13138735, 160000.00, 250000, 8310000, 63.26\n"
    "TCS, EQ, 25-Sep-2026, 2087.00, 2054.00, 2090.00, 2050.00, 2082.00, "
    "2082.00, 2070.00, 3342195, 69000.00, 90000, 1581000, 47.33\n"
    "SOMEBOND, N1, 25-Sep-2026, 100.00, 100.00, 100.00, 100.00, 100.00, "
    "100.00, 100.00, 500, 0.50, 5, 0, 0.00\n"
)

# Kite-shaped quote payload.
BROKER_QUOTE = json.dumps(
    {
        "status": "success",
        "data": {
            "NSE:RELIANCE": {
                "instrument_token": 738561,
                "last_price": 1250.5,
                "volume": 9000000,
                "average_price": 1245.0,
                "timestamp": "2026-09-25 11:30:00",
                "ohlc": {"open": 1230.0, "high": 1255.0, "low": 1228.0, "close": 1226.0},
                "upper_circuit_limit": 1348.6,
                "lower_circuit_limit": 1103.4,
                "depth": {
                    "buy": [{"price": 1250.4}],
                    "sell": [{"price": 1250.6}],
                },
            },
            # No last price: skipped rather than stored as zero.
            "NSE:BROKEN": {"instrument_token": 1, "ohlc": {}},
        },
    }
)


def response(text: str, *, status: int = 200) -> HttpResponse:
    return HttpResponse(
        url="https://example.test/data",
        status_code=status,
        text=text,
        content=text.encode("utf-8"),
        headers={},
    )


# --------------------------------------------------------------------------- #
# the end-of-day provider
# --------------------------------------------------------------------------- #

def test_the_end_of_day_provider_is_always_flagged_delayed():
    """It is yesterday's close and must never look like a live price."""
    provider = NseBhavcopyProvider()
    assert provider.is_configured()
    assert provider.is_delayed
    assert provider.capabilities.delay_seconds >= 24 * 3600
    assert not provider.capabilities.supports_intraday
    assert any("END-OF-DAY" in note for note in provider.capabilities.limitations)


def test_the_end_of_day_file_parses_and_skips_non_equity_series():
    from datetime import date

    provider = NseBhavcopyProvider()
    rows = provider._parse(BHAVCOPY_CSV, date(2026, 9, 25))

    assert set(rows) == {"RELIANCE", "TCS"}
    reliance = rows["RELIANCE"]
    assert reliance.prev_close == 1219.20
    assert reliance.close == 1226.00
    assert reliance.volume == 13138735
    assert reliance.delivery_pct == 63.26
    # A debt series is not an equity and is left out.
    assert "SOMEBOND" not in rows


def test_an_html_page_is_not_parsed_as_the_end_of_day_file():
    from datetime import date

    provider = NseBhavcopyProvider()
    rows = provider._parse("<!doctype html><html>Not found</html>", date(2026, 9, 25))
    assert rows == {}
    assert provider.health().last_error


def test_an_end_of_day_quote_carries_the_delayed_flag():
    from datetime import date

    provider = NseBhavcopyProvider()
    rows = provider._parse(BHAVCOPY_CSV, date(2026, 9, 25))
    quote = rows["RELIANCE"].to_quote(provider.name, now_utc())

    assert quote.delayed is True
    assert quote.staleness_note(stale_after_seconds=120).startswith("DELAYED")


# --------------------------------------------------------------------------- #
# the broker provider
# --------------------------------------------------------------------------- #

def test_the_broker_is_unconfigured_without_both_credentials():
    """A key alone is not enough, and neither is a token alone."""
    assert not BrokerProvider({}).is_configured()
    assert not BrokerProvider({"api_key": "k"}).is_configured()
    assert not BrokerProvider({"access_token": "t"}).is_configured()
    assert BrokerProvider({"api_key": "k", "access_token": "t"}).is_configured()


def test_an_unconfigured_broker_says_what_to_do():
    health = BrokerProvider({}).health()
    assert health.configured is False
    assert "BROKER_API_KEY" in health.action_required
    assert "DELAYED" in health.action_required


def test_the_broker_never_sends_a_password():
    """Only the key and the token are ever transmitted."""
    provider = BrokerProvider({"api_key": "key123", "access_token": "tok456"})
    headers = provider._headers()
    joined = " ".join(f"{k}:{v}" for k, v in headers.items()).lower()

    assert "key123" in joined and "tok456" in joined
    assert "password" not in joined
    assert "secret" not in joined


def test_requesting_quotes_without_credentials_raises_rather_than_guessing():
    with pytest.raises(ProviderNotConfigured):
        BrokerProvider({})._headers()


def test_a_broker_quote_payload_maps_onto_a_quote():
    provider = BrokerProvider({"api_key": "k", "access_token": "t"})
    payload = json.loads(BROKER_QUOTE)["data"]["NSE:RELIANCE"]
    quote = provider._parse_quote("RELIANCE", payload)

    assert quote is not None
    assert quote.delayed is False
    assert quote.last_price == 1250.5
    assert quote.prev_close == 1226.0
    assert quote.open == 1230.0
    assert quote.volume == 9000000
    assert quote.upper_circuit == 1348.6
    assert quote.bid == 1250.4 and quote.ask == 1250.6
    assert quote.as_of.astimezone(IST).strftime("%H:%M") == "11:30"


def test_a_payload_with_no_last_price_is_skipped_not_zeroed():
    provider = BrokerProvider({"api_key": "k", "access_token": "t"})
    payload = json.loads(BROKER_QUOTE)["data"]["NSE:BROKEN"]
    assert provider._parse_quote("BROKEN", payload) is None


def test_a_bare_symbol_gets_the_exchange_prefix():
    provider = BrokerProvider({"api_key": "k", "access_token": "t"})
    assert provider.instrument("RELIANCE") == "NSE:RELIANCE"
    assert provider.instrument("BSE:500325") == "BSE:500325"


def test_price_bands_are_derived_from_the_circuit_limits():
    """A stock in a 10% band cannot reach +12%, so the band must be known."""
    provider = BrokerProvider({"api_key": "k", "access_token": "t"})
    payload = json.loads(BROKER_QUOTE)["data"]["NSE:RELIANCE"]
    quote = provider._parse_quote("RELIANCE", payload)
    band = (quote.upper_circuit - quote.prev_close) / quote.prev_close * 100
    assert band == pytest.approx(10.0, abs=0.6)


# --------------------------------------------------------------------------- #
# the manager
# --------------------------------------------------------------------------- #

class FakeProvider(MarketDataProvider):
    """A controllable provider, for the manager's selection logic."""

    def __init__(self, name, *, configured=True, delayed=False, serves=None, cap=None, fail=None):
        super().__init__({})
        self.name = name
        self._configured = configured
        self._delayed = delayed
        self._serves = serves or []
        self._cap = cap
        self._fail = fail
        self.requested: list[str] = []

    @property
    def capabilities(self):
        return ProviderCapabilities(
            delay_seconds=3600 if self._delayed else 0,
            max_streaming_symbols=self._cap,
            supports_intraday=True,
        )

    def is_configured(self):
        return self._configured

    async def get_quotes(self, symbols):
        self.requested = list(symbols)
        if self._fail:
            raise self._fail
        return {
            symbol: Quote(
                symbol=symbol, last_price=100.0, as_of=now_utc(),
                provider=self.name, delayed=self._delayed,
            )
            for symbol in symbols
            if symbol in self._serves
        }

    async def get_intraday(self, symbol, start, end, *, interval_seconds=60):
        return []


def test_the_manager_prefers_the_first_configured_provider(settings):
    live = FakeProvider("live", serves=["A"])
    delayed = FakeProvider("eod", delayed=True, serves=["A"])
    manager = MarketDataManager(settings, providers=[live, delayed])

    assert manager.active() is live
    assert manager.has_live_prices
    assert manager.live_provider() is live


def test_an_unconfigured_provider_is_skipped(settings):
    broker = FakeProvider("broker", configured=False)
    delayed = FakeProvider("eod", delayed=True, serves=["A"])
    manager = MarketDataManager(settings, providers=[broker, delayed])

    assert manager.active() is delayed
    assert not manager.has_live_prices


def test_the_status_says_plainly_when_there_are_no_live_prices(settings):
    broker = FakeProvider("broker", configured=False)
    delayed = FakeProvider("eod", delayed=True, serves=["A"])
    status = MarketDataManager(settings, providers=[broker, delayed]).status()

    assert status["has_live_prices"] is False
    assert "NO LIVE PRICES" in status["summary"]
    assert status["delayed"] is True
    # The reason there is no free live route is stated, not implied.
    assert "robots.txt" in status["why_no_free_live_feed"]


def test_the_status_says_when_nothing_is_configured(settings):
    status = MarketDataManager(
        settings, providers=[FakeProvider("broker", configured=False)]
    ).status()
    assert "NO MARKET DATA" in status["summary"]


@pytest.mark.asyncio
async def test_symbols_nobody_served_are_reported_missing(settings):
    provider = FakeProvider("eod", delayed=True, serves=["A", "B"])
    manager = MarketDataManager(settings, providers=[provider])

    result = await manager.get_quotes(["A", "B", "C"])
    assert set(result.quotes) == {"A", "B"}
    assert result.missing == ["C"]
    assert result.delayed is True


@pytest.mark.asyncio
async def test_the_watchlist_is_never_trimmed_to_fit_a_cap(settings):
    """Spec section 7: watchlist stocks are always included."""
    provider = FakeProvider("capped", serves=["W1", "W2", "X1"], cap=3)
    manager = MarketDataManager(settings, providers=[provider])

    result = await manager.get_quotes(
        ["X1", "X2", "X3", "X4"], must_include=["W1", "W2"]
    )
    assert "W1" in provider.requested and "W2" in provider.requested
    assert len(provider.requested) == 3
    assert result.trimmed


@pytest.mark.asyncio
async def test_a_failing_provider_falls_through_to_the_next(settings):
    broken = FakeProvider("broken", serves=["A"], fail=RuntimeError("boom"))
    working = FakeProvider("eod", delayed=True, serves=["A"])
    manager = MarketDataManager(settings, providers=[broken, working])

    result = await manager.get_quotes(["A"])
    assert result.provider == "eod"
    assert any("broken" in error for error in result.errors)


@pytest.mark.asyncio
async def test_a_rejected_token_is_surfaced_not_swallowed(settings):
    broker = FakeProvider("broker", serves=["A"], fail=ProviderNotConfigured(TOKEN_ACTION))
    delayed = FakeProvider("eod", delayed=True, serves=["A"])
    manager = MarketDataManager(settings, providers=[broker, delayed])

    result = await manager.get_quotes(["A"])
    assert result.provider == "eod"
    assert any("token" in error.lower() for error in result.errors)


@pytest.mark.asyncio
async def test_a_working_live_source_is_asked_first_and_named(settings):
    """Dhan's expired token must not make Upstox's live prices look like a problem."""
    dhan = FakeProvider("dhan", serves=["A"])
    dhan._note_failure("Dhan rejected the access token")
    upstox = FakeProvider("upstox", serves=["A"])
    eod = FakeProvider("eod", delayed=True, serves=["A"])
    manager = MarketDataManager(settings, providers=[dhan, upstox, eod])
    assert manager.status()["summary"] == "live prices from upstox"
    assert [p.name for p in manager._in_order()] == ["upstox", "dhan", "eod"]
    result = await manager.get_quotes(["A"])
    assert result.provider == "upstox" and not result.errors

    # A live source that gives nothing before another live one answers: a note, not an error.
    empty = FakeProvider("dhan", serves=[])
    manager = MarketDataManager(settings, providers=[empty, upstox, eod])
    result = await manager.get_quotes(["A"])
    assert result.provider == "upstox" and result.errors == []
    assert result.notes == ["dhan: returned no quotes - upstox answered instead"]


# --------------------------------------------------------------------------- #
# daily quotes and baselines
# --------------------------------------------------------------------------- #

@pytest.fixture
def security(db):
    repo = SecurityRepository(db)
    security_id, _, _ = repo.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE",
        company_name="Reliance Industries Limited",
    )
    return security_id


def test_a_volume_baseline_needs_enough_days(db, security):
    """"3x normal volume" judged from two days is not a judgement."""
    repo = DailyQuoteRepository(db)
    for day in range(1, 4):
        repo.store(
            security_id=security, trading_date=f"2026-09-0{day}", volume=1_000_000
        )

    average, used = repo.average_volume(security)
    assert average is None
    assert used == 3

    for day in range(4, 9):
        repo.store(
            security_id=security, trading_date=f"2026-09-0{day}", volume=1_000_000
        )
    average, used = repo.average_volume(security)
    assert average == pytest.approx(1_000_000)
    assert used >= MIN_BASELINE_DAYS


def test_volatility_needs_enough_returns(db, security):
    """Same principle as the volume baseline: two days is not a measurement.

    The live tab shows this as a column, so a figure produced from one or two
    sessions would look exactly like a real one.
    """
    repo = DailyQuoteRepository(db)
    for day in range(1, 4):
        repo.store(
            security_id=security, trading_date=f"2026-09-0{day}",
            close=100.0 + day, volume=1_000_000,
        )

    volatility, used = repo.realised_volatility(security)
    assert volatility is None
    # Three closes give two returns.
    assert used == 2

    for day in range(4, 10):
        repo.store(
            security_id=security, trading_date=f"2026-09-0{day}",
            close=100.0 + day, volume=1_000_000,
        )
    volatility, used = repo.realised_volatility(security)
    assert volatility is not None
    assert used >= MIN_BASELINE_DAYS


def test_a_flat_series_has_no_volatility(db, security):
    """An unchanged close every day is zero volatility, not a missing one."""
    repo = DailyQuoteRepository(db)
    for day in range(1, 10):
        repo.store(
            security_id=security, trading_date=f"2026-09-0{day}",
            close=250.0, volume=1_000_000,
        )
    volatility, _ = repo.realised_volatility(security)
    assert volatility == pytest.approx(0.0)


def test_volatility_is_larger_for_the_more_volatile_series(db, registry):
    """The number has to actually track how much the price moved."""
    from backend.database.repositories.securities import SecurityRepository

    securities = SecurityRepository(db)
    calm, _, _ = securities.upsert_from_exchange(
        isin="INE111C01011", nse_symbol="CALM", company_name="Calm Limited",
    )
    wild, _, _ = securities.upsert_from_exchange(
        isin="INE111W01011", nse_symbol="WILD", company_name="Wild Limited",
    )

    repo = DailyQuoteRepository(db)
    for day in range(1, 10):
        # Calm: +/-0.5%. Wild: +/-8%, off the same base.
        repo.store(
            security_id=calm, trading_date=f"2026-09-0{day}",
            close=100.0 + (0.5 if day % 2 else -0.5), volume=1_000_000,
        )
        repo.store(
            security_id=wild, trading_date=f"2026-09-0{day}",
            close=100.0 + (8.0 if day % 2 else -8.0), volume=1_000_000,
        )

    calm_vol, _ = repo.realised_volatility(calm)
    wild_vol, _ = repo.realised_volatility(wild)
    assert calm_vol is not None and wild_vol is not None
    assert wild_vol > calm_vol


def test_refreshing_baselines_reports_what_it_could_not_compute(db, security):
    repo = DailyQuoteRepository(db)
    for day in range(1, 8):
        repo.store(
            security_id=security, trading_date=f"2026-09-0{day}", volume=1_000_000
        )
    result = repo.refresh_volume_baselines("2026-09-07")
    assert result["updated"] == 1

    other = SecurityRepository(db).upsert_from_exchange(
        isin="INE999X01011", nse_symbol="NEWCO", company_name="New Co Limited"
    )[0]
    repo.store(security_id=other, trading_date="2026-09-08", volume=5_000)
    result = repo.refresh_volume_baselines("2026-09-08")
    assert result["too_few_days"] == 1


def test_a_later_load_does_not_erase_what_it_does_not_know(db, security):
    """The broker knows the circuit limits; the end-of-day file does not."""
    repo = DailyQuoteRepository(db)
    repo.store(
        security_id=security, trading_date="2026-09-25",
        close=1226.0, upper_circuit=1348.6, price_band_pct=10.0, provider="broker",
    )
    repo.store(
        security_id=security, trading_date="2026-09-25",
        close=1226.0, provider="nse_bhavcopy",
    )
    row = repo.for_day(security, "2026-09-25")
    assert row["upper_circuit"] == 1348.6
    assert row["price_band_pct"] == 10.0


# --------------------------------------------------------------------------- #
# alerts
# --------------------------------------------------------------------------- #

class RecordingChannel(AlertChannel):
    name = "recording"

    def __init__(self, *, configured=True, fail=False):
        super().__init__({})
        self._configured = configured
        self._fail = fail
        self.sent: list[Notification] = []

    def is_configured(self):
        return self._configured

    async def send(self, notification):
        if self._fail:
            return DeliveryResult(channel=self.name, status="failed", error="nope")
        self.sent.append(notification)
        return DeliveryResult(channel=self.name, status="sent")


def note(**kwargs) -> Notification:
    base = {"title": "MOVEMENT: ABC +7.2%", "body": "vs prev close: +7.20%"}
    base.update(kwargs)
    return Notification(**base)


@pytest.mark.asyncio
async def test_a_watched_stock_always_alerts(db, settings):
    """Spec section 17: regardless of importance score."""
    channel = RecordingChannel()
    dispatcher = AlertDispatcher(db, settings, channels=[channel])

    result = await dispatcher.send(note(), importance=1.0, on_watchlist=True)
    assert result.delivered
    assert channel.sent


@pytest.mark.asyncio
async def test_a_low_importance_item_is_suppressed_with_its_reason(db, settings):
    channel = RecordingChannel()
    dispatcher = AlertDispatcher(db, settings, channels=[channel])

    result = await dispatcher.send(note(), importance=1.0, on_watchlist=False)
    assert not result.delivered
    assert "below the alert threshold" in result.suppressed_reason
    # Recorded, not dropped: "why did I not get an alert" has an answer.
    rows = AlertRepository(db).recent()
    assert rows and rows[0]["status"] == "suppressed"
    assert rows[0]["error"]


@pytest.mark.asyncio
async def test_a_failing_channel_does_not_stop_the_others(db, settings):
    broken = RecordingChannel(fail=True)
    working = RecordingChannel()
    working.name = "working"
    dispatcher = AlertDispatcher(db, settings, channels=[broken, working])

    result = await dispatcher.send(note(), on_watchlist=True)
    assert "working" in result.sent
    assert "recording" in result.failed


@pytest.mark.asyncio
async def test_quiet_hours_do_not_silence_a_watched_stock(db, settings):
    settings.alerts.quiet_hours.enabled = True
    settings.alerts.quiet_hours.start = "00:00"
    settings.alerts.quiet_hours.end = "23:59"
    channel = RecordingChannel()
    dispatcher = AlertDispatcher(db, settings, channels=[channel])

    quiet = await dispatcher.send(note(), importance=100.0, on_watchlist=False)
    assert not quiet.delivered
    assert "quiet hours" in quiet.suppressed_reason

    watched = await dispatcher.send(note(), importance=1.0, on_watchlist=True)
    assert watched.delivered


@pytest.mark.asyncio
async def test_alerts_disabled_in_config_suppresses_everything(db, settings):
    settings.alerts.enabled = False
    dispatcher = AlertDispatcher(db, settings, channels=[RecordingChannel()])

    result = await dispatcher.send(note(), on_watchlist=True)
    assert not result.delivered
    assert "disabled" in result.suppressed_reason


@pytest.mark.asyncio
async def test_the_console_channel_always_works(db, settings):
    """It is the safety net, so it must need no configuration."""
    channel = ConsoleChannel()
    assert channel.is_configured()
    assert channel.unavailable_reason() is None
    result = await channel.send(note())
    assert result.status == "sent"


def test_an_unconfigured_channel_says_what_is_missing(settings):
    from backend.alerts.channels import EmailChannel, TelegramChannel

    telegram = TelegramChannel({})
    assert not telegram.is_configured()
    assert "TELEGRAM_BOT_TOKEN" in telegram.unavailable_reason()

    email = EmailChannel({})
    assert not email.is_configured()
    # The rule that matters: never an account password.
    assert "app-specific password" in email.unavailable_reason()


def test_a_movement_alert_tags_a_nifty500_stock(db, settings):
    from backend.movement_scanner.runner import ScanRunner
    from backend.movement_scanner.scanner import Trigger

    def trigger(security_id, symbol):
        at = datetime(2026, 10, 6, 10, 15)
        return Trigger(security_id=security_id, symbol=symbol, trigger_type="price", direction="up",
                       reference_type="rolling_low", window_minutes=15, threshold_pct=3.0, start_time=at,
                       trigger_time=at, price_start=100.0, price_trigger=103.5, change_pct=3.5)

    runner = ScanRunner(db, settings)
    runner._nifty500 = {7}                         # set from the scanned rows each tick
    tagged = runner._notification(trigger(7, "ABC"), alert_id=1)
    plain = runner._notification(trigger(8, "XYZ"), alert_id=2)
    assert tagged.title.startswith("MOVEMENT: ABC") and tagged.title.endswith(" [Nifty 500]")
    assert "Nifty 500" not in plain.title
