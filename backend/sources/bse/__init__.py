"""BSE official announcement adapters.

BSE's published XML files are used. Its JSON API and corporate-action pages
sit behind a single-page application that returns the app shell to a plain
request, so they are left disabled with that reason recorded rather than
worked around.
"""

from backend.sources.bse.announcements import BseAnnouncements, BseNotices


def register(registry) -> None:
    """Register the BSE adapters."""
    registry.register_adapter("bse_announcements", BseAnnouncements)
    registry.register_adapter("bse_notices", BseNotices)


__all__ = ["BseAnnouncements", "BseNotices", "register"]
