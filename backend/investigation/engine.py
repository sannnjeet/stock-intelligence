"""The "why is this stock moving?" engine (spec section 8).

Given a movement, it searches every source the system has - NSE, BSE, company
filings, news, sector news, regulators, and unofficial leads - correlates their
timestamps against the move, and states what the evidence supports.

The discipline that matters here is what it refuses to say. Every conclusion
comes from :class:`ConclusionCode`, a closed set of evidence-based phrasings,
and the engine reaches for the weakest one the evidence supports rather than
the most satisfying:

* news *before* the move is a **possible** catalyst, never the cause;
* the move starting first is reported as such, because ruling a story out is
  more useful than leaving it ambiguous;
* inside the tolerance window the answer is that the timing does not decide it;
* when several stocks in the sector moved together, that is said, because a
  company-specific explanation would be misleading;
* when nothing is found, "no obvious news catalyst found" is the answer - not
  silence, and not the nearest available story.

Every source consulted is recorded, including the ones that returned nothing,
so a thin investigation is distinguishable from a thorough one that found
little.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from backend.database.base import Database, Row
from backend.database.repositories.base import BaseRepository
from backend.investigation.timing import (
    NEAR_SIMULTANEOUS_SECONDS,
    Timeline,
    TimingFact,
    add_event_fact,
    build_timeline,
    classify,
    describe_delta,
    in_dissemination_gap,
    window_for,
)
from backend.models.enums import (
    CONCLUSION_TEXT,
    ConclusionCode,
    ConfirmationStatus,
    EventRelation,
    InvestigationStatus,
    TimingRelation,
)
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import from_db, now_utc, to_db

logger = get_logger(__name__)

#: How many other stocks in the sector must have moved for a move to be called
#: sector-wide rather than company-specific.
SECTOR_WIDE_MIN_PEERS = 3

#: And across the whole market: this many other stocks' price moves the same way in
#: the window (about 5% of the scanned NIFTY 500 + F&O names).
MARKET_WIDE_MIN_STOCKS = 25
#: The alerts that are a price move - not a volume or volatility reading, which a
#: quiet stock can set off without moving.
PRICE_MOVES = ("price_window", "day_move", "upper_circuit", "lower_circuit")

#: The sources an investigation consults, in the spec's own order. Recorded on
#: every investigation - including the ones that found nothing - so a thin
#: result is distinguishable from a thorough search that came up empty.
SOURCE_GROUPS = (
    "NSE announcements",
    "BSE announcements",
    "Company filings",
    "News sources",
    "Sector news",
    "Regulatory sources",
    "Unofficial leads",
)


@dataclass(slots=True)
class Finding:
    """One piece of evidence, with its timing against the movement."""

    event_id: int
    headline: str
    status: str
    relation: str
    timing_relation: str | None
    delta_seconds: int | None
    at: datetime | None
    sources: list[str] = field(default_factory=list)
    event_type: str | None = None
    sentiment: str | None = None
    is_official: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "headline": self.headline,
            "status": self.status,
            "relation": self.relation,
            "timing_relation": self.timing_relation,
            "delta_seconds": self.delta_seconds,
            "timing_text": describe_delta(self.delta_seconds),
            "at": to_db(self.at) if self.at else None,
            "sources": self.sources,
            "event_type": self.event_type,
            "sentiment": self.sentiment,
            "is_official": self.is_official,
        }


@dataclass(slots=True)
class Investigation:
    """The outcome of investigating one movement."""

    security_id: int
    symbol: str | None = None
    company_name: str | None = None
    movement_alert_id: int | None = None
    started_at: datetime = field(default_factory=now_utc)
    completed_at: datetime | None = None
    status: str = InvestigationStatus.RUNNING.value

    movement_start_at: datetime | None = None
    movement_trigger_at: datetime | None = None
    change_pct: float | None = None
    change_from_prev_close_pct: float | None = None
    volume_ratio: float | None = None

    findings: list[Finding] = field(default_factory=list)
    timeline: Timeline = field(default_factory=Timeline)
    sources_checked: dict[str, int] = field(default_factory=dict)
    peer_movers: list[str] = field(default_factory=list)
    market_movers: int = 0

    conclusion_code: str = ConclusionCode.NO_CATALYST_FOUND.value
    conclusion: str = ""
    timing_relation: str | None = None
    lead_lag_seconds: int | None = None
    #: Factors the investigation could not check, named rather than implied.
    unavailable: list[str] = field(default_factory=list)
    investigation_id: int | None = None

    # --- counts the dashboard shows ---------------------------------------

    @property
    def confirmed_count(self) -> int:
        return sum(1 for f in self.findings if f.status == ConfirmationStatus.CONFIRMED.value)

    @property
    def reported_count(self) -> int:
        return sum(1 for f in self.findings if f.status == ConfirmationStatus.REPORTED.value)

    @property
    def unconfirmed_count(self) -> int:
        return sum(1 for f in self.findings if f.status == ConfirmationStatus.UNCONFIRMED.value)

    @property
    def rumour_count(self) -> int:
        return sum(1 for f in self.findings if f.status == ConfirmationStatus.RUMOUR.value)

    def summary(self) -> str:
        bits = []
        if self.change_pct is not None:
            bits.append(f"{self.change_pct:+.2f}%")
        bits.append(f"{len(self.findings)} finding(s)")
        bits.append(self.conclusion_code)
        return "; ".join(bits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "investigation_id": self.investigation_id,
            "security_id": self.security_id,
            "symbol": self.symbol,
            "company_name": self.company_name,
            "movement_alert_id": self.movement_alert_id,
            "status": self.status,
            "started_at": to_db(self.started_at),
            "completed_at": to_db(self.completed_at) if self.completed_at else None,
            "movement": {
                "start_at": to_db(self.movement_start_at) if self.movement_start_at else None,
                "trigger_at": (
                    to_db(self.movement_trigger_at) if self.movement_trigger_at else None
                ),
                "change_pct": self.change_pct,
                "change_from_prev_close_pct": self.change_from_prev_close_pct,
                "volume_ratio": self.volume_ratio,
            },
            "counts": {
                "confirmed": self.confirmed_count,
                "reported": self.reported_count,
                "unconfirmed": self.unconfirmed_count,
                "rumour": self.rumour_count,
                "total": len(self.findings),
            },
            "conclusion_code": self.conclusion_code,
            "conclusion": self.conclusion,
            "timing_relation": self.timing_relation,
            "lead_lag_seconds": self.lead_lag_seconds,
            "lead_lag_text": describe_delta(self.lead_lag_seconds),
            "sources_checked": self.sources_checked,
            "peer_movers": self.peer_movers,
            "market_movers": self.market_movers,
            "unavailable": self.unavailable,
            "timeline": self.timeline.to_dict(),
            "findings": [finding.to_dict() for finding in self.findings],
        }


class InvestigationEngine:
    """Investigates a movement against everything the system has collected."""

    def __init__(
        self,
        db: Database,
        *,
        tolerance_seconds: int = NEAR_SIMULTANEOUS_SECONDS,
        lookback_minutes: int | None = None,
    ) -> None:
        self.db = db
        self.tolerance_seconds = tolerance_seconds
        self.lookback_minutes = lookback_minutes

    # --- entry points -------------------------------------------------------

    def investigate_alert(self, alert_id: int) -> Investigation | None:
        """Investigate a stored movement alert."""
        alert = self.db.query_one(
            """
            SELECT m.*, s.nse_symbol, s.company_name, s.sector_id
            FROM movement_alerts m
            JOIN securities s ON s.id = m.security_id
            WHERE m.id = ?
            """,
            [alert_id],
        )
        if alert is None:
            logger.warning("no movement alert with id %s", alert_id)
            return None

        return self.investigate(
            security_id=int(alert["security_id"]),
            movement_start_at=from_db(alert["start_time"]),
            movement_trigger_at=from_db(alert["trigger_time"]),
            change_pct=alert["change_pct"],
            change_from_prev_close_pct=alert["change_from_prev_close_pct"],
            volume_ratio=alert["volume_ratio"],
            movement_alert_id=alert_id,
            symbol=alert["nse_symbol"],
            company_name=alert["company_name"],
            sector_id=alert["sector_id"],
        )

    def investigate(
        self,
        *,
        security_id: int,
        movement_start_at: datetime | None,
        movement_trigger_at: datetime | None = None,
        change_pct: float | None = None,
        change_from_prev_close_pct: float | None = None,
        volume_ratio: float | None = None,
        movement_alert_id: int | None = None,
        symbol: str | None = None,
        company_name: str | None = None,
        sector_id: int | None = None,
    ) -> Investigation:
        """Search every source, correlate the timing, state the evidence."""
        if symbol is None or company_name is None or sector_id is None:
            row = self.db.query_one(
                "SELECT nse_symbol, company_name, sector_id FROM securities WHERE id = ?",
                [security_id],
            )
            if row is not None:
                symbol = symbol or row["nse_symbol"]
                company_name = company_name or row["company_name"]
                sector_id = sector_id if sector_id is not None else row["sector_id"]

        investigation = Investigation(
            security_id=security_id,
            symbol=symbol,
            company_name=company_name,
            movement_alert_id=movement_alert_id,
            movement_start_at=movement_start_at,
            movement_trigger_at=movement_trigger_at,
            change_pct=change_pct,
            change_from_prev_close_pct=change_from_prev_close_pct,
            volume_ratio=volume_ratio,
        )
        investigation.timeline = build_timeline(
            movement_start=movement_start_at,
            movement_trigger=movement_trigger_at,
            tolerance_seconds=self.tolerance_seconds,
        )

        if volume_ratio is None:
            investigation.unavailable.append(
                "volume ratio (no volume baseline for this security)"
            )

        span = window_for(
            movement_start_at,
            movement_trigger_at,
            lookback_minutes=self.lookback_minutes or 180,
        )
        if span is None:
            investigation.unavailable.append(
                "news search (the movement has no known start time)"
            )
            investigation.status = InvestigationStatus.COMPLETE.value
            investigation.completed_at = now_utc()
            investigation.conclusion_code = ConclusionCode.NO_CATALYST_FOUND.value
            investigation.conclusion = CONCLUSION_TEXT[investigation.conclusion_code]
            return investigation

        start, end = span
        self._collect_company_events(investigation, start, end)
        self._collect_filing_timing(investigation, start, end)
        self._collect_sector_and_market(investigation, start, end, sector_id)
        self._conclude(investigation)

        investigation.status = InvestigationStatus.COMPLETE.value
        investigation.completed_at = now_utc()
        return investigation

    # --- searching ----------------------------------------------------------

    def _collect_company_events(
        self, investigation: Investigation, start: datetime, end: datetime
    ) -> None:
        """Events about this security inside the search window."""
        rows = self.db.query(
            """
            SELECT e.*, s.nse_symbol
            FROM events e
            LEFT JOIN securities s ON s.id = e.primary_security_id
            WHERE e.primary_security_id = ?
              AND COALESCE(e.event_at, e.first_seen_at) >= ?
              AND COALESCE(e.event_at, e.first_seen_at) <= ?
            ORDER BY COALESCE(e.event_at, e.first_seen_at)
            """,
            [investigation.security_id, to_db(start), to_db(end)],
        )

        # Also anything recorded as *related* rather than primary, so a
        # two-company headline still surfaces for both of them.
        related = self.db.query(
            """
            SELECT e.*, NULL AS nse_symbol
            FROM events e
            JOIN event_securities es ON es.event_id = e.id
            WHERE es.security_id = ? AND es.relation != 'primary'
              AND COALESCE(e.event_at, e.first_seen_at) >= ?
              AND COALESCE(e.event_at, e.first_seen_at) <= ?
            """,
            [investigation.security_id, to_db(start), to_db(end)],
        )

        seen: set[int] = set()
        counts = {name: 0 for name in SOURCE_GROUPS}

        for row in list(rows) + list(related):
            event_id = int(row["id"])
            if event_id in seen:
                continue
            seen.add(event_id)

            moment = from_db(row["event_at"]) or from_db(row["first_seen_at"])
            sources = self._sources_for(event_id)
            official = int(row["official_source_count"] or 0) > 0

            relation, delta = classify(
                investigation.movement_start_at,
                moment,
                tolerance_seconds=self.tolerance_seconds,
            )
            finding = Finding(
                event_id=event_id,
                headline=row["canonical_headline"],
                status=row["confirmation_status"],
                relation=self._relation_for(row, relation, official),
                timing_relation=relation,
                delta_seconds=delta,
                at=moment,
                sources=sources,
                event_type=row["event_type"],
                sentiment=row["sentiment"],
                is_official=official,
            )
            investigation.findings.append(finding)

            add_event_fact(
                investigation.timeline,
                label=row["canonical_headline"][:90],
                at=moment,
                precision=row["event_at_precision"] or "unknown",
                note=", ".join(sources[:3]) or None,
                tolerance_seconds=self.tolerance_seconds,
            )

            for name in self._source_groups_for(sources, row):
                counts[name] = counts.get(name, 0) + 1

        # Recorded even when zero, so "searched and found nothing" is visible.
        investigation.sources_checked = counts

    def _relation_for(self, row: Row, timing: str, official: bool) -> str:
        if official:
            return EventRelation.OFFICIAL_CONFIRMATION.value
        if timing == TimingRelation.NEWS_BEFORE_MOVEMENT.value:
            return EventRelation.POSSIBLE_CATALYST.value
        return EventRelation.RELATED_NEWS.value

    def _sources_for(self, event_id: int) -> list[str]:
        rows = self.db.query(
            """
            SELECT DISTINCT s.name, s.tier
            FROM article_events ae
            JOIN articles a ON a.id = ae.article_id
            JOIN sources s ON s.id = a.source_id
            WHERE ae.event_id = ?
            ORDER BY s.name
            """,
            [event_id],
        )
        return [row["name"] for row in rows]

    def _source_groups_for(self, sources: list[str], row: Row) -> list[str]:
        """Which of the spec's source groups this finding came from."""
        groups: set[str] = set()
        for name in sources:
            lowered = name.lower()
            if lowered.startswith("nse"):
                groups.add("NSE announcements")
            elif lowered.startswith("bse"):
                groups.add("BSE announcements")
            elif lowered.startswith(("sebi", "rbi")):
                groups.add("Regulatory sources")
            elif "screener" in lowered or "company" in lowered:
                groups.add("Company filings")
            else:
                groups.add("News sources")
        if row["category"] == "general_market":
            groups.add("Sector news")
        if row["confirmation_status"] in {
            ConfirmationStatus.RUMOUR.value,
            ConfirmationStatus.UNCONFIRMED.value,
        }:
            groups.add("Unofficial leads")
        return sorted(groups)

    def _collect_filing_timing(
        self, investigation: Investigation, start: datetime, end: datetime
    ) -> None:
        """Exchange receipt vs dissemination, and the gap between them.

        Spec section 9 asks for this explicitly: a move that began between the
        exchange receiving a filing and publishing it is worth flagging.
        """
        rows = self.db.query(
            """
            SELECT a.subject, a.exchange, a.exchange_received_at,
                   a.exchange_disseminated_at
            FROM announcements a
            WHERE a.security_id = ?
              AND COALESCE(a.exchange_disseminated_at, a.announcement_at) >= ?
              AND COALESCE(a.exchange_disseminated_at, a.announcement_at) <= ?
            ORDER BY COALESCE(a.exchange_disseminated_at, a.announcement_at)
            """,
            [investigation.security_id, to_db(start), to_db(end)],
        )
        for row in rows:
            received = from_db(row["exchange_received_at"])
            disseminated = from_db(row["exchange_disseminated_at"])
            if received is None or disseminated is None:
                continue
            if received == disseminated:
                continue

            add_event_fact(
                investigation.timeline,
                label=f"{row['exchange']} received: {row['subject'][:70]}",
                at=received,
                precision="exact",
                note="the exchange had this before the market could see it",
                tolerance_seconds=self.tolerance_seconds,
            )
            if in_dissemination_gap(
                investigation.movement_start_at, received, disseminated
            ):
                investigation.unavailable.append(
                    "cause of the move inside the exchange's receipt-to-"
                    "dissemination gap (not something this system can determine)"
                )
                investigation.conclusion_code = (
                    ConclusionCode.MOVEMENT_INSIDE_DISSEMINATION_GAP.value
                )

    def _collect_sector_and_market(
        self,
        investigation: Investigation,
        start: datetime,
        end: datetime,
        sector_id: int | None,
    ) -> None:
        """Did the sector or the whole market move at the same time?

        Without this, a market-wide selloff gets explained as a
        company-specific event, which is worse than saying nothing.
        """
        window_start = to_db(start)
        window_end = to_db(end)
        # Only other stocks' price moves count, the same way as this one when its way is known.
        kinds = ", ".join("?" for _ in PRICE_MOVES)
        moves = f"m.trigger_type IN ({kinds})"
        params: list[Any] = list(PRICE_MOVES)
        if investigation.change_pct is not None:
            moves += " AND m.direction = ?"
            params.append("up" if investigation.change_pct >= 0 else "down")

        if sector_id is not None:
            peers = self.db.query(
                f"""
                SELECT DISTINCT s.nse_symbol
                FROM movement_alerts m
                JOIN securities s ON s.id = m.security_id
                WHERE s.sector_id = ? AND m.security_id != ?
                  AND m.trigger_time >= ? AND m.trigger_time <= ? AND {moves}
                ORDER BY s.nse_symbol
                """,
                [sector_id, investigation.security_id, window_start, window_end, *params],
            )
            investigation.peer_movers = [
                row["nse_symbol"] for row in peers if row["nse_symbol"]
            ]
        else:
            investigation.unavailable.append(
                "sector comparison (NSE publishes no sector for this security)"
            )

        investigation.market_movers = int(
            self.db.scalar(
                f"""
                SELECT COUNT(DISTINCT m.security_id) FROM movement_alerts m
                WHERE m.security_id != ? AND m.trigger_time >= ? AND m.trigger_time <= ? AND {moves}
                """,
                [investigation.security_id, window_start, window_end, *params],
            )
            or 0
        )

    # --- concluding ---------------------------------------------------------

    def _conclude(self, investigation: Investigation) -> None:
        """Pick the weakest conclusion the evidence supports."""
        # A dissemination-gap finding already set the conclusion and outranks
        # the rest: it says the cause is outside what can be determined.
        if investigation.conclusion_code == (
            ConclusionCode.MOVEMENT_INSIDE_DISSEMINATION_GAP.value
        ):
            investigation.conclusion = CONCLUSION_TEXT[investigation.conclusion_code]
            investigation.timing_relation = TimingRelation.NEAR_SIMULTANEOUS.value
            return

        findings = investigation.findings
        before = [
            f for f in findings
            if f.timing_relation == TimingRelation.NEWS_BEFORE_MOVEMENT.value
        ]
        after = [
            f for f in findings
            if f.timing_relation == TimingRelation.MOVEMENT_BEFORE_NEWS.value
        ]
        simultaneous = [
            f for f in findings
            if f.timing_relation == TimingRelation.NEAR_SIMULTANEOUS.value
        ]
        official_before = [f for f in before if f.is_official]

        # The lead/lag headline uses the closest thing to the move.
        closest = min(
            (f for f in findings if f.delta_seconds is not None),
            key=lambda f: abs(f.delta_seconds),
            default=None,
        )
        if closest is not None:
            investigation.lead_lag_seconds = closest.delta_seconds
            investigation.timing_relation = closest.timing_relation

        # Market-wide and sector-wide movement are checked before any
        # company-specific story, because attributing a broad move to one
        # company's news would be the most misleading answer available.
        if investigation.market_movers >= MARKET_WIDE_MIN_STOCKS and not official_before:
            investigation.conclusion_code = ConclusionCode.MARKET_WIDE_MOVEMENT.value
        elif len(investigation.peer_movers) >= SECTOR_WIDE_MIN_PEERS and not official_before:
            investigation.conclusion_code = ConclusionCode.SECTOR_WIDE_MOVEMENT.value
        elif official_before:
            investigation.conclusion_code = (
                ConclusionCode.OFFICIAL_CONFIRMATION_FOUND.value
            )
        elif before and after:
            # News on both sides: the honest answer is that it is unresolved.
            investigation.conclusion_code = (
                ConclusionCode.MULTIPLE_POSSIBLE_EXPLANATIONS.value
            )
        elif before:
            strongest = max(
                before, key=lambda f: (f.is_official, f.status == "CONFIRMED")
            )
            if strongest.status in {
                ConfirmationStatus.RUMOUR.value,
                ConfirmationStatus.UNCONFIRMED.value,
            }:
                investigation.conclusion_code = ConclusionCode.UNCONFIRMED_LEAD_ONLY.value
            else:
                investigation.conclusion_code = ConclusionCode.POSSIBLE_CATALYST.value
        elif after:
            # The useful negative: the news cannot have started this move.
            investigation.conclusion_code = ConclusionCode.MOVEMENT_PRECEDED_NEWS.value
        elif simultaneous:
            investigation.conclusion_code = ConclusionCode.RELATED_NEWS_DETECTED.value
        else:
            investigation.conclusion_code = ConclusionCode.NO_CATALYST_FOUND.value

        text = CONCLUSION_TEXT[investigation.conclusion_code]
        # The spec's own example phrasing: "movement preceded the announcement
        # by 88 minutes".
        if investigation.conclusion_code == ConclusionCode.MOVEMENT_PRECEDED_NEWS.value:
            text = f"{text} ({describe_delta(investigation.lead_lag_seconds)})."
        elif (
            investigation.conclusion_code == ConclusionCode.SECTOR_WIDE_MOVEMENT.value
            and investigation.peer_movers
        ):
            peers = ", ".join(investigation.peer_movers[:6])
            text = f"{text} Others moving: {peers}."
        elif investigation.conclusion_code == ConclusionCode.MARKET_WIDE_MOVEMENT.value:
            text = f"{text} {investigation.market_movers} stocks triggered in this window."
        investigation.conclusion = text


__all__ = [
    "InvestigationEngine",
    "Investigation",
    "Finding",
    "SOURCE_GROUPS",
    "SECTOR_WIDE_MIN_PEERS",
    "MARKET_WIDE_MIN_STOCKS",
]
