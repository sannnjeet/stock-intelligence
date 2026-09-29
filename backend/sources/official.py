"""Shared base for official exchange, regulator and company sources.

What separates an official source from a news feed (spec sections 2, 4 and 5):

* Its items are **CONFIRMED** by virtue of being the primary record.
* It carries two distinct timestamps: when the exchange *received* the filing
  and when it *disseminated* it. Price comparisons use dissemination, and a
  move that began between the two is worth flagging (spec section 9), so both
  are preserved.
* It identifies the security itself - an NSE symbol, a BSE scrip code, often an
  ISIN - rather than leaving it to be guessed from prose.

The ``announcement`` payload each adapter attaches to
:attr:`RawItem.raw_metadata` is what the pipeline writes into the
``announcements`` table alongside the normal article row.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from backend.models.enums import BackfillCapability, SourceTier
from backend.sources.base import NewsSource, RawItem, SourceUnavailable
from backend.sources.http import HttpFetcher, HttpResponse
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import TimeWindow, to_db

logger = get_logger(__name__)

#: "Company Name (531212)" - BSE puts the scrip code in the feed title.
_SCRIP_IN_TITLE = re.compile(r"^(?P<name>.+?)\s*\((?P<scrip>\d{6})\)\s*$")

#: NSE packs the category after a pipe: "... |SUBJECT: Board Meeting".
_SUBJECT_SUFFIX = re.compile(r"\s*\|\s*SUBJECT\s*:\s*(?P<subject>.+?)\s*$", re.IGNORECASE)

#: NSE corporate actions pack structured fields into the description:
#: "SERIES:EQ |PURPOSE:DIVIDEND - RE 0.50 PER SHARE |FACE VALUE:1 |RECORD DATE:..."
_PIPE_FIELD = re.compile(r"(?P<key>[A-Z][A-Z \-/]*?)\s*:\s*(?P<value>[^|]*)")


@dataclass(slots=True)
class AnnouncementPayload:
    """The official-record fields of one filing.

    Written to the ``announcements`` table. Everything here comes from the
    source; nothing is inferred.
    """

    #: NSE | BSE | COMPANY | SEBI | RBI
    exchange: str
    subject: str
    external_id: str | None = None
    body: str | None = None
    category: str | None = None
    sub_category: str | None = None
    attachment_url: str | None = None
    attachment_size: int | None = None
    #: When the exchange received the filing.
    exchange_received_at: datetime | None = None
    #: When the exchange published it. Price comparisons use this.
    exchange_disseminated_at: datetime | None = None
    announcement_at: datetime | None = None
    #: Security identity as the source stated it.
    symbol: str | None = None
    bse_code: str | None = None
    isin: str | None = None
    company_name: str | None = None
    industry: str | None = None
    #: Set when this filing is an exchange clarification request or a company
    #: reply to one - the usual way a REPORTED item gets resolved.
    is_clarification: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    def to_metadata(self) -> dict[str, Any]:
        payload = asdict(self)
        for key in ("exchange_received_at", "exchange_disseminated_at", "announcement_at"):
            payload[key] = to_db(payload[key]) if payload[key] else None
        return {k: v for k, v in payload.items() if v not in (None, "", {}, False)}


class OfficialSource(NewsSource):
    """Base class for exchange, regulator and company-filing adapters."""

    source_group = "exchange"
    tier = SourceTier.OFFICIAL_EXCHANGE
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY
    #: NSE | BSE | COMPANY | SEBI | RBI
    exchange = "NSE"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        tier = SourceTier.parse(self.config.get("tier"), self.tier)
        if tier is not None:
            self.tier = tier
        capability = BackfillCapability.parse(
            self.config.get("backfill_capability"), self.backfill_capability
        )
        if capability is not None:
            self.backfill_capability = capability
        #: Shared HTTP client, injected by the pipeline.
        self.fetcher: HttpFetcher | None = self.config.get("fetcher")

    # --- fetching ---------------------------------------------------------

    async def _get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        raw_suffix: str = "xml",
    ) -> HttpResponse:
        """Fetch with the shared client, or a private one if none was given."""
        fetcher = self.fetcher
        owns = fetcher is None
        if fetcher is None:
            fetcher = HttpFetcher()
        try:
            return await fetcher.get(
                url,
                source_name=self.name,
                params=params,
                headers=headers,
                rate_limit_seconds=self.rate_limit_seconds,
                raw_suffix=raw_suffix,
            )
        finally:
            if owns:
                await fetcher.close()

    # --- helpers every exchange adapter needs -----------------------------

    @staticmethod
    def split_scrip_title(title: str) -> tuple[str, str | None]:
        """``"Nalin Lease Finance Ltd (531212)"`` -> name, scrip code."""
        match = _SCRIP_IN_TITLE.match((title or "").strip())
        if match:
            return match.group("name").strip(), match.group("scrip")
        return (title or "").strip(), None

    @staticmethod
    def split_subject_suffix(description: str) -> tuple[str, str | None]:
        """Separate NSE's ``|SUBJECT: ...`` category from the body text."""
        text = (description or "").strip()
        match = _SUBJECT_SUFFIX.search(text)
        if not match:
            return text, None
        return text[: match.start()].strip(), match.group("subject").strip()

    @staticmethod
    def parse_pipe_fields(description: str) -> dict[str, str]:
        """Parse ``"SERIES:EQ |PURPOSE:DIVIDEND |FACE VALUE:1"`` into a dict.

        Keys are upper-cased and space-normalised, so ``RECORD DATE`` becomes
        ``RECORD_DATE``.
        """
        out: dict[str, str] = {}
        for chunk in (description or "").split("|"):
            match = _PIPE_FIELD.match(chunk.strip())
            if not match:
                continue
            key = re.sub(r"[\s\-/]+", "_", match.group("key").strip()).upper()
            value = match.group("value").strip()
            if key and value:
                out[key] = value
        return out

    def build_item(
        self,
        *,
        headline: str,
        announcement: AnnouncementPayload,
        url: str | None = None,
        summary: str | None = None,
        external_id: str | None = None,
    ) -> RawItem:
        """Assemble a :class:`RawItem` carrying its official-record payload."""
        metadata: dict[str, Any] = {"announcement": announcement.to_metadata()}
        if announcement.industry:
            metadata["industry"] = announcement.industry

        return RawItem(
            source_name=self.name,
            original_headline=headline,
            url=url or announcement.attachment_url,
            external_id=external_id or announcement.external_id,
            summary=summary,
            announcement_at=announcement.announcement_at,
            exchange_received_at=announcement.exchange_received_at,
            exchange_disseminated_at=announcement.exchange_disseminated_at,
            symbol_hint=announcement.symbol,
            bse_code_hint=announcement.bse_code,
            isin_hint=announcement.isin,
            category_hint=announcement.category,
            raw_metadata=metadata,
        )

    # --- truncation -------------------------------------------------------

    def detect_truncation(self, records: list[Any]) -> bool:
        """A date-range source that was asked for a window is not truncated."""
        if self.backfill_capability == BackfillCapability.DATE_RANGE:
            return False
        return bool(records)

    def require_url(self) -> str:
        if not self.url:
            raise SourceUnavailable(self.name, "no URL configured")
        return self.url


#: Phrases that mark an exchange clarification request, or a company's reply to
#: one. These are how a REPORTED item becomes CONFIRMED or DENIED (spec
#: section 4), so they are detected explicitly rather than left to the
#: keyword classifier.
CLARIFICATION_PATTERNS = re.compile(
    r"\b(?:clarification(?:\s+(?:sought|requested|on|regarding))?|"
    r"seeks?\s+clarification|sought\s+clarification|"
    r"price\s*(?:\s|&|and)\s*volume\s+movement|"
    r"reply\s+to\s+(?:the\s+)?exchange|"
    r"response\s+to\s+(?:exchange|clarification)|"
    r"news\s+(?:item|article|report)\s+(?:appearing|published|circulating)|"
    # SEBI LODR Regulation 30(11): the company's own verification of a market
    # rumour. NSE files these with no form of the word "clarification" in the
    # subject, so without this they were not recognised at all - which is the
    # one filing type that most directly resolves a rumour.
    r"rumour\s+verification|rumor\s+verification|news\s+verification|"
    # The exchange's own query when a scrip moves: "Significant movement in
    # price has been observed in X. The Exchange, in order to ensure ...".
    r"significant\s+(?:movement\s+in\s+price|increase\s+in\s+volume)|"
    r"spurt\s+in\s+(?:volume|price)|"
    r"newspaper\s+clipping)\b",
    re.IGNORECASE,
)

#: Phrases in which a company denies or refutes a report. A match makes the
#: filing a resolution of whatever it is replying to.
DENIAL_PATTERNS = re.compile(
    r"\b(?:den(?:y|ies|ied|ial)|refut\w*|incorrect|factually\s+incorrect|"
    r"baseless|speculative|not\s+true|untrue|no\s+truth|"
    r"has\s+not\s+(?:entered|signed|received|approved)|"
    r"no\s+such\s+(?:proposal|transaction|agreement|discussion)|"
    r"clarif\w*\s+that\s+(?:the\s+)?(?:news|report|article)\s+is\s+"
    r"(?:incorrect|false|baseless|speculative)|"
    r"unsubstantiated|without\s+any\s+basis)\b",
    re.IGNORECASE,
)


#: The exchange's own filing category mapped to an event type.
#:
#: NSE and BSE label every filing with a SEBI LODR Regulation 30 category.
#: That label is the exchange's classification, not a guess made from the
#: subject line, so it is a better signal than keyword matching - and the
#: keyword catalogue misses most of it, because a subject like "Canarys
#: Automations Limited has informed the Exchange about Rumour Verification"
#: contains none of the words the catalogue looks for.
#:
#: Matching is on a normalised prefix, so "Trading Window-XBRL" and
#: "Bagging/Receiving of orders/contracts  (Sub-para 4-Para B)" both resolve.
#: Purely procedural categories are deliberately absent: a trading-window
#: closure or a NAV declaration is not a market event, and giving it an event
#: type would invent one.
EXCHANGE_CATEGORY_EVENT_TYPES: tuple[tuple[str, str], ...] = (
    ("outcome of board meeting", "board_meeting"),
    ("board meeting intimation", "board_meeting"),
    ("committee meeting", "board_meeting"),
    ("credit rating", "credit_rating_change"),
    ("appointment", "management_change"),
    ("cessation", "management_change"),
    ("resignation", "management_change"),
    ("change in management", "management_change"),
    ("change in director", "management_change"),
    ("change in company secretary", "management_change"),
    ("bagging/receiving of orders", "big_order"),
    ("awarding of order", "big_order"),
    ("amalgamation/merger", "merger"),
    ("acquisition", "acquisition"),
    ("scheme of arrangement", "merger"),
    ("corporate insolvency resolution", "insolvency_nclt"),
    ("insolvency", "insolvency_nclt"),
    ("commencement of commercial production", "production_change"),
    ("capacity addition", "expansion"),
    ("reply to clarification", "clarification_reply"),
    ("rumour verification", "clarification_reply"),
    ("rumor verification", "clarification_reply"),
    # The exchange asks; these are queries, not company statements.
    ("news verification", "clarification_request"),
    ("price movement", "clarification_request"),
    ("spurt in volume", "clarification_request"),
    ("pendency of litigation", "court_legal"),
    ("action(s) taken or orders passed", "court_legal"),
    ("action(s) initiated or orders passed", "court_legal"),
    ("alteration of capital and fund raising", "fund_raising"),
    ("issue of securities", "fund_raising"),
    ("allotment of securities", "fund_raising"),
    # Regulation 29 substantial-acquisition disclosures. Direction (bought or
    # sold) is not stated by the category, so the direction-neutral type is
    # used rather than guessing stake_purchase.
    ("disclosure under sebi takeover regulations", "promoter_activity"),
)


def event_type_for_category(category: str | None) -> str | None:
    """Map an exchange filing category to an event type, if one applies.

    Returns ``None`` for procedural categories and for anything unrecognised,
    which leaves the event type unset rather than approximated.
    """
    if not category:
        return None
    text = category.strip().lower()
    if not text:
        return None
    for prefix, event_type in EXCHANGE_CATEGORY_EVENT_TYPES:
        if text.startswith(prefix):
            return event_type
    # Some categories carry the qualifier first ("Credit Rating- Revision"),
    # others bury it ("Analyst/Investor Meet Para A-XBRL"), so fall back to a
    # containment test once the prefix test has had its chance.
    for prefix, event_type in EXCHANGE_CATEGORY_EVENT_TYPES:
        if prefix in text:
            return event_type
    return None


#: Exchange filing categories that are compliance paperwork rather than news.
#:
#: A trading-window closure, an AGM scrutinizer's report or a newspaper-copy
#: filing is a real, correctly recorded official filing - it belongs in the
#: Official Announcements section - but it is not something that moves a
#: stock, and on a normal night these outnumber actual news several times
#: over. The pre-market report leaves them out so that "only show stocks and
#: sectors with relevant news" (spec section 3) means something.
#:
#: Nothing here is deleted or hidden: these filings stay queryable, the report
#: says how many it set aside, and anything carrying a real event type is kept
#: whatever its category.
PROCEDURAL_CATEGORIES: tuple[str, ...] = (
    "trading window",
    "declaration of nav",
    "copy of newspaper publication",
    "newspaper publication",
    "shareholders meeting",
    "notice of shareholders meetings",
    "general updates",
    "updates",
    "analysts/institutional investor meet",
    "analyst/investor meet",
    "confirmation of redemption",
    "record date updates",
    "loss of share certificates",
    "corrigendum",
    "notification",
    "compliance certificate",
    "certificate under",
    "reconciliation of share capital",
    "statement of investor complaints",
    "related party transactions",
    "shareholding pattern",
)

#: Formulaic subject wording, for BSE filings - its announcements XML carries
#: no category at all, so the subject is the only signal. These patterns match
#: the exchange's own boilerplate, not news prose, which is why text matching
#: is acceptable here: a miss only means a procedural filing appears in the
#: report, and it is visible and correct either way.
PROCEDURAL_SUBJECT_PATTERNS = re.compile(
    r"(?:"
    r"closure\s+of\s+trading\s+window|trading\s+window\s+closure|"
    r"intimation\s+of\s+trading\s+window|"
    r"scrutinizer(?:'|\u2019)?s?\s+report|scrutiniser(?:'|\u2019)?s?\s+report|"
    r"proceedings?\s+of\s+(?:the\s+)?\d*\s*(?:annual|extra-?ordinary)\s+general\s+meeting|"
    r"voting\s+results|"
    r"newspaper\s+(?:publication|advertisement|clipping)|"
    r"publication\s+of\s+(?:notice|extract)|"
    r"compliance\s+certificate|"
    r"certificate\s+under\s+regulation|"
    r"reconciliation\s+of\s+share\s+capital|"
    r"statement\s+of\s+investor\s+complaints|"
    r"shareholding\s+pattern|"
    r"declaration\s+of\s+nav"
    r")",
    re.IGNORECASE,
)


def is_procedural_filing(category: str | None, subject: str | None = None) -> bool:
    """Is this filing compliance paperwork rather than market news?

    Checked on the exchange's own category first, then on its boilerplate
    subject wording for feeds that publish no category.
    """
    text = (category or "").strip().lower()
    if text and any(text.startswith(name) for name in PROCEDURAL_CATEGORIES):
        return True
    if text and any(name in text for name in PROCEDURAL_CATEGORIES):
        return True
    return bool(subject and PROCEDURAL_SUBJECT_PATTERNS.search(subject))


def procedural_events(db, event_ids) -> dict[int, bool]:
    """Which of ``event_ids`` are backed *only* by compliance paperwork.

    "Only", not "partly": an event that also carries a substantive filing is
    news, and one routine filing alongside it must not suppress it. An event
    with no filing at all (a news report) is absent from the result, which
    callers read as "not procedural".

    Two linear passes rather than a join. ``announcements`` has no index on
    ``article_id``, and the join the planner chose scanned every filing once
    per event id - 22 seconds for 7,500 events.
    """
    wanted = {int(event_id) for event_id in event_ids}
    if not wanted:
        return {}

    by_article: dict[int, bool] = {}
    for row in db.query(
        "SELECT article_id, category, subject FROM announcements "
        "WHERE article_id IS NOT NULL"
    ):
        article = int(row["article_id"])
        procedural = is_procedural_filing(row["category"], row["subject"])
        by_article[article] = by_article.get(article, True) and procedural

    verdicts: dict[int, bool] = {}
    for row in db.query("SELECT event_id, article_id FROM article_events"):
        event_id = int(row["event_id"])
        article = int(row["article_id"])
        if event_id not in wanted or article not in by_article:
            continue
        # False wins: one substantive filing makes the event news.
        verdicts[event_id] = verdicts.get(event_id, True) and by_article[article]
    return verdicts


def looks_like_clarification(*texts: str | None) -> bool:
    """Is this filing a clarification request or a reply to one?"""
    for text in texts:
        if text and CLARIFICATION_PATTERNS.search(text):
            return True
    return False


def looks_like_denial(*texts: str | None) -> bool:
    """Does this filing deny or refute a report?"""
    for text in texts:
        if text and DENIAL_PATTERNS.search(text):
            return True
    return False


__all__ = [
    "AnnouncementPayload",
    "OfficialSource",
    "CLARIFICATION_PATTERNS",
    "EXCHANGE_CATEGORY_EVENT_TYPES",
    "event_type_for_category",
    "PROCEDURAL_CATEGORIES",
    "PROCEDURAL_SUBJECT_PATTERNS",
    "is_procedural_filing",
    "procedural_events",
    "DENIAL_PATTERNS",
    "looks_like_clarification",
    "looks_like_denial",
]
