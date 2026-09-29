"""Company-level filing adapters.

Screener.in renders each company's recent exchange filings with a readable
one-line summary. It is a third-party rendering, not the primary record, so it
carries the ``credible_news`` tier - see ``screener.py`` for the full reasoning
and its limits.

Direct company investor-relations pages are configured per company under
``company:`` in ``sources.yaml``; exchange filings already cover the same
announcements, so that list is normally empty.
"""

from backend.sources.company.screener import ScreenerCompanySource


def register(registry) -> None:
    """Register the company adapters."""
    registry.register_adapter("screener_company", ScreenerCompanySource)


__all__ = ["ScreenerCompanySource", "register"]
