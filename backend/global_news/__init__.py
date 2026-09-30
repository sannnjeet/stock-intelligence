"""Global News: world markets, governments and Trump, as they bear on India.

Collected from the ``global`` group of ``config/sources.yaml`` and shown in its
own dashboard tab. These items are stored as articles but never become events,
so they cannot reach the Indian news views or the Pre-Market report.
"""

from backend.global_news.topics import (
    SECTIONS,
    GlobalItem,
    classify,
    india_angle,
    is_speculative,
)

__all__ = ["SECTIONS", "GlobalItem", "classify", "india_angle", "is_speculative"]
