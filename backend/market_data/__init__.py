"""Market data: the provider abstraction, its implementations and the manager.

Spec section 19: the application depends on :class:, never
on one feed, because free Indian market data comes with delays, rate limits,
patchy BSE coverage and streaming symbol caps.
"""

from backend.market_data.base import (
    Bar,
    MarketDataError,
    MarketDataProvider,
    ProviderCapabilities,
    ProviderHealth,
    ProviderNotConfigured,
    Quote,
)
from backend.market_data.manager import MarketDataManager, QuoteResult
from backend.market_data.providers import BrokerProvider, DailyRow, NseBhavcopyProvider

__all__ = [
    "MarketDataProvider",
    "MarketDataManager",
    "QuoteResult",
    "Quote",
    "Bar",
    "ProviderCapabilities",
    "ProviderHealth",
    "MarketDataError",
    "ProviderNotConfigured",
    "BrokerProvider",
    "NseBhavcopyProvider",
    "DailyRow",
]
