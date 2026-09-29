"""Entry points shared by the scheduler, the API and the CLI (Phase 9)."""

from __future__ import annotations

from backend.database.base import Database
from backend.history.reactions import ReactionCalculator, ReactionRunReport
from backend.ranking.importance import ImportanceScorer


def rebuild_reactions(db: Database, settings, calendar) -> ReactionRunReport:
    """Recompute every event reaction from stored events and prices.

    Synchronous: callers inside the event loop run it in a worker thread.
    """
    calculator = ReactionCalculator(
        db, calendar, scorer=ImportanceScorer.from_settings(settings)
    )
    return calculator.rebuild()


__all__ = ["rebuild_reactions"]
