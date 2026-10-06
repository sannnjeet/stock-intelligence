"""Live prices from Upstox, for the movement scanner and the Live Market tab.

The provider after Dhan in ``market_data.provider_priority``: used when Dhan is
not set up or its token stopped working. A thin adapter over the quote cache in
:mod:`backend.market_data.live` (Upstox's quote endpoints only - the client
cannot read the account behind the token). Configured exactly when
``UPSTOX_ANALYTICS_TOKEN`` is in ``.env``; a rejected token is reported with
what to do. Quotes only: no intraday bars from this source.
"""

from __future__ import annotations

from datetime import datetime

from backend.market_data import live, upstox_client
from backend.market_data.base import (
    Bar,
    MarketDataProvider,
    ProviderCapabilities,
    ProviderHealth,
    Quote,
)
from backend.market_data.dhan_instruments import instruments
from backend.utils.timeutils import now_utc


class UpstoxProvider(MarketDataProvider):
    name = "upstox"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_quotes=True,
            supports_intraday=False,
            supports_streaming=False,
            supports_historical_daily=False,
            max_streaming_symbols=500,
            delay_seconds=0,
            covers_nse=True,
            covers_bse=False,
            limitations=[
                "needs an Upstox Analytics Token (free, read-only, valid for a year)",
                "quotes polled about every 5 seconds, at most one request a second",
                "quotes only - the account behind the token is never read",
            ],
        )

    def is_configured(self) -> bool:
        return upstox_client.configured()

    def health(self) -> ProviderHealth:
        state = upstox_client.status()
        health = super().health()
        if state.get("last_error"):
            health.last_error = state["last_error"]
            health.available = False
            health.action_required = state["last_error"]
        return health

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        mapping = await instruments()
        ids: dict[int, str] = {}
        for symbol in symbols:
            security_id = mapping.equity_id(symbol)
            if security_id:
                ids[security_id] = symbol
        raw = await live.upstox_quotes("NSE_EQ", list(ids))
        if not raw and ids:
            self._note_failure(upstox_client.status().get("last_error") or "no quotes from Upstox")
            return {}
        self._note_success()
        out: dict[str, Quote] = {}
        as_of = now_utc()
        for security_id, data in raw.items():
            symbol = ids.get(int(security_id))
            if not symbol:
                continue
            view = live.quote_view(data)
            depth = data.get("depth") or {}
            out[symbol] = Quote(
                symbol=symbol,
                last_price=view["last"],
                as_of=as_of,
                provider=self.name,
                delayed=False,
                prev_close=view["prev_close"],
                open=view["open"],
                high=view["high"],
                low=view["low"],
                volume=data.get("volume"),
                average_price=data.get("average_price"),
                bid=((depth.get("buy") or [{}])[0] or {}).get("price"),
                ask=((depth.get("sell") or [{}])[0] or {}).get("price"),
                upper_circuit=data.get("upper_circuit_limit"),
                lower_circuit=data.get("lower_circuit_limit"),
                exchange="NSE",
            )
        return out

    async def get_intraday(
        self, symbol: str, start: datetime, end: datetime, *, interval_seconds: int = 60
    ) -> list[Bar]:
        return []


__all__ = ["UpstoxProvider"]
