"""Deterministic importance ranking (spec section 14).

The behaviour worth pinning is not the exact numbers - those are config the
user retunes - but the properties that make the score trustworthy:

* the same event always scores the same;
* a factor that cannot be computed is *excluded*, not scored zero, so the
  score means "out of what is knowable now";
* watchlist membership is not a factor at all.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.models.enums import ConfirmationStatus, Sentiment
from backend.ranking.importance import (
    EVENT_TYPE_WEIGHT,
    FULL_VALUE_RUPEES,
    ImportanceScorer,
    event_type_display,
)
from backend.utils.timeutils import IST, now_utc, to_db

WEIGHTS = {
    "official_confirmation": 25,
    "independent_sources": 10,
    "financial_value": 20,
    "market_relevance": 10,
    "company_size": 10,
    "sector_importance": 5,
    "national_relevance": 5,
    "event_type": 15,
    "recency": 10,
    "materiality": 10,
    "abnormal_reaction": 15,
}

NOW = datetime(2025, 8, 11, 8, 0, tzinfo=IST)


def event(**overrides):
    base = {
        "id": 1,
        "canonical_headline": "Some Company wins an order",
        "canonical_summary": None,
        "confirmation_status": ConfirmationStatus.CONFIRMED.value,
        "event_type": "big_order",
        "category": "business_event",
        "sentiment": Sentiment.POSITIVE.value,
        "event_at": to_db(NOW - timedelta(hours=1)),
        "first_seen_at": to_db(NOW - timedelta(hours=1)),
        "primary_security_id": 7,
        "financial_value": None,
        "financial_value_text": None,
        "source_count": 1,
        "independent_source_count": 1,
    }
    base.update(overrides)
    return base


@pytest.fixture
def scorer():
    return ImportanceScorer(WEIGHTS, window_hours=18.0)


# --------------------------------------------------------------------------- #
# determinism and honesty about what is unknown
# --------------------------------------------------------------------------- #

def test_the_same_event_always_scores_the_same(scorer):
    first = scorer.score(event(), now=NOW)
    second = scorer.score(event(), now=NOW)
    assert first.value == second.value
    assert first.factors == second.factors


def test_an_unavailable_factor_is_excluded_not_scored_zero(scorer):
    """Live market data is Phase 6.

    Scoring "abnormal reaction" as 0 would quietly push every event down as
    though it had been checked and found unremarkable.
    """
    score = scorer.score(
        event(), sector_importance=1.0, now=NOW, has_market_data=False
    )

    assert not score.complete
    assert any("abnormal_reaction" in name for name in score.unavailable_factors)
    assert "abnormal_reaction" not in score.factors
    # Its weight is out of the denominator too.
    assert score.possible == sum(WEIGHTS.values()) - WEIGHTS["abnormal_reaction"]


def test_excluding_a_factor_does_not_depress_the_score(scorer):
    """An event with nothing missing and one with a missing factor are
    comparable, because both are scored out of what applied to them."""
    with_data = scorer.score(
        event(abnormal_reaction=1.0), now=NOW, has_market_data=True
    )
    without = scorer.score(event(), now=NOW, has_market_data=False)
    # Not equal, but close: the missing factor removes both its earned value
    # and its weight, rather than counting as a zero.
    assert abs(with_data.value - without.value) < 12


def test_a_security_with_no_published_sector_loses_the_factor_not_the_score(scorer):
    with_sector = scorer.score(event(), sector_importance=1.3, now=NOW)
    without = scorer.score(event(), sector_importance=None, now=NOW)

    assert "sector_importance" in with_sector.factors
    assert "sector_importance" not in without.factors
    assert any("sector_importance" in n for n in without.unavailable_factors)
    assert without.possible < with_sector.possible


def test_score_is_a_percentage_of_what_applied(scorer):
    score = scorer.score(event(), now=NOW)
    assert 0.0 <= score.value <= 100.0
    assert score.earned <= score.possible


# --------------------------------------------------------------------------- #
# individual factors
# --------------------------------------------------------------------------- #

def test_confirmation_outranks_report_outranks_rumour(scorer):
    def value(status):
        return scorer.score(event(confirmation_status=status), now=NOW).value

    assert (
        value(ConfirmationStatus.CONFIRMED.value)
        > value(ConfirmationStatus.REPORTED.value)
        > value(ConfirmationStatus.UNCONFIRMED.value)
        > value(ConfirmationStatus.RUMOUR.value)
    )


def test_more_independent_sources_rank_higher(scorer):
    one = scorer.score(event(independent_source_count=1), now=NOW).value
    three = scorer.score(event(independent_source_count=3), now=NOW).value
    assert three > one


def test_a_larger_stated_value_ranks_higher_but_saturates(scorer):
    small = scorer.score(event(financial_value=100 * 10_000_000.0), now=NOW).value
    large = scorer.score(event(financial_value=FULL_VALUE_RUPEES), now=NOW).value
    huge = scorer.score(event(financial_value=FULL_VALUE_RUPEES * 5), now=NOW).value

    assert large > small
    # Five times the value is not worth five times the weight.
    assert huge == large


def test_an_unconverted_foreign_amount_is_not_ranked_on_value(scorer):
    """No FX rate is invented, so it scores as "no stated value"."""
    foreign = scorer.score(
        event(financial_value=None, financial_value_text="$450 mn"), now=NOW
    )
    assert foreign.factors["financial_value"] == 0.0
    # But it still counts as quantified for materiality.
    assert foreign.factors["materiality"] > 0


def test_an_identified_security_ranks_above_general_commentary(scorer):
    stock = scorer.score(event(), now=NOW).value
    commentary = scorer.score(
        event(primary_security_id=None, event_type="global_markets"), now=NOW
    ).value
    assert stock > commentary


def test_index_membership_is_the_company_size_signal(scorer):
    """NSE publishes no market cap for download; index membership it does."""
    large = scorer.score(event(), indices=["NIFTY50"], now=NOW)
    small = scorer.score(event(), indices=["NIFTYMICROCAP250"], now=NOW)
    assert large.factors["company_size"] > small.factors["company_size"]


def test_a_government_counterparty_adds_national_relevance(scorer):
    plain = scorer.score(event(), now=NOW)
    government = scorer.score(
        event(canonical_headline="Some Company wins a Ministry of Railways order"),
        now=NOW,
    )
    assert government.factors["national_relevance"] > plain.factors["national_relevance"]


def test_a_more_recent_event_ranks_higher(scorer):
    fresh = scorer.score(
        event(event_at=to_db(NOW - timedelta(minutes=30))), now=NOW
    ).value
    stale = scorer.score(
        event(event_at=to_db(NOW - timedelta(hours=17))), now=NOW
    ).value
    assert fresh > stale


def test_an_undated_item_is_not_treated_as_stale(scorer):
    """Its time is unknown, which is not the same as old."""
    undated = scorer.score(event(event_at=None, first_seen_at=None), now=NOW)
    stale = scorer.score(event(event_at=to_db(NOW - timedelta(hours=17))), now=NOW)
    assert undated.factors["recency"] > stale.factors["recency"]


def test_recency_is_measured_across_the_window_not_a_fixed_span():
    """A long-weekend window must not penalise its own earliest items."""
    short = ImportanceScorer(WEIGHTS, window_hours=18.0)
    long = ImportanceScorer(WEIGHTS, window_hours=66.0)
    old_item = event(event_at=to_db(NOW - timedelta(hours=40)))

    assert short.score(old_item, now=NOW).factors["recency"] == 0.0
    assert long.score(old_item, now=NOW).factors["recency"] > 0.0


def test_a_material_event_type_outranks_a_procedural_one(scorer):
    order = scorer.score(event(event_type="big_order"), now=NOW).value
    meeting = scorer.score(event(event_type="board_meeting"), now=NOW).value
    assert order > meeting


def test_every_catalogued_event_type_has_a_weight():
    """A type with no weight would silently rank as the default."""
    from backend.models.enums import EventType

    missing = [e.value for e in EventType if e.value not in EVENT_TYPE_WEIGHT]
    assert not missing, f"no ranking weight for: {missing}"


def test_weights_set_to_zero_are_skipped_entirely():
    scorer = ImportanceScorer({**WEIGHTS, "financial_value": 0})
    score = scorer.score(
        event(financial_value=FULL_VALUE_RUPEES), sector_importance=1.0, now=NOW
    )
    assert "financial_value" not in score.factors
    assert (
        score.possible
        == sum(WEIGHTS.values()) - WEIGHTS["financial_value"] - WEIGHTS["abnormal_reaction"]
    )


def test_event_type_display_is_readable():
    assert event_type_display("big_order") == "Big order"
    assert event_type_display("credit_rating_change") == "Credit rating change"
    assert event_type_display(None) == "Uncategorised"
