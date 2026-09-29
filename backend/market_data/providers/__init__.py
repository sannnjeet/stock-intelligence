"""Concrete market-data providers (Phase 6).

Two routes, both free and neither bypassing anything:

broker
    Live quotes from the API the user's own trading account gives them free
    access to. The user completes the broker's login themselves; this reads
    only the resulting key and access token from .env.

nse_bhavcopy (also registered as delayed_fallback)
    NSE's published end-of-day file. Not live - every quote from it is
    labelled DELAYED - but free, official and robots-permitted, and it carries
    the previous close and volume baseline the movement scanner needs.

There is deliberately no scraped quote provider. Every candidate free quote
API was checked and each one either disallows automated access in robots.txt
(Yahoo, Stooq) or answers with an anti-bot interstitial (Alpha Vantage).
"""

from backend.market_data.providers.bhavcopy import DailyRow, NseBhavcopyProvider
from backend.market_data.providers.broker import BrokerProvider

__all__ = ["NseBhavcopyProvider", "DailyRow", "BrokerProvider"]
