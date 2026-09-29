"""Market-data provider abstraction (spec section 19).

The application depends on :class:`MarketDataProvider`, never on a specific
feed, because free Indian market data comes with delays, rate limits, patchy
BSE coverage and streaming symbol caps - and the provider will change.

Two rules the interface enforces:

* **Limitations are reported, never papered over.** Every quote carries its
  provider and whether it is delayed; a provider that cannot serve a symbol
  says so instead of returning a plausible number.
* **Watchlist symbols always get priority** when a provider caps how many
  symbols can stream at once (see :meth:`MarketDataProvider.prioritise`).
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from backend.utils.timeutils import TimeWindow, now_utc, to_db


class MarketDataError(RuntimeError):
    """A market-data request failed."""


class ProviderNotConfigured(MarketDataError):
    """The provider needs credentials or a token the user has not supplied.

    Raised rather than falling back silently, so the dashboard can tell the
    user exactly what to set up (e.g. the daily broker token refresh).
    """


@dataclass(slots=True)
class Quote:
    """A point-in-time quote.

    ``delayed`` and ``as_of`` are not optional extras: the dashboard labels
    delayed feeds and shows a stale-data warning from them.
    """

    symbol: str
    last_price: float | None
    as_of: datetime
    provider: str
    delayed: bool = False

    prev_close: float | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: int | None = None
    average_price: float | None = None
    bid: float | None = None
    ask: float | None = None

    #: Circuit limits, when the provider reports them.
    upper_circuit: float | None = None
    lower_circuit: float | None = None

    isin: str | None = None
    exchange: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def change_from_prev_close_pct(self) -> float | None:
        if self.last_price is None or not self.prev_close:
            return None
        return (self.last_price - self.prev_close) / self.prev_close * 100

    @property
    def change_from_open_pct(self) -> float | None:
        if self.last_price is None or not self.open:
            return None
        return (self.last_price - self.open) / self.open * 100

    @property
    def distance_to_upper_circuit_pct(self) -> float | None:
        if self.last_price is None or not self.upper_circuit:
            return None
        return (self.upper_circuit - self.last_price) / self.upper_circuit * 100

    @property
    def distance_to_lower_circuit_pct(self) -> float | None:
        if self.last_price is None or not self.lower_circuit:
            return None
        return (self.last_price - self.lower_circuit) / self.lower_circuit * 100

    def is_stale(self, *, stale_after_seconds: int, now: datetime | None = None) -> bool:
        return ((now or now_utc()) - self.as_of).total_seconds() > stale_after_seconds

    def staleness_note(self, *, stale_after_seconds: int) -> str | None:
        """Warning text for the dashboard, or ``None`` when the quote is fresh."""
        age = int((now_utc() - self.as_of).total_seconds())
        if self.delayed:
            return f"DELAYED feed ({self.provider}), quote {age}s old"
        if age > stale_after_seconds:
            return f"STALE: last update {age}s ago from {self.provider}"
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "last_price": self.last_price,
            "as_of": to_db(self.as_of),
            "provider": self.provider,
            "delayed": self.delayed,
            "prev_close": self.prev_close,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "volume": self.volume,
            "change_from_prev_close_pct": self.change_from_prev_close_pct,
            "change_from_open_pct": self.change_from_open_pct,
            "upper_circuit": self.upper_circuit,
            "lower_circuit": self.lower_circuit,
        }


@dataclass(slots=True)
class Bar:
    """One OHLCV bar."""

    symbol: str
    ts: datetime
    interval_seconds: int
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: int | None
    provider: str
    delayed: bool = False
    vwap: float | None = None


@dataclass(slots=True)
class ProviderCapabilities:
    """What a provider can actually do, so callers never assume.

    ``max_streaming_symbols`` is the reason the scan universe is configurable
    and the watchlist gets priority: free feeds cap concurrent subscriptions.
    """

    supports_quotes: bool = True
    supports_intraday: bool = False
    supports_streaming: bool = False
    supports_historical_daily: bool = False
    #: ``None`` means no known cap.
    max_streaming_symbols: int | None = None
    #: Typical delay in seconds; 0 for a real-time feed.
    delay_seconds: int = 0
    covers_nse: bool = True
    covers_bse: bool = False
    #: Free-text notes shown on the dashboard's data-source panel.
    limitations: list[str] = field(default_factory=list)

    @property
    def is_delayed(self) -> bool:
        return self.delay_seconds > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "supports_quotes": self.supports_quotes,
            "supports_intraday": self.supports_intraday,
            "supports_streaming": self.supports_streaming,
            "supports_historical_daily": self.supports_historical_daily,
            "max_streaming_symbols": self.max_streaming_symbols,
            "delay_seconds": self.delay_seconds,
            "is_delayed": self.is_delayed,
            "covers_nse": self.covers_nse,
            "covers_bse": self.covers_bse,
            "limitations": self.limitations,
        }


@dataclass(slots=True)
class ProviderHealth:
    """Current state of a provider, for the dashboard."""

    name: str
    configured: bool
    available: bool
    delayed: bool
    last_success_at: datetime | None = None
    last_error: str | None = None
    #: What the user must do, when the provider needs attention (e.g. "broker
    #: access token expired - re-run the daily login").
    action_required: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "configured": self.configured,
            "available": self.available,
            "delayed": self.delayed,
            "last_success_at": to_db(self.last_success_at),
            "last_error": self.last_error,
            "action_required": self.action_required,
        }


class MarketDataProvider(abc.ABC):
    """Interface every market-data source implements.

    The concrete providers arrive in Phase 6:

    * a broker adapter using the API the user's own trading account gives them
      free access to (the user completes the broker's login themselves; the
      system only reads the resulting token from ``.env``), and
    * a clearly-labelled DELAYED polled fallback.
    """

    #: Short identifier used in config ``market_data.provider_priority``.
    name: str = "unnamed"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self._last_success_at: datetime | None = None
        self._last_error: str | None = None

    # --- capability / health ---------------------------------------------

    @property
    @abc.abstractmethod
    def capabilities(self) -> ProviderCapabilities: ...

    @property
    def is_delayed(self) -> bool:
        return self.capabilities.is_delayed

    @abc.abstractmethod
    def is_configured(self) -> bool:
        """Are the credentials/tokens this provider needs present?"""

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            name=self.name,
            configured=self.is_configured(),
            available=self.is_configured() and self._last_error is None,
            delayed=self.is_delayed,
            last_success_at=self._last_success_at,
            last_error=self._last_error,
        )

    def _note_success(self) -> None:
        self._last_success_at = now_utc()
        self._last_error = None

    def _note_failure(self, error: str) -> None:
        self._last_error = error

    # --- data -------------------------------------------------------------

    @abc.abstractmethod
    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Quotes for several symbols.

        Symbols the provider cannot serve are **omitted** from the result
        rather than returned with invented values. The caller logs the
        difference as missing market data.
        """

    async def get_quote(self, symbol: str) -> Quote | None:
        """One quote, or ``None`` when the provider cannot serve it."""
        quotes = await self.get_quotes([symbol])
        return quotes.get(symbol)

    @abc.abstractmethod
    async def get_intraday(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        interval_seconds: int = 60,
    ) -> list[Bar]:
        """Intraday bars for ``[start, end]``. Empty list when unsupported."""

    async def get_volume(self, symbol: str) -> int | None:
        """Cumulative traded volume for the day, when available."""
        quote = await self.get_quote(symbol)
        return quote.volume if quote else None

    async def get_daily(self, symbol: str, start: date, end: date) -> list[Bar]:
        """Daily bars. Default: unsupported."""
        return []

    async def get_price_bands(self, symbols: list[str]) -> dict[str, float]:
        """Current price band percentage per symbol, when the provider knows it.

        Needed because a stock in a 5% band cannot reach +7% at all, so the
        movement scanner must scale or skip thresholds that exceed the band.
        """
        return {}

    # --- lifecycle --------------------------------------------------------

    async def open(self) -> None:
        """Establish sessions/connections. Default: nothing to do."""

    async def close(self) -> None:
        """Release connections. Default: nothing to do."""

    async def __aenter__(self) -> "MarketDataProvider":
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    # --- helpers ----------------------------------------------------------

    def prioritise(self, symbols: list[str], must_include: list[str]) -> list[str]:
        """Trim ``symbols`` to the provider's cap, keeping ``must_include``.

        ``must_include`` is the Hot Stocks watchlist. Watched stocks are never
        dropped to fit a symbol limit; other symbols are trimmed instead, and
        the caller reports which ones are not covered.
        """
        cap = self.capabilities.max_streaming_symbols
        pinned = [s for s in dict.fromkeys(must_include) if s]
        rest = [s for s in dict.fromkeys(symbols) if s and s not in set(pinned)]
        if cap is None or cap <= 0:
            return pinned + rest
        if len(pinned) >= cap:
            # Even the watchlist exceeds the cap: keep the watchlist and let
            # the caller report the shortfall rather than silently truncating
            # something the user asked to watch.
            return pinned
        return pinned + rest[: cap - len(pinned)]

    def coverage_report(self, requested: list[str], served: list[str]) -> dict[str, Any]:
        """Which requested symbols the provider actually covered."""
        served_set = set(served)
        missing = [s for s in requested if s not in served_set]
        return {
            "provider": self.name,
            "requested": len(requested),
            "served": len(served_set),
            "missing": missing,
            "delayed": self.is_delayed,
            "max_streaming_symbols": self.capabilities.max_streaming_symbols,
        }

    def window_for_lookback(self, minutes: int, *, end: datetime | None = None) -> TimeWindow:
        finish = end or now_utc()
        return TimeWindow(finish - timedelta(minutes=minutes), finish)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} {self.name} delayed={self.is_delayed}>"


__all__ = [
    "MarketDataError",
    "ProviderNotConfigured",
    "Quote",
    "Bar",
    "ProviderCapabilities",
    "ProviderHealth",
    "MarketDataProvider",
]
