"""Deterministic keyword classification into category and event type.

Reads the event-type catalogue seeded into the ``categories`` table (migration
002), so the keyword lists are user-editable in the database rather than
hard-coded here.

This is the **first pass** that Phase 2 needs: deduplication compares category
overlap, and filtering needs to know whether an item describes a market event
at all. Phase 4 refines classification with resolved entities and, for genuinely
ambiguous cases only, optional local AI.

Deterministic by design (spec section 4): the sentiment that comes with an
event type is assigned from the type and its direction, never guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from backend.database.base import Database
from backend.models.enums import Category, EventType, Sentiment
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Weight for a keyword matched in the headline vs in the body. A headline
#: match is far more indicative of what the item is about.
HEADLINE_WEIGHT = 3.0
SUMMARY_WEIGHT = 1.5
BODY_WEIGHT = 0.5

#: Phrases that negate the event itself. These may override an event type's
#: fixed sentiment, because "order cancelled" is not good news however much the
#: word "order" suggests otherwise.
_EVENT_NEGATION = re.compile(
    r"\b(?:cancel\w*|terminat\w*|withdraw\w*|withdrew|revok\w*|rescind\w*|"
    r"scrap(?:s|ped|ping)?|annul\w*|call(?:s|ed)?\s+off|reject\w*|"
    r"lapse[ds]?|expir\w*|forfeit\w*|"
    r"los(?:e|es|t|ing)\b|loss\s+of\s+(?:order|contract)|"
    r"fail(?:s|ed)?\s+to\s+(?:win|secure|receive)|"
    r"denie[ds]|deny|deferr?(?:s|ed|ing)?|"
    r"not\s+(?:approv\w*|receiv\w*|award\w*))\b",
    re.IGNORECASE,
)

#: General market tone. Used only when the event type has no fixed sentiment,
#: never to override one - a company can win an order on a falling day.
_NEGATIVE_DIRECTION = re.compile(
    r"\b(?:cancel\w*|terminat\w*|withdraw\w*|reject\w*|lapse\w*|downgrad\w*|"
    r"cut\b|slash\w*|decline\w*|fell|falls|fall\b|drop\w*|loss(?:es)?|"
    r"de-?grew|shrank|miss(?:es|ed)?\b|weak\w*|deferr?\w*|delay\w*|halt\w*|"
    r"suspend\w*|penal\w*|fine[ds]?\b|default\w*|fraud|probe|raid|resign\w*|"
    r"steps?\s+down|quit\w*|shut\w*|impair\w*|writ(?:e|ten)-?off)\b",
    re.IGNORECASE,
)
_POSITIVE_DIRECTION = re.compile(
    r"\b(?:win[s]?\b|won\b|wins\b|bag[s]?\b|bagged|secure[sd]?\b|receive[sd]?\b|"
    r"award(?:s|ed)?\b|"
    # Only a granted approval is positive. "seeks board approval" and "pending
    # approval" are procedural, so a bare "approval" must not count.
    r"approved\b|approves\b|approval\s+(?:received|granted|obtained)|"
    r"clear(?:s|ed|ance\s+received)\b|upgrad\w*|hike[sd]?\b|surge\w*|jump\w*|"
    r"rose|rise[s]?\b|grow\w*|grew|beat[s]?\b|record\s+(?:profit|revenue)|"
    r"expand\w*|launch\w*|commission\w*|resume[sd]?\b)\b",
    re.IGNORECASE,
)


def direction_sentiment(text: str) -> Sentiment:
    """Sentiment from direction words alone, for unclassified items.

    Deterministic and deliberately cautious: mixed wording, or none at all,
    stays Neutral rather than picking a side. This describes the news, not a
    price prediction.
    """
    if not text:
        return Sentiment.NEUTRAL
    negative = bool(_NEGATIVE_DIRECTION.search(text))
    positive = bool(_POSITIVE_DIRECTION.search(text))
    if negative and not positive:
        return Sentiment.NEGATIVE
    if positive and not negative:
        return Sentiment.POSITIVE
    return Sentiment.NEUTRAL


@dataclass(slots=True)
class CategoryEntry:
    """One row of the event-type catalogue."""

    code: str
    category: str
    display_name: str
    is_corporate_action: bool
    default_sentiment: str | None
    base_importance: float
    keywords: tuple[str, ...]
    #: Combined matcher over every keyword. Used as a cheap gate: if this does
    #: not match, none of the individual keywords can.
    pattern: re.Pattern[str] | None = None
    #: One matcher per keyword, so scoring can count how many *distinct
    #: keywords* matched. A combined pattern cannot: its matches are
    #: non-overlapping, so a long phrase swallows a short one inside it
    #: ("files IPO papers with SEBI" hides the separate "ipo" match) and the
    #: type ends up under-scored.
    keyword_patterns: tuple[re.Pattern[str], ...] = ()


@dataclass(slots=True)
class Classification:
    """The outcome of classifying one item."""

    category: Category | None = None
    event_type: EventType | None = None
    sentiment: Sentiment | None = None
    #: Confidence-ish score from the weighted keyword matches. Not a probability.
    score: float = 0.0
    matched_terms: list[str] = field(default_factory=list)
    #: Runner-up types, for the review queue when the top two are close.
    alternatives: list[tuple[str, float]] = field(default_factory=list)
    #: True when the top two scores are too close to call deterministically.
    ambiguous: bool = False
    base_importance: float = 0.0
    is_corporate_action: bool = False
    #: How the event type was decided. ``keywords`` is the catalogue matcher;
    #: ``exchange_category`` means the exchange's own SEBI LODR filing label
    #: supplied it. Recorded so a report can say which, rather than presenting
    #: an inferred type and a stated one as the same thing.
    source: str = "keywords"

    @property
    def classified(self) -> bool:
        return self.event_type is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category.value if self.category else None,
            "event_type": self.event_type.value if self.event_type else None,
            "sentiment": self.sentiment.value if self.sentiment else None,
            "score": round(self.score, 3),
            "matched_terms": self.matched_terms[:12],
            "alternatives": self.alternatives[:3],
            "ambiguous": self.ambiguous,
            "source": self.source,
        }


#: What a ``*`` in a keyword phrase expands to: up to five intervening words.
#: Market headlines put the value between the verb and the noun - "bags Rs 811
#: crore order", "wins Rs 500 crore government railways order" - so a rigid
#: phrase like "bags order" would miss almost every real order win. Five is
#: enough for a currency, an amount, a scale word and a qualifier, and short
#: enough that the verb and the noun still belong to the same clause.
_WILDCARD = r"(?:\s+\S+){0,5}\s+"


def _compile_keyword(keyword: str) -> str:
    """Turn one keyword phrase into a regex fragment.

    ``*`` matches up to four words. Whitespace in a phrase matches any run of
    whitespace, so "q1 results" also matches "q1  results".
    """
    segments = [segment for segment in keyword.strip().lower().split("*")]
    compiled: list[str] = []
    for segment in segments:
        segment = segment.strip()
        if not segment:
            compiled.append("")
            continue
        escaped = re.escape(segment).replace(r"\ ", r"\s+")
        compiled.append(escaped)

    body = _WILDCARD.join(part for part in compiled if part)
    first = next((s for s in segments if s.strip()), "")
    last = next((s for s in reversed(segments) if s.strip()), "")
    # \b does not work next to punctuation like "m&a" or "rs.", so a boundary
    # is only added where the phrase starts or ends alphanumeric.
    prefix = r"\b" if first[:1].isalnum() else ""
    suffix = r"\b" if last[-1:].isalnum() else ""
    return f"{prefix}{body}{suffix}"


def _compile(keywords: tuple[str, ...]) -> re.Pattern[str] | None:
    """One alternation per event type."""
    if not keywords:
        return None
    parts = [_compile_keyword(keyword) for keyword in keywords if keyword.strip()]
    parts = [part for part in parts if part]
    if not parts:
        return None
    try:
        return re.compile("|".join(parts), re.IGNORECASE)
    except re.error as exc:  # pragma: no cover - keywords are user-editable
        logger.warning("could not compile keyword pattern %r: %s", keywords, exc)
        return None


def _compile_each(keywords: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """One compiled pattern per keyword phrase."""
    out: list[re.Pattern[str]] = []
    for keyword in keywords:
        if not keyword.strip():
            continue
        fragment = _compile_keyword(keyword)
        if not fragment:
            continue
        try:
            out.append(re.compile(fragment, re.IGNORECASE))
        except re.error as exc:  # pragma: no cover - keywords are user-editable
            logger.warning("could not compile keyword %r: %s", keyword, exc)
    return tuple(out)


def load_catalogue(db: Database) -> list[CategoryEntry]:
    """Read the event-type catalogue from the database."""
    import json

    entries: list[CategoryEntry] = []
    for row in db.query("SELECT * FROM categories ORDER BY base_importance DESC, code"):
        try:
            keywords = tuple(json.loads(row["keywords_json"] or "[]"))
        except (TypeError, ValueError):
            keywords = ()
        entry = CategoryEntry(
            code=row["code"],
            category=row["category"],
            display_name=row["display_name"],
            is_corporate_action=bool(row["is_corporate_action"]),
            default_sentiment=row["default_sentiment"],
            base_importance=float(row["base_importance"] or 0),
            keywords=keywords,
        )
        entry.pattern = _compile(entry.keywords)
        entry.keyword_patterns = _compile_each(entry.keywords)
        entries.append(entry)
    return entries


class KeywordClassifier:
    """Scores text against the event-type catalogue."""

    #: Below this the item is not considered classified at all.
    min_score = 1.0
    #: Top two within this ratio of each other is ambiguous.
    ambiguity_ratio = 0.85

    def __init__(self, entries: list[CategoryEntry]) -> None:
        self.entries = [e for e in entries if e.pattern is not None]
        self._by_code = {e.code: e for e in entries}
        if not self.entries:
            logger.warning(
                "event-type catalogue has no usable keywords; classification "
                "will return nothing until the categories table is seeded"
            )

    @classmethod
    def from_database(cls, db: Database) -> "KeywordClassifier":
        return cls(load_catalogue(db))

    def entry(self, code: str) -> CategoryEntry | None:
        return self._by_code.get(code)

    def classify(
        self,
        headline: str | None,
        summary: str | None = None,
        body: str | None = None,
        *,
        strip_citations: bool = True,
    ) -> Classification:
        """Classify an item from its text.

        Regulation citations are removed first: "pursuant to SEBI (PIT)
        Regulations" says which rule a filing is made under, not that the
        filing is about SEBI. ``strip_citations=False`` exists only so the
        effect can be measured.
        """
        from backend.categorization.citations import strip_regulatory_citations

        clean = strip_regulatory_citations if strip_citations else (lambda t: t or "")
        fields = (
            (clean(headline or ""), HEADLINE_WEIGHT),
            (clean(summary or ""), SUMMARY_WEIGHT),
            (clean((body or "")[:4000]), BODY_WEIGHT),
        )
        if not any(text for text, _ in fields):
            return Classification()

        scores: dict[str, float] = {}
        matches: dict[str, set[str]] = {}

        for entry in self.entries:
            total = 0.0
            found: set[str] = set()
            for text, weight in fields:
                if not text:
                    continue
                # Cheap gate: if the combined pattern misses, no keyword hits.
                if not entry.pattern.search(text):  # type: ignore[union-attr]
                    continue
                # Count how many *distinct keyword phrases* matched, not how
                # many substrings: repetition in a long body must not dominate,
                # and overlapping phrases must each still count.
                hits = {
                    match.group(0).lower()
                    for pattern in entry.keyword_patterns
                    if (match := pattern.search(text))
                }
                if hits:
                    found |= hits
                    total += weight * len(hits)
            if total > 0:
                scores[entry.code] = total
                matches[entry.code] = found

        text_for_direction = " ".join(text for text, _ in fields if text)

        if not scores:
            # No event type matched, but the news still reads positive,
            # negative or neutral for the company, and that is what sentiment
            # describes (spec section 4).
            return Classification(sentiment=direction_sentiment(text_for_direction))

        # Ties are broken by the event type's base importance, so a genuine
        # draw prefers the more consequential reading rather than whichever
        # code sorts first alphabetically.
        ranked = sorted(
            scores.items(),
            key=lambda item: (
                -item[1],
                -self._by_code[item[0]].base_importance,
                item[0],
            ),
        )
        top_code, top_score = ranked[0]
        if top_score < self.min_score:
            return Classification(
                score=top_score, sentiment=direction_sentiment(text_for_direction)
            )

        entry = self._by_code[top_code]
        ambiguous = (
            len(ranked) > 1
            and ranked[1][1] > 0
            and ranked[1][1] / top_score >= self.ambiguity_ratio
            # Two types inside the same category is not a real ambiguity.
            and self._by_code[ranked[1][0]].category != entry.category
        )

        return Classification(
            category=Category.parse(entry.category),
            event_type=EventType.parse(entry.code),
            sentiment=self.sentiment_for(entry, text_for_direction),
            score=top_score,
            matched_terms=sorted(matches[top_code]),
            alternatives=[(code, round(score, 2)) for code, score in ranked[1:4]],
            ambiguous=ambiguous,
            base_importance=entry.base_importance,
            is_corporate_action=entry.is_corporate_action,
        )

    def classify_item(
        self,
        headline: str | None,
        summary: str | None = None,
        body: str | None = None,
        *,
        exchange_category: str | None = None,
        is_filing: bool = False,
        strip_citations: bool = True,
    ) -> Classification:
        """The collection pipeline's whole rule, in one place.

        Keywords first. When they find no event type and the item is an
        exchange filing, the exchange's own SEBI LODR category label is used
        instead - the exchange's classification rather than a guess. The label
        never overrides a keyword match.
        """
        classification = self.classify(
            headline, summary, body, strip_citations=strip_citations
        )
        if classification.event_type is None and is_filing:
            from backend.sources.official import event_type_for_category

            stated = self.from_event_type(
                event_type_for_category(exchange_category),
                text=headline or "",
                source="exchange_category",
            )
            if stated is not None:
                classification = stated
        return classification

    def from_event_type(
        self, code: str | None, *, text: str = "", source: str = "catalogue"
    ) -> Classification | None:
        """Build a classification from an event-type code stated elsewhere.

        Used when an authoritative label identifies the event type directly -
        the exchange's own SEBI LODR filing category - so the catalogue still
        supplies the matching category, sentiment and importance instead of
        leaving them blank. ``score`` stays 0 because no keyword matched, and
        ``source`` records that the type was stated rather than inferred from
        the text.

        Returns ``None`` when the code is not in the catalogue, so an unknown
        label cannot introduce an event type the rest of the system has no
        definition for.
        """
        entry = self._by_code.get(code or "")
        if entry is None:
            return None
        return Classification(
            category=Category.parse(entry.category),
            event_type=EventType.parse(entry.code),
            sentiment=self.sentiment_for(entry, text),
            base_importance=entry.base_importance,
            is_corporate_action=entry.is_corporate_action,
            source=source,
        )

    def sentiment_for(self, entry: CategoryEntry, text: str) -> Sentiment | None:
        """Deterministic sentiment for the company concerned.

        The event type decides it when it has a fixed direction (an order win
        is Positive, an order loss Negative, a board-meeting notice Neutral).
        Otherwise direction words in the text decide. Nothing here predicts a
        price move - it describes the news.
        """
        if entry.default_sentiment:
            fixed = Sentiment.parse(entry.default_sentiment)
            # Only an actual negation of the event overrides its fixed
            # sentiment. General market tone must not: "shares rise in a weak
            # market after bagging a Rs 811 crore order" is still Positive for
            # the company.
            if fixed is Sentiment.POSITIVE and _EVENT_NEGATION.search(text):
                return Sentiment.NEGATIVE
            if fixed is Sentiment.NEGATIVE and _EVENT_NEGATION.search(text):
                # "cancellation withdrawn" - do not guess, leave it neutral.
                return Sentiment.NEUTRAL
            return fixed

        return direction_sentiment(text)


def get_classifier(db: Database) -> KeywordClassifier:
    """Build a classifier for this database.

    Not cached across databases: the keyword lists live in the ``categories``
    table and a user edit should take effect on the next run.
    """
    return KeywordClassifier.from_database(db)


__all__ = [
    "HEADLINE_WEIGHT",
    "SUMMARY_WEIGHT",
    "BODY_WEIGHT",
    "CategoryEntry",
    "Classification",
    "KeywordClassifier",
    "load_catalogue",
    "get_classifier",
    "direction_sentiment",
]
