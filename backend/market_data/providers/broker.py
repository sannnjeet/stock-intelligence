"""Broker REST adapter for live quotes (spec section 19).

This is the spec's intended route to live data: several Indian brokers give
their own account holders free REST market data, which is legitimate access
rather than scraping an exchange site.

What this adapter does and does not do:

* **It never sees a password.** The user completes the broker's own login in
  their browser and pastes the resulting API key and access token into
  ``.env``. This reads those two values and nothing else.
* **An expired token is reported, not worked around.** Broker access tokens
  typically expire daily. On a 401/403 the provider marks itself unavailable
  with an ``action_required`` telling the user to re-run the login, so the
  dashboard says why prices stopped rather than showing stale numbers.
* **It is shaped for the Kite Connect API** (``api.kite.trade``), which is the
  most widely available free option, and the request/response mapping is
  isolated in :meth:`_parse_quote` so another broker can be added without
  touching the scanner.

**Not verified against a live broker account.** There are no broker
credentials in this environment, so the request shape, headers and field names
follow the published API documentation and the parsing is covered by tests
against recorded-shape payloads - but nobody has yet run it against a real
token. It reports itself as unconfigured until one is supplied, so nothing
downstream mistakes it for a working feed.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from backend.market_data.base import (
    Bar,
    MarketDataProvider,
    ProviderCapabilities,
    ProviderHealth,
    ProviderNotConfigured,
    Quote,
)
from backend.sources.http import HttpFetcher
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, from_db, now_utc, to_utc

logger = get_logger(__name__)

KITE_BASE = "https://api.kite.trade"

#: Kite streams a few hundred instruments per WebSocket connection. The exact
#: figure is the broker's to change, so it is configurable and used only to
#: decide what to trim - the watchlist is never trimmed.
DEFAULT_MAX_STREAMING_SYMBOLS = 200

#: What the user has to do when the token has expired. Shown on the dashboard.
TOKEN_ACTION = (
    "broker access token rejected - it has probably expired. Re-run your "
    "broker's login to get a new access token and update BROKER_ACCESS_TOKEN "
    "in .env (see the README: Broker API setup and daily token refresh)."
)


class BrokerProvider(MarketDataProvider):
    """Live quotes from the user's own broker account."""

    name = "broker"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.api_key: str | None = self.config.get("api_key")
        self.access_token: str | None = self.config.get("access_token")
        self.broker_name: str = str(self.config.get("broker_name") or "kite")
        self.base_url: str = str(self.config.get("base_url") or KITE_BASE)
        self.max_streaming_symbols: int = int(
            self.config.get("max_streaming_symbols") or DEFAULT_MAX_STREAMING_SYMBOLS
        )
        #: Default exchange prefix for a bare symbol.
        self.exchange: str = str(self.config.get("exchange") or "NSE")
        self.fetcher: HttpFetcher | None = self.config.get("fetcher")
        self._token_rejected = False

    @classmethod
    def from_settings(cls, settings, *, fetcher: HttpFetcher | None = None) -> "BrokerProvider":
        secrets = settings.secrets
        market = settings.market_data
        return cls(
            {
                "api_key": secrets.broker_api_key,
                "access_token": secrets.broker_access_token,
                "broker_name": secrets.broker_name or "kite",
                "max_streaming_symbols": getattr(
                    market, "max_streaming_symbols", DEFAULT_MAX_STREAMING_SYMBOLS
                ),
                "fetcher": fetcher,
            }
        )

    # --- capability / health ------------------------------------------------

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_quotes=True,
            supports_intraday=True,
            supports_streaming=True,
            supports_historical_daily=True,
            max_streaming_symbols=self.max_streaming_symbols,
            # A broker feed is real-time for the account holder.
            delay_seconds=0,
            covers_nse=True,
            covers_bse=True,
            limitations=[
                f"needs your own {self.broker_name} account and a daily access token",
                "the access token expires daily and must be refreshed",
                f"roughly {self.max_streaming_symbols} instruments per streaming "
                "connection, so the scan universe is capped and watchlist stocks "
                "take priority",
                "NOT yet verified against a live broker account in this install",
            ],
        )

    def is_configured(self) -> bool:
        """Both the key and a token are needed; a key alone is not enough."""
        return bool(self.api_key and self.access_token)

    def health(self) -> ProviderHealth:
        base = super().health()
        if not self.is_configured():
            base.action_required = (
                "set BROKER_API_KEY and BROKER_ACCESS_TOKEN in .env to enable "
                "live prices (see the README: Broker API setup and daily token "
                "refresh). Without them there are no live quotes - end-of-day "
                "NSE data is used instead and is labelled DELAYED."
            )
        elif self._token_rejected:
            base.available = False
            base.action_required = TOKEN_ACTION
        return base

    # --- requests -----------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if not self.is_configured():
            raise ProviderNotConfigured(
                "broker API key and access token are not set; no live quotes"
            )
        return {
            "X-Kite-Version": "3",
            # The broker's documented scheme. Only the key and the token are
            # ever sent - there is no password anywhere in this flow.
            "Authorization": f"token {self.api_key}:{self.access_token}",
        }

    def instrument(self, symbol: str) -> str:
        """``RELIANCE`` -> ``NSE:RELIANCE``; an explicit prefix is kept."""
        text = (symbol or "").strip().upper()
        return text if ":" in text else f"{self.exchange}:{text}"

    async def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        fetcher = self.fetcher
        owns = fetcher is None
        if fetcher is None:
            fetcher = HttpFetcher()
        try:
            response = await fetcher.get(
                f"{self.base_url}{path}",
                source_name=self.name,
                params=params,
                headers=self._headers(),
                raw_suffix="json",
                store_raw=False,
            )
        finally:
            if owns:
                await fetcher.close()

        if response.status_code in (401, 403):
            # Do not retry and do not fall back silently: the user has to act.
            self._token_rejected = True
            self._note_failure(TOKEN_ACTION)
            raise ProviderNotConfigured(TOKEN_ACTION)

        import json

        try:
            payload = json.loads(response.text or "{}")
        except ValueError as exc:
            self._note_failure(f"broker returned invalid JSON: {exc}")
            raise

        if payload.get("status") == "error":
            message = str(payload.get("message") or "broker reported an error")
            self._note_failure(message)
            raise RuntimeError(f"broker API error: {message}")

        self._token_rejected = False
        self._note_success()
        return payload.get("data") or {}

    # --- provider interface -------------------------------------------------

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Live quotes. Symbols the broker does not return are omitted."""
        wanted = [s for s in dict.fromkeys(symbols) if s]
        if not wanted:
            return {}

        instruments = [self.instrument(symbol) for symbol in wanted]
        data = await self._get_json("/quote", {"i": instruments})

        out: dict[str, Quote] = {}
        for instrument, payload in (data or {}).items():
            symbol = instrument.split(":", 1)[-1].upper()
            quote = self._parse_quote(symbol, payload)
            if quote is not None:
                out[symbol] = quote
        return out

    def _parse_quote(self, symbol: str, payload: dict[str, Any]) -> Quote | None:
        """Map one broker quote payload onto :class:`Quote`.

        Isolated so another broker can be supported by overriding this alone.
        A payload with no last price is skipped rather than stored as zero.
        """
        if not isinstance(payload, dict):
            return None
        last_price = payload.get("last_price")
        if last_price is None:
            return None

        ohlc = payload.get("ohlc") or {}
        timestamp = _parse_broker_time(payload.get("timestamp")) or now_utc()

        return Quote(
            symbol=symbol,
            last_price=float(last_price),
            as_of=timestamp,
            provider=self.name,
            delayed=False,
            prev_close=_maybe_float(ohlc.get("close")),
            open=_maybe_float(ohlc.get("open")),
            high=_maybe_float(ohlc.get("high")),
            low=_maybe_float(ohlc.get("low")),
            volume=_maybe_int(payload.get("volume") or payload.get("volume_traded")),
            average_price=_maybe_float(payload.get("average_price")),
            bid=_best_depth_price(payload, "buy"),
            ask=_best_depth_price(payload, "sell"),
            upper_circuit=_maybe_float(payload.get("upper_circuit_limit")),
            lower_circuit=_maybe_float(payload.get("lower_circuit_limit")),
            exchange=self.exchange,
            raw={"instrument_token": payload.get("instrument_token")},
        )

    async def get_intraday(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        interval_seconds: int = 60,
    ) -> list[Bar]:
        """Intraday bars from the broker's historical endpoint.

        Needs the instrument token rather than the symbol, which the caller
        supplies through ``instrument_tokens`` in config. Without it this
        returns nothing rather than guessing a token.
        """
        tokens = self.config.get("instrument_tokens") or {}
        token = tokens.get(symbol.strip().upper())
        if not token:
            logger.debug(
                "no instrument token for %s, so no intraday bars from the broker",
                symbol,
            )
            return []

        interval = _kite_interval(interval_seconds)
        data = await self._get_json(
            f"/instruments/historical/{token}/{interval}",
            {
                "from": start.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"),
                "to": end.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"),
            },
        )

        bars: list[Bar] = []
        for candle in (data or {}).get("candles") or []:
            if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                continue
            ts = _parse_broker_time(candle[0])
            if ts is None:
                continue
            bars.append(
                Bar(
                    symbol=symbol.strip().upper(),
                    ts=ts,
                    interval_seconds=interval_seconds,
                    open=_maybe_float(candle[1]),
                    high=_maybe_float(candle[2]),
                    low=_maybe_float(candle[3]),
                    close=_maybe_float(candle[4]),
                    volume=_maybe_int(candle[5]),
                    provider=self.name,
                    delayed=False,
                )
            )
        return bars

    async def get_price_bands(self, symbols: list[str]) -> dict[str, float]:
        """Band percentage derived from the circuit limits the broker reports.

        Computed from the limits rather than assumed: a stock in a 5% band
        cannot reach +7%, and guessing the band would make the scanner wait
        for a move that cannot legally happen.
        """
        quotes = await self.get_quotes(symbols)
        bands: dict[str, float] = {}
        for symbol, quote in quotes.items():
            if quote.prev_close and quote.upper_circuit:
                band = (quote.upper_circuit - quote.prev_close) / quote.prev_close * 100
                # Round to the published band steps.
                for candidate in (2.0, 5.0, 10.0, 20.0):
                    if abs(band - candidate) < 0.6:
                        bands[symbol] = candidate
                        break
        return bands


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _maybe_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _maybe_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _best_depth_price(payload: dict[str, Any], side: str) -> float | None:
    depth = (payload.get("depth") or {}).get(side) or []
    if depth and isinstance(depth[0], dict):
        return _maybe_float(depth[0].get("price"))
    return None


def _parse_broker_time(value: Any) -> datetime | None:
    """Broker timestamps are IST-local and carry no offset."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_utc(value) if value.tzinfo is None else value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else to_utc(parsed)
    return from_db(text)


def _kite_interval(interval_seconds: int) -> str:
    """Seconds to the broker's interval name, rounded down to a supported one."""
    supported = [
        (60, "minute"), (180, "3minute"), (300, "5minute"), (600, "10minute"),
        (900, "15minute"), (1800, "30minute"), (3600, "60minute"), (86400, "day"),
    ]
    chosen = "minute"
    for seconds, name in supported:
        if interval_seconds >= seconds:
            chosen = name
    return chosen


__all__ = ["BrokerProvider", "KITE_BASE", "TOKEN_ACTION", "DEFAULT_MAX_STREAMING_SYMBOLS"]
