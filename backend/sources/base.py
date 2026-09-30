"""Source adapter interfaces (spec sections 20 and 1C).

Every source - exchange archive, RSS feed, regulator page, company IR page -
is an adapter implementing :class:`NewsSource`. The pipeline treats them
identically, so one failing source never stops the run.

Two things every adapter must declare honestly:

* :attr:`NewsSource.backfill_capability` - how far back it can be queried.
* What a fetch actually covered, via :class:`FetchResult`, so the pre-market
  report can print real per-source coverage instead of implying completeness.
"""

from __future__ import annotations

import abc
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.utils.timeutils import (
    PRECISION_EXACT,
    PRECISION_MINUTE,
    PRECISION_UNKNOWN,
    TimeWindow,
    now_utc,
    to_db,
    to_ist,
)

#: Status implied by a source's tier before any corroboration is considered.
#: The status engine (Phase 3) may strengthen or resolve it, never weaken an
#: official filing.
TIER_DEFAULT_STATUS: dict[SourceTier, ConfirmationStatus] = {
    SourceTier.OFFICIAL_EXCHANGE: ConfirmationStatus.CONFIRMED,
    SourceTier.OFFICIAL_COMPANY: ConfirmationStatus.CONFIRMED,
    SourceTier.OFFICIAL_REGULATOR: ConfirmationStatus.CONFIRMED,
    SourceTier.CREDIBLE_NEWS: ConfirmationStatus.REPORTED,
    SourceTier.OTHER_NEWS: ConfirmationStatus.UNCONFIRMED,
    SourceTier.PUBLIC_UNOFFICIAL: ConfirmationStatus.RUMOUR,
}


@dataclass(slots=True)
class RawItem:
    """One item as the source published it, before any processing.

    Timestamps are preserved exactly as found. A missing time stays ``None``
    with ``published_precision`` recording how much is actually known, so an
    approximate date is never rendered as an exact time.
    """

    source_name: str
    original_headline: str
    url: str | None = None
    external_id: str | None = None
    summary: str | None = None
    body: str | None = None

    published_at: datetime | None = None
    published_precision: str = PRECISION_UNKNOWN
    source_updated_at: datetime | None = None
    announcement_at: datetime | None = None
    #: NSE/BSE filings: when the exchange received it, and when it published it.
    #: Price comparisons use the dissemination time.
    exchange_received_at: datetime | None = None
    exchange_disseminated_at: datetime | None = None
    detected_at: datetime = field(default_factory=now_utc)

    #: Hints the adapter can supply; the pipeline decides the final values.
    symbol_hint: str | None = None
    isin_hint: str | None = None
    bse_code_hint: str | None = None
    category_hint: str | None = None
    language: str | None = None

    raw_metadata: dict[str, Any] = field(default_factory=dict)
    raw_path: str | None = None

    def __post_init__(self) -> None:
        self.original_headline = (self.original_headline or "").strip()
        # Precision describes the item's best-known time, whichever field it
        # came from. An exchange filing sets `announcement_at` and
        # `exchange_disseminated_at` rather than `published_at`, and leaving
        # those at "unknown" precision would make second-accurate filings look
        # undatable. Seconds present means the source stated them.
        if self.published_precision == PRECISION_UNKNOWN:
            moment = self.best_time
            if moment is not None:
                self.published_precision = (
                    PRECISION_EXACT if moment.second else PRECISION_MINUTE
                )

    @property
    def best_time(self) -> datetime | None:
        """The most authoritative known time for ordering and windowing.

        Exchange dissemination beats the announcement time, which beats the
        publication time. Never falls back to "now" - detection time is not
        the event time.
        """
        return (
            self.exchange_disseminated_at
            or self.announcement_at
            or self.published_at
            or self.source_updated_at
        )

    @property
    def has_known_time(self) -> bool:
        return self.best_time is not None

    def url_hash(self) -> str | None:
        if not self.url:
            return None
        return hashlib.sha256(self.url.strip().encode("utf-8")).hexdigest()

    def content_hash(self) -> str:
        """Stable hash of the identifying content, used for duplicate checks.

        Deliberately excludes detection time so re-fetching the same item
        produces the same hash.
        """
        parts = [
            self.source_name,
            self.original_headline.lower(),
            (self.url or "").strip(),
            to_db(self.best_time) or "",
        ]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()

    def in_window(self, window: TimeWindow) -> bool:
        """Is this item inside ``window``?

        An item with no known time is *not* assumed to be in the window; it is
        surfaced for review instead of being silently dated.
        """
        moment = self.best_time
        return moment is not None and window.contains(moment)

    def describe(self) -> str:
        from backend.utils.timeutils import format_precision

        stamp = format_precision(self.best_time, self.published_precision)
        return f"{self.original_headline} - {stamp} [{self.source_name}]"


@dataclass(slots=True)
class FetchResult:
    """Outcome of one fetch, recording everything spec section 20 requires."""

    source_name: str
    started_at: datetime = field(default_factory=now_utc)
    finished_at: datetime | None = None
    http_status: int | None = None
    parse_ok: bool = False
    items: list[RawItem] = field(default_factory=list)
    #: Fatal problems: the fetch or the parse failed, so there is no usable
    #: payload. These make the whole result not-ok.
    errors: list[str] = field(default_factory=list)
    #: Problems with individual records inside an otherwise good payload. One
    #: malformed item must not discard the rest of the feed, so these are
    #: reported and logged without failing the fetch.
    item_errors: list[str] = field(default_factory=list)
    #: Window the fetch was asked to cover, for a windowed/backfill call.
    window: TimeWindow | None = None
    raw_path: str | None = None
    #: True when the source returned as many items as it will ever return in
    #: one call, so older items exist but are unreachable. This is what turns
    #: "no older items" into an honest coverage gap.
    truncated: bool = False
    #: Set by the adapter when the whole window was genuinely queryable.
    covers_full_window: bool = False
    backfill_capability: BackfillCapability = BackfillCapability.RECENT_ITEMS_ONLY

    @property
    def ok(self) -> bool:
        return self.parse_ok and not self.errors

    @property
    def item_count(self) -> int:
        return len(self.items)

    @property
    def duration_ms(self) -> int | None:
        if self.finished_at is None:
            return None
        return int((self.finished_at - self.started_at).total_seconds() * 1000)

    @property
    def timed_items(self) -> list[RawItem]:
        return [item for item in self.items if item.has_known_time]

    @property
    def undated_items(self) -> list[RawItem]:
        """Items with no usable timestamp. Kept, flagged, never guessed at."""
        return [item for item in self.items if not item.has_known_time]

    @property
    def earliest_item_at(self) -> datetime | None:
        times = [item.best_time for item in self.timed_items]
        return min(times) if times else None

    @property
    def latest_item_at(self) -> datetime | None:
        times = [item.best_time for item in self.timed_items]
        return max(times) if times else None

    def items_in(self, window: TimeWindow) -> list[RawItem]:
        return [item for item in self.items if item.in_window(window)]

    def finish(
        self,
        *,
        parse_ok: bool | None = None,
        http_status: int | None = None,
        error: str | None = None,
    ) -> "FetchResult":
        self.finished_at = now_utc()
        if http_status is not None:
            self.http_status = http_status
        if error:
            self.errors.append(error)
        if parse_ok is not None:
            self.parse_ok = parse_ok
        return self

    def coverage(self, window: TimeWindow) -> tuple[datetime | None, datetime | None, str | None]:
        """What this fetch genuinely covered of ``window``.

        Returns ``(covered_from, covered_to, gap_reason)``.

        The rules are deliberately conservative:

        * A failed fetch covers nothing.
        * A ``date_range`` source that queried the window covers all of it -
          an empty result then means "no news", which is real information.
        * Any other source can only vouch for the span its items actually
          reach back to. If its oldest item is Sunday 22:40, everything before
          that is a gap, exactly as in the spec's example.
        """
        if not self.ok:
            return None, None, f"fetch failed: {'; '.join(self.errors) or 'unknown error'}"

        upper = min(self.finished_at or now_utc(), window.end)

        if self.covers_full_window and self.backfill_capability == BackfillCapability.DATE_RANGE:
            return window.start, window.end, None

        earliest = self.earliest_item_at
        if earliest is None:
            return (
                None,
                None,
                "source returned no dated items for this window, so its coverage "
                "cannot be established",
            )

        covered_from = max(min(earliest, window.end), window.start) if earliest <= window.start else earliest
        covered_to = max(min(self.latest_item_at or upper, window.end), covered_from)
        # We know the feed is current up to the fetch time even if the newest
        # item is older than that.
        covered_to = max(covered_to, min(upper, window.end))

        gap_reason = None
        if covered_from > window.start:
            start_ist = to_ist(window.start)
            from_ist = to_ist(covered_from)
            gap_reason = (
                f"GAP: {start_ist.strftime('%a %H:%M')} -> {from_ist.strftime('%a %H:%M')}"
                + (" (feed holds only recent items)" if self.truncated else "")
            )
        return covered_from, covered_to, gap_reason

    def summary(self) -> dict[str, Any]:
        return {
            "source": self.source_name,
            "ok": self.ok,
            "http_status": self.http_status,
            "parse_ok": self.parse_ok,
            "items": self.item_count,
            "undated_items": len(self.undated_items),
            "item_errors": self.item_errors,
            "earliest_item_at": to_db(self.earliest_item_at),
            "latest_item_at": to_db(self.latest_item_at),
            "duration_ms": self.duration_ms,
            "truncated": self.truncated,
            "errors": self.errors,
        }


def _payload_field(payload: Any, field_name: str, default: Any = None) -> Any:
    """Read a field from a fetch payload, whatever shape the adapter used.

    ``HttpFetcher`` returns an ``HttpResponse`` object, but an adapter is free
    to return a dict (a JSON API response, a parsed archive page), so both are
    supported rather than quietly losing the HTTP status.
    """
    value = getattr(payload, field_name, None)
    if value is not None:
        return value
    if isinstance(payload, dict):
        found = payload.get(field_name)
        if found is not None:
            return found
    return default


class SourceUnavailable(RuntimeError):
    """The source cannot be read within the system's rules.

    Raised instead of attempting a workaround when a source is blocked by a
    login, paywall, CAPTCHA, anti-bot protection or robots.txt. The source is
    marked unavailable and the pipeline continues.
    """

    def __init__(self, source_name: str, reason: str) -> None:
        super().__init__(f"{source_name}: {reason}")
        self.source_name = source_name
        self.reason = reason


class NewsSource(abc.ABC):
    """Base class for every source adapter.

    Subclasses implement :meth:`fetch`, :meth:`parse` and :meth:`normalize`.
    :meth:`collect` ties them together with error handling, so a broken
    adapter yields a failed :class:`FetchResult` rather than an exception that
    stops the pipeline.
    """

    #: Unique adapter name, matching the ``name`` in ``config/sources.yaml``.
    name: str = "unnamed"
    #: exchange | regulator | news | company | unofficial | global
    source_group: str = "news"
    tier: SourceTier = SourceTier.OTHER_NEWS
    backfill_capability: BackfillCapability = BackfillCapability.RECENT_ITEMS_ONLY
    url: str | None = None
    #: 0 until the adapter has been checked against the live source.
    verified: bool = False

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.name = str(self.config.get("name") or self.name)
        # The config section wins: the same RSS adapter serves Indian news and
        # the world-news feeds, and the group decides where their items go.
        self.source_group = str(self.config.get("source_group") or self.source_group)
        self.url = self.config.get("url") or self.url
        self.enabled = bool(self.config.get("enabled", True))
        self.verified = bool(self.config.get("verified", self.verified))
        self.rate_limit_seconds = self.config.get("rate_limit_seconds")

    # --- the three methods an adapter implements --------------------------

    @abc.abstractmethod
    async def fetch(self, window: TimeWindow | None = None) -> Any:
        """Retrieve the raw payload.

        ``window`` is a hint. A ``date_range`` source should use it; a
        ``recent_items_only`` source ignores it and lets
        :meth:`FetchResult.coverage` report the resulting gap.
        """

    @abc.abstractmethod
    def parse(self, response: Any) -> list[Any]:
        """Turn the raw payload into a list of source-shaped records."""

    @abc.abstractmethod
    def normalize(self, item: Any) -> RawItem | None:
        """Convert one source record into a :class:`RawItem`.

        Return ``None`` to drop a record that is not an article (navigation
        rows, empty entries).
        """

    # --- orchestration ----------------------------------------------------

    @property
    def default_status(self) -> ConfirmationStatus:
        """Status implied by this source's tier."""
        return TIER_DEFAULT_STATUS.get(self.tier, ConfirmationStatus.UNCONFIRMED)

    @property
    def is_official(self) -> bool:
        return self.tier in (
            SourceTier.OFFICIAL_EXCHANGE,
            SourceTier.OFFICIAL_COMPANY,
            SourceTier.OFFICIAL_REGULATOR,
        )

    def supports_window(self, window: TimeWindow) -> bool:
        """Can this source be asked for that whole window?"""
        if self.backfill_capability == BackfillCapability.DATE_RANGE:
            return True
        if self.backfill_capability == BackfillCapability.SITEMAP:
            # News sitemaps conventionally cover the last 48 hours.
            return window.duration <= timedelta(hours=48)
        return False

    async def collect(self, window: TimeWindow | None = None) -> FetchResult:
        """Full fetch -> parse -> normalize cycle, never raising.

        Every failure lands in :attr:`FetchResult.errors` and is logged by the
        caller, so one bad source cannot take down a collection run.
        """
        from backend.utils.logging_setup import get_logger, log_source_failure

        logger = get_logger(f"sources.{self.name}")
        result = FetchResult(
            source_name=self.name,
            window=window,
            backfill_capability=self.backfill_capability,
            covers_full_window=bool(window and self.supports_window(window)),
        )

        try:
            payload = await self.fetch(window)
        except SourceUnavailable as exc:
            log_source_failure(logger, self.name, stage="fetch", error=exc.reason, url=self.url)
            return result.finish(parse_ok=False, error=exc.reason)
        except Exception as exc:  # adapters talk to the network; anything can happen
            log_source_failure(logger, self.name, stage="fetch", error=repr(exc), url=self.url)
            return result.finish(parse_ok=False, error=f"fetch failed: {exc}")

        result.http_status = _payload_field(payload, "status_code", result.http_status)
        result.raw_path = _payload_field(payload, "raw_path", None)

        try:
            records = self.parse(payload)
        except Exception as exc:
            log_source_failure(logger, self.name, stage="parse", error=repr(exc), url=self.url)
            return result.finish(parse_ok=False, error=f"parse failed: {exc}")

        for record in records:
            try:
                item = self.normalize(record)
            except Exception as exc:
                # One malformed record must not discard the rest of the feed.
                result.item_errors.append(f"normalize failed for one item: {exc}")
                continue
            if item is not None:
                result.items.append(item)

        result.parse_ok = True
        result.truncated = self.detect_truncation(records)
        result.finish()
        if result.item_errors:
            logger.warning(
                "%s: %d of %d records could not be normalised (%s)",
                self.name,
                len(result.item_errors),
                len(records),
                result.item_errors[0],
            )
        logger.debug(
            "%s: %d items (%d undated) in %sms",
            self.name,
            result.item_count,
            len(result.undated_items),
            result.duration_ms,
        )
        return result

    def detect_truncation(self, records: list[Any]) -> bool:
        """Did the source return everything it has, or just a page?

        Default: assume a non-``date_range`` source that returned any items is
        showing a capped window, because that is true of essentially every RSS
        feed. Adapters that know better should override.
        """
        if self.backfill_capability == BackfillCapability.DATE_RANGE:
            return False
        return bool(records)

    def descriptor(self) -> dict[str, Any]:
        """Registration payload for the ``sources`` table."""
        return {
            "name": self.name,
            "adapter": type(self).__name__,
            "source_group": self.source_group,
            "tier": self.tier.value,
            "backfill_capability": self.backfill_capability.value,
            "url": self.url,
            "enabled": self.enabled,
            "verified": self.verified,
            "rate_limit_seconds": self.rate_limit_seconds,
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<{type(self).__name__} {self.name} tier={self.tier.value} "
            f"backfill={self.backfill_capability.value}>"
        )


__all__ = [
    "TIER_DEFAULT_STATUS",
    "RawItem",
    "FetchResult",
    "NewsSource",
    "SourceUnavailable",
]
