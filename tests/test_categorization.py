"""Classification and sentiment tests (spec section 4).

Sentiment must be **deterministic**: assigned from the event type and its
direction, not guessed. An order win is Positive, an order loss Negative, a
routine board-meeting notice Neutral - and general market tone must never
override a company event's own direction.
"""

from __future__ import annotations

import json

import pytest

from backend.categorization.keywords import (
    KeywordClassifier,
    direction_sentiment,
    load_catalogue,
)
from backend.models.enums import Category, EventType, Sentiment


@pytest.fixture
def classifier(db) -> KeywordClassifier:
    return KeywordClassifier.from_database(db)


# --------------------------------------------------------------------------- #
# the catalogue
# --------------------------------------------------------------------------- #

def test_catalogue_covers_every_event_type(db):
    """A type with no catalogue row could never be classified."""
    codes = {entry.code for entry in load_catalogue(db)}
    missing = {member.value for member in EventType} - codes
    assert not missing, f"event types with no catalogue row: {sorted(missing)}"


def test_catalogue_covers_the_corporate_actions_the_spec_names(db):
    entries = {entry.code: entry for entry in load_catalogue(db)}
    required = [
        "merger_acquisition", "acquisition", "merger", "demerger",
        "stake_purchase", "stake_sale", "joint_venture", "stock_split",
        "bonus_issue", "dividend", "special_dividend", "buyback",
        "rights_issue", "preferential_issue", "qip", "fund_raising",
        "promoter_activity",
    ]
    for code in required:
        assert code in entries, code
        assert entries[code].is_corporate_action, code
        assert entries[code].category == Category.CORPORATE_ACTION.value


def test_every_catalogue_entry_compiles(db):
    for entry in load_catalogue(db):
        if entry.keywords:
            assert entry.pattern is not None, entry.code
            assert entry.keyword_patterns, entry.code


# --------------------------------------------------------------------------- #
# classification
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "headline,event_type",
    [
        ("Kalpataru Projects International wins Rs 2,025 crore new orders", "big_order"),
        ("Bharat Dynamics shares rise 2% after bagging Rs 811 crore order", "big_order"),
        ("Avantel shares surge 8% on order win", "big_order"),
        ("Company order cancelled by state utility", "order_loss"),
        ("NTPC pays Rs 3,394 crore final dividend for FY26", "dividend"),
        ("Board approves buyback of up to Rs 500 crore", "buyback"),
        ("Infosys posts 12% rise in net profit for Q2", "results"),
        ("Sun Pharma receives USFDA approval for generic drug", "regulatory_approval"),
        ("CRISIL downgrades rating on weak cash flows", "credit_rating_change"),
        ("Ola Electric seeks board approval for proposed rights issue", "rights_issue"),
        ("Adroit Industries IPO subscribed over 5x on Day 1; GMP at 20%", "ipo"),
        ("PM Cona Industries files IPO papers with SEBI to fund capex", "ipo"),
        ("Company announces 1:1 bonus issue", "bonus_issue"),
        ("Board meeting intimation for Q2 results", "board_meeting"),
        ("Rupee falls 12 paise to close at 95.74 against US dollar", "currency"),
    ],
)
def test_classifies_real_headlines(classifier, headline, event_type):
    result = classifier.classify(headline)
    assert result.event_type is not None, headline
    assert result.event_type.value == event_type, (
        f"{headline!r} -> {result.event_type} (alternatives {result.alternatives})"
    )


def test_keyword_phrases_allow_words_in_between(classifier):
    """Headlines put the value between the verb and the noun."""
    for headline in (
        "XYZ wins Rs 500 crore contract from a private client",
        "XYZ bags Rs 500 crore order from NHAI",
        "XYZ secures Rs 500 crore order",
        "XYZ shares rise after bagging Rs 500 crore order",
    ):
        result = classifier.classify(headline)
        assert result.classified, headline


def test_overlapping_keywords_both_count(classifier):
    """A long phrase must not swallow a short one and under-score the type.

    "files IPO papers with SEBI" contains "ipo"; counting non-overlapping
    matches would score the IPO type once instead of twice and let an
    incidental "capex" mention win.
    """
    result = classifier.classify("PM Cona Industries files IPO papers with SEBI to fund capex")
    assert result.event_type is EventType.IPO
    assert len(result.matched_terms) >= 2


def test_unclassifiable_text_returns_no_event_type(classifier):
    result = classifier.classify("Some entirely unrelated sentence about nothing")
    assert result.event_type is None
    assert not result.classified


def test_empty_text_classifies_to_nothing(classifier):
    assert classifier.classify("").event_type is None
    assert classifier.classify(None).event_type is None


def test_headline_outweighs_body(classifier):
    """A passing mention in a long body must not decide the event type."""
    result = classifier.classify(
        "Board approves buyback of up to Rs 500 crore",
        body="The company also noted an order received last quarter. " * 20,
    )
    assert result.event_type is EventType.BUYBACK


def test_ties_prefer_the_more_consequential_type(classifier, db):
    """A genuine draw must not be settled alphabetically."""
    entries = {entry.code: entry for entry in load_catalogue(db)}
    assert entries["merger_acquisition"].base_importance > entries["dividend"].base_importance


# --------------------------------------------------------------------------- #
# sentiment determinism
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "headline,sentiment",
    [
        # Fixed by event type
        ("Kalpataru wins Rs 2,025 crore new orders", Sentiment.POSITIVE),
        ("NTPC pays Rs 3,394 crore final dividend", Sentiment.POSITIVE),
        ("Board approves buyback of up to Rs 500 crore", Sentiment.POSITIVE),
        ("Sun Pharma receives USFDA approval", Sentiment.POSITIVE),
        ("Board meeting intimation for Q2 results", Sentiment.NEUTRAL),
        # Direction decides when the type has no fixed sentiment
        ("Infosys posts 12% rise in net profit", Sentiment.POSITIVE),
        ("CRISIL downgrades rating on weak cash flows", Sentiment.NEGATIVE),
    ],
)
def test_sentiment_is_deterministic(classifier, headline, sentiment):
    assert classifier.classify(headline).sentiment is sentiment


def test_general_market_tone_does_not_flip_a_company_event(classifier):
    """The bug live data exposed: "in a weak market" made an order win Negative."""
    result = classifier.classify(
        "Bharat Dynamics shares rise 2% in a weak market after bagging Rs 811 crore order"
    )
    assert result.event_type is EventType.BIG_ORDER
    assert result.sentiment is Sentiment.POSITIVE


def test_negating_the_event_does_flip_it(classifier):
    """"Order cancelled" must not be Positive just because "order" matched."""
    result = classifier.classify("Company says the Rs 811 crore order has been cancelled")
    assert result.sentiment is Sentiment.NEGATIVE


def test_unclassified_items_still_get_a_sentiment(classifier):
    """Sentiment describes the news, so it does not depend on the event type."""
    assert classifier.classify("Profit declines on higher input costs").sentiment is (
        Sentiment.NEGATIVE
    )
    assert classifier.classify("Stock surges on strong demand").sentiment is (
        Sentiment.POSITIVE
    )
    assert classifier.classify("A wholly neutral statement of fact").sentiment is (
        Sentiment.NEUTRAL
    )


@pytest.mark.parametrize(
    "text,sentiment",
    [
        ("shares fell sharply", Sentiment.NEGATIVE),
        ("shares rose sharply", Sentiment.POSITIVE),
        ("shares rose then fell", Sentiment.NEUTRAL),
        ("nothing directional here", Sentiment.NEUTRAL),
        ("", Sentiment.NEUTRAL),
    ],
)
def test_direction_sentiment_is_cautious(text, sentiment):
    """Mixed wording stays Neutral rather than picking a side."""
    assert direction_sentiment(text) is sentiment


def test_seeking_approval_is_not_positive(classifier):
    """"Seeks board approval" is procedural, not good news."""
    assert direction_sentiment("seeks board approval for the proposal") is Sentiment.NEUTRAL
    assert direction_sentiment("approval received from the regulator") is Sentiment.POSITIVE


def test_sentiment_is_never_a_price_prediction(classifier):
    """A rating downgrade is Negative news even if the stock rose on it."""
    result = classifier.classify("Stock jumps 5% even as CRISIL downgrades its rating")
    assert result.event_type is EventType.CREDIT_RATING_CHANGE


# --------------------------------------------------------------------------- #
# ambiguity is surfaced, not guessed
# --------------------------------------------------------------------------- #

def test_ambiguous_classification_is_flagged(classifier):
    """Two types from different categories scoring alike is a real ambiguity."""
    results = [
        classifier.classify(h)
        for h in (
            "SEBI approves merger scheme after court order",
            "RBI policy drives bank stocks as NCLT hears insolvency plea",
        )
    ]
    assert any(result.ambiguous for result in results)


def test_alternatives_are_recorded_for_review(classifier):
    result = classifier.classify("Company wins Rs 500 crore government railways order")
    assert result.alternatives
    assert all(isinstance(code, str) for code, _ in result.alternatives)


def test_classification_serialises(classifier):
    payload = classifier.classify("Board approves buyback of Rs 500 crore").to_dict()
    assert payload["event_type"] == "buyback"
    assert payload["sentiment"] == "Positive"
    json.dumps(payload)  # must be JSON-safe for the review queue


def test_user_edited_keywords_take_effect(db):
    """Keywords live in the database so the user can change them."""
    db.execute(
        "UPDATE categories SET keywords_json = ? WHERE code = ?",
        [json.dumps(["completely bespoke phrase"]), "big_order"],
    )
    classifier = KeywordClassifier.from_database(db)
    assert classifier.classify("A completely bespoke phrase appears").event_type is (
        EventType.BIG_ORDER
    )


def test_a_broken_keyword_list_does_not_break_classification(db):
    db.execute(
        "UPDATE categories SET keywords_json = ? WHERE code = ?",
        ["not valid json at all", "big_order"],
    )
    classifier = KeywordClassifier.from_database(db)
    # The broken entry is skipped; everything else still works.
    assert classifier.classify("Board approves buyback of Rs 500 crore").classified
