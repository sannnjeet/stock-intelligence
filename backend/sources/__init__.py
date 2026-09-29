"""Source adapter interfaces and registry.

Adapter implementations arrive in later phases and register themselves with
:func:`~backend.sources.registry.get_registry`:

* Phase 2 - ``rss`` and sitemap adapters (``backend/sources/news``)
* Phase 3 - NSE, BSE, regulator and company adapters
"""

from backend.sources.base import (
    TIER_DEFAULT_STATUS,
    FetchResult,
    NewsSource,
    RawItem,
    SourceUnavailable,
)
from backend.sources.registry import SourceRegistry, SourceSpec, get_registry, set_registry

__all__ = [
    "TIER_DEFAULT_STATUS",
    "RawItem",
    "FetchResult",
    "NewsSource",
    "SourceUnavailable",
    "SourceRegistry",
    "SourceSpec",
    "get_registry",
    "set_registry",
]
