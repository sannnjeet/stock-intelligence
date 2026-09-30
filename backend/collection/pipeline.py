"""Collection pipeline.

    fetch -> parse -> normalize -> classify -> filter -> store -> cluster -> coverage

Every stage is fault-isolated: one broken feed produces a failed
:class:`SourceRunReport` and the run continues (spec section 20). Nothing is
discarded - an irrelevant item is stored with its reason, and an item whose
publication time cannot be determined is stored with an unknown timestamp and
counted, never given the fetch time instead.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from backend.categorization.keywords import KeywordClassifier
from backend.collection.coverage import WindowCoverage, compute_window_coverage
from backend.config.settings import Settings
from backend.database.base import Database
from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
)
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.sources import FetchLogRepository, SourceRepository
from backend.filtering.relevance import RelevanceFilter
from backend.models.enums import GLOBAL_SOURCE_GROUP
from backend.normalization.text import display_headline
from backend.sources.base import FetchResult, NewsSource, RawItem
from backend.sources.http import HttpFetcher
from backend.utils.logging_setup import get_logger, log_source_failure
from backend.utils.timeutils import TimeWindow, now_utc

logger = get_logger(__name__)

#: Concurrent source fetches. Per-host politeness is enforced separately by the
#: rate limiter, so this only bounds total in-flight work.
DEFAULT_CONCURRENCY = 6


@dataclass(slots=True)
class SourceRunReport:
    """What one source produced in one run."""

    source: str
    ok: bool = False
    http_status: int | None = None
    items: int = 0
    new_items: int = 0
    updated_items: int = 0
    filtered_out: int = 0
    undated: int = 0
    enriched: int = 0
    #: Official filings written to the `announcements` table.
    announcements: int = 0
    #: Corporate-action schedules written to `corporate_actions`.
    corporate_actions: int = 0
    duration_ms: int | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "ok": self.ok,
            "http_status": self.http_status,
            "items": self.items,
            "new_items": self.new_items,
            "updated_items": self.updated_items,
            "filtered_out": self.filtered_out,
            "undated": self.undated,
            "enriched": self.enriched,
            "announcements": self.announcements,
            "corporate_actions": self.corporate_actions,
            "duration_ms": self.duration_ms,
            "errors": self.errors,
        }


@dataclass(slots=True)
class CollectionReport:
    """The outcome of a whole collection run."""

    started_at: datetime = field(default_factory=now_utc)
    finished_at: datetime | None = None
    window: TimeWindow | None = None
    sources: list[SourceRunReport] = field(default_factory=list)
    events_created: int = 0
    events_joined: int = 0
    #: Relevant articles still waiting for an event after this run. Not
    #: normally non-zero; it means the per-run clustering ceiling was hit.
    clustering_backlog: int = 0
    #: Events whose status the engine changed after clustering, by new status.
    status_changes: dict[str, int] = field(default_factory=dict)
    #: Clarification filings linked to the report they answer.
    clarifications_resolved: int = 0
    #: What the entity layer attached to a security, and what it could not.
    entity_links: dict[str, Any] = field(default_factory=dict)
    coverage: WindowCoverage | None = None
    skipped_sources: list[str] = field(default_factory=list)

    @property
    def items(self) -> int:
        return sum(report.items for report in self.sources)

    @property
    def new_items(self) -> int:
        return sum(report.new_items for report in self.sources)

    @property
    def updated_items(self) -> int:
        return sum(report.updated_items for report in self.sources)

    @property
    def undated(self) -> int:
        return sum(report.undated for report in self.sources)

    @property
    def announcements(self) -> int:
        return sum(report.announcements for report in self.sources)

    @property
    def corporate_actions(self) -> int:
        return sum(report.corporate_actions for report in self.sources)

    @property
    def filtered_out(self) -> int:
        return sum(report.filtered_out for report in self.sources)

    @property
    def failed_sources(self) -> list[str]:
        return [report.source for report in self.sources if not report.ok]

    @property
    def duration_ms(self) -> int | None:
        if self.finished_at is None:
            return None
        return int((self.finished_at - self.started_at).total_seconds() * 1000)

    def summary(self) -> str:
        parts = [
            f"{self.items} items from {len(self.sources)} sources",
            f"{self.new_items} new",
        ]
        if self.filtered_out:
            parts.append(f"{self.filtered_out} filtered out")
        if self.undated:
            parts.append(f"{self.undated} with no published time")
        if self.events_created or self.events_joined:
            parts.append(
                f"{self.events_created} new events, {self.events_joined} joined existing"
            )
        if self.announcements:
            parts.append(f"{self.announcements} official filings")
        if self.corporate_actions:
            parts.append(f"{self.corporate_actions} corporate actions")
        if self.clustering_backlog:
            parts.append(
                f"{self.clustering_backlog} articles still unclustered "
                "(per-run ceiling reached)"
            )
        if self.clarifications_resolved:
            parts.append(f"{self.clarifications_resolved} clarifications resolved")
        linked = self.entity_links.get("events_linked") if self.entity_links else None
        if linked:
            unidentified = self.entity_links.get("events_unresolved") or 0
            part = f"{linked} events linked to a security"
            if unidentified:
                part += f" ({unidentified} subject not identified)"
            parts.append(part)
        if self.failed_sources:
            parts.append(f"{len(self.failed_sources)} sources failed")
        if self.coverage and self.coverage.gaps:
            parts.append(f"{len(self.coverage.gaps)} coverage gaps")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        from backend.utils.timeutils import to_db

        return {
            "started_at": to_db(self.started_at),
            "finished_at": to_db(self.finished_at),
            "duration_ms": self.duration_ms,
            "window": self.window.to_dict() if self.window else None,
            "items": self.items,
            "new_items": self.new_items,
            "filtered_out": self.filtered_out,
            "undated": self.undated,
            "events_created": self.events_created,
            "events_joined": self.events_joined,
            "clustering_backlog": self.clustering_backlog,
            "announcements": self.announcements,
            "corporate_actions": self.corporate_actions,
            "status_changes": self.status_changes,
            "clarifications_resolved": self.clarifications_resolved,
            "entity_links": self.entity_links,
            "failed_sources": self.failed_sources,
            "skipped_sources": self.skipped_sources,
            "sources": [report.to_dict() for report in self.sources],
            "coverage": self.coverage.to_dict() if self.coverage else None,
        }


class CollectionPipeline:
    """Runs collection across every source that has an adapter."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        *,
        registry=None,
        classifier: KeywordClassifier | None = None,
        relevance: RelevanceFilter | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self.db = db
        self.settings = settings
        if registry is None:
            from backend.sources.registry import get_registry

            registry = get_registry()
        self.registry = registry
        self.classifier = classifier or KeywordClassifier.from_database(db)
        self.relevance = relevance or RelevanceFilter()
        self.concurrency = max(1, concurrency)

        self.sources_repo = SourceRepository(db)
        self.fetch_log = FetchLogRepository(db)
        self.articles = ArticleRepository(db)
        self.announcements = AnnouncementRepository(db)
        self.corporate_actions = CorporateActionRepository(db)
        #: source name -> ids of the other feeds in its mirror group.
        self._mirror_ids: dict[str, list[int]] = {}

        #: Budget for fetching article pages to recover a missing timestamp.
        self._enrich_budget = 0

    # --- entry points -----------------------------------------------------

    async def run(
        self,
        window: TimeWindow | None = None,
        *,
        group: str | None = None,
        source_names: list[str] | None = None,
        cluster: bool = True,
        coverage: bool = True,
        trading_date: date | None = None,
    ) -> CollectionReport:
        """Collect from every matching source, then cluster and score coverage."""
        report = CollectionReport(window=window)

        # Named first, so a run that collects nothing still says which
        # configured sources cannot collect at all.
        report.skipped_sources = [spec.name for spec in self.registry.pending_adapters()]

        sources = self._select_sources(group=group, source_names=source_names)
        if not sources:
            logger.warning("no sources with an implemented adapter to collect from")
            report.finished_at = now_utc()
            return report

        enrich_cfg = self.settings.collection.enrich_missing_timestamps
        self._enrich_budget = enrich_cfg.max_per_run if enrich_cfg.enabled else 0

        semaphore = asyncio.Semaphore(self.concurrency)
        async with HttpFetcher() as fetcher:
            for source in sources:
                # One shared client, so per-host rate limiting actually applies
                # across sources on the same domain.
                setattr(source, "fetcher", fetcher)

            async def run_one(source: NewsSource) -> SourceRunReport:
                async with semaphore:
                    return await self._collect_source(source, window, fetcher)

            results = await asyncio.gather(
                *(run_one(source) for source in sources), return_exceptions=True
            )

        for source, result in zip(sources, results):
            if isinstance(result, BaseException):
                logger.exception("collection crashed for %s: %s", source.name, result)
                report.sources.append(
                    SourceRunReport(source=source.name, ok=False, errors=[repr(result)])
                )
            else:
                report.sources.append(result)

        if cluster:
            # Each of these is synchronous CPU-and-SQLite work. Run inside the
            # event loop it blocks every HTTP request for as long as it takes -
            # on a first catch-up that is minutes, and the dashboard stops
            # answering at all. The SQLite backend is thread-safe by design
            # (check_same_thread=False plus a lock), so each stage runs in a
            # worker thread and the loop stays responsive.
            created, joined, backlog = await asyncio.to_thread(self._cluster)
            report.events_created = created
            report.events_joined = joined
            report.clustering_backlog = backlog
            # Now that official filings and news reports sit in the same
            # events, re-derive each event's status: an official filing
            # confirms, and a clarification resolves the report it answers.
            (
                report.status_changes,
                report.clarifications_resolved,
            ) = await asyncio.to_thread(self._apply_status)
            # Then attach everything to the security it is about, so the run
            # leaves behind "which stock, in which sector" rather than a pile
            # of headlines waiting for the 08:15 job.
            report.entity_links = await asyncio.to_thread(self._link_entities)

        if coverage and window is not None:
            # Coverage scans every source's fetch log, which is also blocking.
            report.coverage = await asyncio.to_thread(
                compute_window_coverage,
                self.db,
                window,
                trading_date=trading_date,
                registry=self.registry,
            )

        report.finished_at = now_utc()
        logger.info("collection run: %s", report.summary())
        return report

    async def run_source(
        self, name: str, window: TimeWindow | None = None
    ) -> SourceRunReport:
        """Collect from a single named source (used by ``--check-sources``)."""
        source = self.registry.build(name)
        if source is None:
            return SourceRunReport(
                source=name, ok=False, errors=["no adapter implemented for this source"]
            )
        async with HttpFetcher() as fetcher:
            setattr(source, "fetcher", fetcher)
            self._enrich_budget = 0
            return await self._collect_source(source, window, fetcher)

    # --- per-source -------------------------------------------------------

    def _select_sources(
        self, *, group: str | None, source_names: list[str] | None
    ) -> list[NewsSource]:
        """Which sources to collect from.

        ``source_names=None`` means every enabled source. An **empty list**
        means none - it is an explicit selection that happens to be empty, and
        treating it as "all" would turn a narrowed run into a full one.
        """
        if source_names is not None:
            built = [self.registry.build(name) for name in source_names]
            return [source for source in built if source is not None]
        return self.registry.build_all(group=group, enabled_only=True)

    async def _collect_source(
        self,
        source: NewsSource,
        window: TimeWindow | None,
        fetcher: HttpFetcher,
    ) -> SourceRunReport:
        report = SourceRunReport(source=source.name)

        source_id = self.sources_repo.id_for(source.name)
        if source_id is None:
            source_id = self.sources_repo.register(**source.descriptor())

        log_id = self.fetch_log.start(source_id, window=window)
        result: FetchResult = await source.collect(window)
        report.http_status = result.http_status
        report.items = result.item_count
        report.duration_ms = result.duration_ms
        report.errors = list(result.errors) + list(result.item_errors)
        report.ok = result.ok

        if not result.ok:
            error = "; ".join(result.errors) or "unknown error"
            self.fetch_log.finish(
                log_id,
                http_status=result.http_status,
                parse_ok=False,
                error=error,
                raw_path=result.raw_path,
            )
            self.sources_repo.record_failure(
                source_id,
                error=error,
                failure_threshold=int(
                    self.registry._defaults.get("failure_threshold", 3)  # noqa: SLF001
                ),
            )
            return report

        # --- store every item ---------------------------------------------
        new_items = 0
        for item in result.items:
            try:
                outcome = await self._store_item(
                    item, source=source, source_id=source_id, fetcher=fetcher
                )
            except Exception as exc:
                # One bad item must not lose the rest of the feed.
                logger.exception("could not store item from %s: %s", source.name, exc)
                report.errors.append(f"store failed for one item: {exc}")
                continue
            if outcome["is_new"]:
                new_items += 1
            else:
                report.updated_items += 1
            if outcome["filtered"]:
                report.filtered_out += 1
            if outcome["undated"]:
                report.undated += 1
            if outcome["enriched"]:
                report.enriched += 1
            if outcome["announcement"]:
                report.announcements += 1
            if outcome["corporate_action"]:
                report.corporate_actions += 1

        report.new_items = new_items

        self.fetch_log.finish(
            log_id,
            http_status=result.http_status,
            parse_ok=True,
            item_count=result.item_count,
            new_item_count=new_items,
            earliest_item_at=result.earliest_item_at,
            latest_item_at=result.latest_item_at,
            raw_path=result.raw_path,
        )
        self.sources_repo.record_success(source_id)

        if report.undated:
            logger.info(
                "%s: %d of %d items had no usable published time",
                source.name, report.undated, report.items,
            )
        return report

    async def _store_item(
        self,
        item: RawItem,
        *,
        source: NewsSource,
        source_id: int,
        fetcher: HttpFetcher,
    ) -> dict[str, bool]:
        """Classify, filter and store one item.

        An official filing is additionally written to ``announcements`` (the
        official record) and, when it carries a schedule, to
        ``corporate_actions``.
        """
        enriched = False
        extra_metadata: dict[str, Any] = {}

        # Recover a missing publication time from the article page, within a
        # per-run budget so this stays a polite number of extra requests.
        if not item.has_known_time and item.url and self._enrich_budget > 0:
            self._enrich_budget -= 1
            enriched = await self._enrich_from_page(item, fetcher, source.name)
            if enriched:
                extra_metadata["timestamp_recovered_from_page"] = True

        # Keywords first; for an exchange filing whose text matched no event
        # type, the exchange's own SEBI LODR category label. The rule lives on
        # the classifier so stored articles can be reclassified by exactly it.
        announcement = item.raw_metadata.get("announcement")
        classification = self.classifier.classify_item(
            item.original_headline,
            item.summary,
            item.body,
            exchange_category=(
                announcement.get("category") if isinstance(announcement, dict) else None
            ),
            is_filing=isinstance(announcement, dict),
        )
        decision = self.relevance.evaluate(
            item.original_headline,
            item.summary,
            item.body,
            tier=source.tier,
            classification=classification,
            has_symbol_hint=bool(item.symbol_hint),
            # World-news feeds (sources.yaml `relevance: global`) are kept for
            # a world-market or government signal, not an Indian-equity one.
            scope=source.config.get("relevance"),
        )

        if decision.market_commentary:
            # Market-wide commentary is relevant context but is not a company
            # event, so it is flagged and kept out of the stock sections.
            extra_metadata["market_commentary"] = True
        if classification.ambiguous:
            extra_metadata["classification_ambiguous"] = True
            extra_metadata["classification_alternatives"] = classification.alternatives
        if decision.signals:
            extra_metadata["relevance_signals"] = decision.signals[:6]

        article_id, is_new = self.articles.store(
            item,
            source_id=source_id,
            status=source.default_status,
            display_headline=display_headline(item.original_headline),
            category=classification.category.value if classification.category else None,
            event_type=classification.event_type.value if classification.event_type else None,
            sentiment=classification.sentiment.value if classification.sentiment else None,
            is_relevant=decision.relevant,
            filtered_reason=decision.reason,
            extra_metadata=extra_metadata,
        )

        undated = not item.has_known_time
        if undated and is_new:
            self._queue_missing_timestamp(article_id, item)
        # A world-news item never becomes an event, so its category is not
        # worth a reviewer's time.
        if classification.ambiguous and is_new and source.source_group != GLOBAL_SOURCE_GROUP:
            self._queue_ambiguous_category(article_id, item, classification)

        # An official filing is also the official record, and may carry a
        # dated schedule. Both are written alongside the article.
        stored_announcement = False
        stored_action = False
        if source.is_official or item.raw_metadata.get("announcement"):
            stored_announcement = self._store_announcement(
                item,
                source_id=source_id,
                article_id=article_id,
                mirror_source_ids=self._mirror_group_ids(source.name),
            )
            stored_action = self._store_corporate_action(
                item, source_id=source_id
            )

        return {
            "is_new": is_new,
            "filtered": not decision.relevant,
            "undated": undated,
            "enriched": enriched,
            "announcement": stored_announcement,
            "corporate_action": stored_action,
        }

    def _mirror_group_ids(self, source_name: str) -> list[int]:
        """Source ids of the other feeds that publish the same filings.

        ``mirror_of`` in ``config/sources.yaml`` says that two feeds carry the
        same filings - NSE's announcements API and its RSS file do - so one
        filing does not become two rows in the official record. The whole
        group is returned, not just the declared target, because fetching is
        concurrent: the mirror can be stored before the primary, and the merge
        has to work either way round. Resolved once and cached; a name that
        does not resolve is logged and skipped rather than silently ignored.
        """
        if source_name in self._mirror_ids:
            return self._mirror_ids[source_name]

        spec = self.registry.spec(source_name)
        names: set[str] = set()
        if spec is not None:
            target = getattr(spec, "mirror_of", None)
            if target:
                names.add(str(target))
            # Sources that name this one, and siblings that mirror the same
            # primary as this one.
            for other in self.registry.specs():
                other_target = getattr(other, "mirror_of", None)
                if not other_target:
                    continue
                if other_target == source_name or (target and other_target == target):
                    names.add(other.name)
        names.discard(source_name)

        resolved: list[int] = []
        for name in sorted(names):
            row = self.db.query_one("SELECT id FROM sources WHERE name = ?", [name])
            if row is None:
                logger.warning(
                    "%s is in a mirror group with %r, which is not registered; "
                    "its filings will be stored separately",
                    source_name, name,
                )
                continue
            resolved.append(int(row["id"]))

        self._mirror_ids[source_name] = resolved
        return resolved

    def _store_announcement(
        self,
        item: RawItem,
        *,
        source_id: int,
        article_id: int,
        mirror_source_ids: list[int] | None = None,
    ) -> bool:
        """Write the official record for a filing."""
        payload = item.raw_metadata.get("announcement")
        if not isinstance(payload, dict):
            return False

        from backend.utils.timeutils import from_db

        def moment(key: str):
            value = payload.get(key)
            return from_db(value) if isinstance(value, str) else value

        try:
            self.announcements.store(
                source_id=source_id,
                exchange=str(payload.get("exchange") or "COMPANY"),
                subject=str(payload.get("subject") or item.original_headline),
                article_id=article_id,
                external_id=payload.get("external_id"),
                body=payload.get("body"),
                category=payload.get("category"),
                sub_category=payload.get("sub_category"),
                attachment_url=payload.get("attachment_url"),
                attachment_size=payload.get("attachment_size"),
                exchange_received_at=moment("exchange_received_at"),
                exchange_disseminated_at=moment("exchange_disseminated_at"),
                announcement_at=moment("announcement_at"),
                detected_at=item.detected_at,
                is_clarification=bool(payload.get("is_clarification")),
                mirror_source_ids=mirror_source_ids,
                raw_metadata={
                    key: payload.get(key)
                    for key in ("symbol", "bse_code", "isin", "company_name", "industry")
                    if payload.get(key)
                },
            )
        except Exception as exc:
            logger.warning("could not store announcement for %s: %s", item.source_name, exc)
            return False
        return True

    def _store_corporate_action(self, item: RawItem, *, source_id: int) -> bool:
        """Write a corporate-action schedule, when the filing carries one."""
        action = item.raw_metadata.get("corporate_action")
        if not isinstance(action, dict) or not action.get("action_type"):
            return False

        payload = item.raw_metadata.get("announcement") or {}
        try:
            self.corporate_actions.store(
                # security_id stays NULL until Phase 4 resolves securities.
                security_id=None,
                action_type=str(action["action_type"]),
                source_id=source_id,
                purpose=action.get("purpose"),
                announced_at=item.best_time,
                record_date=action.get("record_date"),
                ex_date=action.get("ex_date"),
                book_closure_start=action.get("book_closure_start"),
                book_closure_end=action.get("book_closure_end"),
                ratio=action.get("ratio"),
                amount_per_share=action.get("amount_per_share"),
                currency="INR" if action.get("amount_per_share") else None,
                face_value_before=action.get("face_value"),
                status="announced",
                company_name=payload.get("company_name"),
                symbol=payload.get("symbol"),
                isin=payload.get("isin"),
                raw_metadata=action,
            )
        except Exception as exc:
            logger.warning(
                "could not store corporate action for %s: %s", item.source_name, exc
            )
            return False
        return True

    async def _enrich_from_page(
        self, item: RawItem, fetcher: HttpFetcher, source_name: str
    ) -> bool:
        """Fetch the article page to recover its publication time."""
        from backend.extraction.article import extract_article

        try:
            response = await fetcher.get(
                item.url,  # type: ignore[arg-type]
                source_name=f"{source_name}:page",
                raw_suffix="html",
                store_raw=False,
            )
        except Exception as exc:
            logger.debug("could not fetch %s for enrichment: %s", item.url, exc)
            return False

        extracted = extract_article(response.text, url=item.url)
        if extracted.has_published_time:
            item.published_at = extracted.published_at
            item.published_precision = extracted.published_precision
        if extracted.body and not item.body:
            item.body = extracted.body
        if extracted.summary and not item.summary:
            item.summary = extracted.summary
        if extracted.to_metadata():
            item.raw_metadata.update(extracted.to_metadata())
        return extracted.has_published_time

    # --- review queue -----------------------------------------------------

    def _queue_missing_timestamp(self, article_id: int, item: RawItem) -> None:
        """Flag an item with no usable time instead of inventing one."""
        self.db.insert(
            "review_queue",
            {
                "kind": "missing_timestamp",
                "article_id": article_id,
                "payload_json": self.articles.dump_json(
                    {
                        "headline": item.original_headline,
                        "url": item.url,
                        "source": item.source_name,
                        "problem": item.raw_metadata.get("published_problem"),
                    }
                ),
                "suggestion": "no publication time could be parsed; item excluded from windows",
                "state": "open",
                "created_at": self.articles.ts(),
            },
        )

    def _queue_ambiguous_category(
        self, article_id: int, item: RawItem, classification
    ) -> None:
        self.db.insert(
            "review_queue",
            {
                "kind": "ambiguous_category",
                "article_id": article_id,
                "payload_json": self.articles.dump_json(
                    {
                        "headline": item.original_headline,
                        "chosen": classification.event_type.value
                        if classification.event_type
                        else None,
                        "alternatives": classification.alternatives,
                        "matched_terms": classification.matched_terms[:10],
                    }
                ),
                "suggestion": "two event types scored within 15% of each other",
                "confidence": round(classification.score, 3),
                "state": "open",
                "created_at": self.articles.ts(),
            },
        )

    # --- clustering -------------------------------------------------------

    def _cluster(self) -> tuple[int, int, int]:
        """Drain the unclustered backlog. Returns (created, joined, left).

        ``left`` is reported rather than ignored: if a run hits the
        per-run ceiling, the event table covers less than the window did
        and the report has to say so.
        """
        from backend.deduplication.clustering import EventClusterer

        clusterer = EventClusterer.from_settings(self.db, self.settings)
        results = clusterer.cluster_pending()
        created = sum(1 for result in results if result.created_event)
        return created, len(results) - created, self.articles.unclustered_count()

    def _link_entities(self) -> dict[str, Any]:
        """Attach filings, corporate actions and events to their securities.

        Never fatal: the entity layer failing costs the "which stock" view,
        but the articles and events themselves are already stored and correct.
        """
        from backend.entities.linker import EntityLinker

        try:
            return EntityLinker(self.db).run().to_dict()
        except Exception as exc:
            logger.exception("entity linking failed: %s", exc)
            return {"errors": [f"{type(exc).__name__}: {exc}"]}

    def _apply_status(self) -> tuple[dict[str, int], int]:
        """Re-derive event statuses and resolve clarification filings."""
        from backend.event_engine.status import StatusEngine

        engine = StatusEngine(self.db)
        try:
            resolved = engine.resolve_pending_clarifications()
        except Exception as exc:
            logger.exception("clarification resolution failed: %s", exc)
            resolved = 0
        try:
            counts = engine.refresh_recent()
        except Exception as exc:
            logger.exception("status refresh failed: %s", exc)
            counts = {}
        return counts, resolved


__all__ = [
    "DEFAULT_CONCURRENCY",
    "SourceRunReport",
    "CollectionReport",
    "CollectionPipeline",
]
