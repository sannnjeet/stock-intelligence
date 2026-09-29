"""Repository implementations (DB-dialect agnostic SQL).

Repositories added in later phases:

* Phase 2 - ``ArticleRepository``
* Phase 3 - delivered: ``AnnouncementRepository``, ``CorporateActionRepository``
* Phase 4 - ``SecurityRepository``, ``EventRepository``, ``WatchlistRepository``
* Phase 5 - ``PreMarketReportRepository``
* Phase 6 - ``MarketDataRepository``, ``MovementAlertRepository``
* Phase 7 - ``InvestigationRepository``
"""

from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
)
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.events import (
    EventRepository,
    StatusHistoryRepository,
)
from backend.database.repositories.jobs import JobRepository, SettingsRepository
from backend.database.repositories.sources import (
    CoverageRepository,
    FetchLogRepository,
    SourceRepository,
)

__all__ = [
    "BaseRepository",
    "AnnouncementRepository",
    "CorporateActionRepository",
    "ArticleRepository",
    "EventRepository",
    "StatusHistoryRepository",
    "SourceRepository",
    "FetchLogRepository",
    "CoverageRepository",
    "JobRepository",
    "SettingsRepository",
]
