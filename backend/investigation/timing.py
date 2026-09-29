"""News-to-price timing correlation (spec section 9).

The question this answers is narrow and worth stating precisely: *given when a
move started and when a piece of news became public, what can be said about the
order of the two?* That is all. It never concludes that the news caused the
move.

Four relationships, exactly as the spec lists them:

``news_before_movement``
    The news was public before the move began. That makes it a **possible**
    catalyst - nothing stronger.
``movement_before_news``
    The move began first. This is the useful negative: the news cannot be the
    catalyst for the *start* of the move, and saying so is more informative
    than staying silent.
``near_simultaneous``
    Inside the tolerance window, where the order cannot be established from the
    timestamps. The honest answer is that the timing does not decide it.
``no_catalyst``
    No news in range at all.

For an exchange filing the comparison uses ``exchange_disseminated_at``,
because that is when the market could see it - but ``exchange_received_at`` is
kept, and a move that began *between* the two is flagged as its own case. The
exchange knew before the market did, and that gap is worth pointing at rather
than reasoning through.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from backend.models.enums import TimingRelation
from backend.utils.timeutils import format_precision, from_db, to_db, to_ist

#: Inside this many seconds the order of two timestamps is not established.
#: News feeds round publication times to the minute, so anything tighter than
#: about a minute is noise dressed up as precision.
NEAR_SIMULTANEOUS_SECONDS = 120

#: How far before a move to look for news that could plausibly precede it.
DEFAULT_LOOKBACK_MINUTES = 180

#: How far after the trigger to keep looking, so a filing that landed during
#: the move is still found.
DEFAULT_LOOKAHEAD_MINUTES = 30


@dataclass(slots=True)
class TimingFact:
    """One timestamped thing, and how it sits against the movement."""

    label: str
    at: datetime | None
    precision: str = "unknown"
    #: Seconds from the movement's start. Negative = before the move began.
    delta_seconds: int | None = None
    relation: str | None = None
    note: str | None = None

    @property
    def known(self) -> bool:
        return self.at is not None

    def display(self) -> str:
        """Rendered only as precisely as the source actually stated it."""
        if self.at is None:
            return "time not known"
        return format_precision(self.at, self.precision)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "at": to_db(self.at) if self.at else None,
            "at_display": self.display(),
            "precision": self.precision,
            "delta_seconds": self.delta_seconds,
            "relation": self.relation,
            "note": self.note,
        }


@dataclass(slots=True)
class Timeline:
    """The movement's own timestamps plus every news time compared to them."""

    movement_start: datetime | None = None
    movement_trigger: datetime | None = None
    facts: list[TimingFact] = field(default_factory=list)

    def add(self, fact: TimingFact) -> None:
        self.facts.append(fact)

    @property
    def known_facts(self) -> list[TimingFact]:
        return [fact for fact in self.facts if fact.known]

    def earliest_before(self) -> TimingFact | None:
        """The most recent thing that was public before the move began."""
        before = [
            fact for fact in self.known_facts
            if fact.relation == TimingRelation.NEWS_BEFORE_MOVEMENT.value
        ]
        return max(before, key=lambda f: f.at) if before else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "movement_start": to_db(self.movement_start) if self.movement_start else None,
            "movement_trigger": (
                to_db(self.movement_trigger) if self.movement_trigger else None
            ),
            "movement_start_display": (
                to_ist(self.movement_start).strftime("%H:%M:%S")
                if self.movement_start else None
            ),
            "movement_trigger_display": (
                to_ist(self.movement_trigger).strftime("%H:%M:%S")
                if self.movement_trigger else None
            ),
            "facts": [fact.to_dict() for fact in self.facts],
        }


def classify(
    movement_start: datetime | None,
    news_at: datetime | None,
    *,
    tolerance_seconds: int = NEAR_SIMULTANEOUS_SECONDS,
) -> tuple[str, int | None]:
    """Order two timestamps, or say the order is not established.

    Returns ``(relation, delta_seconds)`` where delta is the news time minus
    the movement start - negative when the news came first.
    """
    if movement_start is None or news_at is None:
        return TimingRelation.NO_CATALYST.value, None

    delta = int((news_at - movement_start).total_seconds())
    if abs(delta) <= tolerance_seconds:
        # Within the tolerance the timestamps do not establish an order, and
        # pretending otherwise would be false precision.
        return TimingRelation.NEAR_SIMULTANEOUS.value, delta
    if delta < 0:
        return TimingRelation.NEWS_BEFORE_MOVEMENT.value, delta
    return TimingRelation.MOVEMENT_BEFORE_NEWS.value, delta


def describe_delta(delta_seconds: int | None) -> str:
    """"Movement preceded the news by 88 minutes", in the spec's own style."""
    if delta_seconds is None:
        return "timing unknown"
    seconds = abs(delta_seconds)
    if seconds < 90:
        magnitude = f"{seconds} seconds"
    elif seconds < 5400:
        magnitude = f"{round(seconds / 60)} minutes"
    else:
        hours = seconds / 3600
        magnitude = f"{hours:.1f} hours"

    if delta_seconds < 0:
        return f"news preceded the movement by {magnitude}"
    if delta_seconds > 0:
        return f"movement preceded the news by {magnitude}"
    return "movement and news are simultaneous to the second"


def in_dissemination_gap(
    movement_start: datetime | None,
    received_at: datetime | None,
    disseminated_at: datetime | None,
) -> bool:
    """Did the move begin after the exchange had the filing but before it published?

    Spec section 9 asks for this case specifically. It is not an explanation -
    it is an observation that the exchange knew something the market did not
    yet, during the window when the price started moving.
    """
    if movement_start is None or received_at is None or disseminated_at is None:
        return False
    if disseminated_at <= received_at:
        return False
    return received_at <= movement_start <= disseminated_at


def build_timeline(
    *,
    movement_start: datetime | None,
    movement_trigger: datetime | None,
    tolerance_seconds: int = NEAR_SIMULTANEOUS_SECONDS,
) -> Timeline:
    """Start a timeline from the movement's own timestamps."""
    timeline = Timeline(
        movement_start=movement_start, movement_trigger=movement_trigger
    )
    if movement_start is not None:
        timeline.add(
            TimingFact(
                label="Movement began",
                at=movement_start,
                precision="exact",
                delta_seconds=0,
            )
        )
    if movement_trigger is not None and movement_trigger != movement_start:
        _, delta = classify(
            movement_start, movement_trigger, tolerance_seconds=tolerance_seconds
        )
        timeline.add(
            TimingFact(
                label="Trigger threshold reached",
                at=movement_trigger,
                precision="exact",
                delta_seconds=delta,
            )
        )
    return timeline


def add_event_fact(
    timeline: Timeline,
    *,
    label: str,
    at: datetime | None,
    precision: str = "unknown",
    note: str | None = None,
    tolerance_seconds: int = NEAR_SIMULTANEOUS_SECONDS,
) -> TimingFact:
    """Compare one news/filing time against the movement and record it."""
    relation, delta = classify(
        timeline.movement_start, at, tolerance_seconds=tolerance_seconds
    )
    fact = TimingFact(
        label=label,
        at=at,
        precision=precision or "unknown",
        delta_seconds=delta,
        relation=relation if at is not None else None,
        note=note,
    )
    timeline.add(fact)
    return fact


def window_for(
    movement_start: datetime | None,
    movement_trigger: datetime | None,
    *,
    lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES,
    lookahead_minutes: int = DEFAULT_LOOKAHEAD_MINUTES,
) -> tuple[datetime, datetime] | None:
    """The span to search for candidate news."""
    if movement_start is None:
        return None
    end = movement_trigger or movement_start
    return (
        movement_start - timedelta(minutes=lookback_minutes),
        end + timedelta(minutes=lookahead_minutes),
    )


__all__ = [
    "TimingFact",
    "Timeline",
    "classify",
    "describe_delta",
    "in_dissemination_gap",
    "build_timeline",
    "add_event_fact",
    "window_for",
    "NEAR_SIMULTANEOUS_SECONDS",
    "DEFAULT_LOOKBACK_MINUTES",
    "DEFAULT_LOOKAHEAD_MINUTES",
]
