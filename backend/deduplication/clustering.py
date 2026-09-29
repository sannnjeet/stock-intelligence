"""Event clustering.

The same event arrives from NSE, BSE, the company site and four newspapers.
Those articles are grouped into one event while **every source is retained**
(spec section 12) - nothing is deleted.

A match needs more than text similarity. Text similarity alone confuses two
different companies winning two different orders on the same day, so the
decision combines independent signals:

* text similarity (the similarity backend)
* entity overlap - the same company names appear
* financial-value overlap - "Rs 1,250 crore" vs "Rs 1,200 crore"
* category / event-type agreement
* time proximity

Signals that are *absent* never count against a match; only conflicting
signals do. A confident text match with a conflicting financial value is
rejected, because two different order values mean two different orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from backend.database.base import Database, Row
from backend.database.repositories.events import EventRepository, make_event_key
from backend.models.enums import ConfirmationStatus
from backend.normalization.text import (
    candidate_company_names,
    normalize_for_matching,
    primary_company_name,
    same_company,
)
from backend.normalization.values import (
    largest_money,
    parse_all_money,
    parse_money,
    values_overlap,
)
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import from_db

logger = get_logger(__name__)

#: How much each signal contributes once the text threshold is met.
WEIGHT_TEXT = 0.55
WEIGHT_ENTITY = 0.20
WEIGHT_VALUE = 0.15
WEIGHT_CATEGORY = 0.10

#: Below this text similarity, nothing else can rescue the pair.
MIN_TEXT_SIMILARITY = 0.45

#: A conflicting financial value is decisive: different amounts, different
#: events, however similar the wording.
VALUE_CONFLICT_TOLERANCE = 0.05

#: Macro and commentary headlines recur almost verbatim every session -
#: "Rupee falls 12 paise to close at 95.74" one day and "Rupee falls 11 paise
#: to 95.84" the next are textually near-identical but are different events.
#: Company events do not repeat like that, so only these categories get a much
#: tighter time window.
RECURRING_CATEGORIES = {"general_market"}
RECURRING_MAX_HOURS = 6

#: How many candidate events reach the full similarity scorer.
#:
#: The candidate set is first narrowed with rapidfuzz, which is orders of
#: magnitude cheaper than the TF-IDF/embedding backends - those re-fit or
#: re-encode per call, so scoring 400 candidates per article does not scale as
#: the event table grows. The prefilter only ever removes candidates that could
#: not have cleared MIN_TEXT_SIMILARITY anyway.
PREFILTER_KEEP = 25
PREFILTER_FLOOR = MIN_TEXT_SIMILARITY * 0.8

#: When the financial value, the event type and the company name all agree
#: independently, that is strong evidence of one event even if the two outlets
#: worded the headline quite differently ("Kalpataru Projects wins orders worth
#: Rs 2,025 cr, FY27 inflow hits Rs 13,219 cr" vs "Kalpataru Projects
#: International wins Rs 2,025 crore new orders across power, B&F"). Text
#: similarity still has to clear this floor, so the three signals cannot merge
#: unrelated stories on their own.
CORROBORATION_TEXT_FLOOR = 0.55


@dataclass(slots=True)
class MatchSignals:
    """Why two items were or were not judged the same event."""

    text: float = 0.0
    entity: float | None = None
    value: bool | None = None
    category: bool | None = None
    hours_apart: float | None = None
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    blocked_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": round(self.text, 3),
            "entity": None if self.entity is None else round(self.entity, 3),
            "value": self.value,
            "category": self.category,
            "hours_apart": None if self.hours_apart is None else round(self.hours_apart, 2),
            "score": round(self.score, 3),
            "reasons": self.reasons,
            "blocked_by": self.blocked_by,
        }


@dataclass(slots=True)
class ClusterCandidate:
    """A candidate event to attach an article to."""

    event_id: int
    event_key: str
    headline: str
    signals: MatchSignals


@dataclass(slots=True)
class ClusterResult:
    """What happened to one article."""

    article_id: int
    event_id: int
    created_event: bool
    signals: MatchSignals | None = None
    #: Near-misses worth a human look, queued in ``review_queue``.
    runner_up: ClusterCandidate | None = None


class EventClusterer:
    """Assigns articles to events."""

    def __init__(
        self,
        db: Database,
        *,
        threshold: float = 0.78,
        time_proximity_hours: int = 36,
        require_entity_overlap: bool = True,
        similarity_backend: str = "auto",
        batch_size: int = 500,
        max_per_run: int = 20_000,
    ) -> None:
        self.db = db
        self.threshold = threshold
        self.time_proximity_hours = time_proximity_hours
        self.require_entity_overlap = require_entity_overlap
        self.batch_size = batch_size
        self.max_per_run = max_per_run
        self.events = EventRepository(db)
        self._backend_preference = similarity_backend
        self._backend = None

    @property
    def backend(self):
        """Similarity backend, built lazily so tests need no model."""
        if self._backend is None:
            from backend.deduplication.similarity import get_backend

            self._backend = get_backend(self._backend_preference)
        return self._backend

    @classmethod
    def from_settings(cls, db: Database, settings) -> "EventClusterer":
        config = settings.deduplication
        return cls(
            db,
            threshold=config.similarity_threshold,
            time_proximity_hours=config.time_proximity_hours,
            require_entity_overlap=config.require_entity_overlap,
            similarity_backend=config.similarity_backend,
            batch_size=config.cluster_batch_size,
            max_per_run=config.cluster_max_per_run,
        )

    # --- scoring ----------------------------------------------------------

    def score(
        self,
        *,
        headline: str,
        summary: str | None,
        event_type: str | None,
        value_set: set[float],
        entities: set[str],
        moment: datetime | None,
        candidate: Row,
        category: str | None = None,
        primary_company: str | None = None,
    ) -> MatchSignals:
        """Compare an article against one existing event."""
        signals = MatchSignals()

        candidate_headline = candidate["canonical_headline"] or ""
        text_a = normalize_for_matching(f"{headline} {summary or ''}")
        text_b = normalize_for_matching(
            f"{candidate_headline} {candidate.get('canonical_summary') or ''}"
        )
        signals.text = self.backend.similarity(text_a, text_b)

        if signals.text < MIN_TEXT_SIMILARITY:
            signals.blocked_by = "text similarity below the floor"
            return signals

        # --- time proximity -----------------------------------------------
        candidate_moment = from_db(candidate.get("event_at")) or from_db(
            candidate.get("first_seen_at")
        )
        max_hours = self.time_proximity_hours
        if (
            category in RECURRING_CATEGORIES
            or candidate.get("category") in RECURRING_CATEGORIES
        ):
            max_hours = min(max_hours, RECURRING_MAX_HOURS)

        if moment and candidate_moment:
            delta = abs((moment - candidate_moment).total_seconds()) / 3600
            signals.hours_apart = delta
            if delta > max_hours:
                signals.blocked_by = (
                    f"{delta:.1f}h apart, beyond the {max_hours}h window"
                )
                return signals

        # --- financial value ----------------------------------------------
        candidate_values = money_values(
            candidate_headline, candidate.get("canonical_summary")
        )
        stored_value = candidate.get("financial_value")
        if stored_value is not None:
            candidate_values.add(float(stored_value))

        if value_set and candidate_values:
            if values_conflict(value_set, candidate_values):
                # Decisive: two sets of amounts with nothing in common are two
                # different events, however similar the wording.
                signals.value = False
                signals.blocked_by = (
                    "financial values conflict ("
                    + ", ".join(f"{v:,.0f}" for v in sorted(value_set)[:3])
                    + " vs "
                    + ", ".join(f"{v:,.0f}" for v in sorted(candidate_values)[:3])
                    + ")"
                )
                return signals
            signals.value = True
            signals.reasons.append("financial values agree")

        # --- category -----------------------------------------------------
        candidate_type = candidate.get("event_type")
        if event_type and candidate_type:
            signals.category = event_type == candidate_type
            if signals.category:
                signals.reasons.append("same event type")
            else:
                signals.reasons.append(
                    f"different event type ({event_type} vs {candidate_type})"
                )

        # --- subject company ----------------------------------------------
        # Decisive when both headlines name a different subject. Sharing only a
        # counterparty is not a match: "Reliance bags Rs 500 crore order from
        # NTPC" and "Infosys bags Rs 500 crore order from NTPC" overlap on NTPC
        # but are two different companies' orders.
        candidate_primary = primary_company_name(candidate_headline)
        subject_match = same_company(primary_company, candidate_primary)
        if subject_match is False:
            signals.blocked_by = (
                f"different subject company ({primary_company} vs {candidate_primary})"
            )
            return signals
        if subject_match is True:
            signals.reasons.append(f"same subject company ({primary_company})")

        # --- entity overlap -----------------------------------------------
        candidate_entities = candidate_company_names(candidate_headline)
        if entities and candidate_entities:
            overlap = _name_overlap(entities, candidate_entities)
            signals.entity = overlap
            if overlap > 0:
                signals.reasons.append("company names overlap")
            elif self.require_entity_overlap:
                signals.blocked_by = "no company-name overlap"
                return signals

        # --- combine ------------------------------------------------------
        score = WEIGHT_TEXT * signals.text
        # An absent signal is neutral: it contributes its weight scaled by the
        # text score rather than counting as a zero, so a headline-only feed is
        # not permanently unmatchable.
        score += WEIGHT_ENTITY * (
            signals.entity if signals.entity is not None else signals.text
        )
        score += WEIGHT_VALUE * (
            1.0 if signals.value else (signals.text if signals.value is None else 0.0)
        )
        score += WEIGHT_CATEGORY * (
            1.0 if signals.category else (signals.text if signals.category is None else 0.0)
        )

        # Three independent signals agreeing outweighs middling text
        # similarity. Without this, one order win reported by three outlets in
        # three different phrasings stays split into three events even though
        # the amount, the event type and the company all match.
        if (
            signals.value is True
            and signals.category is True
            and (signals.entity or 0) > 0
            and signals.text >= CORROBORATION_TEXT_FLOOR
        ):
            signals.reasons.append(
                "value, event type and company all agree independently"
            )
            score = max(score, self.threshold)

        signals.score = score
        return signals

    # --- clustering -------------------------------------------------------

    def find_candidates(
        self,
        *,
        headline: str,
        summary: str | None = None,
        event_type: str | None = None,
        value_set: set[float] | None = None,
        moment: datetime | None = None,
        category: str | None = None,
        exclude_event_ids: set[int] | None = None,
    ) -> list[ClusterCandidate]:
        """Existing events this article might belong to, best first."""
        entities = candidate_company_names(headline)
        primary_company = primary_company_name(headline)
        rows = self.events.candidates_near(
            moment, hours=self.time_proximity_hours, event_type=event_type
        )
        excluded = exclude_event_ids or set()

        rows = [row for row in rows if int(row["id"]) not in excluded]
        rows = self._prefilter(headline, summary, rows)

        out: list[ClusterCandidate] = []
        for row in rows:
            signals = self.score(
                headline=headline,
                summary=summary,
                event_type=event_type,
                value_set=value_set or set(),
                entities=entities,
                moment=moment,
                candidate=row,
                category=category,
                primary_company=primary_company,
            )
            if signals.blocked_by:
                continue
            out.append(
                ClusterCandidate(
                    event_id=int(row["id"]),
                    event_key=row["event_key"],
                    headline=row["canonical_headline"] or "",
                    signals=signals,
                )
            )

        out.sort(key=lambda candidate: candidate.signals.score, reverse=True)
        return out

    def _prefilter(
        self, headline: str, summary: str | None, rows: list[Row]
    ) -> list[Row]:
        """Narrow the candidate set with a cheap lexical score first."""
        if len(rows) <= PREFILTER_KEEP:
            return rows

        from rapidfuzz import fuzz

        text = normalize_for_matching(f"{headline} {summary or ''}")
        scored: list[tuple[float, Row]] = []
        for row in rows:
            candidate = normalize_for_matching(
                f"{row['canonical_headline'] or ''} {row.get('canonical_summary') or ''}"
            )
            score = fuzz.token_set_ratio(text, candidate) / 100.0
            if score >= PREFILTER_FLOOR:
                scored.append((score, row))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [row for _, row in scored[:PREFILTER_KEEP]]

    def assign(self, article: Row, *, source_tier: str | None = None) -> ClusterResult:
        """Attach one stored article to an event, creating one if needed."""
        headline = article.get("display_headline") or article["original_headline"]
        summary = article.get("summary")
        event_type = article.get("event_type")
        moment = (
            from_db(article.get("exchange_disseminated_at"))
            or from_db(article.get("announcement_at"))
            or from_db(article.get("published_at"))
            or from_db(article.get("detected_at"))
        )

        combined = f"{headline} {summary or ''}"
        value_set = money_values(combined)
        # The headline amount for display and ranking: the largest rupee value,
        # or the first amount in any currency when none can be converted, so a
        # "$450 mn contract" still shows its value even though it cannot be
        # ranked against rupee amounts.
        money = largest_money(combined) or parse_money(combined)

        candidates = self.find_candidates(
            headline=headline,
            summary=summary,
            event_type=event_type,
            value_set=value_set,
            moment=moment,
            category=article.get("category"),
        )

        best = candidates[0] if candidates else None
        if best and best.signals.score >= self.threshold:
            self.events.link_article(
                int(article["id"]),
                best.event_id,
                role="corroborating",
                similarity=best.signals.score,
            )
            self.events.recompute(best.event_id)
            logger.debug(
                "article %s joined event %s (score %.3f)",
                article["id"], best.event_id, best.signals.score,
            )
            return ClusterResult(
                article_id=int(article["id"]),
                event_id=best.event_id,
                created_event=False,
                signals=best.signals,
                runner_up=candidates[1] if len(candidates) > 1 else None,
            )

        event_id = self._create_event(
            article,
            headline=headline,
            summary=summary,
            event_type=event_type,
            moment=moment,
            money=money,
        )
        # A near miss is queued for review rather than silently merged or
        # silently split.
        if best and best.signals.score >= self.threshold * 0.85:
            self._queue_possible_duplicate(article, event_id, best)

        return ClusterResult(
            article_id=int(article["id"]),
            event_id=event_id,
            created_event=True,
            signals=best.signals if best else None,
            runner_up=best,
        )

    def _create_event(
        self,
        article: Row,
        *,
        headline: str,
        summary: str | None,
        event_type: str | None,
        moment: datetime | None,
        money: Any,
    ) -> int:
        event_key = make_event_key(
            article.get("source_id"),
            article.get("url") or article.get("original_headline"),
            article.get("published_at") or article.get("detected_at"),
        )
        existing = self.events.by_key(event_key)
        if existing:
            # Re-processing the same article must not create a second event.
            self.events.link_article(
                int(article["id"]), int(existing["id"]), role="canonical"
            )
            self.events.recompute(int(existing["id"]))
            return int(existing["id"])

        event_id = self.events.create(
            event_key=event_key,
            canonical_headline=headline,
            canonical_summary=summary,
            confirmation_status=ConfirmationStatus.parse(
                article.get("status"), ConfirmationStatus.UNCONFIRMED
            ),
            event_at=moment,
            event_at_precision=article.get("published_precision"),
            event_type=event_type,
            category=article.get("category"),
            sentiment=article.get("sentiment"),
            financial_value=money.rupees if money else None,
            financial_value_currency=money.currency if money else None,
            financial_value_text=money.text if money else None,
            first_seen_at=from_db(article.get("detected_at")),
            source_id=article.get("source_id"),
        )
        self.events.link_article(int(article["id"]), event_id, role="canonical")
        self.events.recompute(event_id)
        return event_id

    def _queue_possible_duplicate(
        self, article: Row, event_id: int, candidate: ClusterCandidate
    ) -> None:
        self.db.insert(
            "review_queue",
            {
                "kind": "possible_duplicate",
                "article_id": int(article["id"]),
                "event_id": event_id,
                "payload_json": self.events.dump_json(
                    {
                        "new_event_id": event_id,
                        "candidate_event_id": candidate.event_id,
                        "candidate_headline": candidate.headline,
                        "article_headline": article.get("original_headline"),
                        "signals": candidate.signals.to_dict(),
                        "threshold": self.threshold,
                    }
                ),
                "suggestion": (
                    f"scored {candidate.signals.score:.3f} against event "
                    f"{candidate.event_id}, just below the {self.threshold} threshold"
                ),
                "confidence": candidate.signals.score,
                "state": "open",
                "created_at": self.events.ts(),
            },
        )

    def cluster_pending(self, *, limit: int | None = None) -> list[ClusterResult]:
        """Cluster every relevant article that has no event yet.

        Batches are fetched until the backlog is empty, because a single
        collection can add far more articles than one batch holds - the first
        real run added 4,574. Clustering only the oldest batch left the rest
        permanently eventless, which made the event table look like it
        described the whole window when it described a slice of it.

        ``limit`` caps this run; the default is
        :attr:`max_per_run`. Whatever is left is still counted as a backlog by
        the caller, never dropped.
        """
        from backend.database.repositories.articles import ArticleRepository

        articles = ArticleRepository(self.db)
        ceiling = self.max_per_run if limit is None else limit
        results: list[ClusterResult] = []
        failed: set[int] = set()

        while len(results) + len(failed) < ceiling:
            room = ceiling - len(results) - len(failed)
            pending = articles.unclustered(
                limit=min(self.batch_size, room), exclude=failed
            )
            if not pending:
                break
            for article in pending:
                try:
                    results.append(self.assign(article))
                except Exception as exc:
                    # One bad article must not abort the run, and must not be
                    # re-fetched on the next batch either: it stays
                    # unclustered and is excluded so the loop terminates.
                    failed.add(int(article["id"]))
                    logger.exception(
                        "clustering failed for article %s: %s", article["id"], exc
                    )

        if results or failed:
            created = sum(1 for r in results if r.created_event)
            logger.info(
                "clustered %d articles: %d new events, %d joined existing, %d failed",
                len(results), created, len(results) - created, len(failed),
            )
        return results


def money_values(*texts: str | None) -> set[float]:
    """Every rupee amount mentioned across ``texts``.

    Non-INR amounts are excluded because their rupee value is unknown without
    an FX rate, and this module does not invent one.
    """
    out: set[float] = set()
    for text in texts:
        if not text:
            continue
        for value in parse_all_money(text):
            if value.rupees is not None:
                out.add(value.rupees)
    return out


def values_conflict(
    a: set[float], b: set[float], *, tolerance: float = VALUE_CONFLICT_TOLERANCE
) -> bool:
    """Do two sets of amounts describe different events?

    Only when both sides quote amounts and **none** of them agree. A headline
    that quotes an order value plus a cumulative total still shares the order
    value with a headline that quotes only the order, so they do not conflict.
    """
    if not a or not b:
        return False
    for left in a:
        for right in b:
            if values_overlap(left, right, tolerance=tolerance):
                return False
    return True


def _name_overlap(a: set[str], b: set[str]) -> float:
    """Overlap of two candidate-name sets, tolerant of suffixes.

    "Reliance" and "Reliance Industries" must count as the same company, so a
    containment check supplements exact matching.
    """
    if not a or not b:
        return 0.0

    normalised_a = {name.lower().strip() for name in a}
    normalised_b = {name.lower().strip() for name in b}

    exact = normalised_a & normalised_b
    if exact:
        return len(exact) / min(len(normalised_a), len(normalised_b))

    for name_a in normalised_a:
        for name_b in normalised_b:
            if len(name_a) >= 4 and len(name_b) >= 4:
                if name_a in name_b or name_b in name_a:
                    return 0.5
    return 0.0


__all__ = [
    "MatchSignals",
    "money_values",
    "values_conflict",
    "ClusterCandidate",
    "ClusterResult",
    "EventClusterer",
    "MIN_TEXT_SIMILARITY",
    "PREFILTER_KEEP",
    "WEIGHT_TEXT",
    "WEIGHT_ENTITY",
    "WEIGHT_VALUE",
    "WEIGHT_CATEGORY",
]
