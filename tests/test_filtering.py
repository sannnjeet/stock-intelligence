"""Relevance filtering tests.

Two principles under test:

* nothing is deleted - an irrelevant item is kept with its reason;
* when in doubt, keep it - losing a real market event silently is far worse
  than keeping something the user can ignore.
"""

from __future__ import annotations

import pytest

from backend.categorization.keywords import KeywordClassifier
from backend.filtering.relevance import RelevanceFilter
from backend.models.enums import SourceTier


@pytest.fixture
def relevance() -> RelevanceFilter:
    return RelevanceFilter()


@pytest.fixture
def classifier(db) -> KeywordClassifier:
    return KeywordClassifier.from_database(db)


# --------------------------------------------------------------------------- #
# kept
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "headline",
    [
        "Reliance bags Rs 1,250 crore order from NTPC",
        "NTPC pays Rs 3,394 crore final dividend for FY26",
        "Board approves buyback of up to Rs 500 crore",
        "Infosys Q2 results: net profit up 18%",
        "SEBI penalises broker for disclosure lapses",
        "RBI keeps repo rate unchanged at 6.5%",
        "Sun Pharma receives USFDA approval for generic drug",
        "Ola Electric seeks board approval for rights issue",
        "Adroit Industries IPO subscribed 5x on Day 1",
        "Tata Motors shares rise after strong sales",
        "CRISIL downgrades rating of the company",
        "Kalpataru Projects wins orders worth Rs 2,025 crore",
    ],
)
def test_keeps_market_news(relevance, headline):
    decision = relevance.evaluate(headline)
    assert decision.relevant, f"{headline!r} was dropped: {decision.reason}"


def test_official_filings_are_always_relevant(relevance):
    """An exchange does not publish film reviews.

    An official filing whose subject happens to contain an off-topic word must
    still be kept - the tier settles it before any topic check runs.
    """
    decision = relevance.evaluate(
        "Sponsorship of a cricket team",
        tier=SourceTier.OFFICIAL_EXCHANGE,
    )
    assert decision.relevant
    assert "official source" in decision.signals


@pytest.mark.parametrize(
    "tier",
    [
        SourceTier.OFFICIAL_EXCHANGE,
        SourceTier.OFFICIAL_COMPANY,
        SourceTier.OFFICIAL_REGULATOR,
    ],
)
def test_every_official_tier_bypasses_the_topic_check(relevance, tier):
    assert relevance.evaluate("Anything at all", tier=tier).relevant


def test_a_symbol_hint_from_the_source_counts(relevance):
    """A feed that tags the item with a ticker is telling us it is a stock."""
    weak = "Quarterly update published"
    assert relevance.evaluate(weak, has_symbol_hint=True).relevant


def test_classification_raises_relevance(relevance, classifier):
    headline = "Board meeting intimation"
    classified = classifier.classify(headline)
    decision = relevance.evaluate(headline, classification=classified)
    assert decision.relevant


# --------------------------------------------------------------------------- #
# dropped, with a reason
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "headline,reason_fragment",
    [
        ("Bigg Boss Telugu 10: contestants pay revealed", "off-topic"),
        ("Gautam Gambhir hints at giving white-ball break to batters", "off-topic"),
        ("Today's horoscope: what the stars say", "off-topic"),
        ("Best phones under Rs 20,000 this festive season", "off-topic"),
        ("How to save income tax with ELSS funds", "personal-finance"),
        ("Gold rate today: check prices in your city", "personal-finance"),
    ],
)
def test_drops_off_topic_with_a_stated_reason(relevance, headline, reason_fragment):
    """Named off-topic sections are dropped and say which term matched."""
    decision = relevance.evaluate(headline)
    assert not decision.relevant, headline
    assert decision.reason is not None
    assert reason_fragment in decision.reason


@pytest.mark.parametrize(
    "headline",
    [
        "Imtiaz Ali's daughter gets engaged to longtime boyfriend",
        "15-year-old boy stabbed to death in Delhi, police say",
        "NASA's Hubble survey reveals unexpectedly weak stellar winds",
        "Lonely? It may cost you six healthy years of life",
    ],
)
def test_drops_anything_with_no_market_signal(relevance, headline):
    """The score threshold is the real defence.

    The off-topic list can never be exhaustive, so an item that matches no
    market, company or event signal is dropped on that basis and says so.
    """
    decision = relevance.evaluate(headline)
    assert not decision.relevant, headline
    assert decision.reason == "no market, company or event signal found"


def test_a_dropped_item_is_never_silently_discarded(relevance):
    """The decision must be explainable, because the row is still stored."""
    decision = relevance.evaluate("Bigg Boss Telugu 10: contestants pay revealed")
    assert decision.reason
    assert decision.to_dict()["relevant"] is False
    assert decision.to_dict()["reason"]


def test_no_headline_is_dropped(relevance):
    assert not relevance.evaluate("").relevant
    assert not relevance.evaluate(None).relevant
    assert relevance.evaluate(None).reason == "no headline"


# --------------------------------------------------------------------------- #
# the borderline cases that matter
# --------------------------------------------------------------------------- #

def test_a_listed_company_in_a_sports_story_is_kept(relevance):
    """A sponsorship by a listed company is market news, not sport."""
    decision = relevance.evaluate(
        "Jio to sponsor the IPL as shares of Reliance Industries Ltd rise on the deal"
    )
    assert decision.relevant


def test_index_commentary_is_kept_but_flagged(relevance):
    """It feeds the market-context block, never a per-stock line."""
    decision = relevance.evaluate("Sensex closes 700 points lower, Nifty ends below 24,000")
    assert decision.relevant
    assert decision.market_commentary


@pytest.mark.parametrize(
    "headline",
    [
        "Top stocks in focus today: GHCL, Max Estates, Bharat Dynamics",
        "Buzzing stocks: Avantel, Bharat Dynamics in focus",
        "Stock Market LIVE Updates: Sensex slips 700 pts",
        "Market wrap: gainers and losers of the session",
    ],
)
def test_multi_stock_roundups_are_flagged_not_treated_as_one_event(relevance, headline):
    """These name many companies at once, so they are not a company event."""
    decision = relevance.evaluate(headline)
    assert decision.relevant
    assert decision.market_commentary, headline


def test_a_real_company_event_is_not_flagged_as_commentary(relevance):
    decision = relevance.evaluate("Reliance bags Rs 1,250 crore order from NTPC")
    assert decision.relevant
    assert not decision.market_commentary


def test_personal_finance_with_a_company_event_is_kept(relevance):
    """"Home loan rates" plus a real company action is still market news."""
    decision = relevance.evaluate(
        "HDFC Bank Ltd cuts home loan rates after board approves the revision"
    )
    assert decision.relevant


def test_signals_explain_why_something_was_kept(relevance):
    decision = relevance.evaluate("Reliance Industries Ltd bags Rs 1,250 crore order")
    assert decision.relevant
    assert decision.signals
    joined = " ".join(decision.signals)
    assert "market terms" in joined or "event terms" in joined or "company markers" in joined


def test_score_rises_with_more_signals(relevance):
    weak = relevance.evaluate("Company issues a statement")
    strong = relevance.evaluate(
        "Reliance Industries Ltd bags Rs 1,250 crore order from NTPC; shares rise"
    )
    assert strong.score > weak.score


def test_threshold_is_configurable(relevance):
    strict = RelevanceFilter(threshold=99.0)
    assert not strict.evaluate("Tata Motors shares rise").relevant
    assert relevance.evaluate("Tata Motors shares rise").relevant


def test_is_relevant_shorthand(relevance):
    assert relevance.is_relevant("Reliance bags Rs 1,250 crore order")
    assert not relevance.is_relevant("Today's horoscope: what the stars say")
