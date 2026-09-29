"""Pre-market engine (spec sections 1B, 3 and 15.1).

Builds the report for the exact overnight window - previous trading day 15:00
IST to this trading day 08:30 IST - as SECTOR -> STOCK -> NEWS -> TIMESTAMP ->
SOURCE/STATUS, with the pinned Hot Stocks block, the India Daybook output and
the per-source window coverage that applied when it was built.
"""

from backend.premarket.report import (
    UNIDENTIFIED_GROUP,
    UNSECTORED_GROUP,
    NewsItem,
    PreMarketReport,
    PreMarketReportBuilder,
    SectorBlock,
    StockBlock,
)
from backend.premarket.service import GeneratedReport, PreMarketService

__all__ = [
    "PreMarketService",
    "GeneratedReport",
    "PreMarketReportBuilder",
    "PreMarketReport",
    "SectorBlock",
    "StockBlock",
    "NewsItem",
    "UNIDENTIFIED_GROUP",
    "UNSECTORED_GROUP",
]
