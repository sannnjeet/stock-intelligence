"""Forward-only, versioned migrations.

Each migration runs exactly once and is recorded in ``schema_migrations``.
Adding a migration means appending to :data:`MIGRATIONS` - never editing an
existing one, because it has already run on the user's database.

Migration 1 is the schema in ``schema.sql``. Migration 2 seeds the reference
data (event-type catalogue) that the classifier and ranking rely on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from backend.database.base import Database
from backend.normalization.text import primary_company_name
from backend.models.enums import Category, EventType, Sentiment
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc, to_db

logger = get_logger(__name__)

SCHEMA_FILE = Path(__file__).with_name("schema.sql")

MigrationFn = Callable[[Database], None]


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    apply: MigrationFn


def _ensure_version_table(db: Database) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    INTEGER PRIMARY KEY,
            name       TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );
        """
    )


def applied_versions(db: Database) -> set[int]:
    _ensure_version_table(db)
    rows = db.query("SELECT version FROM schema_migrations ORDER BY version")
    return {int(row["version"]) for row in rows}


def current_version(db: Database) -> int:
    versions = applied_versions(db)
    return max(versions) if versions else 0


# --------------------------------------------------------------------------- #
# 001 - initial schema
# --------------------------------------------------------------------------- #

def _migration_001_initial_schema(db: Database) -> None:
    sql = SCHEMA_FILE.read_text(encoding="utf-8")
    db.executescript(sql)


# --------------------------------------------------------------------------- #
# 002 - event-type catalogue
# --------------------------------------------------------------------------- #
# (event_type, category, display name, is_corporate_action,
#  deterministic sentiment or None, base importance, keywords)
#
# `default_sentiment = None` means the sentiment depends on direction and must
# be read from the text (spec section 4: assign deterministically from event
# type and direction first). Keywords are the starting point for the Phase 4
# classifier and are user-editable in the database.
_CATALOGUE: list[tuple[EventType, Category, str, bool, Sentiment | None, float, list[str]]] = [
    # --- corporate actions -------------------------------------------------
    (EventType.MERGER_ACQUISITION, Category.CORPORATE_ACTION, "M&A", True, None, 85,
     ["merger and acquisition", "m&a", "takeover"]),
    (EventType.ACQUISITION, Category.CORPORATE_ACTION, "Acquisition", True, Sentiment.POSITIVE, 80,
     ["acquires", "acquisition of", "to acquire", "buys stake in", "acquire 100%"]),
    (EventType.MERGER, Category.CORPORATE_ACTION, "Merger", True, None, 80,
     ["merger", "merge with", "amalgamation", "scheme of arrangement"]),
    (EventType.DEMERGER, Category.CORPORATE_ACTION, "Demerger", True, None, 75,
     ["demerger", "demerge", "spin off", "spin-off"]),
    (EventType.STAKE_PURCHASE, Category.CORPORATE_ACTION, "Stake purchase", True, Sentiment.POSITIVE, 65,
     ["acquires stake", "raises stake", "increases stake", "buys shares of"]),
    (EventType.STAKE_SALE, Category.CORPORATE_ACTION, "Stake sale", True, None, 65,
     ["sells stake", "stake sale", "divests", "offloads stake", "pares stake"]),
    (EventType.JOINT_VENTURE, Category.CORPORATE_ACTION, "Joint venture", True, Sentiment.POSITIVE, 65,
     ["joint venture", "jv with", "forms jv"]),
    (EventType.STOCK_SPLIT, Category.CORPORATE_ACTION, "Stock split", True, Sentiment.POSITIVE, 60,
     ["stock split", "share split", "sub-division of shares", "subdivision of equity"]),
    (EventType.BONUS_ISSUE, Category.CORPORATE_ACTION, "Bonus issue", True, Sentiment.POSITIVE, 65,
     ["bonus issue", "bonus shares", "issue of bonus"]),
    (EventType.DIVIDEND, Category.CORPORATE_ACTION, "Dividend", True, Sentiment.POSITIVE, 45,
     ["dividend", "interim dividend", "final dividend"]),
    (EventType.SPECIAL_DIVIDEND, Category.CORPORATE_ACTION, "Special dividend", True, Sentiment.POSITIVE, 60,
     ["special dividend"]),
    (EventType.BUYBACK, Category.CORPORATE_ACTION, "Buyback", True, Sentiment.POSITIVE, 70,
     ["buyback", "buy-back", "repurchase of shares", "share repurchase"]),
    (EventType.RIGHTS_ISSUE, Category.CORPORATE_ACTION, "Rights issue", True, None, 55,
     ["rights issue", "rights entitlement"]),
    (EventType.PREFERENTIAL_ISSUE, Category.CORPORATE_ACTION, "Preferential issue", True, None, 55,
     ["preferential issue", "preferential allotment", "warrants on preferential"]),
    (EventType.QIP, Category.CORPORATE_ACTION, "QIP", True, None, 60,
     ["qip", "qualified institutional placement", "qualified institutions placement"]),
    (EventType.FUND_RAISING, Category.CORPORATE_ACTION, "Fund raising", True, None, 60,
     ["fund raising", "fundraise", "raise funds", "board approves raising", "ncd issue"]),
    (EventType.PROMOTER_ACTIVITY, Category.CORPORATE_ACTION, "Promoter activity", True, None, 60,
     ["promoter", "promoter group", "pledge of shares", "release of pledge", "promoter buying"]),

    # --- business events ---------------------------------------------------
    (EventType.BIG_ORDER, Category.BUSINESS_EVENT, "Big order", False, Sentiment.POSITIVE, 75,
     ["order win", "bags order", "wins order", "receives order", "secures order", "letter of award", "loa"]),
    (EventType.MAJOR_CONTRACT, Category.BUSINESS_EVENT, "Major contract", False, Sentiment.POSITIVE, 75,
     ["contract win", "awarded contract", "bags contract", "wins contract"]),
    (EventType.GOVERNMENT_ORDER, Category.BUSINESS_EVENT, "Government order", False, Sentiment.POSITIVE, 75,
     ["government order", "ministry of", "railways order", "defence order", "psu order"]),
    (EventType.EXPORT_ORDER, Category.BUSINESS_EVENT, "Export order", False, Sentiment.POSITIVE, 70,
     ["export order", "overseas order", "international order"]),
    (EventType.ORDER_LOSS, Category.BUSINESS_EVENT, "Order loss / cancellation", False, Sentiment.NEGATIVE, 75,
     ["order cancelled", "cancellation of order", "loses contract", "contract terminated", "order termination"]),
    (EventType.MOU, Category.BUSINESS_EVENT, "MoU", False, Sentiment.POSITIVE, 55,
     ["mou", "memorandum of understanding", "signs mou"]),
    (EventType.NEW_PROJECT, Category.BUSINESS_EVENT, "New project", False, Sentiment.POSITIVE, 60,
     ["new project", "project commissioned", "groundbreaking"]),
    (EventType.NEW_PLANT, Category.BUSINESS_EVENT, "New plant", False, Sentiment.POSITIVE, 60,
     ["new plant", "new facility", "commissions plant", "plant inauguration"]),
    (EventType.EXPANSION, Category.BUSINESS_EVENT, "Expansion", False, Sentiment.POSITIVE, 55,
     ["expansion", "capacity expansion", "brownfield", "greenfield"]),
    (EventType.CAPEX, Category.BUSINESS_EVENT, "Capex", False, Sentiment.POSITIVE, 60,
     ["capex", "capital expenditure", "to invest rs", "investment of rs"]),
    (EventType.PARTNERSHIP, Category.BUSINESS_EVENT, "Partnership", False, Sentiment.POSITIVE, 55,
     ["partnership", "partners with", "strategic tie-up", "collaboration with"]),
    (EventType.STRATEGIC_INVESTMENT, Category.BUSINESS_EVENT, "Strategic investment", False, Sentiment.POSITIVE, 60,
     ["strategic investment", "invests in", "funding round"]),
    (EventType.NEW_PRODUCT, Category.BUSINESS_EVENT, "New product", False, Sentiment.POSITIVE, 50,
     ["launches", "new product", "unveils", "product launch"]),
    (EventType.MAJOR_CUSTOMER, Category.BUSINESS_EVENT, "Major customer", False, Sentiment.POSITIVE, 55,
     ["new client", "major customer", "onboards client"]),
    (EventType.PRODUCTION_CHANGE, Category.BUSINESS_EVENT, "Production change", False, None, 50,
     ["production halt", "shutdown of plant", "resumes production", "production update", "output"]),
    (EventType.MANAGEMENT_CHANGE, Category.BUSINESS_EVENT, "Management change", False, None, 55,
     ["resignation", "appoints", "new ceo", "new md", "steps down", "cfo resigns", "board appoints"]),
    (EventType.RESULTS, Category.BUSINESS_EVENT, "Results", False, None, 70,
     ["results", "quarterly results", "q1 results", "q2 results", "q3 results", "q4 results",
      "net profit", "revenue rises", "revenue falls", "earnings"]),
    (EventType.GUIDANCE, Category.BUSINESS_EVENT, "Guidance", False, None, 60,
     ["guidance", "outlook", "raises guidance", "cuts guidance"]),

    # --- market / regulatory ----------------------------------------------
    (EventType.NSE_ANNOUNCEMENT, Category.MARKET_REGULATORY, "NSE announcement", False, Sentiment.NEUTRAL, 50,
     ["nse circular", "national stock exchange"]),
    (EventType.BSE_ANNOUNCEMENT, Category.MARKET_REGULATORY, "BSE announcement", False, Sentiment.NEUTRAL, 50,
     ["bse notice", "bombay stock exchange"]),
    (EventType.SEBI, Category.MARKET_REGULATORY, "SEBI", False, None, 65,
     ["sebi", "securities and exchange board"]),
    (EventType.RBI, Category.MARKET_REGULATORY, "RBI", False, None, 70,
     ["rbi", "reserve bank of india", "monetary policy"]),
    (EventType.GOVERNMENT_POLICY, Category.MARKET_REGULATORY, "Government policy", False, None, 65,
     ["government policy", "cabinet approves", "pli scheme", "notification"]),
    (EventType.TAX_CHANGE, Category.MARKET_REGULATORY, "Tax change", False, None, 60,
     ["gst", "tax rate", "customs duty", "import duty", "export duty", "cess"]),
    (EventType.REGULATORY_DECISION, Category.MARKET_REGULATORY, "Regulatory decision", False, None, 60,
     ["regulator", "regulatory decision", "cci approves", "trai", "cera"]),
    (EventType.REGULATORY_APPROVAL, Category.MARKET_REGULATORY, "Regulatory approval", False, Sentiment.POSITIVE, 70,
     ["usfda approval", "fda approval", "drug approval", "anda approval", "licence granted",
      "clearance received", "cdsco", "approval received"]),
    (EventType.COURT_LEGAL, Category.MARKET_REGULATORY, "Court / legal", False, None, 65,
     ["court", "supreme court", "high court", "tribunal", "verdict", "judgment", "litigation"]),
    (EventType.INDUSTRY_REGULATION, Category.MARKET_REGULATORY, "Industry regulation", False, None, 55,
     ["industry regulation", "new norms", "guidelines issued"]),
    (EventType.CREDIT_RATING_CHANGE, Category.MARKET_REGULATORY, "Credit rating change", False, None, 65,
     ["rating upgrade", "rating downgrade", "crisil", "icra", "care ratings", "outlook revised"]),
    (EventType.TAX_NOTICE, Category.MARKET_REGULATORY, "Tax notice / demand", False, None, 60,
     ["tax demand", "gst notice", "show cause notice", "income tax notice", "tax refund"]),
    (EventType.INSOLVENCY_NCLT, Category.MARKET_REGULATORY, "Insolvency / NCLT", False, None, 70,
     ["nclt", "insolvency", "ibc", "resolution plan", "liquidation"]),
    (EventType.CLARIFICATION_REQUEST, Category.MARKET_REGULATORY, "Exchange clarification request", False, Sentiment.NEUTRAL, 55,
     ["clarification sought", "exchange seeks clarification", "price volume movement"]),
    (EventType.CLARIFICATION_REPLY, Category.MARKET_REGULATORY, "Clarification reply", False, Sentiment.NEUTRAL, 60,
     ["clarification on news", "company clarifies", "reply to exchange", "denies report"]),
    (EventType.BOARD_MEETING, Category.MARKET_REGULATORY, "Board meeting", False, Sentiment.NEUTRAL, 30,
     ["board meeting", "intimation of board meeting", "meeting of the board"]),

    # --- general market ----------------------------------------------------
    (EventType.SECTOR_NEWS, Category.GENERAL_MARKET, "Sector news", False, None, 40, ["sector", "industry"]),
    (EventType.MACRO, Category.GENERAL_MARKET, "Macro", False, None, 45, ["gdp", "iip", "pmi", "macro"]),
    (EventType.INTEREST_RATES, Category.GENERAL_MARKET, "Interest rates", False, None, 55,
     ["repo rate", "interest rate", "rate cut", "rate hike", "fed"]),
    (EventType.INFLATION, Category.GENERAL_MARKET, "Inflation", False, None, 50, ["cpi", "wpi", "inflation"]),
    (EventType.CURRENCY, Category.GENERAL_MARKET, "Currency", False, None, 45,
     ["rupee", "usd/inr", "dollar index", "currency"]),
    (EventType.COMMODITIES, Category.GENERAL_MARKET, "Commodities", False, None, 45,
     ["crude", "brent", "gold", "silver", "steel prices", "commodity"]),
    (EventType.GLOBAL_MARKETS, Category.GENERAL_MARKET, "Global markets", False, None, 45,
     ["dow jones", "nasdaq", "s&p 500", "nikkei", "hang seng", "us markets", "asian markets"]),
    (EventType.GEOPOLITICAL, Category.GENERAL_MARKET, "Geopolitical", False, None, 50,
     ["war", "sanctions", "tariff", "geopolitical", "border"]),
    (EventType.ECONOMIC_INDICATOR, Category.GENERAL_MARKET, "Economic indicator", False, None, 45,
     ["trade deficit", "fiscal deficit", "economic indicator", "unemployment"]),

    (EventType.OTHER, Category.GENERAL_MARKET, "Other", False, None, 10, []),
]


def _migration_002_seed_catalogue(db: Database) -> None:
    stamp = to_db(now_utc())
    with db.transaction():
        for event_type, category, display, is_ca, sentiment, importance, keywords in _CATALOGUE:
            db.upsert(
                "categories",
                {
                    "code": event_type.value,
                    "category": category.value,
                    "display_name": display,
                    "is_corporate_action": 1 if is_ca else 0,
                    "default_sentiment": sentiment.value if sentiment else None,
                    "base_importance": importance,
                    "keywords_json": json.dumps(keywords),
                    "created_at": stamp,
                },
                conflict_columns=["code"],
                update_columns=[
                    "category",
                    "display_name",
                    "is_corporate_action",
                    "default_sentiment",
                    "base_importance",
                ],
            )
    logger.debug("seeded %d event types", len(_CATALOGUE))




# --------------------------------------------------------------------------- #
# 003 - keyword refinements found by running against real feeds
# --------------------------------------------------------------------------- #
# Two problems showed up once the pipeline ran over live articles:
#
#   * Rigid phrases missed the majority of real order wins. Headlines read
#     "bags Rs 811 crore order", not "bags order", so the phrases now use `*`
#     to allow up to four intervening words.
#   * Primary-market news (DRHP / IPO / FPO / OFS / listing) had no event type,
#     leaving those stories unclassified.
#
# Only the affected rows are rewritten; a user's own keyword edits to other
# rows are untouched.
_KEYWORD_UPDATES: dict[str, list[str]] = {
    "big_order": [
        "order win", "wins * order", "win * order", "won * order",
        "winning * order",
        "bags * order", "bag * order", "bagged * order", "bagging * order",
        "secures * order", "secure * order", "secured * order",
        "securing * order",
        "receives * order", "receive * order", "received * order",
        "receiving * order",
        "gets * order", "get * order", "got * order", "getting * order",
        "order worth", "order valued", "new orders", "order inflow",
        "order intake", "letter of award", "loa", "work order",
    ],
    "major_contract": [
        "contract win", "wins * contract", "win * contract", "won * contract",
        "winning * contract",
        "bags * contract", "bagged * contract", "bagging * contract",
        "awarded * contract", "award * contract", "awarding * contract",
        "secures * contract", "secured * contract", "securing * contract",
        "receives * contract", "received * contract", "receiving * contract",
        "contract worth", "contract valued", "signs * contract",
        "signing * contract", "wins * deal", "bags * deal", "bagging * deal",
        "deal worth", "multi-year deal",
    ],
    "government_order": [
        "government order", "ministry of", "railways order", "defence order",
        "defense order", "psu order", "wins * from railways",
        "order from * ministry", "order from government", "nhai",
        "bharat electronics * order", "public sector order",
    ],
    "export_order": [
        "export order", "overseas order", "international order",
        "wins * export order", "order from * usa", "order from * europe",
    ],
    "order_loss": [
        "order cancelled", "order canceled", "cancellation of order",
        "cancels * order", "cancelled * order",
        "loses * contract", "lost * contract", "loses * order", "lost * order",
        "contract terminated", "terminates * contract", "order termination",
        "withdraws * order", "order withdrawn", "scrapped * contract",
    ],
    "buyback": [
        "buyback", "buy-back", "repurchase of shares", "share repurchase",
        "approves * buyback", "board approves buyback", "tender offer buyback",
    ],
    "bonus_issue": [
        "bonus issue", "bonus shares", "issue of bonus", "approves * bonus",
        "bonus in the ratio",
    ],
    "stock_split": [
        "stock split", "share split", "sub-division of shares",
        "subdivision of equity", "split * face value", "splits * shares",
    ],
    "dividend": [
        "dividend", "interim dividend", "final dividend", "dividend per share",
        "declares * dividend", "approves * dividend", "pays * dividend",
        "record date * dividend",
    ],
    "acquisition": [
        "acquires", "acquisition of", "to acquire", "acquires * stake",
        "buys * stake", "buys stake in", "acquire 100%", "buyout of",
        "completes * acquisition", "signs * to acquire",
    ],
    "regulatory_approval": [
        "usfda approval", "fda approval", "drug approval", "anda approval",
        "licence granted", "license granted", "clearance received",
        "cdsco", "approval received", "receives * approval",
        "gets * approval", "receives * clearance", "cci approves",
        "approves * scheme", "nod from", "receives * licence",
    ],
    "credit_rating_change": [
        "rating upgrade", "rating downgrade", "upgrades * rating",
        "downgrades * rating", "crisil", "icra", "care ratings",
        "outlook revised", "reaffirms * rating", "assigns * rating",
        "india ratings",
    ],
    "fund_raising": [
        "fund raising", "fundraise", "raise funds", "raises * crore",
        "board approves raising", "ncd issue", "debenture issue",
        "approves * fund raising", "to raise * via",
    ],
    "results": [
        "results", "quarterly results", "q1 results", "q2 results",
        "q3 results", "q4 results", "net profit", "revenue rises",
        "revenue falls", "earnings", "profit rises", "profit falls",
        "profit jumps", "profit declines", "reports * profit",
        "posts * profit", "posts * loss", "ebitda",
    ],
    "management_change": [
        "resignation", "appoints", "new ceo", "new md", "steps down",
        "cfo resigns", "board appoints", "elevates * to",
        "names * as ceo", "names * as md", "resigns as", "quits as",
    ],
}

#: The IPO / primary-market event type, absent from migration 002.
_IPO_ENTRY = (
    EventType.IPO,
    Category.CORPORATE_ACTION,
    "IPO / primary market",
    True,
    None,
    60,
    [
        "ipo", "initial public offering", "drhp", "rhp", "red herring",
        "fpo", "follow-on public offer", "offer for sale", "ofs",
        "files * papers with sebi", "files * ipo papers",
        "ipo subscribed", "ipo opens", "ipo closes", "ipo allotment",
        "grey market premium", "gmp", "lists at", "listing gains",
        "market debut", "stock market debut", "anchor investors",
        "price band * ipo", "ipo price band",
    ],
)


def _migration_003_refine_keywords(db: Database) -> None:
    stamp = to_db(now_utc())

    # Add the IPO type.
    event_type, category, display, is_ca, sentiment, importance, keywords = _IPO_ENTRY
    db.upsert(
        "categories",
        {
            "code": event_type.value,
            "category": category.value,
            "display_name": display,
            "is_corporate_action": 1 if is_ca else 0,
            "default_sentiment": sentiment.value if sentiment else None,
            "base_importance": importance,
            "keywords_json": json.dumps(keywords),
            "created_at": stamp,
        },
        conflict_columns=["code"],
        update_columns=[
            "category", "display_name", "is_corporate_action",
            "default_sentiment", "base_importance", "keywords_json",
        ],
    )

    # Rewrite the keyword lists that were too rigid.
    updated = 0
    for code, keywords in _KEYWORD_UPDATES.items():
        affected = db.execute(
            "UPDATE categories SET keywords_json = ? WHERE code = ?",
            [json.dumps(keywords), code],
        )
        updated += affected
    logger.debug("refined keywords for %d event types", updated)




# --------------------------------------------------------------------------- #
# 004 - intimations are not the event they are about
# --------------------------------------------------------------------------- #
# "Board meeting intimation for Q2 results" scored higher as `results` than as
# `board_meeting`, because the results keywords matched twice. The results have
# not been declared, though - the event is the notice - so the board-meeting
# keywords now cover the wording exchange filings actually use. Phase 3 sees a
# lot of these as filing subjects.
_MIGRATION_004_KEYWORDS: dict[str, list[str]] = {
    "board_meeting": [
        "board meeting", "board meeting intimation", "intimation of board meeting",
        "intimation of * board meeting", "notice of board meeting",
        "meeting of the board", "board to consider", "board to meet",
        "board meeting on", "intimation under regulation",
        "prior intimation", "intimation of meeting",
    ],
    # "to declare results" is a schedule, not a result.
    "results": [
        "quarterly results", "q1 results", "q2 results", "q3 results",
        "q4 results", "net profit", "revenue rises", "revenue falls",
        "earnings", "profit rises", "profit falls", "profit jumps",
        "profit declines", "reports * profit", "posts * profit",
        "posts * loss", "ebitda", "results declared", "results announced",
        "reports * results", "posts * results",
    ],
}


def _migration_004_intimation_keywords(db: Database) -> None:
    for code, keywords in _MIGRATION_004_KEYWORDS.items():
        db.execute(
            "UPDATE categories SET keywords_json = ? WHERE code = ?",
            [json.dumps(keywords), code],
        )
    logger.debug("refined keywords for %d event types", len(_MIGRATION_004_KEYWORDS))


_CORPORATE_ACTIONS_REBUILD = """
CREATE TABLE corporate_actions_new (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id        INTEGER REFERENCES securities(id) ON DELETE CASCADE,
    event_id           INTEGER REFERENCES events(id) ON DELETE SET NULL,
    announcement_id    INTEGER REFERENCES announcements(id) ON DELETE SET NULL,
    source_id          INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    action_type        TEXT    NOT NULL,
    purpose            TEXT,
    announced_at       TEXT,
    record_date        TEXT,
    ex_date            TEXT,
    payment_date       TEXT,
    book_closure_start TEXT,
    book_closure_end   TEXT,
    ratio              TEXT,
    amount_per_share   REAL,
    currency           TEXT,
    face_value_before  REAL,
    face_value_after   REAL,
    total_value        REAL,
    status             TEXT,
    dedupe_key         TEXT    NOT NULL UNIQUE,
    raw_metadata_json  TEXT,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL
);

INSERT INTO corporate_actions_new SELECT * FROM corporate_actions;

DROP TABLE corporate_actions;

ALTER TABLE corporate_actions_new RENAME TO corporate_actions;

CREATE INDEX IF NOT EXISTS idx_corp_actions_security
    ON corporate_actions(security_id, announced_at DESC);
CREATE INDEX IF NOT EXISTS idx_corp_actions_type ON corporate_actions(action_type);
CREATE INDEX IF NOT EXISTS idx_corp_actions_ex_date ON corporate_actions(ex_date);
"""


def _migration_005_nullable_action_security(db: Database) -> None:
    """Make ``corporate_actions.security_id`` nullable.

    Phase 1 declared the column ``NOT NULL``, which does not survive contact
    with a real exchange feed: NSE announces a dividend, split or bonus long
    before there is a row in ``securities`` to point at - the security master
    is Phase 4. With the constraint in place every corporate action collected
    was rejected at insert time, and because the pipeline logs a store failure
    rather than aborting a fetch, the whole published schedule was lost
    quietly. The column stays a foreign key and is filled in once the scrip is
    resolved; until then the action is recorded against its symbol and
    company name.
    """
    info = db.query("PRAGMA table_info(corporate_actions)")
    if not info:
        return
    if not any(row["name"] == "security_id" and row["notnull"] for row in info):
        logger.debug("corporate_actions.security_id is already nullable")
        return

    # No other table references corporate_actions, so the rebuild cannot
    # orphan a child row. Verified after the swap all the same.
    db.executescript(_CORPORATE_ACTIONS_REBUILD)
    violations = db.query("PRAGMA foreign_key_check(corporate_actions)")
    if violations:
        raise RuntimeError(
            f"rebuilding corporate_actions left {len(violations)} foreign-key "
            "violations; refusing to continue"
        )
    logger.info("corporate_actions.security_id is now nullable")


def _migration_006_action_security_identity(db: Database) -> None:
    """Record which security a corporate action belongs to.

    ``CorporateActionRepository.store`` already accepted ``symbol``,
    ``company_name`` and the ISIN, but the table had no columns for them, so
    they were used to build the dedupe key and then dropped. That left rows
    like "dividend, Rs 2.50 per share, ex-date 2026-09-25" with no indication
    of *whose* dividend it was - unusable on its own, and impossible for
    Phase 4 to resolve to a security afterwards.

    The ISIN also becomes the preferred identity in the dedupe key. Without
    it, the same NSE action arriving from the API (which states a symbol) and
    from the RSS feed (which states a company name) hashed to two different
    keys and was stored twice.
    """
    existing = {row["name"] for row in db.query("PRAGMA table_info(corporate_actions)")}
    if not existing:
        return
    for column in ("symbol", "company_name", "isin"):
        if column not in existing:
            db.execute(f"ALTER TABLE corporate_actions ADD COLUMN {column} TEXT")

    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_corp_actions_isin "
        "ON corporate_actions(isin) WHERE isin IS NOT NULL"
    )

    # Rows written before this migration carry no security identity at all and
    # were keyed the old way, so they would sit alongside their own
    # replacements as permanent duplicates. Every corporate action is
    # re-published by the exchange on each collection, so they are dropped
    # here and rebuilt on the next run rather than left as unattributable
    # records. Deliberately loud: this is the only migration that deletes.
    stale = db.scalar("SELECT COUNT(*) FROM corporate_actions") or 0
    if stale:
        db.execute("DELETE FROM corporate_actions")
        logger.warning(
            "cleared %d corporate action(s) written without a security "
            "identity; they are re-collected from the exchange on the next run",
            stale,
        )


def _migration_007_rekey_actions_by_company(db: Database) -> None:
    """Recompute corporate-action keys from the normalised company name.

    Migration 006 keyed an action by its ISIN where one was available. That
    turned out to split rather than merge: NSE's corporate-actions API states
    an ISIN and its RSS feed does not, so the same dividend was stored twice,
    once under the ISIN and once under the company name. The company name is
    the only identifier both feeds state, and it normalises to the same value
    from either ("Arfin India Limited" and "Arfin India Ltd" alike).

    Rows are rekeyed in place instead of being deleted. Where two rows collide
    under the new key they were always the same action, so the one carrying an
    ISIN is kept and anything the other knew that it did not - in practice the
    broadcast time, which the API omits - is copied over first.
    """
    from backend.database.repositories.announcements import _action_key

    rows = db.query("SELECT * FROM corporate_actions ORDER BY id")
    if not rows:
        return

    winners: dict[str, dict[str, Any]] = {}
    merged = 0
    for row in rows:
        key = _action_key(
            primary_company_name(row["company_name"]) or row["isin"] or row["symbol"],
            row["action_type"],
            row["ex_date"],
            row["record_date"],
            row["ratio"],
            row["amount_per_share"],
        )
        held = winners.get(key)
        if held is None:
            winners[key] = dict(row)
            continue

        # Same action from two feeds. Keep the richer identity, but never lose
        # a field the loser knew and the winner did not.
        keep, drop = (held, dict(row)) if held.get("isin") else (dict(row), held)
        for column in ("announced_at", "isin", "symbol", "company_name", "purpose"):
            if not keep.get(column) and drop.get(column):
                keep[column] = drop[column]
        winners[key] = keep
        db.execute("DELETE FROM corporate_actions WHERE id = ?", [drop["id"]])
        merged += 1

    for key, row in winners.items():
        db.execute(
            "UPDATE corporate_actions SET dedupe_key = ?, announced_at = ?, "
            "isin = ?, symbol = ?, company_name = ?, purpose = ? WHERE id = ?",
            [
                key, row.get("announced_at"), row.get("isin"), row.get("symbol"),
                row.get("company_name"), row.get("purpose"), row["id"],
            ],
        )

    if merged:
        logger.info("merged %d duplicate corporate action(s) across NSE feeds", merged)


def _migration_008_announcement_content_key(db: Database) -> None:
    """Give every filing a content key, so mirrored feeds can be matched.

    NSE publishes its announcements twice: as a JSON API and as an RSS file.
    Both carry the same filing with different identifiers, so keying only on
    ``(exchange, external_id)`` stored each one twice - 825 duplicated filings
    in the first full collection, which made the official record overstate
    itself by that much.

    The key is deliberately **not unique**. Two genuinely different filings
    can share it: NSE's own API shows Prime Focus filing two separate
    Regulation 30 outcomes 39 seconds apart, with the same subject and the
    same minute. It is used only to find a candidate row for a feed that is
    declared a mirror of another, never to reject an insert.
    """
    existing = {row["name"] for row in db.query("PRAGMA table_info(announcements)")}
    if not existing:
        return
    if "content_key" not in existing:
        db.execute("ALTER TABLE announcements ADD COLUMN content_key TEXT")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_announcements_content_key "
        "ON announcements(content_key) WHERE content_key IS NOT NULL"
    )


def _migration_009_merge_mirrored_announcements(db: Database) -> None:
    """Fill in ``content_key`` and collapse filings stored twice.

    Migration 008 added the column; rows written before it have none, so the
    mirror matching in ``AnnouncementRepository.store`` could not find them.
    This backfills every row and then merges the duplicates already on disk.

    Only groups whose rows come from **different sources** are merged. That
    restriction is what makes this safe: a single feed can legitimately carry
    two filings that share a company, a subject and a minute - NSE's API
    holds two Prime Focus Regulation 30 outcomes 39 seconds apart, and BSE
    files one trading-window intimation against every listed series of an
    issuer - so rows from one source are always left alone. On the first real
    database this touched exactly the NSE announcements API and its RSS
    mirror, and nothing else.

    The surviving row is the one with the most complete record, and anything
    the others knew that it did not is copied across before they go.
    """
    from backend.database.repositories.announcements import _content_key
    from backend.database.repositories.base import BaseRepository

    rows = db.query(
        """
        SELECT id, source_id, exchange, subject, raw_metadata_json,
               exchange_received_at, exchange_disseminated_at, announcement_at,
               body, category, sub_category, attachment_url, security_id,
               article_id, event_id, is_clarification
        FROM announcements
        ORDER BY id
        """
    )
    if not rows:
        return

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        metadata = BaseRepository.load_json(row["raw_metadata_json"], {}) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        key = _content_key(
            row["exchange"],
            metadata.get("company_name"),
            row["subject"],
            row["exchange_disseminated_at"] or row["announcement_at"],
        )
        groups.setdefault(key, []).append(dict(row))
        db.execute(
            "UPDATE announcements SET content_key = ? WHERE id = ?", [key, row["id"]]
        )

    #: Fields a less complete feed may contribute to the surviving row.
    fillable = (
        "body", "category", "sub_category", "attachment_url",
        "exchange_received_at", "exchange_disseminated_at", "announcement_at",
        "security_id", "article_id", "event_id",
    )

    def completeness(row: dict[str, Any]) -> tuple[int, int]:
        filled = sum(1 for column in fillable if row.get(column))
        # Prefer a row that carries both exchange timestamps: that is the
        # primary record rather than the mirror.
        both = 1 if (row.get("exchange_received_at") and row.get("exchange_disseminated_at")) else 0
        return (both, filled)

    merged = 0
    for group in groups.values():
        if len(group) < 2 or len({row["source_id"] for row in group}) < 2:
            continue
        keep, *drop = sorted(group, key=completeness, reverse=True)

        updates: dict[str, Any] = {}
        for row in drop:
            for column in fillable:
                if not keep.get(column) and row.get(column):
                    updates[column] = row[column]
                    keep[column] = row[column]
            # A clarification flag set by either feed must survive the merge.
            if row.get("is_clarification") and not keep.get("is_clarification"):
                updates["is_clarification"] = 1
                keep["is_clarification"] = 1
        if updates:
            # No updated_at on this table: a filing is described by the
            # exchange's own timestamps, not by when we last touched the row.
            assignments = ", ".join(f"{column} = ?" for column in updates)
            db.execute(
                f"UPDATE announcements SET {assignments} WHERE id = ?",
                [*updates.values(), keep["id"]],
            )
        for row in drop:
            db.execute("DELETE FROM announcements WHERE id = ?", [row["id"]])
            merged += 1

    if merged:
        logger.info(
            "merged %d announcement(s) that two feeds of the same exchange "
            "had each stored separately",
            merged,
        )


def _migration_010_rebuild_name_aliases(db: Database) -> None:
    """Recompute ``security_aliases.normalized`` for name-type aliases.

    ``alias_key`` treated "India Limited" as a legal-form suffix, so
    "Bata India Limited" reduced to "bata" while "Bata India Ltd" - the
    spelling BSE uses - reduced to "bata india". The two spellings of one
    company therefore never matched, and BSE filings for NSE-listed companies
    failed to resolve.

    ``normalized`` is derived entirely from ``alias``, so this recomputes it
    in place. Where the corrected value collides with a row that already has
    it, the duplicate is dropped: both described the same alias of the same
    security, and the table's uniqueness constraint covers exactly that.
    """
    from backend.database.repositories.securities import alias_key

    rows = db.query(
        """
        SELECT id, security_id, alias, alias_type, normalized
        FROM security_aliases
        WHERE alias_type IN ('name', 'former_name', 'manual')
        ORDER BY id
        """
    )
    if not rows:
        return

    seen: set[tuple[int, str, str]] = set()
    fixed = 0
    dropped = 0
    for row in rows:
        corrected = alias_key(row["alias"])
        if not corrected:
            db.execute("DELETE FROM security_aliases WHERE id = ?", [row["id"]])
            dropped += 1
            continue

        key = (int(row["security_id"]), str(row["alias_type"]), corrected)
        if key in seen:
            db.execute("DELETE FROM security_aliases WHERE id = ?", [row["id"]])
            dropped += 1
            continue
        seen.add(key)

        if corrected != row["normalized"]:
            # A row may already hold the corrected value; drop this one rather
            # than violating the uniqueness constraint.
            clash = db.query_one(
                """
                SELECT id FROM security_aliases
                WHERE security_id = ? AND alias_type = ? AND normalized = ?
                  AND id != ?
                """,
                [row["security_id"], row["alias_type"], corrected, row["id"]],
            )
            if clash is not None:
                db.execute("DELETE FROM security_aliases WHERE id = ?", [row["id"]])
                dropped += 1
                continue
            db.execute(
                "UPDATE security_aliases SET normalized = ? WHERE id = ?",
                [corrected, row["id"]],
            )
            fixed += 1

    if fixed or dropped:
        logger.info(
            "rebuilt %d company-name alias key(s), dropped %d duplicate(s)",
            fixed, dropped,
        )


def _migration_011_unlink_exchange_notices(db: Database) -> None:
    """Detach exchange notices from the company they were attributed to.

    A BSE exchange notice is the exchange speaking about the market - a listing
    of someone else's debentures, a change to an index, a surveillance measure.
    Phase 4's linker resolved these from headline prose, and because the
    leading word is the exchange's own name, all of them landed on BSE
    Limited. That one security then held 80 events with nothing to do with it,
    which made its "why is this moving?" investigation useless.

    Events backed *only* by exchange notices lose their primary security and
    their event_securities rows. Nothing is deleted: the events and their
    articles stay exactly as collected, they simply stop claiming a subject
    company they never had.
    """
    rows = db.query(
        """
        SELECT e.id
        FROM events e
        JOIN article_events ae ON ae.event_id = e.id
        JOIN announcements a ON a.article_id = ae.article_id
        WHERE e.primary_security_id IS NOT NULL
        GROUP BY e.id
        HAVING SUM(CASE WHEN a.category = 'Exchange notice' THEN 0 ELSE 1 END) = 0
        """
    )
    if not rows:
        return

    for row in rows:
        event_id = int(row["id"])
        db.execute(
            "UPDATE events SET primary_security_id = NULL WHERE id = ?", [event_id]
        )
        db.execute(
            "DELETE FROM event_securities WHERE event_id = ? AND relation = 'primary'",
            [event_id],
        )

    logger.info(
        "detached %d exchange notice(s) from the company they were attributed to",
        len(rows),
    )


def _migration_012_recheck_stated_subjects(db: Database) -> None:
    """Detach events attributed to a company they merely mention.

    An exchange filing names its subject before the colon - "ADC India
    Communications Ltd: has informed BSE that ...". Where that company is not
    in the NSE-seeded security master (a BSE-only listing, typically), the
    resolver used to scan on through the text and accept whichever other name
    did resolve. Every such filing mentions the exchange, so 123 of them were
    attributed to BSE Limited, which then dominated its own investigation with
    events that had nothing to do with it.

    Every event whose headline states a subject before a colon is re-checked
    against that subject alone. One that does not match loses its primary
    security; nothing is deleted, and an event whose stated subject *does*
    resolve keeps the link it already had.
    """
    from backend.database.repositories.securities import alias_key
    from backend.entities.resolver import _subject_before_colon

    rows = db.query(
        """
        SELECT e.id, e.canonical_headline, e.primary_security_id,
               s.company_name AS linked_name
        FROM events e
        JOIN securities s ON s.id = e.primary_security_id
        WHERE e.canonical_headline LIKE '%:%'
        """
    )
    if not rows:
        return

    detached = 0
    for row in rows:
        stated = _subject_before_colon(row["canonical_headline"])
        if not stated:
            continue
        # The link is correct when the stated subject is the linked company.
        if alias_key(stated) == alias_key(row["linked_name"]):
            continue

        event_id = int(row["id"])
        db.execute(
            "UPDATE events SET primary_security_id = NULL WHERE id = ?", [event_id]
        )
        db.execute(
            "DELETE FROM event_securities WHERE event_id = ? AND relation = 'primary'",
            [event_id],
        )
        detached += 1

    if detached:
        logger.info(
            "detached %d event(s) from a company they only mentioned; their "
            "stated subject is not in the security master",
            detached,
        )


def _migration_013_stated_company_wins(db: Database) -> None:
    """Detach events whose filing states a company other than the linked one.

    An official filing states whose it is in its own metadata. Where that
    company is not in the NSE-seeded security master - a BSE-only listing, an
    ETF unit - the resolver used to read the headline instead and accept
    whichever name did resolve, which attributed those filings to whichever
    company their body mentioned (in practice, the exchange).

    Every announcement-backed event is re-checked against the company its
    filing states. Where none of the stated companies matches the linked one,
    the link goes; nothing is deleted, and an event whose filing states the
    company it is linked to keeps it.
    """
    from backend.database.repositories.securities import alias_key

    rows = db.query(
        """
        SELECT e.id,
               s.company_name AS linked_name,
               GROUP_CONCAT(
                   json_extract(a.raw_metadata_json, '$.company_name'), char(31)
               ) AS stated
        FROM events e
        JOIN securities s ON s.id = e.primary_security_id
        JOIN article_events ae ON ae.event_id = e.id
        JOIN announcements a ON a.article_id = ae.article_id
        WHERE json_extract(a.raw_metadata_json, '$.company_name') IS NOT NULL
        GROUP BY e.id
        """
    )
    if not rows:
        return

    detached = 0
    for row in rows:
        stated = [part for part in str(row["stated"] or "").split(chr(31)) if part]
        if not stated:
            continue
        linked = alias_key(row["linked_name"])
        if any(alias_key(name) == linked for name in stated):
            continue

        event_id = int(row["id"])
        db.execute(
            "UPDATE events SET primary_security_id = NULL WHERE id = ?", [event_id]
        )
        db.execute(
            "DELETE FROM event_securities WHERE event_id = ? AND relation = 'primary'",
            [event_id],
        )
        detached += 1

    if detached:
        logger.info(
            "detached %d event(s) whose filing states a different company from "
            "the one they were linked to",
            detached,
        )


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #

def _migration_014_event_reactions(db: Database) -> None:
    """How each stock moved after its news (spec section 11, Phase 9).

    Returns are percentages measured from NSE's own previous close for the
    reaction session, and chained day by day through each session's
    ``prev_close`` - which NSE adjusts on ex-dates, so a split or bonus inside
    the window does not show up as a crash. A horizon whose session has not
    happened yet, or where the stock has no row, is NULL: never estimated.

    ``status`` says which of those applies, so a missing number always has a
    stated reason next to it.

    Replaces Phase 1's placeholder of the same name, which was shaped for
    intraday horizons in minutes and has never been written to - with no
    intraday feed nothing could write to it. An empty placeholder is dropped;
    one holding rows is renamed aside rather than dropped, so this step can
    never lose stored data.
    """
    columns = {row["name"] for row in db.query("PRAGMA table_info(event_reactions)")}
    if columns and "horizon_minutes" in columns:
        rows = db.scalar("SELECT COUNT(*) FROM event_reactions") or 0
        if rows:
            db.executescript("ALTER TABLE event_reactions RENAME TO event_reactions_v1;")
        else:
            db.executescript("DROP TABLE event_reactions;")

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS event_reactions (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id            INTEGER NOT NULL UNIQUE
                                REFERENCES events(id) ON DELETE CASCADE,
            security_id         INTEGER REFERENCES securities(id) ON DELETE SET NULL,

            -- the event as it stood when this row was computed
            event_at            TEXT,
            event_at_precision  TEXT,
            event_type          TEXT,
            category            TEXT,
            sentiment           TEXT,
            confirmation_status TEXT,
            importance_score    REAL,
            sector_id           INTEGER,
            -- on the Hot Stocks watchlist when the event happened
            was_watched         INTEGER NOT NULL DEFAULT 0,

            -- pre_open | during_session | after_close | non_trading_day |
            -- time_unknown. during_session means the reaction-session return
            -- includes trading from before the news.
            event_timing        TEXT,
            timing_ambiguous    INTEGER NOT NULL DEFAULT 0,

            -- the first session that could react, and the close before it
            reaction_date       TEXT,
            ref_date            TEXT,
            ref_close           REAL,
            -- an intraday price at the event time, NULL without intraday bars
            price_at_event      REAL,

            open_d0             REAL,
            high_d0             REAL,
            low_d0              REAL,
            close_d0            REAL,

            -- all returns in percent
            gap_pct             REAL,
            ret_d0              REAL,
            intraday_d0         REAL,
            max_up_d0           REAL,
            max_down_d0         REAL,
            ret_d1              REAL,
            ret_d3              REAL,
            ret_d5              REAL,
            ret_d10             REAL,
            -- from the reaction session's open: what acting on the news at
            -- the first opportunity would have seen (the gap excluded)
            open_ret_d1         REAL,
            open_ret_d3         REAL,
            open_ret_d5         REAL,
            open_ret_d10        REAL,
            -- equal-weight median of stored EQ-series stocks, chained
            market_ret_d0       REAL,
            market_ret_d1       REAL,
            market_ret_d3       REAL,
            market_ret_d5       REAL,
            market_ret_d10      REAL,
            excess_ret_d0       REAL,
            excess_ret_d1       REAL,
            excess_ret_d3       REAL,
            excess_ret_d5       REAL,
            excess_ret_d10      REAL,

            volume_d0           INTEGER,
            avg_volume_ref      REAL,
            volume_ratio_d0     REAL,

            -- the session before the news: had the stock already moved?
            pre_ret             REAL,
            pre_volume_ratio    REAL,

            -- largest cumulative move within 10 sessions, and which session
            peak_ret_d10        REAL,
            peak_session_d10    INTEGER,

            sessions_available  INTEGER NOT NULL DEFAULT 0,

            -- confounders, so statistics can count each stock-session once
            -- and set aside what is not a reaction to news:
            -- the reaction session was the stock's first stored session, so
            -- NSE's prev_close is a base price (e.g. an IPO's issue price)
            listing_session     INTEGER NOT NULL DEFAULT 0,
            -- the event is only compliance paperwork (the Phase 5 rule)
            procedural          INTEGER NOT NULL DEFAULT 0,
            -- measured events for the same stock on the same reaction session
            cluster_size        INTEGER NOT NULL DEFAULT 1,
            -- 1 for the one event that represents that stock-session
            cluster_lead        INTEGER NOT NULL DEFAULT 1,

            -- complete | partial | awaiting_price_data | no_price_data |
            -- before_price_history | no_event_time | no_calendar | unlinked
            status              TEXT NOT NULL,
            status_reason       TEXT,
            computed_at         TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_reactions_security
            ON event_reactions(security_id);
        CREATE INDEX IF NOT EXISTS idx_reactions_type
            ON event_reactions(event_type);
        CREATE INDEX IF NOT EXISTS idx_reactions_date
            ON event_reactions(reaction_date);
        CREATE INDEX IF NOT EXISTS idx_reactions_status
            ON event_reactions(status);
        """
    )


def _migration_015_citations_are_not_events(db: Database) -> None:
    """Reclassify items typed from a regulation citation (Phase 9).

    A filing that cites "SEBI (Prohibition of Insider Trading) Regulations" is
    not news about SEBI. See :mod:`backend.categorization.citations`.

    Changed only where the stored type is exactly what the classifier gives
    without citation stripping, so types assigned any other way stay. Events
    follow their canonical article, and only while they still carry its old
    type. The previous type is kept in the article's metadata.
    """
    from backend.categorization.keywords import KeywordClassifier

    classifier = KeywordClassifier.from_database(db)
    if not classifier.entries:
        return  # nothing seeded - nothing was classified by keywords either

    # One transaction: thousands of row updates, and a half-applied
    # reclassification would leave events disagreeing with their articles.
    with db.transaction():
        changed: dict[int, tuple[str | None, str | None, str | None, str | None]] = {}
        for row in db.query(
            "SELECT id, original_headline, summary, body, event_type, raw_metadata_json "
            "FROM articles"
        ):
            try:
                meta = json.loads(row["raw_metadata_json"] or "{}") or {}
            except ValueError:
                meta = {}
            announcement = meta.get("announcement") if isinstance(meta, dict) else None
            kwargs = dict(
                exchange_category=(
                    announcement.get("category") if isinstance(announcement, dict) else None
                ),
                is_filing=isinstance(announcement, dict),
            )
            old = classifier.classify_item(
                row["original_headline"], row["summary"], row["body"],
                strip_citations=False, **kwargs,
            )
            old_type = old.event_type.value if old.event_type else None
            if old_type != row["event_type"]:
                continue  # typed some other way: not ours to change
            new = classifier.classify_item(
                row["original_headline"], row["summary"], row["body"], **kwargs
            )
            new_type = new.event_type.value if new.event_type else None
            if new_type == old_type:
                continue

            if isinstance(meta, dict):
                meta["reclassified_from"] = old_type
                meta["reclassified_reason"] = "regulation citation removed before keyword matching"
            changed[int(row["id"])] = (
                old_type,
                new_type,
                new.category.value if new.category else None,
                new.sentiment.value if new.sentiment else None,
            )
            db.execute(
                "UPDATE articles SET event_type = ?, category = ?, sentiment = ?, "
                "raw_metadata_json = ? WHERE id = ?",
                [
                    new_type,
                    new.category.value if new.category else None,
                    new.sentiment.value if new.sentiment else None,
                    json.dumps(meta) if isinstance(meta, dict) else row["raw_metadata_json"],
                    row["id"],
                ],
            )

        events = 0
        for row in db.query(
            "SELECT ae.event_id, ae.article_id, e.event_type "
            "FROM article_events ae JOIN events e ON e.id = ae.event_id "
            "WHERE ae.role = 'canonical'"
        ):
            change = changed.get(int(row["article_id"]))
            if change is None or row["event_type"] != change[0]:
                continue
            db.execute(
                "UPDATE events SET event_type = ?, category = ? WHERE id = ?",
                [change[1], change[2], row["event_id"]],
            )
            events += 1
    logger.info(
        "migration 015: %d article(s) and %d event(s) reclassified after removing "
        "regulation citations",
        len(changed),
        events,
    )


def _migration_016_remove_mislabelled_price_days(db: Database) -> None:
    """Remove stored price days that are copies of the previous session.

    Asked for a holiday (14 Sep 2026), the end-of-day loader received the
    previous session's file and stored it under the holiday's date. Such a
    day is recognised by its rows: for nearly every security, prev_close,
    open, high, low, close and volume are identical to the stored session
    before it - which two real sessions never are. Those rows carry no
    information of their own (they are a copy), so they are removed, and the
    20-day volume baselines they were counted in are recomputed.

    The provider now refuses such a file (it checks the file's own DATE1), so
    this cannot recur.
    """
    from backend.database.repositories.market import DailyQuoteRepository

    days = [
        row["trading_date"]
        for row in db.query("SELECT DISTINCT trading_date FROM daily_quotes ORDER BY trading_date")
    ]
    removed: list[str] = []
    for previous, day in zip(days, days[1:]):
        row = db.query_one(
            """
            SELECT COUNT(*) AS both_days,
                   SUM(CASE WHEN d.prev_close IS p.prev_close AND d.open IS p.open
                             AND d.high IS p.high AND d.low IS p.low
                             AND d.close IS p.close AND d.volume IS p.volume
                            THEN 1 ELSE 0 END) AS identical
            FROM daily_quotes d
            JOIN daily_quotes p ON p.security_id = d.security_id AND p.trading_date = ?
            WHERE d.trading_date = ?
            """,
            [previous, day],
        ) or {}
        both, identical = int(row.get("both_days") or 0), int(row.get("identical") or 0)
        # Two real sessions share a handful of untraded stocks at most.
        if both >= 100 and identical >= 0.9 * both:
            removed.append(day)

    if not removed:
        return
    repo = DailyQuoteRepository(db)
    with db.transaction():
        for day in removed:
            db.execute("DELETE FROM daily_quotes WHERE trading_date = ?", [day])
        # Every baseline computed after the first removed day may have
        # counted the copy; recompute them from what remains.
        for day in [d for d in days if d > removed[0] and d not in removed]:
            repo.refresh_volume_baselines(day)
    logger.warning(
        "migration 016: removed %d stored price day(s) that were copies of the "
        "session before (%s) and recomputed volume baselines",
        len(removed),
        ", ".join(removed),
    )


def _migration_017_local_ai(db: Database) -> None:
    """Storage for the optional local model (spec section 25, Phase 10).

    ``ai_decisions`` records every request the model answered - the input it
    saw (hashed, so the same question is not asked twice), what it said, what
    the deterministic guards made of it, and what changed as a result, with
    the previous values so it can be reverted.

    ``event_ai_text`` holds text the model wrote for display - a summary or a
    shortened headline. It never replaces a source's own text: the original
    headline and every article stay exactly as collected.
    """
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS ai_decisions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            -- ambiguous_categorization | entity_normalization | ...
            task          TEXT    NOT NULL,
            -- article | event | review_item
            subject_type  TEXT    NOT NULL,
            subject_id    INTEGER NOT NULL,
            model         TEXT,
            prompt_version TEXT,
            input_hash    TEXT    NOT NULL,
            request_json  TEXT,
            response_text TEXT,
            parsed_json   TEXT,
            -- applied | suggested | rejected | no_change | resolved_without_model | error
            outcome       TEXT    NOT NULL,
            reason        TEXT,
            previous_json TEXT,
            applied_json  TEXT,
            duration_ms   INTEGER,
            created_at    TEXT    NOT NULL,
            reverted_at   TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ai_decisions_subject
            ON ai_decisions(task, subject_type, subject_id);
        CREATE INDEX IF NOT EXISTS idx_ai_decisions_hash
            ON ai_decisions(task, input_hash);

        CREATE TABLE IF NOT EXISTS event_ai_text (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id     INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            -- summary | display_headline
            kind         TEXT    NOT NULL,
            text         TEXT    NOT NULL,
            model        TEXT,
            decision_id  INTEGER REFERENCES ai_decisions(id) ON DELETE SET NULL,
            created_at   TEXT    NOT NULL,
            UNIQUE(event_id, kind)
        );
        """
    )


def _migration_018_announcement_article_index(db: Database) -> None:
    """Index ``announcements.article_id``.

    Linking an event to its security reads the filings behind it through
    ``article_events`` -> ``announcements.article_id``, three lookups per
    event. Without an index each lookup scanned every announcement: with
    36,000 filings and 6,600 events still to link, one linking pass took about
    13 minutes and ran after every collection.
    """
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_announcements_article ON announcements(article_id)"
    )


def _migration_019_user_accounts(db: Database) -> None:
    """Personal accounts, each with its own Hot Stocks list.

    ``username_key`` is the lower-cased name, so "Ravi" and "ravi" cannot be
    two accounts. ``password_hash`` is empty for the master account, whose
    password lives in ``data/.dashboard_auth.json`` (set with ``run.py
    --set-password``). ``session_key`` is mixed into every session cookie the
    account signs, so replacing it - a password reset, a block - signs that
    one person out everywhere without touching anyone else.

    Watchlist rows gain an owner. Rows from before accounts existed have none
    until the master account is created, which claims them: they were the
    owner's list.
    """
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            username       TEXT    NOT NULL,
            username_key   TEXT    NOT NULL UNIQUE,
            password_hash  TEXT,
            is_admin       INTEGER NOT NULL DEFAULT 0,
            blocked        INTEGER NOT NULL DEFAULT 0,
            session_key    TEXT    NOT NULL,
            created_at     TEXT    NOT NULL,
            last_login_at  TEXT,
            updated_at     TEXT    NOT NULL
        );
        """
    )
    columns = {row["name"] for row in db.query("PRAGMA table_info(watchlist)")}
    if "user_id" not in columns:
        db.execute("ALTER TABLE watchlist ADD COLUMN user_id INTEGER REFERENCES users(id)")
    # One active entry per stock per person, rather than per stock overall.
    db.execute("DROP INDEX IF EXISTS idx_watchlist_active")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_watchlist_active "
        "ON watchlist(COALESCE(user_id, 0), security_id) WHERE removed_at IS NULL"
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_watchlist_user ON watchlist(user_id)")


def _migration_020_telegram_alerts(db: Database) -> None:
    """Personal Telegram alerts: who is linked, one-time link codes, what was sent.

    ``telegram_links`` holds one chat per account and what that person wants
    (official filings, news reports, unconfirmed items; paused). A link code
    is single-use and short-lived. ``personal_alerts_sent`` records each event
    sent to each person and the status it had then, so nothing is sent twice
    and a report that later becomes CONFIRMED can be sent once more as an
    update.
    """
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS telegram_links (
            user_id           INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            chat_id           TEXT    NOT NULL,
            chat_name         TEXT,
            linked_at         TEXT    NOT NULL,
            paused            INTEGER NOT NULL DEFAULT 0,
            send_confirmed    INTEGER NOT NULL DEFAULT 1,
            send_reported     INTEGER NOT NULL DEFAULT 1,
            send_unconfirmed  INTEGER NOT NULL DEFAULT 0,
            last_sent_at      TEXT,
            last_error        TEXT,
            updated_at        TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_telegram_links_chat ON telegram_links(chat_id);

        CREATE TABLE IF NOT EXISTS telegram_link_codes (
            code        TEXT    PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at  TEXT    NOT NULL,
            expires_at  TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS personal_alerts_sent (
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            event_id     INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            status_sent  TEXT    NOT NULL,
            sent_at      TEXT    NOT NULL,
            PRIMARY KEY (user_id, event_id)
        );
        """
    )


def _migration_021_broker_calls(db: Database) -> None:
    """Broker calls read from news headlines (Hot Stocks -> Upgrades & Downgrades).

    ``broker_calls`` holds one row per article whose headline is a broker's
    call on one stock - broker, rating and its rank, what kind of call
    (initiation, upgrade, downgrade, target change...), target price, any
    stated upside - linked to the security when the name could be matched.
    ``broker_call_scan`` remembers the last article read and the parser
    version, so a better parser re-reads everything once.
    """
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS broker_calls (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id     INTEGER NOT NULL UNIQUE REFERENCES articles(id) ON DELETE CASCADE,
            security_id    INTEGER REFERENCES securities(id) ON DELETE SET NULL,
            stock_name     TEXT    NOT NULL,
            broker         TEXT    NOT NULL,
            rating         TEXT,
            rating_rank    INTEGER,
            action         TEXT    NOT NULL,
            target         REAL,
            upside_stated  REAL,
            called_at      TEXT    NOT NULL,
            created_at     TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_broker_calls_time ON broker_calls(called_at);
        CREATE INDEX IF NOT EXISTS idx_broker_calls_security ON broker_calls(security_id);

        CREATE TABLE IF NOT EXISTS broker_call_scan (
            id               INTEGER PRIMARY KEY CHECK (id = 1),
            last_article_id  INTEGER NOT NULL,
            parser_version   INTEGER NOT NULL,
            scanned_at       TEXT    NOT NULL
        );
        """
    )


def _migration_022_backtest_baskets(db: Database) -> None:
    """Saved backtest baskets and settings, per account (Market -> Backtest).

    A basket is a named list of strategies (stored as JSON: legs, times,
    multiplier, slippage, days...) with notes. Settings hold the lot sizes
    (fixed or by date), the default slippage and how the overall MTM is
    checked. Private to each account, like Hot Stocks.
    """
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS backtest_baskets (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name             TEXT    NOT NULL,
            notes            TEXT,
            strategies_json  TEXT    NOT NULL DEFAULT '[]',
            created_at       TEXT    NOT NULL,
            updated_at       TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_backtest_baskets_user ON backtest_baskets(user_id);

        CREATE TABLE IF NOT EXISTS backtest_settings (
            user_id        INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            settings_json  TEXT    NOT NULL,
            updated_at     TEXT    NOT NULL
        );
        """
    )


def _migration_023_backtest_basket_kind(db: Database) -> None:
    """Which Backtest sub-tab a basket belongs to: options (NIFTY, SENSEX) or
    crude (MCX crude oil options). Existing baskets are options baskets."""
    columns = {row["name"] for row in db.query("PRAGMA table_info(backtest_baskets)")}
    if "kind" not in columns:
        db.execute("ALTER TABLE backtest_baskets ADD COLUMN kind TEXT NOT NULL DEFAULT 'options'")
    db.execute("CREATE INDEX IF NOT EXISTS idx_backtest_baskets_kind ON backtest_baskets(user_id, kind)")


def _migration_024_stock_ai_views(db: Database) -> None:
    """The Stock Analysis tab's AI outlooks: one per stock per day (and per
    set of news), so a page reload does not ask the model again."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS stock_ai_views (
            symbol       TEXT NOT NULL,
            day          TEXT NOT NULL,
            fingerprint  TEXT NOT NULL,
            view_json    TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (symbol, day)
        );
        """
    )


def _migration_025_company_data(db: Database) -> None:
    """The Stock Analysis tab's company data, kept between fetches: the
    Wikipedia / Wikidata profile and BharatStock's ratios, statements and
    shareholding, each with when it was fetched."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS company_data (
            symbol      TEXT NOT NULL,
            kind        TEXT NOT NULL,
            fetched_at  TEXT NOT NULL,
            data_json   TEXT NOT NULL,
            PRIMARY KEY (symbol, kind)
        );
        """
    )


def _migration_027_stock_research(db: Database) -> None:
    """The Stock Analysis tab's analyst reports (Claude, else Gemini): each one
    kept with who asked, which model wrote it, the documents it read (names and
    sizes, not the files), its token use and about what it cost."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS stock_research (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol             TEXT NOT NULL,
            created_at         TEXT NOT NULL,
            user_id            INTEGER,
            by_ai              TEXT NOT NULL,
            model              TEXT NOT NULL,
            report_json        TEXT NOT NULL,
            documents_json     TEXT NOT NULL DEFAULT '[]',
            usage_json         TEXT NOT NULL DEFAULT '{}',
            brief_fingerprint  TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_stock_research_symbol ON stock_research(symbol, id);
        CREATE INDEX IF NOT EXISTS idx_stock_research_created ON stock_research(created_at);
        """
    )


def _migration_028_etfs(db: Database) -> None:
    """The ETFs tab: each ETF's daily NAV from AMFI's public file (only the ETFs' rows,
    kept about 400 days - AMFI's terms forbid storing a significant portion of its site),
    and the AI's ETF reports."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS etf_navs (
            isin         TEXT NOT NULL,
            nav_date     TEXT NOT NULL,
            nav          REAL NOT NULL,
            scheme_code  TEXT,
            scheme_name  TEXT,
            section      TEXT,
            amc          TEXT,
            fetched_at   TEXT NOT NULL,
            PRIMARY KEY (isin, nav_date)
        );
        CREATE INDEX IF NOT EXISTS idx_etf_navs_day ON etf_navs(nav_date);
        CREATE TABLE IF NOT EXISTS etf_reports (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            user_id      INTEGER,
            by_ai        TEXT NOT NULL,
            model        TEXT NOT NULL,
            report_json  TEXT NOT NULL,
            note         TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_etf_reports_symbol ON etf_reports(symbol, id);
        CREATE INDEX IF NOT EXISTS idx_etf_reports_created ON etf_reports(created_at);
        """
    )


def _migration_026_price_alerts(db: Database) -> None:
    """Price alerts: each person's own levels for a stock, an index or an MCX
    commodity, sent to their connected Telegram chat when the price gets there.
    ``active`` is 0 once a one-time alert has been sent (or it was switched
    off); ``triggered_at`` / ``triggered_price`` keep the last time it fired."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS price_alerts (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind             TEXT    NOT NULL,
            symbol           TEXT    NOT NULL,
            name             TEXT,
            condition        TEXT    NOT NULL,
            value            REAL    NOT NULL,
            repeat           TEXT    NOT NULL DEFAULT 'once',
            note             TEXT,
            price_at_set     REAL,
            active           INTEGER NOT NULL DEFAULT 1,
            created_at       TEXT    NOT NULL,
            updated_at       TEXT    NOT NULL,
            triggered_at     TEXT,
            triggered_price  REAL,
            trigger_count    INTEGER NOT NULL DEFAULT 0,
            last_error       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_price_alerts_user ON price_alerts(user_id);
        CREATE INDEX IF NOT EXISTS idx_price_alerts_active ON price_alerts(active);
        """
    )


MIGRATIONS: list[Migration] = [
    Migration(1, "initial_schema", _migration_001_initial_schema),
    Migration(2, "seed_event_type_catalogue", _migration_002_seed_catalogue),
    Migration(3, "refine_event_keywords", _migration_003_refine_keywords),
    Migration(4, "intimation_keywords", _migration_004_intimation_keywords),
    Migration(5, "nullable_action_security", _migration_005_nullable_action_security),
    Migration(6, "action_security_identity", _migration_006_action_security_identity),
    Migration(7, "rekey_actions_by_company", _migration_007_rekey_actions_by_company),
    Migration(8, "announcement_content_key", _migration_008_announcement_content_key),
    Migration(
        9, "merge_mirrored_announcements", _migration_009_merge_mirrored_announcements
    ),
    Migration(10, "rebuild_name_aliases", _migration_010_rebuild_name_aliases),
    Migration(11, "unlink_exchange_notices", _migration_011_unlink_exchange_notices),
    Migration(12, "recheck_stated_subjects", _migration_012_recheck_stated_subjects),
    Migration(13, "stated_company_wins", _migration_013_stated_company_wins),
    Migration(14, "event_reactions", _migration_014_event_reactions),
    Migration(15, "citations_are_not_events", _migration_015_citations_are_not_events),
    Migration(16, "remove_mislabelled_price_days", _migration_016_remove_mislabelled_price_days),
    Migration(17, "local_ai", _migration_017_local_ai),
    Migration(18, "announcement_article_index", _migration_018_announcement_article_index),
    Migration(19, "user_accounts", _migration_019_user_accounts),
    Migration(20, "telegram_alerts", _migration_020_telegram_alerts),
    Migration(21, "broker_calls", _migration_021_broker_calls),
    Migration(22, "backtest_baskets", _migration_022_backtest_baskets),
    Migration(23, "backtest_basket_kind", _migration_023_backtest_basket_kind),
    Migration(24, "stock_ai_views", _migration_024_stock_ai_views),
    Migration(25, "company_data", _migration_025_company_data),
    Migration(26, "price_alerts", _migration_026_price_alerts),
    Migration(27, "stock_research", _migration_027_stock_research),
    Migration(28, "etfs", _migration_028_etfs),
]


def migrate(db: Database) -> list[int]:
    """Apply every pending migration in order. Returns versions applied."""
    if not db.is_connected:
        db.connect()

    done = applied_versions(db)
    pending = [m for m in sorted(MIGRATIONS, key=lambda m: m.version) if m.version not in done]

    if not pending:
        logger.debug("database schema up to date (version %d)", current_version(db))
        return []

    applied: list[int] = []
    for migration in pending:
        logger.info("applying migration %03d %s", migration.version, migration.name)
        migration.apply(db)
        db.insert(
            "schema_migrations",
            {
                "version": migration.version,
                "name": migration.name,
                "applied_at": to_db(now_utc()),
            },
        )
        applied.append(migration.version)

    logger.info("database schema now at version %d", current_version(db))
    return applied


__all__ = [
    "Migration",
    "MIGRATIONS",
    "migrate",
    "applied_versions",
    "current_version",
    "SCHEMA_FILE",
]
