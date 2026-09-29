"""Confirmation-status engine (spec section 4).

The rules, in the order they apply:

1. **A source's tier sets the floor.** An official exchange, company or
   regulator filing is ``CONFIRMED`` because it *is* the record. A credible
   news organisation is ``REPORTED``. A smaller identifiable outlet is
   ``UNCONFIRMED``. Anonymous or social chatter is ``RUMOUR``.
2. **Corroboration raises importance, never confirmation.** Five newspapers
   reporting the same thing is still ``REPORTED``. Only an official source
   confirms.
3. **A denial resolves.** When a company tells the exchange that a report is
   incorrect, the event becomes ``DENIED`` - and the original report stays
   attached to it, because the fact that it was reported is itself part of the
   record.
4. **Nothing is overwritten.** Every transition is appended to
   ``status_history`` with its own timestamp and the evidence that caused it.

Clarification requests and company replies get special handling because they
are the mechanism by which a ``REPORTED`` item is resolved: the exchange asks
about a news report, the company answers, and the answer either confirms or
denies it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from backend.database.base import Database, Row
from backend.database.repositories.events import EventRepository
from backend.models.enums import (
    STATUS_STRENGTH,
    ConfirmationStatus,
    EventType,
    SourceTier,
)
from backend.normalization.text import primary_company_name, same_company
from backend.sources.base import TIER_DEFAULT_STATUS
from backend.sources.official import looks_like_clarification, looks_like_denial
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import from_db

logger = get_logger(__name__)

#: Tiers whose word is the official record.
OFFICIAL_TIERS = frozenset(
    {
        SourceTier.OFFICIAL_EXCHANGE.value,
        SourceTier.OFFICIAL_COMPANY.value,
        SourceTier.OFFICIAL_REGULATOR.value,
    }
)

#: How far back to look for the report a clarification is answering. A company
#: normally replies within a day or two of the exchange asking.
CLARIFICATION_LOOKBACK = timedelta(days=7)

#: Event types that mark a clarification exchange.
CLARIFICATION_TYPES = frozenset(
    {EventType.CLARIFICATION_REQUEST.value, EventType.CLARIFICATION_REPLY.value}
)


@dataclass(slots=True)
class StatusDecision:
    """The status an item or event should carry, and why."""

    status: ConfirmationStatus
    reason: str
    #: True when this decision resolves an earlier report.
    resolves: bool = False
    #: The event this item is answering, when it is a clarification reply.
    parent_event_id: int | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "resolves": self.resolves,
            "parent_event_id": self.parent_event_id,
            "evidence": self.evidence,
        }


# --------------------------------------------------------------------------- #
# per-article status
# --------------------------------------------------------------------------- #

def status_for_article(
    *,
    tier: SourceTier | str,
    headline: str | None = None,
    summary: str | None = None,
    body: str | None = None,
    is_clarification: bool = False,
) -> StatusDecision:
    """The status one item carries on its own.

    An official filing that denies a report is ``DENIED`` rather than
    ``CONFIRMED``: it confirms only that the report was wrong.
    """
    tier_value = str(tier)
    parsed_tier = SourceTier.parse(tier_value, SourceTier.OTHER_NEWS)
    base = TIER_DEFAULT_STATUS.get(parsed_tier, ConfirmationStatus.UNCONFIRMED)

    if tier_value in OFFICIAL_TIERS and looks_like_denial(headline, summary, body):
        return StatusDecision(
            status=ConfirmationStatus.DENIED,
            reason="official filing denies or refutes a report",
            resolves=True,
            evidence={"tier": tier_value, "denial": True},
        )

    if is_clarification or looks_like_clarification(headline, summary, body):
        # A clarification is itself an official event. Whether it resolves
        # anything depends on finding the report it answers, which
        # `resolve_clarification` does with the database.
        return StatusDecision(
            status=base,
            reason=f"{tier_value} clarification filing",
            resolves=tier_value in OFFICIAL_TIERS,
            evidence={"tier": tier_value, "clarification": True},
        )

    return StatusDecision(
        status=base, reason=f"tier {tier_value}", evidence={"tier": tier_value}
    )


def classify_clarification(
    headline: str | None, summary: str | None = None, body: str | None = None
) -> EventType | None:
    """Is this a clarification *request* or a *reply*?

    The exchange asks; the company answers. Distinguishing them matters
    because only the reply can resolve the original report.
    """
    text = " ".join(part for part in (headline, summary, body) if part)
    if not text or not looks_like_clarification(text):
        return None

    import re

    asked = re.search(
        # "had sought" as well as "has sought": NSE writes both, and the past
        # perfect is the one it uses on the reply notice.
        r"\b(?:exchange\s+(?:ha[sd]\s+)?(?:sought|seeks|requested)|"
        r"clarification\s+(?:sought|requested)|"
        r"seeking\s+clarification|"
        r"price\s*(?:\s|&|and)\s*volume\s+movement|"
        # The exchange's unprompted query on an unusual move.
        r"significant\s+(?:movement\s+in\s+price|increase\s+in\s+volume)|"
        r"spurt\s+in\s+(?:volume|price))\b",
        text,
        re.IGNORECASE,
    )
    replied = re.search(
        r"\b(?:clarification\s+(?:on|regarding|with\s+respect\s+to)|"
        r"reply\s+to|response\s+to|"
        r"company\s+(?:has\s+)?clarif\w*|"
        # A Regulation 30(11) rumour verification is filed by the company, so
        # "X has informed the Exchange about ..." is an answer, not a question.
        r"ha[sd]\s+informed\s+the\s+exchange|"
        r"in\s+response\s+to\s+(?:your|the)\s+(?:letter|email|query))\b",
        text,
        re.IGNORECASE,
    )

    if replied and not asked:
        return EventType.CLARIFICATION_REPLY
    if asked and not replied:
        return EventType.CLARIFICATION_REQUEST
    # Both or neither: a filing that quotes the exchange's question while
    # answering it is a reply, because the company is the one filing.
    return EventType.CLARIFICATION_REPLY if replied else EventType.CLARIFICATION_REQUEST


# --------------------------------------------------------------------------- #
# per-event status
# --------------------------------------------------------------------------- #

def aggregate_status(articles: list[Row]) -> StatusDecision:
    """The status an event carries, from every article attached to it.

    Derived, never accumulated, so it can never claim more than the evidence
    supports.
    """
    if not articles:
        return StatusDecision(
            status=ConfirmationStatus.UNCONFIRMED, reason="no articles attached"
        )

    statuses = [
        ConfirmationStatus.parse(row.get("status"), ConfirmationStatus.UNCONFIRMED)
        for row in articles
    ]

    # A denial resolves the event whatever else is attached.
    if ConfirmationStatus.DENIED in statuses:
        denier = next(
            (row for row in articles if row.get("status") == ConfirmationStatus.DENIED.value),
            articles[-1],
        )
        return StatusDecision(
            status=ConfirmationStatus.DENIED,
            reason=f"denied by {denier.get('source_name') or 'an official source'}",
            resolves=True,
            evidence={"denied_by": denier.get("source_name")},
        )

    official = [row for row in articles if row.get("source_tier") in OFFICIAL_TIERS]
    if official:
        return StatusDecision(
            status=ConfirmationStatus.CONFIRMED,
            reason=(
                f"official filing from {official[0].get('source_name')}"
                if len(official) == 1
                else f"{len(official)} official filings"
            ),
            evidence={
                "official_sources": [row.get("source_name") for row in official][:5]
            },
        )

    strongest = max(statuses, key=lambda status: STATUS_STRENGTH.get(status, 0))
    distinct_sources = {row.get("source_id") for row in articles}
    return StatusDecision(
        status=strongest,
        reason=(
            f"{len(distinct_sources)} non-official source(s); "
            "corroboration raises importance, not confirmation"
        ),
        evidence={"source_count": len(distinct_sources)},
    )


# --------------------------------------------------------------------------- #
# clarification resolution
# --------------------------------------------------------------------------- #

class StatusEngine:
    """Applies the status rules against the database."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.events = EventRepository(db)

    # --- clarifications ---------------------------------------------------

    def find_reported_event_for(
        self,
        *,
        company: str | None,
        moment: datetime | None,
        exclude_event_id: int | None = None,
        lookback: timedelta = CLARIFICATION_LOOKBACK,
    ) -> Row | None:
        """The recent REPORTED event about ``company`` that a filing answers.

        Matched on the subject company and recency only. If the company cannot
        be identified, nothing is linked - guessing which report a denial
        refers to would be worse than leaving it unlinked.
        """
        if not company or moment is None:
            return None

        from backend.utils.timeutils import to_db

        rows = self.db.query(
            """
            SELECT * FROM events
            WHERE confirmation_status IN (?, ?, ?)
              AND COALESCE(event_at, first_seen_at) >= ?
              AND COALESCE(event_at, first_seen_at) <= ?
              AND (event_type IS NULL OR event_type NOT IN (?, ?))
            ORDER BY COALESCE(event_at, first_seen_at) DESC
            LIMIT 60
            """,
            [
                ConfirmationStatus.REPORTED.value,
                ConfirmationStatus.UNCONFIRMED.value,
                ConfirmationStatus.RUMOUR.value,
                to_db(moment - lookback),
                to_db(moment + timedelta(hours=6)),
                EventType.CLARIFICATION_REQUEST.value,
                EventType.CLARIFICATION_REPLY.value,
            ],
        )

        for row in rows:
            if exclude_event_id is not None and int(row["id"]) == exclude_event_id:
                continue
            if same_company(company, primary_company_name(row["canonical_headline"])) is True:
                return row
        return None

    def resolve_clarification(
        self,
        *,
        event_id: int,
        article: Row,
        company: str | None = None,
    ) -> StatusDecision | None:
        """Link a clarification filing to the report it answers, and resolve it.

        Returns the decision applied to the **parent** event, or ``None`` when
        no report could be identified - in which case the clarification stands
        as its own event and nothing is guessed.
        """
        headline = article.get("display_headline") or article.get("original_headline") or ""
        summary = article.get("summary")
        tier = article.get("source_tier")

        if tier not in OFFICIAL_TIERS:
            return None
        if not looks_like_clarification(headline, summary):
            return None

        subject = company or primary_company_name(headline)
        moment = (
            from_db(article.get("exchange_disseminated_at"))
            or from_db(article.get("announcement_at"))
            or from_db(article.get("published_at"))
            or from_db(article.get("detected_at"))
        )

        parent = self.find_reported_event_for(
            company=subject, moment=moment, exclude_event_id=event_id
        )
        if parent is None:
            logger.debug(
                "clarification for %r has no matching prior report; left unlinked",
                subject,
            )
            return None

        parent_id = int(parent["id"])
        denies = looks_like_denial(headline, summary, article.get("body"))
        new_status = (
            ConfirmationStatus.DENIED if denies else ConfirmationStatus.CONFIRMED
        )

        # Link the clarification to the report it answers, both ways.
        self.events.update_by_id(event_id, {"parent_event_id": parent_id})
        self.db.upsert(
            "announcements",
            {
                "source_id": article["source_id"],
                "security_id": None,
                "exchange": _exchange_of(article),
                "external_id": article.get("external_id") or f"clar:{article['id']}",
                "subject": headline[:500],
                "detected_at": article.get("detected_at"),
                "is_clarification": 1,
                "clarification_for_event_id": parent_id,
                "event_id": event_id,
                "article_id": int(article["id"]),
                "created_at": self.events.ts(),
            },
            conflict_columns=["exchange", "external_id"],
            update_columns=[
                "is_clarification",
                "clarification_for_event_id",
                "event_id",
                "article_id",
            ],
        )

        previous = parent["confirmation_status"]
        if previous != new_status.value:
            self.events.update_by_id(
                parent_id,
                {
                    "confirmation_status": new_status.value,
                    "denied": 1 if denies else 0,
                    "updated_at": self.events.ts(),
                },
            )
            self.events.history.record(
                to_status=new_status,
                from_status=previous,
                event_id=parent_id,
                article_id=int(article["id"]),
                source_id=int(article["source_id"]),
                changed_at=moment,
                reason=(
                    "company denied the report in a filing to the exchange"
                    if denies
                    else "company confirmed the report in a filing to the exchange"
                ),
                evidence_url=article.get("url"),
            )
            logger.info(
                "clarification resolved event %s: %s -> %s",
                parent_id, previous, new_status.value,
            )

        return StatusDecision(
            status=new_status,
            reason=(
                "denied by the company in a clarification filing"
                if denies
                else "confirmed by the company in a clarification filing"
            ),
            resolves=True,
            parent_event_id=parent_id,
            evidence={"clarification_article_id": int(article["id"])},
        )

    # --- event refresh ----------------------------------------------------

    def refresh_event(self, event_id: int) -> StatusDecision:
        """Recompute one event's status and record any transition."""
        articles = self.events.articles(event_id)
        decision = aggregate_status(articles)

        event = self.events.get(event_id)
        if event is None:
            return decision

        previous = event["confirmation_status"]
        if previous == decision.status.value:
            return decision

        trigger = next(
            (row for row in articles if row.get("status") == decision.status.value),
            articles[-1] if articles else None,
        )
        self.events.update_by_id(
            event_id,
            {
                "confirmation_status": decision.status.value,
                "denied": 1 if decision.status is ConfirmationStatus.DENIED else 0,
                "updated_at": self.events.ts(),
            },
        )
        self.events.history.record(
            to_status=decision.status,
            from_status=previous,
            event_id=event_id,
            article_id=int(trigger["id"]) if trigger else None,
            source_id=int(trigger["source_id"]) if trigger else None,
            changed_at=from_db(trigger["best_at"]) if trigger and trigger.get("best_at") else None,
            reason=decision.reason,
            evidence_url=trigger.get("url") if trigger else None,
        )
        return decision

    def refresh_recent(self, *, limit: int = 500) -> dict[str, int]:
        """Refresh the status of recently touched events.

        Run after a collection pass, so an official filing that arrived after
        a news report promotes the event it belongs to.
        """
        rows = self.db.query(
            "SELECT id FROM events ORDER BY updated_at DESC LIMIT ?", [limit]
        )
        counts: dict[str, int] = {}
        for row in rows:
            decision = self.refresh_event(int(row["id"]))
            counts[decision.status.value] = counts.get(decision.status.value, 0) + 1
        return counts

    def resolve_pending_clarifications(self, *, limit: int = 200) -> int:
        """Link any unlinked official clarification filings to their reports."""
        rows = self.db.query(
            """
            SELECT a.*, s.tier AS source_tier, s.name AS source_name,
                   ae.event_id AS event_id
            FROM articles a
            JOIN sources s ON s.id = a.source_id
            JOIN article_events ae ON ae.article_id = a.id
            JOIN events e ON e.id = ae.event_id
            WHERE s.tier IN (?, ?, ?)
              AND e.parent_event_id IS NULL
            ORDER BY a.detected_at DESC
            LIMIT ?
            """,
            [
                SourceTier.OFFICIAL_EXCHANGE.value,
                SourceTier.OFFICIAL_COMPANY.value,
                SourceTier.OFFICIAL_REGULATOR.value,
                limit,
            ],
        )
        resolved = 0
        for row in rows:
            headline = row.get("display_headline") or row.get("original_headline") or ""
            if not looks_like_clarification(headline, row.get("summary")):
                continue
            decision = self.resolve_clarification(
                event_id=int(row["event_id"]), article=row
            )
            if decision is not None:
                resolved += 1
        if resolved:
            logger.info("resolved %d clarification filing(s) to their reports", resolved)
        return resolved


def _exchange_of(article: Row) -> str:
    """Which authority filed this, from the announcement payload."""
    import json

    raw = article.get("raw_metadata_json")
    if raw:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = {}
        announcement = payload.get("announcement") or {}
        exchange = announcement.get("exchange")
        if exchange:
            return str(exchange)
    return "COMPANY"


__all__ = [
    "OFFICIAL_TIERS",
    "CLARIFICATION_LOOKBACK",
    "CLARIFICATION_TYPES",
    "StatusDecision",
    "StatusEngine",
    "status_for_article",
    "classify_clarification",
    "aggregate_status",
]
