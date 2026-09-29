"""The "why is this stock moving?" engine (spec sections 8 and 9).

The single most important test here is
:func:`test_no_conclusion_ever_claims_causation`. The spec says "do not claim
causation unless supported" and "do not automatically conclude that news caused
the movement", so the permitted phrasings are a closed set and this suite
asserts that none of them contains causal language.

The rest cover the four timing relationships and the conclusion each one
supports - including the two that a naive implementation gets wrong: a move
that *started before* the news (the news cannot be its catalyst) and a
market-wide move (attributing it to one company's news would be worse than
saying nothing).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.database.repositories.investigations import InvestigationRepository
from backend.database.repositories.securities import SectorRepository, SecurityRepository
from backend.database.repositories.sources import SourceRepository
from backend.investigation import (
    InvestigationEngine,
    InvestigationService,
    classify,
    describe_delta,
    in_dissemination_gap,
    render_investigation,
)
from backend.investigation.engine import MARKET_WIDE_MIN_STOCKS, SECTOR_WIDE_MIN_PEERS
from backend.investigation.timing import NEAR_SIMULTANEOUS_SECONDS
from backend.models.enums import (
    CONCLUSION_TEXT,
    BackfillCapability,
    ConclusionCode,
    ConfirmationStatus,
    MovementDirection,
    ReferenceType,
    Sentiment,
    SourceTier,
    TimingRelation,
    TriggerType,
)
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.movement_scanner.scanner import Trigger
from backend.utils.timeutils import IST, to_db

MOVE_START = datetime(2026, 9, 25, 10, 14, 20, tzinfo=IST)
MOVE_TRIGGER = datetime(2026, 9, 25, 11, 43, 0, tzinfo=IST)


# --------------------------------------------------------------------------- #
# the rule the whole phase turns on
# --------------------------------------------------------------------------- #

def test_no_conclusion_ever_claims_causation():
    """Spec section 8: "Do not claim causation unless supported."

    The conclusions are a closed set precisely so this can be checked. The
    strongest any of them goes is "possible catalyst".
    """
    forbidden = (
        "caused", "causing", "because of", "due to", "led to", "resulted in",
        "as a result of", "driven by", "triggered by", "on the back of",
        "thanks to", "owing to",
    )
    for code, text in CONCLUSION_TEXT.items():
        lowered = text.lower()
        for phrase in forbidden:
            assert phrase not in lowered, f"{code} contains causal language: {phrase!r}"


def test_every_conclusion_code_has_text():
    """A code with no sentence would surface as a bare identifier."""
    missing = [c.value for c in ConclusionCode if c.value not in CONCLUSION_TEXT]
    assert not missing


# --------------------------------------------------------------------------- #
# timing arithmetic
# --------------------------------------------------------------------------- #

def test_news_before_movement_is_recognised():
    relation, delta = classify(MOVE_START, MOVE_START - timedelta(minutes=13))
    assert relation == TimingRelation.NEWS_BEFORE_MOVEMENT.value
    assert delta == -780


def test_movement_before_news_is_recognised():
    relation, delta = classify(MOVE_START, MOVE_START + timedelta(minutes=88))
    assert relation == TimingRelation.MOVEMENT_BEFORE_NEWS.value
    assert delta == 5280


def test_inside_the_tolerance_the_order_is_not_established():
    """News feeds round to the minute; tighter than that is false precision."""
    relation, _ = classify(
        MOVE_START, MOVE_START + timedelta(seconds=NEAR_SIMULTANEOUS_SECONDS - 1)
    )
    assert relation == TimingRelation.NEAR_SIMULTANEOUS.value


def test_no_news_time_means_no_catalyst_can_be_established():
    relation, delta = classify(MOVE_START, None)
    assert relation == TimingRelation.NO_CATALYST.value
    assert delta is None


def test_an_unknown_movement_start_cannot_be_correlated():
    relation, _ = classify(None, MOVE_START)
    assert relation == TimingRelation.NO_CATALYST.value


def test_the_delta_is_described_in_the_specs_own_style():
    """"Movement preceded the announcement by 88 minutes"."""
    assert "movement preceded the news by 88 minutes" == describe_delta(88 * 60)
    assert "news preceded the movement by 13 minutes" == describe_delta(-13 * 60)
    assert "seconds" in describe_delta(45)
    assert describe_delta(None) == "timing unknown"


def test_the_dissemination_gap_is_detected():
    """Spec section 9 asks for this case specifically."""
    received = MOVE_START - timedelta(minutes=2)
    disseminated = MOVE_START + timedelta(minutes=3)
    assert in_dissemination_gap(MOVE_START, received, disseminated)

    # Outside the gap, or with no gap at all.
    assert not in_dissemination_gap(MOVE_START, MOVE_START + timedelta(minutes=1), disseminated)
    assert not in_dissemination_gap(MOVE_START, received, received)


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture
def world(db, registry):
    """A security, a sector and the sources events can come from."""
    registry.sync_to_database(db)
    sources = SourceRepository(db)
    ids = {
        "nse": sources.register(
            name="nse_announcements", adapter="nse_announcements",
            source_group="exchange", tier=SourceTier.OFFICIAL_EXCHANGE,
            backfill_capability=BackfillCapability.DATE_RANGE,
        ),
        "paper": sources.register(
            name="economic_times_markets", adapter="rss", source_group="news",
            tier=SourceTier.CREDIBLE_NEWS,
            backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        ),
        "social": sources.register(
            name="social_leads", adapter="rss", source_group="unofficial",
            tier=SourceTier.PUBLIC_UNOFFICIAL,
            backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        ),
    }

    sector_id = SectorRepository(db).get_or_create(
        sector="Information Technology", display_name="IT"
    )
    securities = SecurityRepository(db)
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited", sector_id=sector_id,
    )
    return {"sources": ids, "sector_id": sector_id, "tcs": tcs}


def add_event(
    db,
    world,
    *,
    key: str,
    headline: str,
    at: datetime,
    security_id: int | None = None,
    status=ConfirmationStatus.REPORTED,
    source: str = "paper",
    official: bool = False,
    event_type: str | None = "big_order",
    category: str = "business_event",
) -> int:
    """An event with an article behind it, so source attribution works."""
    from backend.database.repositories.events import EventRepository

    events = EventRepository(db)
    event_id = events.create(
        event_key=key, canonical_headline=headline,
        confirmation_status=status, event_at=at,
        event_type=event_type, category=category, sentiment=Sentiment.POSITIVE,
    )
    events.update_by_id(
        event_id,
        {
            "primary_security_id": security_id,
            "source_count": 1,
            "official_source_count": 1 if official else 0,
            "independent_source_count": 1,
        },
    )

    article_id = db.insert(
        "articles",
        {
            "source_id": world["sources"][source],
            "original_headline": headline,
            "status": str(status),
            "published_precision": "exact",
            "published_at": to_db(at),
            "detected_at": to_db(at),
            "is_relevant": 1,
            "created_at": to_db(at),
            "updated_at": to_db(at),
        },
    )
    db.insert(
        "article_events",
        {"article_id": article_id, "event_id": event_id, "added_at": to_db(at)},
    )
    return event_id


def investigate(db, world, **kwargs):
    return InvestigationEngine(db).investigate(
        security_id=world["tcs"],
        movement_start_at=MOVE_START,
        movement_trigger_at=MOVE_TRIGGER,
        change_pct=7.12,
        volume_ratio=3.8,
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# conclusions
# --------------------------------------------------------------------------- #

def test_news_before_the_move_is_a_possible_catalyst_not_a_cause(db, world):
    add_event(
        db, world, key="ev-before",
        headline="TCS wins a large deal",
        at=MOVE_START - timedelta(minutes=20),
        security_id=world["tcs"],
    )
    result = investigate(db, world)

    assert result.conclusion_code == ConclusionCode.POSSIBLE_CATALYST.value
    assert "possible catalyst" in result.conclusion.lower()
    # The word "caused" must not appear anywhere in the conclusion.
    assert "caused" not in result.conclusion.lower()


def test_an_official_filing_before_the_move_is_reported_as_confirmation(db, world):
    add_event(
        db, world, key="ev-filing",
        headline="Tata Consultancy Services Limited: order win intimation",
        at=MOVE_START - timedelta(minutes=10),
        security_id=world["tcs"],
        status=ConfirmationStatus.CONFIRMED, source="nse", official=True,
    )
    result = investigate(db, world)
    assert result.conclusion_code == ConclusionCode.OFFICIAL_CONFIRMATION_FOUND.value


def test_a_move_that_started_first_rules_the_news_out(db, world):
    """The useful negative: ruling a story out beats leaving it ambiguous."""
    add_event(
        db, world, key="ev-after",
        headline="TCS wins a large deal",
        at=MOVE_START + timedelta(minutes=88),
        security_id=world["tcs"],
    )
    result = investigate(db, world)

    assert result.conclusion_code == ConclusionCode.MOVEMENT_PRECEDED_NEWS.value
    assert "cannot be the catalyst" in result.conclusion
    assert "88 minutes" in result.conclusion
    assert result.timing_relation == TimingRelation.MOVEMENT_BEFORE_NEWS.value


def test_news_on_both_sides_is_reported_as_unresolved(db, world):
    add_event(
        db, world, key="ev-b", headline="TCS deal talk",
        at=MOVE_START - timedelta(minutes=30), security_id=world["tcs"],
    )
    add_event(
        db, world, key="ev-a", headline="TCS confirms the deal",
        at=MOVE_START + timedelta(minutes=30), security_id=world["tcs"],
    )
    result = investigate(db, world)
    assert result.conclusion_code == ConclusionCode.MULTIPLE_POSSIBLE_EXPLANATIONS.value


def test_nothing_found_says_so_rather_than_reaching(db, world):
    """"No obvious news catalyst found" - not silence, and not a near-miss."""
    result = investigate(db, world)
    assert result.conclusion_code == ConclusionCode.NO_CATALYST_FOUND.value
    assert result.findings == []
    # And every source is recorded as checked, so this is distinguishable from
    # not having looked.
    assert result.sources_checked
    assert all(count == 0 for count in result.sources_checked.values())


def test_only_a_rumour_is_reported_as_an_unconfirmed_lead(db, world):
    add_event(
        db, world, key="ev-rumour",
        headline="TCS said to be in talks",
        at=MOVE_START - timedelta(minutes=20),
        security_id=world["tcs"],
        status=ConfirmationStatus.RUMOUR, source="social",
    )
    result = investigate(db, world)
    assert result.conclusion_code == ConclusionCode.UNCONFIRMED_LEAD_ONLY.value
    assert "Nothing official" in result.conclusion


def test_a_sector_wide_move_is_not_attributed_to_one_company(db, world):
    """Attributing a broad move to one company's news would be misleading."""
    alerts = MovementAlertRepository(db)
    securities = SecurityRepository(db)

    for index in range(SECTOR_WIDE_MIN_PEERS):
        peer, _, _ = securities.upsert_from_exchange(
            isin=f"INE00{index}P01011", nse_symbol=f"PEER{index}",
            company_name=f"Peer Company {index} Limited",
            sector_id=world["sector_id"],
        )
        alerts.store(
            Trigger(
                security_id=peer, symbol=f"PEER{index}",
                trigger_type=TriggerType.PRICE_WINDOW.value,
                direction=MovementDirection.UP.value,
                reference_type=ReferenceType.ROLLING_LOW.value,
                window_minutes=120, threshold_pct=7.0,
                start_time=MOVE_START, trigger_time=MOVE_TRIGGER,
                price_start=100.0, price_trigger=107.0, change_pct=7.0,
            )
        )

    add_event(
        db, world, key="ev-news", headline="TCS wins a deal",
        at=MOVE_START - timedelta(minutes=20), security_id=world["tcs"],
    )
    result = investigate(db, world, sector_id=world["sector_id"])

    assert result.conclusion_code == ConclusionCode.SECTOR_WIDE_MOVEMENT.value
    assert "may not be company-specific" in result.conclusion
    assert len(result.peer_movers) >= SECTOR_WIDE_MIN_PEERS


def test_a_market_wide_move_is_reported_as_such(db, world):
    alerts = MovementAlertRepository(db)
    securities = SecurityRepository(db)

    for index in range(MARKET_WIDE_MIN_STOCKS):
        other, _, _ = securities.upsert_from_exchange(
            isin=f"INE0{index:02d}M01011", nse_symbol=f"MKT{index}",
            company_name=f"Market Company {index} Limited",
        )
        alerts.store(
            Trigger(
                security_id=other, symbol=f"MKT{index}",
                trigger_type=TriggerType.PRICE_WINDOW.value,
                direction=MovementDirection.UP.value,
                reference_type=ReferenceType.ROLLING_LOW.value,
                window_minutes=120, threshold_pct=7.0,
                start_time=MOVE_START, trigger_time=MOVE_TRIGGER,
                price_start=100.0, price_trigger=107.0, change_pct=7.0,
            )
        )

    result = investigate(db, world)
    assert result.conclusion_code == ConclusionCode.MARKET_WIDE_MOVEMENT.value
    assert str(result.market_movers) in result.conclusion


def test_an_official_filing_outranks_a_broad_move(db, world):
    """A company's own filing is specific evidence; the breadth is context."""
    alerts = MovementAlertRepository(db)
    securities = SecurityRepository(db)
    for index in range(MARKET_WIDE_MIN_STOCKS):
        other, _, _ = securities.upsert_from_exchange(
            isin=f"INE0{index:02d}Q01011", nse_symbol=f"BRD{index}",
            company_name=f"Broad Company {index} Limited",
        )
        alerts.store(
            Trigger(
                security_id=other, symbol=f"BRD{index}",
                trigger_type=TriggerType.PRICE_WINDOW.value,
                direction=MovementDirection.UP.value,
                reference_type=ReferenceType.ROLLING_LOW.value,
                window_minutes=120, threshold_pct=7.0,
                start_time=MOVE_START, trigger_time=MOVE_TRIGGER,
                price_start=100.0, price_trigger=107.0, change_pct=7.0,
            )
        )
    add_event(
        db, world, key="ev-official",
        headline="Tata Consultancy Services Limited: order intimation",
        at=MOVE_START - timedelta(minutes=5), security_id=world["tcs"],
        status=ConfirmationStatus.CONFIRMED, source="nse", official=True,
    )
    result = investigate(db, world)
    assert result.conclusion_code == ConclusionCode.OFFICIAL_CONFIRMATION_FOUND.value


# --------------------------------------------------------------------------- #
# honesty about what could not be checked
# --------------------------------------------------------------------------- #

def test_a_missing_volume_baseline_is_named_not_implied(db, world):
    result = InvestigationEngine(db).investigate(
        security_id=world["tcs"],
        movement_start_at=MOVE_START,
        movement_trigger_at=MOVE_TRIGGER,
        change_pct=7.0,
        volume_ratio=None,
    )
    assert any("volume ratio" in item for item in result.unavailable)


def test_an_unknown_movement_start_cannot_be_investigated(db, world):
    result = InvestigationEngine(db).investigate(
        security_id=world["tcs"], movement_start_at=None
    )
    assert result.conclusion_code == ConclusionCode.NO_CATALYST_FOUND.value
    assert any("no known start time" in item for item in result.unavailable)


def test_a_security_with_no_sector_says_the_comparison_was_impossible(db, world):
    other, _, _ = SecurityRepository(db).upsert_from_exchange(
        isin="INE777N01011", nse_symbol="NOSECTOR",
        company_name="No Sector Limited",
    )
    result = InvestigationEngine(db).investigate(
        security_id=other, movement_start_at=MOVE_START, change_pct=7.0
    )
    assert any("sector comparison" in item for item in result.unavailable)


def test_every_source_group_is_recorded_even_when_empty(db, world):
    """"Searched and found nothing" must differ from "did not look"."""
    from backend.investigation import SOURCE_GROUPS

    result = investigate(db, world)
    assert set(result.sources_checked) == set(SOURCE_GROUPS)


# --------------------------------------------------------------------------- #
# storage and rendering
# --------------------------------------------------------------------------- #

def test_an_investigation_is_stored_whole_and_reloads(db, world):
    add_event(
        db, world, key="ev-store", headline="TCS wins a deal",
        at=MOVE_START - timedelta(minutes=20), security_id=world["tcs"],
    )
    service = InvestigationService(db)
    fresh = service.engine.investigate(
        security_id=world["tcs"], movement_start_at=MOVE_START,
        movement_trigger_at=MOVE_TRIGGER, change_pct=7.12, volume_ratio=3.8,
    )
    investigation_id = service.repo.store(fresh)

    loaded = service.load(investigation_id)
    assert loaded is not None
    payload = loaded.to_dict()
    assert payload["conclusion_code"] == fresh.conclusion_code
    assert payload["counts"]["total"] == len(fresh.findings)
    # The sources checked survive, including the empty ones.
    assert payload["sources_checked"]


def test_investigating_an_alert_links_it_back(db, world):
    alert_id = MovementAlertRepository(db).store(
        Trigger(
            security_id=world["tcs"], symbol="TCS",
            trigger_type=TriggerType.PRICE_WINDOW.value,
            direction=MovementDirection.UP.value,
            reference_type=ReferenceType.ROLLING_LOW.value,
            window_minutes=120, threshold_pct=7.0,
            start_time=MOVE_START, trigger_time=MOVE_TRIGGER,
            price_start=100.0, price_trigger=107.1, change_pct=7.1,
            volume_ratio=3.8,
        )
    )
    result = InvestigationService(db).investigate_alert(alert_id)

    assert result is not None
    row = db.query_one(
        "SELECT investigation_id FROM movement_alerts WHERE id = ?", [alert_id]
    )
    assert row["investigation_id"] == result.investigation_id


def test_investigating_an_alert_again_reuses_the_stored_result(db, world):
    alert_id = MovementAlertRepository(db).store(
        Trigger(
            security_id=world["tcs"], symbol="TCS",
            trigger_type=TriggerType.PRICE_WINDOW.value,
            direction=MovementDirection.UP.value,
            reference_type=ReferenceType.ROLLING_LOW.value,
            window_minutes=120, threshold_pct=7.0,
            start_time=MOVE_START, trigger_time=MOVE_TRIGGER,
            price_start=100.0, price_trigger=107.1, change_pct=7.1,
        )
    )
    service = InvestigationService(db)
    first = service.investigate_alert(alert_id)
    second = service.investigate_alert(alert_id)

    assert first.investigation_id == second.investigation_id
    assert InvestigationRepository(db).count() == 1


def test_investigating_an_unknown_alert_returns_nothing(db, world):
    assert InvestigationService(db).investigate_alert(99999) is None


def test_the_rendered_report_follows_the_specs_layout(db, world):
    add_event(
        db, world, key="ev-render", headline="TCS wins a large deal",
        at=MOVE_START - timedelta(minutes=20), security_id=world["tcs"],
    )
    text = render_investigation(investigate(db, world).to_dict())

    assert text.startswith("WHY IS TCS MOVING?")
    for heading in ("Price:", "Window:", "Volume:", "News:", "Status:"):
        assert heading in text
    assert "3.8x normal" in text
    assert "Sources checked:" in text
    # And the disclaimer, so the report cannot be read as a causal claim.
    assert "not a causal claim" in text


def test_the_report_says_when_volume_cannot_be_judged(db, world):
    result = InvestigationEngine(db).investigate(
        security_id=world["tcs"], movement_start_at=MOVE_START,
        change_pct=7.0, volume_ratio=None,
    )
    text = render_investigation(result.to_dict())
    assert "no volume baseline available" in text


def test_the_report_never_contains_causal_language(db, world):
    """The rendered text, not just the conclusion enum."""
    add_event(
        db, world, key="ev-lang", headline="TCS wins a deal",
        at=MOVE_START + timedelta(minutes=40), security_id=world["tcs"],
    )
    text = render_investigation(investigate(db, world).to_dict()).lower()
    for phrase in ("caused", "because of", "due to", "resulted in", "driven by"):
        assert phrase not in text
