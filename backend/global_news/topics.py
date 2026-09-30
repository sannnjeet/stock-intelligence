"""Which Global News sub-tab an item belongs in.

Four sub-tabs, decided from the headline, the summary, the source and the
stored event type - when the tab is read, not when the item is stored, so a
change to these rules applies to everything already collected:

* **news** - world indexes, big global stocks, bonds, oil, gold, currencies.
* **gov** - government and central-bank policy and action, foreign or Indian,
  that can move Indian markets or the economy: tariffs, sanctions, trade deals,
  rate decisions, budgets, taxes. "President" alone does not qualify - a White
  House ceremony is Trump news, not policy.
* **trump** - Donald Trump: what he says, signs and does, at home and abroad.
  Everything the White House publishes is his administration's, so it is here.
* **rumours** - unconfirmed or speculative items: "reportedly", "people
  familiar with the matter", "in talks", "mulls". A rumour is shown **only**
  here, never in the other three, the same rule the Indian Rumours tab keeps.

An item can be in more than one of news, gov and trump ("Trump's tariffs sink
Wall Street" is all three). One that matches none of them is not listed: it
passed the relevance filter on a passing mention (a UK pensions explainer that
names "prices"), and a sub-tab that promises index and stock news should not
fill up with it. It is still stored, like every filtered item.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from backend.models.enums import ConfirmationStatus

#: Sub-tab ids, in display order, with their titles.
SECTIONS: tuple[tuple[str, str], ...] = (
    ("news", "News"),
    ("gov", "Gov News"),
    ("trump", "Trump"),
    ("rumours", "Rumours"),
)
SECTION_IDS = tuple(section_id for section_id, _ in SECTIONS)

#: World indexes, asset classes, the economic data that moves them and the
#: global companies that do.
_MARKETS = re.compile(
    r"\b(?:stocks?|shares?|equit(?:y|ies)|wall\s+street|dow(?:\s+jones)?|s&p(?:\s*500)?|"
    r"nasdaq|russell\s*2000|nikkei|topix|hang\s+seng|shanghai\s+composite|csi\s*300|"
    r"kospi|ftse|dax|cac\s*40|stoxx|asx|sensex|nifty|indices|indexes|index|"
    r"markets?|rally|rallies|sell-?off|selloff|record\s+(?:high|low|close)|"
    r"earnings|ipo|investors?|bonds?|treasur(?:y|ies)|yields?|"
    r"oil|crude|brent|wti|opec\+?|gold|silver|copper|steel|commodit(?:y|ies)|"
    r"fuel|diesel|petrol|lng|natural\s+gas|energy\s+(?:prices?|bills?|costs?)|"
    r"dollar|yen|yuan|euro|sterling|currenc(?:y|ies)|forex|bitcoin|crypto\w*|"
    r"economy|gdp|inflation|cpi|pmi|recession|job\s+openings|jobs\s+report|payrolls?|"
    r"unemployment|factory\s+activity|industrial\s+(?:output|production|profits?)|"
    r"retail\s+sales|imports|exports|global\s+debt|monsoon|el\s+ni(?:n|ñ)o|"
    r"apple|microsoft|nvidia|amazon|alphabet|google|meta|tesla|berkshire|"
    r"jpmorgan|goldman\s+sachs|morgan\s+stanley|tsmc|samsung|alibaba|tencent|"
    r"toyota|aramco|broadcom|netflix|intel|amd|oracle|walmart|exxon|chevron|"
    r"boeing|softbank|sony|asml|novo\s+nordisk|hsbc|blackrock|openai)\b",
    re.IGNORECASE,
)

#: Government and central-bank policy and action, and the geopolitics that
#: governments conduct (wars, sanctions, the Strait of Hormuz).
_GOVERNMENT = re.compile(
    r"\b(?:government|govt|(?<!data\s)centre|ministry|minister|ministers|fm|sitharaman|"
    r"cabinet|parliament|lok\s+sabha|rajya\s+sabha|congress|senate|supreme\s+court|"
    r"prime\s+minister|pm's|pm\s+modi|pmo|modi|cea|executive\s+orders?|polic(?:y|ies)|"
    r"budget|fiscal|"
    r"spending|stimulus|deficit|tax(?:es|ation)?|gst|cbdt|cbic|tds|tariffs?|sanctions?|"
    r"trade\s+(?:deal|pact|talks|war|truce|agreement|policy|deficit|rift|tensions?)|"
    r"(?:exports?|imports?)\s+(?:bans?|curbs?|controls?|restrictions?|duty|duties)|"
    r"anti-?dumping|duty|duties|embargo|subsid(?:y|ies)|regulat(?:or|ors|ion|ions|ory)|"
    r"bans?|fta|free\s+trade|"
    r"central\s+bank|fed|federal\s+reserve|fomc|powell|warsh|rbi|reserve\s+bank|"
    r"ecb|boj|bank\s+of\s+(?:japan|england)|pboc|interest\s+rates?|"
    r"rate\s+(?:cut|cuts|hike|hikes|decision)|repo\s+rate|monetary\s+policy|"
    r"sebi|ibbi|irdai|pfrda|epfo|dgft|niti\s+aayog|"
    r"imf|world\s+bank|wto|g20|g7|brics|summit|un|unga|"
    r"diplomat\w*|treaty|h-?1b|visas?|immigration|shutdown|debt\s+ceiling|"
    r"wars?|ceasefire|truce|nato|putin|zelenskyy|kremlin|xi|military|army|troops|"
    r"missiles?|air\s?strikes?|nuclear|hormuz|red\s+sea)\b",
    re.IGNORECASE,
)

_TRUMP = re.compile(r"\b(?:trump(?:'s)?|white\s+house|oval\s+office|maga)\b", re.IGNORECASE)

#: Sourcing that marks a claim as unconfirmed wherever it appears: nobody is
#: on the record for it.
_UNSOURCED = re.compile(
    r"\b(?:rumou?r(?:s|ed)?|reportedly|speculat(?:e|es|ed|ion|ive)|unconfirmed|"
    r"said\s+to\s+be|people\s+familiar|familiar\s+with\s+the\s+(?:matter|plans?|talks|situation)|"
    r"sources?\s+(?:say|says|said|told)|according\s+to\s+(?:sources|people|a\s+person)|"
    r"(?:un)?named\s+sources?|insiders?\s+(?:say|says|said)|leaked)\b"
    r"|(?:,|-|–|—|:)\s*sources\s*$"
    r"|\bsays\s+report\b|\bmedia\s+reports?\b",
    re.IGNORECASE,
)

#: A plan not yet decided. Unconfirmed only when nobody is quoted saying it:
#: "Trump says US is considering a diesel export ban" is his own statement,
#: while "Rosatom in talks with Adani" is not attributed to anyone. "Weighs on"
#: (as in "tariffs weigh on stocks") is a market move, not a plan.
_TENTATIVE = re.compile(
    r"\b(?:mulls?|mulling|weigh(?:s|ing)?(?!\s+(?:on|in|down|heavily))|considering|"
    r"in\s+talks|early\s+talks|"
    r"explor(?:es|ing)\s+(?:a\s+)?(?:sale|deal|merger|bid|options|ipo|listing)|tipped\s+to)\b",
    re.IGNORECASE,
)
_ON_RECORD = re.compile(
    r"\b(?:says|said|tells|told|announces|announced|confirms|confirmed|chairman|ceo)\b",
    re.IGNORECASE,
)

#: A direct Indian link: the item names India, its markets or its policy makers.
_INDIA = re.compile(
    r"\b(?:india|indian|indians|rupee|sensex|nifty|rbi|reserve\s+bank\s+of\s+india|"
    r"modi|new\s+delhi|delhi|mumbai|dalal\s+street|sebi|gst|nirmala\s+sitharaman|"
    r"adani|reliance|tata|infosys|wipro|hdfc|icici)\b",
    re.IGNORECASE,
)

#: Stored event types (the keyword classifier's) that mark each sub-tab.
_MARKET_TYPES = {"global_markets", "commodities", "currency"}
_GOVERNMENT_TYPES = {
    "government_policy", "tax_change", "interest_rates", "inflation",
    "geopolitical", "regulatory_decision",
}

#: Sources whose every item is about a sub-tab by definition.
_WHITE_HOUSE = re.compile(r"^whitehouse_", re.IGNORECASE)
_CENTRAL_BANK = re.compile(r"^federal_reserve_", re.IGNORECASE)


@dataclass(slots=True)
class GlobalItem:
    """One item's placement."""

    sections: list[str] = field(default_factory=list)
    speculative: bool = False
    india_angle: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sections": list(self.sections),
            "speculative": self.speculative,
            "india_angle": self.india_angle,
        }


def is_speculative(headline: str | None, summary: str | None = None) -> bool:
    """Does the wording present the claim as unconfirmed?

    Unnamed sourcing ("reportedly", "people familiar with the matter") counts
    in the headline or the summary. A plan still being weighed counts only in
    the headline, and only when no one is quoted saying it: a summary often
    says what might happen next without the story being a rumour.
    """
    title = headline or ""
    if _UNSOURCED.search(title) or (summary and _UNSOURCED.search(summary)):
        return True
    return bool(_TENTATIVE.search(title)) and not _ON_RECORD.search(title)


def _distinct(pattern: re.Pattern[str], text: str) -> int:
    """How many different terms of ``pattern`` appear in ``text``."""
    return len({match.group(0).lower() for match in pattern.finditer(text)})


def india_angle(headline: str | None, summary: str | None = None) -> bool:
    """Does the item name India directly?"""
    return bool(_INDIA.search(" ".join(filter(None, [headline, summary]))))


def classify(
    *,
    headline: str | None,
    summary: str | None = None,
    source: str | None = None,
    status: str | None = None,
    event_type: str | None = None,
) -> GlobalItem:
    """Place one item in its sub-tab(s)."""
    item = GlobalItem(india_angle=india_angle(headline, summary))
    parsed = ConfirmationStatus.parse(status)
    source_name = source or ""

    # Official publications are the record itself, never a rumour. A news-tier
    # item is one when the source says so (UNCONFIRMED, RUMOUR) or its own
    # wording does.
    if parsed in (ConfirmationStatus.UNCONFIRMED, ConfirmationStatus.RUMOUR):
        item.speculative = True
    elif parsed != ConfirmationStatus.CONFIRMED and is_speculative(headline, summary):
        item.speculative = True

    if item.speculative:
        item.sections = ["rumours"]
        return item

    # The headline says what the story is about; a summary mentions far more
    # in passing ("...as markets weighed the Budget"), so it is consulted only
    # when the headline names no sub-tab at all.
    title = headline or ""
    official = bool(_WHITE_HOUSE.match(source_name) or _CENTRAL_BANK.match(source_name))
    sections: list[str] = []
    # What a government publishes about imports, steel or oil is an action on
    # them, not a market report: it goes under Gov News, not News.
    markets = bool(_MARKETS.search(title))
    if markets and not official:
        sections.append("news")
    if (
        _GOVERNMENT.search(title)
        or _CENTRAL_BANK.match(source_name)
        or (markets and official)
    ):
        sections.append("gov")
    if _TRUMP.search(title) or _WHITE_HOUSE.match(source_name):
        sections.append("trump")
    if not sections and summary:
        # Two different terms, not one: a beach's history that mentions a
        # "budget crisis" in passing is not policy news.
        if _distinct(_MARKETS, summary) >= 2 or event_type in _MARKET_TYPES:
            sections.append("news")
        if _distinct(_GOVERNMENT, summary) >= 2 or event_type in _GOVERNMENT_TYPES:
            sections.append("gov")
    item.sections = sections
    return item


__all__ = [
    "SECTIONS",
    "SECTION_IDS",
    "GlobalItem",
    "classify",
    "india_angle",
    "is_speculative",
]
