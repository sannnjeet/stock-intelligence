"""News source adapters (RSS / public pages / sitemaps).

Registering here means ``config/sources.yaml`` can name ``adapter: rss`` or
``adapter: sitemap`` and the registry will build it.
"""

from backend.sources.news.rss import RssSource
from backend.sources.news.sitemap import SitemapSource


def register(registry) -> None:
    """Register the news adapters with a :class:`SourceRegistry`."""
    registry.register_adapter("rss", RssSource)
    registry.register_adapter("atom", RssSource)
    registry.register_adapter("sitemap", SitemapSource)


__all__ = ["RssSource", "SitemapSource", "register"]
