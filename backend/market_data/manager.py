"""Picks a market-data provider and reports what is actually available.

Order comes from ``market_data.provider_priority`` in config. The first
provider that is configured and has not most recently failed wins.

The point of this class is the honesty at its edges:

* **If there is no live feed, that is stated.** With no broker token the only
  provider left is NSE's end-of-day file, so quotes are yesterday's close and
  every one of them is labelled DELAYED. :meth:`status` says so in words the
  dashboard can show, rather than letting a stale number look live.
* **Symbols nobody served are reported missing**, never filled in.
* **Watchlist symbols are never trimmed** to fit a provider's streaming cap;
  other symbols are dropped first and the shortfall is reported.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from backend.config.settings import Settings
from backend.market_data.base import (
    Bar,
    MarketDataProvider,
    ProviderNotConfigured,
    Quote,
)
from backend.market_data.providers.bhavcopy import NseBhavcopyProvider
from backend.market_data.providers.broker import BrokerProvider
from backend.market_data.providers.dhan import DhanProvider
from backend.market_data.providers.upstox import UpstoxProvider
from backend.sources.http import HttpFetcher
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc

logger = get_logger(__name__)

#: Provider name in config -> factory. ``delayed_fallback`` is an alias for the
#: NSE end-of-day file, which is the only free route that does not require
#: bypassing a robots.txt or an anti-bot check.
PROVIDER_FACTORIES: dict[str, Any] = {
    "dhan": DhanProvider,
    "upstox": UpstoxProvider,
    "broker": BrokerProvider,
    "nse_bhavcopy": NseBhavcopyProvider,
    "delayed_fallback": NseBhavcopyProvider,
}


@dataclass(slots=True)
class QuoteResult:
    """Quotes plus what could not be served, and by whom."""

    quotes: dict[str, Quote] = field(default_factory=dict)
    provider: str | None = None
    delayed: bool = True
    missing: list[str] = field(default_factory=list)
    trimmed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: Sources that gave nothing before another one answered - said, but not a problem.
    notes: list[str] = field(default_factory=list)
    as_of: datetime | None = None

    @property
    def ok(self) -> bool:
        return bool(self.quotes)

    def to_dict(self) -> dict[str, Any]:
        from backend.utils.timeutils import to_db

        return {
            "provider": self.provider,
            "delayed": self.delayed,
            "served": len(self.quotes),
            "missing": self.missing,
            "trimmed": self.trimmed,
            "errors": self.errors,
            "notes": self.notes,
            "as_of": to_db(self.as_of) if self.as_of else None,
        }


class MarketDataManager:
    """The single way the rest of the system asks for prices."""

    def __init__(
        self,
        settings: Settings,
        *,
        providers: list[MarketDataProvider] | None = None,
        fetcher: HttpFetcher | None = None,
    ) -> None:
        self.settings = settings
        self.fetcher = fetcher
        self._providers = providers if providers is not None else self._build(settings)

    def _build(self, settings: Settings) -> list[MarketDataProvider]:
        built: list[MarketDataProvider] = []
        for name in settings.market_data.provider_priority:
            factory = PROVIDER_FACTORIES.get(name)
            if factory is None:
                logger.error(
                    "unknown market-data provider %r in provider_priority; "
                    "known providers are %s",
                    name, ", ".join(sorted(PROVIDER_FACTORIES)),
                )
                continue
            if factory is BrokerProvider:
                built.append(BrokerProvider.from_settings(settings, fetcher=self.fetcher))
            else:
                built.append(factory({"fetcher": self.fetcher}))
        if not built:
            # Never leave the system with no provider at all: the end-of-day
            # file needs no credentials and is always better than nothing.
            built.append(NseBhavcopyProvider({"fetcher": self.fetcher}))
        return built

    # --- selection ----------------------------------------------------------

    @property
    def providers(self) -> list[MarketDataProvider]:
        return list(self._providers)

    def active(self) -> MarketDataProvider | None:
        """The first configured provider that has not just failed."""
        for provider in self._providers:
            if not provider.is_configured():
                continue
            health = provider.health()
            if health.available:
                return provider
        # Everything configured has failed recently; fall back to whatever is
        # configured at all rather than returning nothing.
        for provider in self._providers:
            if provider.is_configured():
                return provider
        return None

    def live_provider(self) -> MarketDataProvider | None:
        """The first configured real-time provider that is working - or, when none is, the
        first configured real-time one (a Dhan token that just expired still names Dhan)."""
        live = [p for p in self._providers if p.is_configured() and not p.is_delayed]
        return next((p for p in live if p.health().available), live[0] if live else None)

    def _in_order(self) -> list[MarketDataProvider]:
        """The configured providers to ask, in order: working real-time ones, then real-time
        ones that just failed (still before end-of-day data), then the delayed ones."""
        configured = [p for p in self._providers if p.is_configured()]
        live = [p for p in configured if not p.is_delayed]
        delayed = [p for p in configured if p.is_delayed]
        working = [p for p in live if p.health().available]
        return working + [p for p in live if p not in working] + delayed

    @property
    def has_live_prices(self) -> bool:
        return self.live_provider() is not None

    # --- status -------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """What the dashboard shows on its data-source panel."""
        active = self.active()
        live = self.live_provider()

        if live is not None:
            summary = f"live prices from {live.name}"
            action = None
        elif active is not None:
            summary = (
                f"NO LIVE PRICES - showing {active.name}, which is "
                "end-of-day data labelled DELAYED"
            )
            action = next(
                (
                    p.health().action_required
                    for p in self._providers
                    if not p.is_delayed and p.health().action_required
                ),
                None,
            )
        else:
            summary = "NO MARKET DATA - no provider is configured"
            action = "configure a broker API key and access token in .env"

        return {
            "summary": summary,
            "has_live_prices": live is not None,
            "active_provider": active.name if active else None,
            "delayed": bool(active.is_delayed) if active else True,
            "action_required": action,
            "stale_after_seconds": self.settings.market_data.stale_after_seconds,
            "providers": [
                {
                    **provider.health().to_dict(),
                    "capabilities": provider.capabilities.to_dict(),
                }
                for provider in self._providers
            ],
            # Stated plainly, because it explains why there is no free live feed.
            "why_no_free_live_feed": (
                "Live quotes come from a broker API your own trading account "
                "gives you free access to. Public exchange websites are not "
                "sanctioned live feeds, and every candidate free quote API "
                "(Yahoo, Stooq, Alpha Vantage) either disallows automated "
                "access in robots.txt or answers with an anti-bot check - none "
                "of which this system bypasses."
            ),
        }

    # --- data ---------------------------------------------------------------

    async def get_quotes(
        self, symbols: list[str], *, must_include: list[str] | None = None
    ) -> QuoteResult:
        """Quotes for ``symbols``, trying each provider in priority order.

        ``must_include`` is the Hot Stocks watchlist: those symbols are never
        trimmed to fit a provider's cap.
        """
        wanted = [s.strip().upper() for s in dict.fromkeys(symbols) if s and s.strip()]
        pinned = [s.strip().upper() for s in dict.fromkeys(must_include or []) if s and s.strip()]
        result = QuoteResult(missing=list(wanted))
        if not wanted and not pinned:
            return result

        for provider in self._in_order():
            requested = provider.prioritise(wanted, pinned)
            trimmed = [s for s in wanted + pinned if s not in set(requested)]

            try:
                quotes = await provider.get_quotes(requested)
            except ProviderNotConfigured as exc:
                # A rejected token is worth surfacing, not swallowing.
                result.errors.append(f"{provider.name}: {exc}")
                logger.warning("%s cannot serve quotes: %s", provider.name, exc)
                continue
            except Exception as exc:
                result.errors.append(f"{provider.name}: {type(exc).__name__}: {exc}")
                logger.warning("%s quote request failed: %s", provider.name, exc)
                continue

            if not quotes:
                result.errors.append(f"{provider.name}: returned no quotes")
                continue

            # Another live source answered: what the earlier ones said is a note, not an error.
            # (Falling back to end-of-day data is a problem, and stays an error.)
            if not provider.is_delayed:
                result.notes = [f"{error} - {provider.name} answered instead" for error in result.errors]
                result.errors = []
            result.quotes = quotes
            result.provider = provider.name
            result.delayed = provider.is_delayed
            result.trimmed = sorted(set(trimmed))
            result.missing = sorted(set(requested) - set(quotes))
            result.as_of = max((q.as_of for q in quotes.values()), default=now_utc())
            if result.missing:
                logger.info(
                    "%s served %d of %d symbols; %d not covered",
                    provider.name, len(quotes), len(requested), len(result.missing),
                )
            return result

        result.missing = sorted(set(wanted) | set(pinned))
        if not result.errors:
            result.errors.append("no market-data provider is configured")
        return result

    async def get_intraday(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        interval_seconds: int = 60,
    ) -> list[Bar]:
        for provider in self._providers:
            if not provider.is_configured() or not provider.capabilities.supports_intraday:
                continue
            try:
                bars = await provider.get_intraday(
                    symbol, start, end, interval_seconds=interval_seconds
                )
            except Exception as exc:
                logger.warning("%s intraday request failed: %s", provider.name, exc)
                continue
            if bars:
                return bars
        return []

    async def get_daily(self, symbol: str, start: date, end: date) -> list[Bar]:
        for provider in self._providers:
            if not provider.is_configured():
                continue
            if not provider.capabilities.supports_historical_daily:
                continue
            try:
                bars = await provider.get_daily(symbol, start, end)
            except Exception as exc:
                logger.warning("%s daily request failed: %s", provider.name, exc)
                continue
            if bars:
                return bars
        return []

    def bhavcopy(self) -> NseBhavcopyProvider | None:
        """The end-of-day provider, for the daily-stats loader."""
        for provider in self._providers:
            if isinstance(provider, NseBhavcopyProvider):
                return provider
        return None

    async def close(self) -> None:
        for provider in self._providers:
            try:
                await provider.close()
            except Exception as exc:  # pragma: no cover
                logger.debug("closing %s failed: %s", provider.name, exc)


__all__ = ["MarketDataManager", "QuoteResult", "PROVIDER_FACTORIES"]
