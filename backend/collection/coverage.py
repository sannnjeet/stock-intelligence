"""Per-source window coverage (spec section 1C).

The question this answers is: *for this overnight window, how much of it did
each source genuinely cover?* Nothing is collected while the machine is off,
and most RSS feeds cannot be asked for older items, so real reports have gaps.
They are computed here and printed, never hidden.

How coverage is derived, per source:

* A **date_range** source (an exchange archive) that was queried for the whole
  window covers all of it. An empty result then means "no announcements",
  which is real information.
* Any other source can only vouch for what its successful fetches actually
  saw. A fetch at 22:40 that returned items back to 19:05 proves coverage from
  19:05 to 22:40 - and nothing before 19:05. With no successful fetch inside
  the window at all, coverage is *none*, whatever is sitting in the database
  from earlier runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from backend.database.base import Database, Row
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.sources import CoverageRepository, SourceRepository
from backend.models.enums import GLOBAL_SOURCE_GROUP, BackfillCapability
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import TimeWindow, from_db, to_db, to_ist

logger = get_logger(__name__)

#: Grace period at the *end* of a window.
#:
#: The scheduler collects at 08:25 for an 08:30 cutoff by design, so the last
#: few minutes before the cutoff are always slightly behind. Reporting that as
#: a gap on every source would mark every report incomplete and bury the gap
#: that actually matters - the hours of overnight history a feed cannot serve.
#: A trailing shortfall larger than this is still reported: it means collection
#: stopped well before the cutoff.
TAIL_GRACE = timedelta(minutes=15)

#: Sources in this group are daily reference files, not publishers of items
#: over time, so they are not part of any window's coverage.
REFERENCE_GROUP = "reference"


@dataclass(slots=True)
class SourceCoverage:
    """One source's coverage of one window."""

    source_id: int
    source_name: str
    backfill_capability: str
    covered_from: datetime | None
    covered_to: datetime | None
    complete: bool
    gap_reason: str | None
    item_count: int
    successful_fetches: int = 0
    #: Set when the source has no adapter, so it cannot collect at all yet.
    adapter_missing: bool = False
    #: Finest timestamp precision this source's items in the window carry.
    #: A source that only dates to the day cannot establish coverage of an
    #: intraday window, however many items it returned.
    timestamp_precision: str | None = None

    def describe(self) -> str:
        """One line of the WINDOW COVERAGE block."""
        if self.covered_from is None or self.covered_to is None:
            span = "no coverage"
        else:
            start = to_ist(self.covered_from)
            end = to_ist(self.covered_to)
            span = f"{start.strftime('%a %H:%M')} -> {end.strftime('%a %H:%M')}"
        status = "complete" if self.complete else (self.gap_reason or "incomplete")
        return f"{self.source_name + ':':<28} {span:<26} {status}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source_name,
            "backfill_capability": self.backfill_capability,
            "covered_from": to_db(self.covered_from),
            "covered_to": to_db(self.covered_to),
            "complete": self.complete,
            "gap_reason": self.gap_reason,
            "item_count": self.item_count,
            "successful_fetches": self.successful_fetches,
            "adapter_missing": self.adapter_missing,
            "timestamp_precision": self.timestamp_precision,
        }


@dataclass(slots=True)
class WindowCoverage:
    """Coverage of a window across every source."""

    window: TimeWindow
    trading_date: date | None
    sources: list[SourceCoverage] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True only when every source covered the whole window.

        A report must never be presented as complete while this is false.
        """
        return bool(self.sources) and all(source.complete for source in self.sources)

    @property
    def gaps(self) -> list[SourceCoverage]:
        return [source for source in self.sources if not source.complete]

    @property
    def total_items(self) -> int:
        return sum(source.item_count for source in self.sources)

    def block(self) -> str:
        """The WINDOW COVERAGE block shown on every report."""
        lines = ["WINDOW COVERAGE"]
        start = to_ist(self.window.start)
        end = to_ist(self.window.end)
        lines.append(
            f"Window: {start.strftime('%a %d %b %H:%M')} -> {end.strftime('%a %d %b %H:%M')} IST"
        )
        if not self.sources:
            lines.append("No source has recorded coverage for this window.")
            return "\n".join(lines)
        for source in self.sources:
            lines.append(source.describe())
        if self.gaps:
            lines.append("")
            lines.append(
                f"INCOMPLETE: {len(self.gaps)} of {len(self.sources)} sources have gaps. "
                "This report does not cover the whole window."
            )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window.to_dict(),
            "trading_date": self.trading_date.isoformat() if self.trading_date else None,
            "complete": self.complete,
            "source_count": len(self.sources),
            "gap_count": len(self.gaps),
            "total_items": self.total_items,
            "sources": [source.to_dict() for source in self.sources],
            "block": self.block(),
        }


def successful_fetches_in(
    db: Database, source_id: int, window: TimeWindow
) -> list[Row]:
    """Successful fetches that can say something about ``window``.

    A fetch does not have to happen *inside* the window to establish coverage
    of it. Feeds roll off oldest-first, so a fetch at 10:30 whose oldest item
    is from 19:05 the previous evening proves everything between 19:05 and the
    fetch was captured - which is exactly the information a 15:00 -> 08:30
    window needs, and it is usually collected after 08:30.

    Only fetches that finished before the window began are useless, so those
    are excluded.
    """
    return db.query(
        """
        SELECT * FROM source_fetch_log
        WHERE source_id = ? AND parse_ok = 1
          AND COALESCE(fetch_finished_at, fetch_started_at) >= ?
        ORDER BY fetch_started_at
        """,
        [source_id, to_db(window.start)],
    )


#: Precisions that cannot place an item within an intraday window.
COARSE_PRECISIONS = frozenset({"day", "unknown"})


def window_precision(db: Database, source_id: int, window: TimeWindow) -> str | None:
    """The finest timestamp precision this source's items in ``window`` carry.

    ``None`` when the source stored nothing in the window.
    """
    rows = db.query(
        """
        SELECT DISTINCT published_precision
        FROM articles
        WHERE source_id = ?
          AND COALESCE(exchange_disseminated_at, announcement_at,
                       published_at, source_updated_at) >= ?
          AND COALESCE(exchange_disseminated_at, announcement_at,
                       published_at, source_updated_at) < ?
        """,
        [source_id, to_db(window.start), to_db(window.end)],
    )
    precisions = {
        (row["published_precision"] or "unknown") for row in rows
    }
    if not precisions:
        return None
    for candidate in ("exact", "minute", "hour", "day", "unknown"):
        if candidate in precisions:
            return candidate
    return "unknown"


def compute_source_coverage(
    db: Database,
    *,
    source: Row,
    window: TimeWindow,
    adapter_available: bool = True,
) -> SourceCoverage:
    """Work out one source's honest coverage of ``window``."""
    source_id = int(source["id"])
    capability = str(source["backfill_capability"])
    _, _, item_count = ArticleRepository(db).coverage_bounds(source_id, window)
    precision = window_precision(db, source_id, window)

    if not adapter_available:
        return SourceCoverage(
            source_id=source_id,
            source_name=source["name"],
            backfill_capability=capability,
            covered_from=None,
            covered_to=None,
            complete=False,
            gap_reason=f"adapter '{source['adapter']}' not implemented yet - nothing collected",
            item_count=item_count,
            adapter_missing=True,
            timestamp_precision=precision,
        )

    fetches = successful_fetches_in(db, source_id, window)
    if not fetches:
        return SourceCoverage(
            source_id=source_id,
            source_name=source["name"],
            backfill_capability=capability,
            covered_from=None,
            covered_to=None,
            complete=False,
            gap_reason=(
                "no successful fetch covers this window - nothing is collected "
                "while the machine is off"
            ),
            item_count=item_count,
            timestamp_precision=precision,
        )

    # A date_range source asked for the whole window covers all of it.
    if capability == BackfillCapability.DATE_RANGE.value:
        windowed = [
            row for row in fetches
            if row["window_start"] and from_db(row["window_start"]) <= window.start
        ]
        if windowed:
            return SourceCoverage(
                source_id=source_id,
                source_name=source["name"],
                backfill_capability=capability,
                covered_from=window.start,
                covered_to=window.end,
                complete=True,
                gap_reason=None,
                item_count=item_count,
                successful_fetches=len(fetches),
                timestamp_precision=precision,
            )

    # Otherwise: the union of what each fetch actually saw, clamped to the
    # window. A fetch covers [oldest item it returned, when it finished].
    spans: list[tuple[datetime, datetime]] = []
    for row in fetches:
        finished = from_db(row["fetch_finished_at"]) or from_db(row["fetch_started_at"])
        if finished is None:
            continue
        oldest = from_db(row["earliest_item_at"])
        if oldest is None:
            # Succeeded but returned nothing dated: it can only vouch for the
            # instant it ran, not for any history.
            oldest = from_db(row["fetch_started_at"])
        if oldest is None:
            continue
        span_start = max(oldest, window.start)
        span_end = min(finished, window.end)
        if span_end > span_start:
            spans.append((span_start, span_end))

    covered_from = min(start for start, _ in spans) if spans else None
    covered_to = max(end for _, end in spans) if spans else None

    if covered_from is None or covered_to is None or covered_to <= covered_from:
        oldest = min(
            (from_db(row["earliest_item_at"]) for row in fetches if row["earliest_item_at"]),
            default=None,
        )
        if oldest is not None and oldest >= window.end:
            reason = (
                "feed has rolled over completely - its oldest item ("
                + to_ist(oldest).strftime("%a %H:%M")
                + ") is newer than the end of this window, so anything "
                "published during it is no longer retrievable"
            )
        else:
            reason = "fetches succeeded but covered no part of this window"
        return SourceCoverage(
            source_id=source_id,
            source_name=source["name"],
            backfill_capability=capability,
            covered_from=None,
            covered_to=None,
            complete=False,
            gap_reason=reason,
            item_count=item_count,
            successful_fetches=len(fetches),
            timestamp_precision=precision,
        )

    complete = (
        covered_from <= window.start and covered_to >= window.end - TAIL_GRACE
    )
    gap_reason = None
    if not complete:
        gap_reason = _gap_text(window, covered_from, covered_to, capability)
    elif (
        precision in COARSE_PRECISIONS
        and window.duration < timedelta(days=1)
    ):
        # The span looks complete only because a date-only item sorts to
        # midnight. A source that never states a time cannot establish that it
        # holds everything published between 15:00 and 08:30.
        complete = False
        gap_reason = (
            "dates carry no time at all"
            if precision == "unknown"
            else "dates are only known to the day"
        ) + " - this source cannot establish coverage of an intraday window"

    return SourceCoverage(
        source_id=source_id,
        source_name=source["name"],
        backfill_capability=capability,
        covered_from=covered_from,
        covered_to=covered_to,
        complete=complete,
        gap_reason=gap_reason,
        item_count=item_count,
        successful_fetches=len(fetches),
        timestamp_precision=precision,
    )


def _gap_text(
    window: TimeWindow,
    covered_from: datetime,
    covered_to: datetime,
    capability: str,
) -> str:
    """Describe the missing spans, in the spec's own format."""
    parts: list[str] = []
    if covered_from > window.start:
        start = to_ist(window.start)
        end = to_ist(covered_from)
        parts.append(f"GAP: {start.strftime('%a %H:%M')} -> {end.strftime('%a %H:%M')}")
    if covered_to < window.end - TAIL_GRACE:
        start = to_ist(covered_to)
        end = to_ist(window.end)
        parts.append(f"GAP: {start.strftime('%a %H:%M')} -> {end.strftime('%a %H:%M')}")
    text = "; ".join(parts) if parts else "incomplete"
    if capability == BackfillCapability.RECENT_ITEMS_ONLY.value:
        text += " (feed holds only recent items)"
    elif capability == BackfillCapability.SITEMAP.value:
        text += " (sitemap lookback is limited)"
    return text


def compute_window_coverage(
    db: Database,
    window: TimeWindow,
    *,
    trading_date: date | None = None,
    registry=None,
    persist: bool = True,
) -> WindowCoverage:
    """Compute and optionally store coverage for every enabled source that
    publishes items over time.

    Reference lists (the ``reference`` group: NSE's equity, F&O and index
    files) are left out. They are the security master's inputs, refreshed once
    a day by their own job; they publish nothing overnight, so they have no
    window to cover - counting them made every window "incomplete" with
    "nothing collected" whatever the news sources did. A news, exchange,
    regulator or company source with no adapter is still counted, and is
    still a gap.

    World-news feeds (the ``global`` group) are left out too: they feed the
    Global News tab only, not the report this coverage describes.
    """
    source_repo = SourceRepository(db)
    coverage_repo = CoverageRepository(db)

    if registry is None:
        from backend.sources.registry import get_registry

        registry = get_registry()

    result = WindowCoverage(window=window, trading_date=trading_date)

    for source in source_repo.enabled_sources():
        if source["source_group"] in (REFERENCE_GROUP, GLOBAL_SOURCE_GROUP):
            continue
        adapter_available = registry.has_adapter(source["adapter"])
        coverage = compute_source_coverage(
            db, source=source, window=window, adapter_available=adapter_available
        )
        result.sources.append(coverage)

        if persist:
            coverage_repo.record(
                source_id=coverage.source_id,
                window=window,
                backfill_capability=coverage.backfill_capability,
                covered_from=coverage.covered_from,
                covered_to=coverage.covered_to,
                item_count=coverage.item_count,
                trading_date=trading_date,
                gap_reason=coverage.gap_reason,
            )

    if result.gaps:
        logger.info(
            "window coverage %s: %d of %d sources incomplete",
            window.describe(),
            len(result.gaps),
            len(result.sources),
        )
    return result


__all__ = [
    "TAIL_GRACE",
    "COARSE_PRECISIONS",
    "window_precision",
    "SourceCoverage",
    "WindowCoverage",
    "successful_fetches_in",
    "compute_source_coverage",
    "compute_window_coverage",
]
