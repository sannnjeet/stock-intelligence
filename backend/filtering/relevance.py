"""Relevance filtering.

RSS feeds from general business sites carry plenty that has nothing to do with
Indian equities: sports, entertainment, lifestyle, gadget reviews, opinion
columns. This decides what enters the event pipeline.

Two principles:

* **Nothing is deleted.** An irrelevant item is still stored, with
  ``is_relevant = 0`` and ``filtered_reason`` recording why. That keeps the
  decision auditable and lets a filter mistake be found later.
* **When in doubt, keep it.** A false negative silently loses a real market
  event, which is much worse than a false positive the user can ignore.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from backend.categorization.keywords import Classification
from backend.models.enums import SourceTier
from backend.normalization.text import clean_headline
from backend.normalization.values import parse_all_money
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Terms that mark an item as market-relevant on their own.
_MARKET_TERMS = re.compile(
    r"\b(?:nse|bse|sensex|nifty|bank\s*nifty|stock\s*exchange|share\s*price|"
    r"shares?|stocks?|equit(?:y|ies)|bourse|listed|listing|ipo|fpo|"
    r"market\s*cap|promoter|shareholder|investor|dividend|buyback|bonus\s*issue|"
    r"stock\s*split|qip|rights\s*issue|preferential|delisting|"
    r"quarterly\s*results?|q[1-4]\s*(?:fy)?\s*results?|earnings|ebitda|"
    r"net\s*profit|revenue|topline|bottomline|order\s*book|"
    r"sebi|rbi|nclt|ibc|cci\b|irdai|trai|"
    r"fii|dii|mutual\s*fund|circuit|upper\s*circuit|lower\s*circuit|"
    r"analyst|brokerage|target\s*price|rating|upgrade|downgrade)\b",
    re.IGNORECASE,
)

#: Corporate-entity markers: a company is being talked about.
_COMPANY_SUFFIX = re.compile(
    r"\b(?:ltd\.?|limited|inc\.?|corp\.?|corporation|plc|llp|pvt\.?|private|"
    r"industries|enterprises|holdings|motors|bank|finance|financial|insurance|"
    r"pharma(?:ceuticals?)?|labs?|laboratories|cements?|steels?|power|energy|"
    r"infra(?:structure)?|technologies|technology|systems|solutions|services|"
    r"telecom|chemicals?|textiles?|foods?|breweries|petroleum|refineries|"
    r"mills|paper|ports|logistics|airlines|hotels|resorts|realty|estates)\b",
    re.IGNORECASE,
)

#: Corporate-action and business-event verbs.
_EVENT_TERMS = re.compile(
    r"\b(?:acquir\w*|acquisition|merger|merge[sd]?|demerger|amalgamation|"
    r"stake|joint\s*venture|\bjv\b|takeover|open\s*offer|"
    r"order|orders|contract|tender|letter\s*of\s*award|\bloa\b|"
    r"mou|memorandum|partnership|tie-?up|collaborat\w*|"
    r"capex|expansion|commission\w*|greenfield|brownfield|"
    r"fund\s*rais\w*|allot\w*|debenture|\bncd\b|bond\s*issue|"
    r"board\s*meeting|board\s*approves?|resolution|"
    r"resign\w*|appoint\w*|steps?\s+down|"
    r"approval|approved|clearance|licen[cs]e|patent|usfda|cdsco|"
    r"credit\s*rating|crisil|icra|care\s*ratings|"
    r"guidance|outlook|production|output|capacity|utilisation|utilization)\b",
    re.IGNORECASE,
)

#: Off-topic sections. Only decisive when nothing market-related is present.
_OFF_TOPIC = re.compile(
    r"\b(?:cricket\w*|ipl\b|world\s*cup|football|soccer|tennis|badminton|hockey|"
    r"olympics?|kabaddi|wrestl\w*|batsman|batters?|bowlers?|all-?rounder|"
    r"test\s+match|odi\b|t20\b|"
    r"bollywood|hollywood|tollywood|movie|film|box\s*office|actor|actress|"
    r"celebrity|web\s*series|netflix\s+release|song|album|trailer|teaser|"
    r"bigg\s*boss|reality\s+show|dance\s+show|"
    r"horoscope|astrolog\w*|zodiac|rashifal|numerolog\w*|tarot|"
    r"recipe|fashion|beauty|skincare|wedding|honeymoon|travel\s*guide|"
    r"obituary|passed\s+away|"
    r"viral\s*video|meme|photo\s*gallery|in\s*pics|watch\s*video|"
    r"smartphone\s*review|gadget\s*review|best\s*phones?\s*under|"
    r"exam\s*result|admit\s*card|recruitment\s*notification|vacanc(?:y|ies)|"
    r"lottery|jackpot|matka|betting\s*tips|dream11)\b",
    re.IGNORECASE,
)

#: Personal-finance and consumer content: legitimate business news, but not a
#: company event, so it is excluded from the event pipeline.
_PERSONAL_FINANCE = re.compile(
    r"\b(?:how\s+to\s+(?:save|invest|file|claim|apply)|"
    r"income\s*tax\s*(?:return|slab|filing)|\bitr\b|"
    r"best\s+(?:mutual\s*funds?|sips?|credit\s*cards?|savings?\s*accounts?)|"
    r"fixed\s*deposit\s*rates?|\bfd\s*rates?|home\s*loan\s*rates?|"
    r"personal\s*loan|emi\s*calculator|retirement\s*planning|"
    r"gold\s*rate\s*today|silver\s*rate\s*today|petrol\s*(?:and\s*diesel\s*)?price\s*today)\b",
    re.IGNORECASE,
)

#: Index/market commentary with no company in it. Kept (it feeds the market
#: context block) but marked so it never becomes a Daybook stock line.
_MARKET_COMMENTARY = re.compile(
    r"\b(?:sensex|nifty)\b.*\b(?:open\w*|clos\w*|end\w*|gain\w*|los[es]\w*|"
    r"rall\w*|slump\w*|surge\w*|tank\w*|flat|higher|lower|"
    r"top\s*gainers?|top\s*losers?)\b",
    re.IGNORECASE,
)


#: Listicles and round-ups. Relevant - they belong in the market-context block -
#: but they name many companies at once and are not a single company event, so
#: they must never become a Daybook stock line.
_ROUNDUP = re.compile(
    r"\b(?:top\s+\d*\s*stocks?\s+(?:in\s+focus|to\s+watch|to\s+buy|to\s+track)|"
    r"stocks?\s+to\s+(?:watch|buy|track)|stocks?\s+in\s+(?:focus|news|the\s+news)|"
    r"buzzing\s+stocks?|hot\s+stocks?|stocks?\s+radar|"
    r"market\s+(?:wrap|round-?up|at\s+close|highlights)|"
    r"gainers?\s+and\s+losers?|losers?\s+and\s+gainers?|"
    r"live\s+updates?|share\s+market\s+(?:today|live)|"
    r"closing\s+bell|opening\s+bell)\b",
    re.IGNORECASE,
)


#: What makes an item from a global source worth keeping: world markets,
#: the economy, trade and government action - the things that move Indian
#: markets from outside. Used only for sources marked `relevance: global`.
_GLOBAL_TERMS = re.compile(
    r"\b(?:stocks?|shares?|equit(?:y|ies)|markets?|wall\s+street|dow(?:\s+jones)?|s&p(?:\s*500)?|"
    r"nasdaq|russell|nikkei|topix|hang\s+seng|shanghai|shenzhen|csi\s*300|kospi|ftse|dax|"
    r"cac\s*40|stoxx|asx|sensex|nifty|investors?|investments?|earnings|profits?|revenue|ipo|"
    r"trading|billion|trillion|crore|debt|capex|sectors?|industry|job\s+cuts|layoffs|"
    r"bonds?|treasur(?:y|ies)|yields?|rates?|inflation|recession|gdp|growth|economy|economic|"
    r"jobs|job\s+openings|jobless|payrolls?|unemployment|prices?|cpi|pmi|"
    r"oil|crude|brent|wti|opec|energy|fuel|diesel|petrol|lng|natural\s+gas|"
    r"gold|silver|copper|steel|commodit(?:y|ies)|"
    r"monsoon|el\s+ni(?:n|ñ)o|kharif|rabi|foodgrains?|"
    r"dollar|rupee|yen|yuan|euro|pound|currenc(?:y|ies)|forex|bitcoin|crypto\w*|"
    r"fed|federal\s+reserve|fomc|central\s+bank|ecb|boj|pboc|bank\s+of\s+(?:japan|england)|"
    r"rbi|reserve\s+bank|sebi|ibbi|insolvency|upi|epfo|moody'?s|fitch|"
    r"tariffs?|sanctions?|trade|exports?|imports?|duty|duties|embargo|bans?|fta|free\s+trade|"
    r"government|govt|centre|ministry|ministers?|fm|sitharaman|cabinet|parliament|"
    r"congress|senate|white\s+house|"
    r"president|prime\s+minister|executive\s+order|polic(?:y|ies)|budget|fiscal|tax\w*|gst|"
    r"subsid\w+|regulat\w+|imf|world\s+bank|wto|g20|g7|summit|"
    r"war|ceasefire|conflict|strikes?|missiles?|nato|geopolitic\w*|trump|"
    # The companies whose news moves world indexes, and India's largest groups.
    r"apple|microsoft|nvidia|amazon|alphabet|google|meta|tesla|berkshire|buffett|"
    r"jpmorgan|dimon|goldman|morgan\s+stanley|tsmc|samsung|boeing|airbus|openai|"
    r"adani|reliance|ril|tata|infosys|ntpc|ongc)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class FilterDecision:
    """Why an item was kept or dropped."""

    relevant: bool
    score: float = 0.0
    reason: str | None = None
    signals: list[str] = field(default_factory=list)
    #: Market-wide commentary rather than a company event. Relevant, but it
    #: belongs in the market-context block, not the stock sections.
    market_commentary: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "relevant": self.relevant,
            "score": round(self.score, 2),
            "reason": self.reason,
            "signals": self.signals,
            "market_commentary": self.market_commentary,
        }


class RelevanceFilter:
    """Scores an item's relevance to Indian equity markets."""

    #: Items scoring below this are marked irrelevant (but still stored).
    threshold = 1.0

    def __init__(self, *, threshold: float | None = None) -> None:
        if threshold is not None:
            self.threshold = threshold

    def evaluate(
        self,
        headline: str | None,
        summary: str | None = None,
        body: str | None = None,
        *,
        tier: SourceTier | str | None = None,
        classification: Classification | None = None,
        has_symbol_hint: bool = False,
        scope: str | None = None,
    ) -> FilterDecision:
        """Decide whether an item belongs in the event pipeline.

        ``scope="global"`` is for world-news sources (the Global News tab):
        there an item is kept for a world-markets, economy, trade or
        government signal rather than an Indian-equity one.
        """
        title = clean_headline(headline)
        if not title:
            return FilterDecision(False, 0.0, "no headline", [])
        if scope == "global":
            return self._evaluate_global(title, summary, tier=tier)

        # Official filings are relevant by definition: an exchange does not
        # publish film reviews. This must come before any off-topic check.
        tier_value = str(tier) if tier else None
        if tier_value in {
            SourceTier.OFFICIAL_EXCHANGE.value,
            SourceTier.OFFICIAL_COMPANY.value,
            SourceTier.OFFICIAL_REGULATOR.value,
        }:
            return FilterDecision(True, 10.0, None, ["official source"])

        # Headline carries most of the signal; the summary supports it.
        haystack = " ".join(filter(None, [title, summary or ""]))
        deep = " ".join(filter(None, [haystack, (body or "")[:2000]]))

        signals: list[str] = []
        score = 0.0

        if has_symbol_hint:
            score += 3.0
            signals.append("symbol supplied by source")

        market_hits = set(m.group(0).lower() for m in _MARKET_TERMS.finditer(haystack))
        if market_hits:
            score += 2.0
            signals.append(f"market terms: {', '.join(sorted(market_hits)[:4])}")

        company_hits = set(m.group(0).lower() for m in _COMPANY_SUFFIX.finditer(haystack))
        if company_hits:
            score += 1.5
            signals.append(f"company markers: {', '.join(sorted(company_hits)[:4])}")

        event_hits = set(m.group(0).lower() for m in _EVENT_TERMS.finditer(haystack))
        if event_hits:
            score += 1.5
            signals.append(f"event terms: {', '.join(sorted(event_hits)[:4])}")

        if classification and classification.classified:
            score += 2.0
            signals.append(f"classified as {classification.event_type}")

        # A rupee figure with a scale word is a strong market signal.
        money = [value for value in parse_all_money(haystack) if value.rupees]
        if money:
            score += 1.0
            signals.append(f"financial value: {money[0].text}")

        roundup = bool(_ROUNDUP.search(title))
        commentary = bool(_MARKET_COMMENTARY.search(title)) or roundup
        if commentary:
            score += 1.0
            signals.append(
                "multi-stock round-up" if roundup else "index/market commentary"
            )

        # --- exclusions ---------------------------------------------------
        off_topic = _OFF_TOPIC.search(title) or (
            not market_hits and not event_hits and _OFF_TOPIC.search(haystack)
        )
        if off_topic:
            # A listed company genuinely in the news for a sports sponsorship
            # is still market news, so a strong market signal wins.
            if score >= 3.5:
                signals.append(f"off-topic term '{off_topic.group(0)}' overridden by market signals")
            else:
                return FilterDecision(
                    False,
                    score,
                    f"off-topic content ({off_topic.group(0)})",
                    signals,
                )

        personal_finance = _PERSONAL_FINANCE.search(haystack)
        if personal_finance and not company_hits and not event_hits:
            return FilterDecision(
                False,
                score,
                f"personal-finance/consumer content ({personal_finance.group(0)})",
                signals,
            )

        if score < self.threshold:
            return FilterDecision(
                False,
                score,
                "no market, company or event signal found",
                signals,
            )

        return FilterDecision(True, score, None, signals, market_commentary=commentary)

    def _evaluate_global(
        self, title: str, summary: str | None, *, tier: SourceTier | str | None
    ) -> FilterDecision:
        """World news: kept for a market, economy, trade or government signal."""
        tier_value = str(tier) if tier else None
        if tier_value in {SourceTier.OFFICIAL_REGULATOR.value, SourceTier.OFFICIAL_EXCHANGE.value}:
            # A central bank or the White House publishing is itself the news.
            return FilterDecision(True, 10.0, None, ["official source"])
        haystack = " ".join(filter(None, [title, summary or ""]))
        hits = sorted({m.group(0).lower() for m in _GLOBAL_TERMS.finditer(haystack)})
        off_topic = _OFF_TOPIC.search(title)
        if off_topic and len(hits) < 2:
            return FilterDecision(False, float(len(hits)), f"off-topic content ({off_topic.group(0)})", [])
        if not hits:
            return FilterDecision(False, 0.0, "no world-market, economy or government signal found", [])
        return FilterDecision(True, 1.0 + len(hits), None, [f"global terms: {', '.join(hits[:4])}"])

    def is_relevant(self, headline: str | None, summary: str | None = None, **kwargs: Any) -> bool:
        return self.evaluate(headline, summary, **kwargs).relevant


_filter: RelevanceFilter | None = None


def get_filter() -> RelevanceFilter:
    global _filter
    if _filter is None:
        _filter = RelevanceFilter()
    return _filter


__all__ = ["FilterDecision", "RelevanceFilter", "get_filter"]
