"""Shared enumerations.

These values are persisted in the database as plain strings, so the string
values are part of the storage contract and must not be renamed casually.
"""

from __future__ import annotations

from enum import Enum


class StrEnum(str, Enum):
    """String enum that serialises to its value."""

    def __str__(self) -> str:  # pragma: no cover - trivial
        return str(self.value)

    @classmethod
    def values(cls) -> list[str]:
        return [m.value for m in cls]

    @classmethod
    def parse(cls, raw: str | None, default: "StrEnum | None" = None):
        """Lenient parse used when reading user config / stored rows."""
        if raw is None:
            return default
        if isinstance(raw, cls):
            return raw
        key = str(raw).strip().upper().replace("-", "_").replace(" ", "_")
        for member in cls:
            if member.value.upper() == key or member.name == key:
                return member
        return default


class ConfirmationStatus(StrEnum):
    """Confirmation status of an event or article.

    The first four run from strongest to weakest evidence; DENIED is a
    resolution rather than a point on that scale.
    """

    CONFIRMED = "CONFIRMED"
    REPORTED = "REPORTED"
    UNCONFIRMED = "UNCONFIRMED"
    RUMOUR = "RUMOUR"
    DENIED = "DENIED"


#: Strength ordering used by the confirmation-status engine (Phase 3).
#: DENIED is deliberately absent - it is a resolution, not a rank.
STATUS_STRENGTH: dict[ConfirmationStatus, int] = {
    ConfirmationStatus.RUMOUR: 1,
    ConfirmationStatus.UNCONFIRMED: 2,
    ConfirmationStatus.REPORTED: 3,
    ConfirmationStatus.CONFIRMED: 4,
}


class Sentiment(StrEnum):
    """Sentiment of the news for the company concerned.

    This describes the news, not a price prediction.
    """

    POSITIVE = "Positive"
    NEUTRAL = "Neutral"
    NEGATIVE = "Negative"


#: Daybook sort order: Positive first, then Neutral, then Negative.
SENTIMENT_ORDER: dict[Sentiment, int] = {
    Sentiment.POSITIVE: 0,
    Sentiment.NEUTRAL: 1,
    Sentiment.NEGATIVE: 2,
}


class Category(StrEnum):
    """Top-level news category."""

    CORPORATE_ACTION = "corporate_action"
    BUSINESS_EVENT = "business_event"
    MARKET_REGULATORY = "market_regulatory"
    GENERAL_MARKET = "general_market"
    UNOFFICIAL = "unofficial"


class EventType(StrEnum):
    """Specific event type. Grouped by category, kept flat for storage."""

    # --- Corporate actions -------------------------------------------------
    MERGER_ACQUISITION = "merger_acquisition"
    ACQUISITION = "acquisition"
    MERGER = "merger"
    DEMERGER = "demerger"
    STAKE_PURCHASE = "stake_purchase"
    STAKE_SALE = "stake_sale"
    JOINT_VENTURE = "joint_venture"
    STOCK_SPLIT = "stock_split"
    BONUS_ISSUE = "bonus_issue"
    DIVIDEND = "dividend"
    SPECIAL_DIVIDEND = "special_dividend"
    BUYBACK = "buyback"
    RIGHTS_ISSUE = "rights_issue"
    PREFERENTIAL_ISSUE = "preferential_issue"
    QIP = "qip"
    FUND_RAISING = "fund_raising"
    PROMOTER_ACTIVITY = "promoter_activity"
    #: Primary-market activity: DRHP, IPO, FPO, OFS, listing, subscription.
    IPO = "ipo"

    # --- Business events ---------------------------------------------------
    BIG_ORDER = "big_order"
    MAJOR_CONTRACT = "major_contract"
    GOVERNMENT_ORDER = "government_order"
    EXPORT_ORDER = "export_order"
    ORDER_LOSS = "order_loss"
    MOU = "mou"
    NEW_PROJECT = "new_project"
    NEW_PLANT = "new_plant"
    EXPANSION = "expansion"
    CAPEX = "capex"
    PARTNERSHIP = "partnership"
    STRATEGIC_INVESTMENT = "strategic_investment"
    NEW_PRODUCT = "new_product"
    MAJOR_CUSTOMER = "major_customer"
    PRODUCTION_CHANGE = "production_change"
    MANAGEMENT_CHANGE = "management_change"
    RESULTS = "results"
    GUIDANCE = "guidance"

    # --- Market / regulatory ----------------------------------------------
    NSE_ANNOUNCEMENT = "nse_announcement"
    BSE_ANNOUNCEMENT = "bse_announcement"
    SEBI = "sebi"
    RBI = "rbi"
    GOVERNMENT_POLICY = "government_policy"
    TAX_CHANGE = "tax_change"
    REGULATORY_DECISION = "regulatory_decision"
    REGULATORY_APPROVAL = "regulatory_approval"
    COURT_LEGAL = "court_legal"
    INDUSTRY_REGULATION = "industry_regulation"
    CREDIT_RATING_CHANGE = "credit_rating_change"
    TAX_NOTICE = "tax_notice"
    INSOLVENCY_NCLT = "insolvency_nclt"
    CLARIFICATION_REQUEST = "clarification_request"
    CLARIFICATION_REPLY = "clarification_reply"
    BOARD_MEETING = "board_meeting"

    # --- General market ----------------------------------------------------
    SECTOR_NEWS = "sector_news"
    MACRO = "macro"
    INTEREST_RATES = "interest_rates"
    INFLATION = "inflation"
    CURRENCY = "currency"
    COMMODITIES = "commodities"
    GLOBAL_MARKETS = "global_markets"
    GEOPOLITICAL = "geopolitical"
    ECONOMIC_INDICATOR = "economic_indicator"

    # --- Fallback ----------------------------------------------------------
    OTHER = "other"


class BackfillCapability(StrEnum):
    """How far back a source adapter can be queried.

    Declared per adapter so the pre-market report can state real per-source
    coverage of the overnight window instead of implying completeness.
    """

    #: Any past window can be queried (e.g. NSE/BSE announcement archives).
    DATE_RANGE = "date_range"
    #: Only the latest items are available (most RSS feeds).
    RECENT_ITEMS_ONLY = "recent_items_only"
    #: Limited lookback via news sitemaps.
    SITEMAP = "sitemap"
    #: No historical access at all.
    NONE = "none"


class SourceTier(StrEnum):
    """Position in the source hierarchy, used by the status engine."""

    OFFICIAL_EXCHANGE = "official_exchange"
    OFFICIAL_COMPANY = "official_company"
    OFFICIAL_REGULATOR = "official_regulator"
    CREDIBLE_NEWS = "credible_news"
    OTHER_NEWS = "other_news"
    PUBLIC_UNOFFICIAL = "public_unofficial"


#: The ``source_group`` of world-news feeds (the ``global:`` section of
#: ``config/sources.yaml``). Their items feed only the Global News tab: they
#: are stored as articles but kept out of events, the Indian news views and
#: window coverage, so a Trump speech never lands in the Pre-Market report.
GLOBAL_SOURCE_GROUP = "global"


class SourceHealth(StrEnum):
    """Current availability of a source."""

    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


class JobStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class SessionType(StrEnum):
    """Type of exchange session for a given date."""

    NORMAL = "normal"
    MUHURAT = "muhurat"
    SPECIAL = "special"
    HOLIDAY = "holiday"
    WEEKEND = "weekend"


class MovementDirection(StrEnum):
    UP = "up"
    DOWN = "down"
    BOTH = "both"


class ReferenceType(StrEnum):
    """Reference point a movement percentage is measured from."""

    ROLLING_LOW = "rolling_low"
    ROLLING_HIGH = "rolling_high"
    DAY_OPEN = "day_open"
    PREV_CLOSE = "prev_close"


class TriggerType(StrEnum):
    PRICE_WINDOW = "price_window"
    VOLUME_ANOMALY = "volume_anomaly"
    VOLATILITY_EXPANSION = "volatility_expansion"
    UPPER_CIRCUIT = "upper_circuit"
    LOWER_CIRCUIT = "lower_circuit"
    NEAR_CIRCUIT = "near_circuit"
    PRICE_LEVEL = "price_level"
    #: The day's move from the previous close crossing a step (5%, 7%, 10% ...), once a step a day.
    DAY_MOVE = "day_move"


class TimingRelation(StrEnum):
    """Relationship between a price movement and a news/announcement time."""

    NEWS_BEFORE_MOVEMENT = "news_before_movement"
    MOVEMENT_BEFORE_NEWS = "movement_before_news"
    NEAR_SIMULTANEOUS = "near_simultaneous"
    NO_CATALYST = "no_catalyst"



class InvestigationStatus(StrEnum):
    """Lifecycle of one "why is this stock moving?" investigation."""

    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"


class EventRelation(StrEnum):
    """How an event relates to the movement being investigated."""

    POSSIBLE_CATALYST = "possible_catalyst"
    RELATED_NEWS = "related_news"
    OFFICIAL_CONFIRMATION = "official_confirmation"
    SECTOR_CONTEXT = "sector_context"
    MARKET_WIDE = "market_wide"


class ConclusionCode(StrEnum):
    """The evidence-based conclusions an investigation may reach.

    Deliberately a closed set. Spec section 8 lists the permitted phrasing -
    "possible catalyst", "related news detected", "official confirmation
    found", "no obvious news catalyst found", "movement preceded the news by X
    minutes" - and forbids claiming causation unless supported. Enumerating
    them keeps every conclusion reviewable in one place instead of letting
    causal wording creep into a format string somewhere.
    """

    OFFICIAL_CONFIRMATION_FOUND = "official_confirmation_found"
    POSSIBLE_CATALYST = "possible_catalyst"
    RELATED_NEWS_DETECTED = "related_news_detected"
    MOVEMENT_PRECEDED_NEWS = "movement_preceded_news"
    MOVEMENT_INSIDE_DISSEMINATION_GAP = "movement_inside_dissemination_gap"
    SECTOR_WIDE_MOVEMENT = "sector_wide_movement"
    MARKET_WIDE_MOVEMENT = "market_wide_movement"
    MULTIPLE_POSSIBLE_EXPLANATIONS = "multiple_possible_explanations"
    NO_CATALYST_FOUND = "no_obvious_news_catalyst_found"
    UNCONFIRMED_LEAD_ONLY = "unconfirmed_lead_only"


#: Conclusion code -> the sentence shown to the user.
#:
#: Every one of these describes evidence, not cause. None of them says a piece
#: of news *caused* a move; the strongest any of them goes is "possible
#: catalyst", and where the timing rules it out they say so outright.
CONCLUSION_TEXT: dict[str, str] = {
    ConclusionCode.OFFICIAL_CONFIRMATION_FOUND.value: (
        "Official confirmation found: an exchange filing covers this movement's "
        "window."
    ),
    ConclusionCode.POSSIBLE_CATALYST.value: (
        "Possible catalyst: news published before the movement began."
    ),
    ConclusionCode.RELATED_NEWS_DETECTED.value: (
        "Related news detected in the same window; the timing does not establish "
        "which came first."
    ),
    ConclusionCode.MOVEMENT_PRECEDED_NEWS.value: (
        "Movement preceded the news. The news cannot be the catalyst for the "
        "start of this move."
    ),
    ConclusionCode.MOVEMENT_INSIDE_DISSEMINATION_GAP.value: (
        "Movement began between the exchange receiving the filing and publishing "
        "it - worth noting, and not something this system can explain."
    ),
    ConclusionCode.SECTOR_WIDE_MOVEMENT.value: (
        "Sector-wide movement: several stocks in the same sector moved together, "
        "so this may not be company-specific."
    ),
    ConclusionCode.MARKET_WIDE_MOVEMENT.value: (
        "Market-wide movement: many stocks moved together, so this may not be "
        "company-specific."
    ),
    ConclusionCode.MULTIPLE_POSSIBLE_EXPLANATIONS.value: (
        "Multiple possible explanations - see the evidence below."
    ),
    ConclusionCode.NO_CATALYST_FOUND.value: (
        "No obvious news catalyst found in the collected sources."
    ),
    ConclusionCode.UNCONFIRMED_LEAD_ONLY.value: (
        "Only unconfirmed leads found. Nothing official or credible corroborates "
        "them."
    ),
}

__all__ = [
    "StrEnum",
    "ConfirmationStatus",
    "STATUS_STRENGTH",
    "Sentiment",
    "SENTIMENT_ORDER",
    "Category",
    "EventType",
    "BackfillCapability",
    "SourceTier",
    "GLOBAL_SOURCE_GROUP",
    "SourceHealth",
    "JobStatus",
    "SessionType",
    "MovementDirection",
    "ReferenceType",
    "TriggerType",
    "TimingRelation",
    "InvestigationStatus",
    "EventRelation",
    "ConclusionCode",
    "CONCLUSION_TEXT",
]
