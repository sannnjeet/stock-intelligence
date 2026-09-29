"""Reference-data sources: the security master, not news.

These publish *what exists* rather than *what happened*. They are kept out of
the news collection pipeline entirely, because an adapter that produces no
articles would otherwise be reported as a feed that collected nothing - which
is exactly the kind of silent emptiness the rest of the system works to avoid.
They are synced by :mod:`backend.entities.master` instead, on their own
schedule.

Every file here is a CSV that NSE publishes for download. None of them needs a
session, a login or any bypass; each was confirmed reachable with a plain
request before being wired in.
"""

from backend.sources.reference.base import ReferenceSource, ReferenceSyncResult
from backend.sources.reference.nse_lists import (
    INDEX_FILES,
    NseEquityList,
    NseFnoList,
    NseIndexList,
    NseSmeEquityList,
    SecurityRecord,
)

__all__ = [
    "ReferenceSource",
    "ReferenceSyncResult",
    "NseEquityList",
    "NseSmeEquityList",
    "NseFnoList",
    "NseIndexList",
    "SecurityRecord",
    "INDEX_FILES",
]
