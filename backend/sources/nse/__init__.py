"""NSE official announcement adapters.

Two routes to the same filings (see ``announcements.py``): the JSON API, which
accepts a date range and carries the symbol, ISIN and both exchange
timestamps; and the published RSS file, which is a cheap reliable fallback.
"""

from backend.sources.nse.announcements import NseAnnouncementsApi, NseAnnouncementsRss
from backend.sources.nse.corporate_actions import (
    NseCorporateActionsApi,
    NseCorporateActionsRss,
)


def register(registry) -> None:
    """Register the NSE adapters."""
    registry.register_adapter("nse_announcements", NseAnnouncementsApi)
    registry.register_adapter("nse_announcements_rss", NseAnnouncementsRss)
    registry.register_adapter("nse_corporate_actions", NseCorporateActionsApi)
    registry.register_adapter("nse_corporate_actions_rss", NseCorporateActionsRss)


__all__ = [
    "NseAnnouncementsApi",
    "NseAnnouncementsRss",
    "NseCorporateActionsApi",
    "NseCorporateActionsRss",
    "register",
]
