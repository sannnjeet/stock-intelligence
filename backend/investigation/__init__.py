"""The "why is this stock moving?" engine (spec sections 8 and 9).

Correlates a price movement against every source the system has collected and
states what the evidence supports - never that the news caused the move. The
permitted phrasings live in :class:`backend.models.enums.ConclusionCode`.
"""

from backend.investigation.engine import (
    MARKET_WIDE_MIN_STOCKS,
    SECTOR_WIDE_MIN_PEERS,
    SOURCE_GROUPS,
    Finding,
    Investigation,
    InvestigationEngine,
)
from backend.investigation.service import InvestigationService, render_investigation
from backend.investigation.timing import (
    Timeline,
    TimingFact,
    classify,
    describe_delta,
    in_dissemination_gap,
)

__all__ = [
    "InvestigationEngine",
    "InvestigationService",
    "Investigation",
    "Finding",
    "render_investigation",
    "Timeline",
    "TimingFact",
    "classify",
    "describe_delta",
    "in_dissemination_gap",
    "SOURCE_GROUPS",
    "SECTOR_WIDE_MIN_PEERS",
    "MARKET_WIDE_MIN_STOCKS",
]
