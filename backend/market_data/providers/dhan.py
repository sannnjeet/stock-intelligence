"""Live prices from Dhan, for the movement scanner and the Live Market tab.

A thin adapter over :mod:`backend.market_data.dhan_client` (market-data
endpoints only - it cannot read the account behind the token) and the shared
quote cache in :mod:`backend.market_data.live`, so the scanner, the Market tab
and the watchlist share one stream of requests within Dhan's limits.
Configured exactly when ``DHAN_CLIENT_ID`` and ``DHAN_ACCESS_TOKEN`` are in
``.env``; a rejected token is reported with what to do.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.market_data import dhan_client, live
from backend.market_data.base import (
    Bar,
    MarketDataProvider,
    ProviderCapabilities,
    ProviderHealth,
    Quote,
)
from backend.market_data.dhan_client import DhanClient, DhanError
from backend.market_data.dhan_instruments import instruments
from backend.utils.timeutils import IST, now_utc


class DhanProvider(MarketDataProvider):
    name = "dhan"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_quotes=True,
            supports_intraday=True,
            supports_streaming=False,
            supports_historical_daily=True,
            max_streaming_symbols=1000,
            delay_seconds=0,
            covers_nse=True,
            covers_bse=False,
            limitations=[
                "needs a Dhan Data API plan and an access token that lasts 24 hours",
                "quotes polled about every 5 seconds (Dhan allows one quote request a second)",
                "market data only - the account behind the token is never read",
            ],
        )

    def is_configured(self) -> bool:
        return dhan_client.configured()

    def health(self) -> ProviderHealth:
        state = dhan_client.status()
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
        raw = await live.dhan_quotes("NSE_EQ", list(ids), full=True)
        if not raw and ids:
            self._note_failure(dhan_client.status().get("last_error") or "no quotes from Dhan")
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
        mapping = await instruments()
        security_id = mapping.equity_id(symbol)
        if not security_id:
            return []
        minutes = max(1, interval_seconds // 60)
        interval = str(min((1, 5, 15, 25, 60), key=lambda allowed: abs(allowed - minutes)))
        try:
            async with DhanClient() as dhan:
                data: dict[str, Any] = await dhan.post("/charts/intraday", {
                    "securityId": str(security_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                    "interval": interval, "oi": False,
                    "fromDate": start.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"),
                    "toDate": end.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"),
                })
        except DhanError as exc:
            self._note_failure(str(exc))
            return []
        self._note_success()
        bars = []
        for i, ts in enumerate(data.get("timestamp") or []):
            def at(key: str) -> Any:
                values = data.get(key) or []
                return values[i] if i < len(values) else None

            bars.append(Bar(
                symbol=symbol, ts=datetime.fromtimestamp(ts, tz=IST), interval_seconds=int(interval) * 60,
                open=at("open"), high=at("high"), low=at("low"), close=at("close"),
                volume=int(at("volume") or 0), provider=self.name,
            ))
        return bars


__all__ = ["DhanProvider"]
