-- ============================================================================
-- Indian Stock Market Intelligence System - initial schema (migration 001)
-- ============================================================================
-- Conventions
--   * Every timestamp column stores ISO-8601 UTC with an explicit offset
--     (see backend/utils/timeutils.py). Column names ending in `_at` are
--     instants; `_date` columns store a plain IST calendar date (YYYY-MM-DD).
--   * Booleans are INTEGER 0/1.
--   * `*_json` columns store JSON text.
--   * Enum-like columns store the string values from backend/models/enums.py.
--   * Nothing here has a default that would fabricate a timestamp: unknown
--     times stay NULL.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- Sources and their health / coverage
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS sources (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    name                  TEXT    NOT NULL UNIQUE,
    adapter               TEXT    NOT NULL,
    -- exchange | regulator | news | company | unofficial
    source_group          TEXT    NOT NULL,
    -- SourceTier: drives the confirmation-status engine
    tier                  TEXT    NOT NULL,
    -- BackfillCapability: date_range | recent_items_only | sitemap | none
    backfill_capability   TEXT    NOT NULL,
    url                   TEXT,
    enabled               INTEGER NOT NULL DEFAULT 1,
    -- 0 until the adapter has been confirmed against the live source
    verified              INTEGER NOT NULL DEFAULT 0,
    rate_limit_seconds    REAL,
    -- SourceHealth
    health                TEXT    NOT NULL DEFAULT 'unknown',
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    last_fetch_at         TEXT,
    last_success_at       TEXT,
    last_error            TEXT,
    config_json           TEXT,
    created_at            TEXT    NOT NULL,
    updated_at            TEXT    NOT NULL
);

-- Per-fetch record required by spec section 20. Never pruned automatically:
-- it is the audit trail behind "Unavailable since 07:18 AM".
CREATE TABLE IF NOT EXISTS source_fetch_log (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id         INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    fetch_started_at  TEXT    NOT NULL,
    fetch_finished_at TEXT,
    http_status       INTEGER,
    parse_ok          INTEGER,
    item_count        INTEGER NOT NULL DEFAULT 0,
    new_item_count    INTEGER NOT NULL DEFAULT 0,
    -- window the fetch was asked to cover, when it was a windowed/backfill call
    window_start      TEXT,
    window_end        TEXT,
    -- oldest / newest item the source actually returned
    earliest_item_at  TEXT,
    latest_item_at    TEXT,
    duration_ms       INTEGER,
    error             TEXT,
    raw_path          TEXT
);

CREATE INDEX IF NOT EXISTS idx_fetch_log_source_time
    ON source_fetch_log(source_id, fetch_started_at DESC);

-- How much of a given window each source genuinely covered (spec section 1C).
-- This is what lets a report say "GAP: Fri 15:00 -> Sun 22:40" instead of
-- implying completeness.
CREATE TABLE IF NOT EXISTS source_coverage (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id           INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    -- the report this coverage row belongs to (IST calendar date)
    trading_date        TEXT,
    window_start        TEXT    NOT NULL,
    window_end          TEXT    NOT NULL,
    -- earliest / latest instant inside the window that is genuinely covered
    covered_from        TEXT,
    covered_to          TEXT,
    complete            INTEGER NOT NULL DEFAULT 0,
    gap_reason          TEXT,
    backfill_capability TEXT    NOT NULL,
    item_count          INTEGER NOT NULL DEFAULT 0,
    recorded_at         TEXT    NOT NULL,
    UNIQUE(source_id, trading_date, window_start, window_end)
);

CREATE INDEX IF NOT EXISTS idx_coverage_date ON source_coverage(trading_date);

-- ---------------------------------------------------------------------------
-- Security master: ISIN is the canonical key (spec section 13)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS sectors (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    -- NSE taxonomy: macro-economic sector -> sector -> industry -> basic industry
    macro_sector   TEXT,
    sector         TEXT    NOT NULL,
    industry       TEXT,
    basic_industry TEXT,
    display_name   TEXT    NOT NULL,
    -- relative weight used by importance ranking; user-editable
    importance     REAL    NOT NULL DEFAULT 1.0,
    created_at     TEXT    NOT NULL,
    UNIQUE(sector, industry, basic_industry)
);

CREATE TABLE IF NOT EXISTS securities (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    -- Canonical security key. NULL only for entities that are referenced in
    -- news but not listed (e.g. a private acquirer).
    isin                  TEXT UNIQUE,
    nse_symbol            TEXT,
    bse_code              TEXT,
    company_name          TEXT    NOT NULL,
    short_name            TEXT,
    series                TEXT,
    sector_id             INTEGER REFERENCES sectors(id) ON DELETE SET NULL,
    face_value            REAL,
    listed                INTEGER NOT NULL DEFAULT 1,
    market_cap            REAL,
    -- large | mid | small | micro
    market_cap_band       TEXT,
    in_fno                INTEGER NOT NULL DEFAULT 0,
    -- JSON array of index names, e.g. ["NIFTY50","NIFTY500"]
    index_membership_json TEXT,
    -- Current price band in percent (2 / 5 / 10 / 20). NULL = no fixed band.
    price_band_pct        REAL,
    price_band_updated_on TEXT,
    active                INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT    NOT NULL,
    updated_at            TEXT    NOT NULL
);

-- A delisted symbol can legitimately be reused later, so uniqueness applies
-- only to active rows.
CREATE UNIQUE INDEX IF NOT EXISTS idx_securities_nse_active
    ON securities(nse_symbol) WHERE nse_symbol IS NOT NULL AND active = 1;
CREATE UNIQUE INDEX IF NOT EXISTS idx_securities_bse_active
    ON securities(bse_code) WHERE bse_code IS NOT NULL AND active = 1;
CREATE INDEX IF NOT EXISTS idx_securities_name ON securities(company_name);
CREATE INDEX IF NOT EXISTS idx_securities_sector ON securities(sector_id);

-- Every name a security is known by, so "Reliance Industries", "RELIANCE" and
-- "500325" all resolve to one identity.
CREATE TABLE IF NOT EXISTS security_aliases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    alias       TEXT    NOT NULL,
    normalized  TEXT    NOT NULL,
    -- name | nse_symbol | bse_code | isin | former_name | ticker_variant | manual
    alias_type  TEXT    NOT NULL,
    source      TEXT,
    confidence  REAL    NOT NULL DEFAULT 1.0,
    created_at  TEXT    NOT NULL,
    UNIQUE(normalized, alias_type, security_id)
);

CREATE INDEX IF NOT EXISTS idx_alias_normalized ON security_aliases(normalized);

-- Renames, mergers, demergers and ISIN changes, so historical records keep
-- resolving after a symbol changes hands.
CREATE TABLE IF NOT EXISTS symbol_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id  INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    isin         TEXT,
    nse_symbol   TEXT,
    bse_code     TEXT,
    company_name TEXT,
    valid_from   TEXT    NOT NULL,
    valid_to     TEXT,
    -- rename | symbol_change | isin_change | merger | demerger | delisting | relisting
    change_type  TEXT    NOT NULL,
    note         TEXT,
    source_id    INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    recorded_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_symbol_history_security
    ON symbol_history(security_id, valid_from);
CREATE INDEX IF NOT EXISTS idx_symbol_history_symbol ON symbol_history(nse_symbol);

-- ---------------------------------------------------------------------------
-- Category / event-type reference data
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS categories (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    -- EventType value
    code               TEXT    NOT NULL UNIQUE,
    -- Category value
    category           TEXT    NOT NULL,
    display_name       TEXT    NOT NULL,
    is_corporate_action INTEGER NOT NULL DEFAULT 0,
    -- Deterministic sentiment for this event type, when it has one
    -- (order win = Positive, order loss = Negative, board meeting = Neutral).
    -- NULL means "depends on direction, decide from the text".
    default_sentiment  TEXT,
    base_importance    REAL    NOT NULL DEFAULT 0,
    -- JSON array of matching keywords/phrases, user-editable
    keywords_json      TEXT,
    created_at         TEXT    NOT NULL
);

-- ---------------------------------------------------------------------------
-- Articles: one row per item from one source. Never merged, never deleted.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS articles (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id               INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    -- source's own id for the item, when it publishes one
    external_id             TEXT,
    url                     TEXT,
    url_hash                TEXT,
    content_hash            TEXT,
    -- Preserved exactly as published. Never overwritten (spec section 14).
    original_headline       TEXT    NOT NULL,
    -- Normalised/shortened for display only.
    display_headline        TEXT,
    summary                 TEXT,
    body                    TEXT,
    published_at            TEXT,
    -- exact | minute | hour | day | unknown - so an approximate date is never
    -- rendered as an exact time
    published_precision     TEXT,
    announcement_at         TEXT,
    detected_at             TEXT    NOT NULL,
    source_updated_at       TEXT,
    -- For exchange filings: when the exchange received it, and when it was
    -- published. Comparisons against price moves use the dissemination time.
    exchange_received_at    TEXT,
    exchange_disseminated_at TEXT,
    -- ConfirmationStatus
    status                  TEXT    NOT NULL,
    -- Sentiment
    sentiment               TEXT,
    -- Category / EventType
    category                TEXT,
    event_type              TEXT,
    sector                  TEXT,
    language                TEXT,
    importance_score        REAL,
    raw_metadata_json       TEXT,
    raw_path                TEXT,
    -- filtering outcome (spec Phase 2); NULL = not yet filtered
    is_relevant             INTEGER,
    filtered_reason         TEXT,
    created_at              TEXT    NOT NULL,
    updated_at              TEXT    NOT NULL,
    UNIQUE(source_id, external_id),
    UNIQUE(source_id, url_hash)
);

CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_articles_detected ON articles(detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_articles_source ON articles(source_id, detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_articles_content_hash ON articles(content_hash);

-- ---------------------------------------------------------------------------
-- Events: the deduplicated unit of meaning. Articles are grouped into an
-- event; duplicates are never deleted (spec section 12).
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS events (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    -- stable cluster key, so re-running deduplication does not renumber events
    event_key                TEXT    NOT NULL UNIQUE,
    event_type               TEXT,
    category                 TEXT,
    canonical_headline       TEXT    NOT NULL,
    canonical_summary        TEXT,
    first_seen_at            TEXT    NOT NULL,
    last_seen_at             TEXT    NOT NULL,
    -- best-known time the event itself occurred (filing time, order date)
    event_at                 TEXT,
    event_at_precision       TEXT,
    -- ConfirmationStatus: current status. History lives in status_history.
    confirmation_status      TEXT    NOT NULL,
    sentiment                TEXT,
    importance_score         REAL    NOT NULL DEFAULT 0,
    primary_security_id      INTEGER REFERENCES securities(id) ON DELETE SET NULL,
    sector_id                INTEGER REFERENCES sectors(id) ON DELETE SET NULL,
    -- normalised financial value in rupees, plus the text it came from
    financial_value          REAL,
    financial_value_currency TEXT,
    financial_value_text     TEXT,
    source_count             INTEGER NOT NULL DEFAULT 0,
    official_source_count    INTEGER NOT NULL DEFAULT 0,
    independent_source_count INTEGER NOT NULL DEFAULT 0,
    -- a REPORTED item the company later denied keeps both sides linked
    denied                   INTEGER NOT NULL DEFAULT 0,
    -- clarification request/reply chains link back to the original report
    parent_event_id          INTEGER REFERENCES events(id) ON DELETE SET NULL,
    -- was the primary security on the Hot Stocks watchlist when this fired?
    on_watchlist_at_event    INTEGER NOT NULL DEFAULT 0,
    created_at               TEXT    NOT NULL,
    updated_at               TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_event_at ON events(event_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_first_seen ON events(first_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_status ON events(confirmation_status);
CREATE INDEX IF NOT EXISTS idx_events_security ON events(primary_security_id, event_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_importance ON events(importance_score DESC);

CREATE TABLE IF NOT EXISTS article_events (
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    event_id   INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    -- canonical | duplicate | corroborating | denial | clarification
    role       TEXT    NOT NULL DEFAULT 'corroborating',
    similarity REAL,
    added_at   TEXT    NOT NULL,
    PRIMARY KEY (article_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_article_events_event ON article_events(event_id);

-- Related stocks / related sectors are link tables rather than text columns,
-- so "which events touched this security" stays a real query.
CREATE TABLE IF NOT EXISTS event_securities (
    event_id    INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    security_id INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    -- primary | related | counterparty | peer
    relation    TEXT    NOT NULL DEFAULT 'related',
    confidence  REAL    NOT NULL DEFAULT 1.0,
    PRIMARY KEY (event_id, security_id)
);

CREATE INDEX IF NOT EXISTS idx_event_securities_security ON event_securities(security_id);

CREATE TABLE IF NOT EXISTS event_sectors (
    event_id  INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    sector_id INTEGER NOT NULL REFERENCES sectors(id) ON DELETE CASCADE,
    relation  TEXT    NOT NULL DEFAULT 'related',
    PRIMARY KEY (event_id, sector_id)
);

-- Every status change, append-only. Earlier statuses are never overwritten
-- (spec section 4).
CREATE TABLE IF NOT EXISTS status_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     INTEGER REFERENCES events(id) ON DELETE CASCADE,
    article_id   INTEGER REFERENCES articles(id) ON DELETE CASCADE,
    from_status  TEXT,
    to_status    TEXT    NOT NULL,
    -- when the evidence itself is dated
    changed_at   TEXT    NOT NULL,
    -- when this system saw it
    detected_at  TEXT    NOT NULL,
    source_id    INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    reason       TEXT,
    evidence_url TEXT,
    created_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_status_history_event ON status_history(event_id, changed_at);

-- ---------------------------------------------------------------------------
-- Entities (spec section 13)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS entities (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    -- company | person | country | sector | industry | amount | percentage
    -- | date | organisation | other
    entity_type   TEXT    NOT NULL,
    name          TEXT    NOT NULL,
    normalized    TEXT    NOT NULL,
    security_id   INTEGER REFERENCES securities(id) ON DELETE SET NULL,
    metadata_json TEXT,
    created_at    TEXT    NOT NULL,
    UNIQUE(entity_type, normalized)
);

CREATE INDEX IF NOT EXISTS idx_entities_security ON entities(security_id);

CREATE TABLE IF NOT EXISTS article_entities (
    article_id   INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    entity_id    INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    mention_text TEXT    NOT NULL DEFAULT '',
    start_offset INTEGER,
    end_offset   INTEGER,
    -- headline | summary | body
    field        TEXT,
    confidence   REAL    NOT NULL DEFAULT 1.0,
    PRIMARY KEY (article_id, entity_id, mention_text)
);

CREATE INDEX IF NOT EXISTS idx_article_entities_entity ON article_entities(entity_id);

-- ---------------------------------------------------------------------------
-- Official announcements (spec section 5, highest priority tier)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS announcements (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id                INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    security_id              INTEGER REFERENCES securities(id) ON DELETE SET NULL,
    -- NSE | BSE | COMPANY | SEBI | RBI
    exchange                 TEXT    NOT NULL,
    external_id              TEXT,
    subject                  TEXT    NOT NULL,
    body                     TEXT,
    category                 TEXT,
    sub_category             TEXT,
    attachment_url           TEXT,
    attachment_size          INTEGER,
    exchange_received_at     TEXT,
    exchange_disseminated_at TEXT,
    announcement_at          TEXT,
    detected_at              TEXT    NOT NULL,
    article_id               INTEGER REFERENCES articles(id) ON DELETE SET NULL,
    event_id                 INTEGER REFERENCES events(id) ON DELETE SET NULL,
    -- exchange clarification requests and company replies are the usual way a
    -- REPORTED item becomes CONFIRMED or DENIED
    is_clarification         INTEGER NOT NULL DEFAULT 0,
    clarification_for_event_id INTEGER REFERENCES events(id) ON DELETE SET NULL,
    raw_metadata_json        TEXT,
    created_at               TEXT    NOT NULL,
    UNIQUE(exchange, external_id)
);

CREATE INDEX IF NOT EXISTS idx_announcements_security
    ON announcements(security_id, exchange_disseminated_at DESC);
CREATE INDEX IF NOT EXISTS idx_announcements_disseminated
    ON announcements(exchange_disseminated_at DESC);

-- ---------------------------------------------------------------------------
-- Corporate actions (spec sections 4 and 15.3)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS corporate_actions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id        INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    event_id           INTEGER REFERENCES events(id) ON DELETE SET NULL,
    announcement_id    INTEGER REFERENCES announcements(id) ON DELETE SET NULL,
    source_id          INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    -- EventType restricted to corporate actions
    action_type        TEXT    NOT NULL,
    purpose            TEXT,
    announced_at       TEXT,
    record_date        TEXT,
    ex_date            TEXT,
    payment_date       TEXT,
    book_closure_start TEXT,
    book_closure_end   TEXT,
    -- "1:1", "3:2" for splits/bonus
    ratio              TEXT,
    amount_per_share   REAL,
    currency           TEXT,
    face_value_before  REAL,
    face_value_after   REAL,
    total_value        REAL,
    -- announced | approved | record_date_set | completed | withdrawn
    status             TEXT,
    -- computed in code from the identifying fields, so re-collection does not
    -- create duplicates
    dedupe_key         TEXT    NOT NULL UNIQUE,
    raw_metadata_json  TEXT,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_corp_actions_security
    ON corporate_actions(security_id, announced_at DESC);
CREATE INDEX IF NOT EXISTS idx_corp_actions_type ON corporate_actions(action_type);
CREATE INDEX IF NOT EXISTS idx_corp_actions_ex_date ON corporate_actions(ex_date);

-- ---------------------------------------------------------------------------
-- Market data
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS market_ticks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    ts          TEXT    NOT NULL,
    last_price  REAL,
    volume      INTEGER,
    bid         REAL,
    ask         REAL,
    provider    TEXT    NOT NULL,
    -- 1 when the provider is a delayed feed, so nothing is presented as live
    -- that is not live
    delayed     INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_ticks_security_ts ON market_ticks(security_id, ts);

CREATE TABLE IF NOT EXISTS market_bars (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id      INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    ts               TEXT    NOT NULL,
    interval_seconds INTEGER NOT NULL,
    open             REAL,
    high             REAL,
    low              REAL,
    close            REAL,
    volume           INTEGER,
    vwap             REAL,
    provider         TEXT    NOT NULL,
    delayed          INTEGER NOT NULL DEFAULT 0,
    UNIQUE(security_id, ts, interval_seconds)
);

CREATE INDEX IF NOT EXISTS idx_bars_security_ts
    ON market_bars(security_id, interval_seconds, ts);

-- Daily reference data the movement scanner needs: previous close, day open,
-- the volume baseline, and the price band / circuit limits.
CREATE TABLE IF NOT EXISTS daily_quotes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id    INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    trading_date   TEXT    NOT NULL,
    prev_close     REAL,
    open           REAL,
    high           REAL,
    low            REAL,
    close          REAL,
    volume         INTEGER,
    avg_volume_20d REAL,
    price_band_pct REAL,
    upper_circuit  REAL,
    lower_circuit  REAL,
    delivery_pct   REAL,
    provider       TEXT,
    created_at     TEXT    NOT NULL,
    UNIQUE(security_id, trading_date)
);

CREATE INDEX IF NOT EXISTS idx_daily_quotes_date ON daily_quotes(trading_date);

-- ---------------------------------------------------------------------------
-- Movement alerts and investigations (spec sections 7, 8, 9)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS movement_alerts (
    id                         INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id                INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    -- TriggerType
    trigger_type               TEXT    NOT NULL,
    -- MovementDirection (up | down)
    direction                  TEXT    NOT NULL,
    -- ReferenceType the change_pct is measured from
    reference_type             TEXT    NOT NULL,
    window_minutes             INTEGER,
    threshold_pct              REAL,
    start_time                 TEXT    NOT NULL,
    trigger_time               TEXT    NOT NULL,
    price_start                REAL,
    price_trigger              REAL,
    change_pct                 REAL,
    -- recorded on every alert so a gap-up is distinguishable from a climb off
    -- an intraday low
    change_from_prev_close_pct REAL,
    change_from_open_pct       REAL,
    volume_ratio               REAL,
    volume                     INTEGER,
    price_band_pct             REAL,
    distance_to_circuit_pct    REAL,
    on_watchlist                INTEGER NOT NULL DEFAULT 0,
    -- set once the investigation row exists; no FK because investigations
    -- also points back here
    investigation_id           INTEGER,
    notified_at                TEXT,
    created_at                 TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_movement_alerts_security
    ON movement_alerts(security_id, trigger_time DESC);
CREATE INDEX IF NOT EXISTS idx_movement_alerts_time ON movement_alerts(trigger_time DESC);

CREATE TABLE IF NOT EXISTS investigations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id         INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    movement_alert_id   INTEGER REFERENCES movement_alerts(id) ON DELETE SET NULL,
    started_at          TEXT    NOT NULL,
    completed_at        TEXT,
    -- running | complete | failed
    status              TEXT    NOT NULL,
    movement_start_at   TEXT,
    movement_trigger_at TEXT,
    change_pct          REAL,
    volume_ratio        REAL,
    confirmed_count     INTEGER NOT NULL DEFAULT 0,
    reported_count      INTEGER NOT NULL DEFAULT 0,
    unconfirmed_count   INTEGER NOT NULL DEFAULT 0,
    rumour_count        INTEGER NOT NULL DEFAULT 0,
    -- TimingRelation
    timing_relation     TEXT,
    -- positive = news led the move, negative = move led the news
    lead_lag_seconds    INTEGER,
    -- evidence-based phrasing only; never a causal claim
    conclusion          TEXT,
    conclusion_code     TEXT,
    sources_checked_json TEXT,
    findings_json       TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_investigations_security
    ON investigations(security_id, started_at DESC);

CREATE TABLE IF NOT EXISTS investigation_events (
    investigation_id INTEGER NOT NULL REFERENCES investigations(id) ON DELETE CASCADE,
    event_id         INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    -- possible_catalyst | related_news | official_confirmation | sector_context
    -- | market_wide
    relation         TEXT    NOT NULL,
    timing_relation  TEXT,
    -- event time minus movement start, in seconds
    delta_seconds    INTEGER,
    created_at       TEXT    NOT NULL,
    PRIMARY KEY (investigation_id, event_id)
);

-- Price/volume reaction after an event, for Phase 9 historical analytics.
CREATE TABLE IF NOT EXISTS event_reactions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id           INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    security_id        INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    price_at_event     REAL,
    price_at_event_ts  TEXT,
    -- horizon in minutes: 5, 15, 30, 60, 1 day, 5 days...
    horizon_minutes    INTEGER NOT NULL,
    price_after        REAL,
    change_pct         REAL,
    volume_ratio       REAL,
    computed_at        TEXT    NOT NULL,
    UNIQUE(event_id, security_id, horizon_minutes)
);

-- ---------------------------------------------------------------------------
-- Hot Stocks watchlist (spec section 17)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS watchlist (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id         INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    added_at            TEXT    NOT NULL,
    -- Removal sets this rather than deleting the row, so later research can
    -- ask how watched stocks behaved after being added.
    removed_at          TEXT,
    note                TEXT,
    -- JSON array of tags, e.g. ["results-week","order-flow"]
    tags_json           TEXT,
    pinned              INTEGER NOT NULL DEFAULT 0,
    expires_at          TEXT,
    alert_settings_json TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);

-- A security can be on the list only once at a time, but can be re-added
-- after removal.
CREATE UNIQUE INDEX IF NOT EXISTS idx_watchlist_active
    ON watchlist(security_id) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_watchlist_security ON watchlist(security_id);

-- ---------------------------------------------------------------------------
-- Alerts
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS alerts_sent (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    -- movement | news | status_change | corporate_action | investigation_update
    alert_type        TEXT    NOT NULL,
    security_id       INTEGER REFERENCES securities(id) ON DELETE SET NULL,
    event_id          INTEGER REFERENCES events(id) ON DELETE SET NULL,
    movement_alert_id INTEGER REFERENCES movement_alerts(id) ON DELETE SET NULL,
    channel           TEXT    NOT NULL,
    sent_at           TEXT    NOT NULL,
    -- deterministic key used for cooldown/dedupe suppression
    dedupe_key        TEXT,
    title             TEXT,
    body              TEXT,
    -- sent | failed | suppressed
    status            TEXT    NOT NULL,
    error             TEXT
);

CREATE INDEX IF NOT EXISTS idx_alerts_sent_dedupe ON alerts_sent(dedupe_key, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_sent_time ON alerts_sent(sent_at DESC);

-- ---------------------------------------------------------------------------
-- Reports (spec section 22)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS pre_market_reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trading_date    TEXT    NOT NULL,
    window_start    TEXT    NOT NULL,
    window_end      TEXT    NOT NULL,
    generated_at    TEXT    NOT NULL,
    market_context  TEXT,
    report_json     TEXT,
    report_html     TEXT,
    report_markdown TEXT,
    daybook_text    TEXT,
    -- per-source window coverage, so a stored report still shows its gaps
    coverage_json   TEXT,
    event_count     INTEGER,
    stock_count     INTEGER,
    sector_count    INTEGER,
    -- 0 when any source had a gap in the window
    complete        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    UNIQUE(trading_date, generated_at)
);

CREATE INDEX IF NOT EXISTS idx_premarket_reports_date
    ON pre_market_reports(trading_date DESC);

-- ---------------------------------------------------------------------------
-- Operations
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    handler     TEXT,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    -- JobStatus
    status      TEXT    NOT NULL,
    duration_ms INTEGER,
    items       INTEGER,
    new_items   INTEGER,
    error       TEXT,
    detail_json TEXT,
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_name_time ON jobs(name, started_at DESC);

-- Things the deterministic pipeline could not decide, surfaced for review
-- instead of being guessed.
CREATE TABLE IF NOT EXISTS review_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    -- ambiguous_entity | ambiguous_security | possible_duplicate
    -- | ambiguous_category | conflicting_report | missing_timestamp
    kind         TEXT    NOT NULL,
    article_id   INTEGER REFERENCES articles(id) ON DELETE CASCADE,
    event_id     INTEGER REFERENCES events(id) ON DELETE CASCADE,
    security_id  INTEGER REFERENCES securities(id) ON DELETE SET NULL,
    payload_json TEXT,
    suggestion   TEXT,
    confidence   REAL,
    -- open | resolved | dismissed
    state        TEXT    NOT NULL DEFAULT 'open',
    resolved_at  TEXT,
    resolution   TEXT,
    created_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_queue_state ON review_queue(state, created_at DESC);

-- Runtime key/value state (last successful run markers, collector cursors).
-- User-facing configuration lives in config/*.yaml, not here.
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    value_type TEXT NOT NULL DEFAULT 'str',
    updated_at TEXT NOT NULL
);
