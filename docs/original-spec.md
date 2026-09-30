# Build Prompt — ₹0-First Indian Stock Market News & Live Market Intelligence System

## ROLE

You are a senior Python software architect and quantitative-market-data engineer.

Build a complete, modular, locally runnable Indian stock-market intelligence system using **Python as the primary language**.

The system must be **₹0-first / free-first**. Do not make any paid API, Claude API, OpenAI API, or other paid service a runtime dependency.

The system must support:

1. Live market monitoring during market hours.
2. News collection and classification.
3. Official NSE/BSE/company announcement tracking.
4. Corporate-action/event tracking.
5. Unofficial/rumour monitoring with strict status labels.
6. Real-time unusual-stock-movement detection.
7. Automatic investigation of why a stock is moving.
8. A pre-market intelligence engine.
9. Historical storage for future research/backtesting.
10. A dashboard with separate sections so important news is not missed.
11. A user-managed Hot Stocks watchlist with its own dashboard tab.
12. An "India Daybook – Stocks in News" report output.

---

# 1. OPERATING MODES

## A. LIVE MARKET MODE

During Indian market hours, continuously monitor:

- NSE stocks
- BSE stocks
- Relevant indices such as NIFTY and BANKNIFTY
- Price
- Volume
- Volatility
- News
- NSE/BSE announcements
- Company announcements
- Corporate actions
- Regulatory developments
- Public/unofficial reports
- Potential rumours

Generate alerts as soon as meaningful events are detected.

## B. OFF-MARKET / PRE-MARKET MODE

The user's computer/monitor may be shut down after the live session. The system must therefore persist all collected information and later process the exact overnight window.

### Tuesday-Friday

Use:

**Previous trading day 03:00 PM IST → Current trading day 08:30 AM IST**

### Monday

Use:

**Friday 03:00 PM IST → Monday 08:30 AM IST**

This must include:

- Friday after-market news
- Friday evening news
- Saturday news
- Sunday news
- Overnight Monday news
- Monday morning news

Do not implement Monday as simply "yesterday".

Use **Asia/Kolkata / IST** for all market logic and timestamps.

## C. OVERNIGHT COVERAGE WHEN THE MACHINE IS OFF

Nothing is collected while the computer is shut down, and the system must never imply otherwise.

- Every source adapter must declare its backfill capability, for example:
  - `date_range` — can query any past window (e.g. NSE/BSE announcement archives)
  - `recent_items_only` — only the latest items are available (most RSS feeds)
  - `sitemap` — limited lookback via news sitemaps
- On startup, run a catch-up job that backfills each source as far into the current pre-market window as that source allows.
- Every pre-market report must show actual per-source coverage of the window:

```text
WINDOW COVERAGE
NSE announcements:   Fri 15:00 → Mon 08:30   complete
BSE announcements:   Fri 15:00 → Mon 08:30   complete
Economic Times RSS:  Sun 22:40 → Mon 08:30   GAP: Fri 15:00 → Sun 22:40
```

- Never present a report as complete when a source has gaps.
- Provide an optional lightweight collector-only mode (e.g. `python run.py --collector`) that can run on an always-on device (old laptop, Raspberry Pi, free-tier cloud VM) and sync collected raw items into the main database, while the main machine does the heavy processing.

---

# 2. EXACT TIMESTAMP REQUIREMENT

Every article/event must preserve its timing.

Ideally store:

- `published_at`
- `announcement_at`
- `detected_at`
- `source_updated_at` when available
- `exchange_received_at` — for NSE/BSE filings, when the exchange received the filing
- `exchange_disseminated_at` — for NSE/BSE filings, when the exchange published it; use this as the filing's time when comparing against price moves

All timestamps must be timezone-aware.

User-facing example:

> RELIANCE — Company announces major new investment project — Tuesday 06:42 PM  
> Source: Company filing  
> Status: CONFIRMED

Unofficial example:

> ABC LTD — Reports circulating regarding possible acquisition — Monday 08:03 AM  
> Source: Public/social posts  
> Status: RUMOUR

Never invent an exact timestamp when only an approximate date/time is known.

---

# 3. EXACT PRE-MARKET NEWS FORMAT

The pre-market report must primarily be organized as:

**SECTOR → STOCK → NEWS → TIMESTAMP → SOURCE/STATUS**

Example:

## IT / Technology

- **Stock A** — News headline/details — **Tuesday 08:12 AM**
- **Stock B** — News headline/details — **Monday 11:47 PM**
- **Stock C** — News headline/details — **Monday 04:36 PM**

## Banking & Financial Services

- **Stock A** — News headline/details — **Tuesday 07:52 AM**
- **Stock B** — News headline/details — **Monday 06:18 PM**

## Auto

- **Stock A** — News headline/details — **Monday 09:41 PM**
- **Stock B** — News headline/details — **Monday 05:03 PM**

## Pharma

- **Stock A** — News headline/details — **Tuesday 07:26 AM**

Do not create empty stock entries.

Only show stocks/sectors with relevant news/events.

A stock may appear multiple times if it has materially different events.

Each item should clearly retain:

- Stock/company
- News
- Exact date/time
- Source
- Confirmation status
- Category/event type
- Sentiment (Positive / Neutral / Negative)

## Hot Stocks block (pinned above the sectors)

Before the sector sections, show a pinned **HOT STOCKS** block for every stock on the user's watchlist (see the Hot Stocks Watchlist section):

- Watched stocks with news in the window use the same Stock → News → Timestamp → Source/Status format.
- Watched stocks with no news in the window are listed together on one line, e.g. `No new items in window: ABC, XYZ`. For watched stocks, "nothing happened" is useful information, so this is the one exception to the no-empty-entries rule.
- Watched stocks' news also appears in its normal sector section.

## India Daybook output (second format)

The same window's events must also render as an **India Daybook – Stocks in News** report:

- Heading: `India Daybook – Stocks in News`
- One line per stock: `Company Name: Brief news in 1–2 lines. (Positive/Neutral/Negative)`
- Include order/transaction value when available.
- Sort Positive first, then Neutral, then Negative.
- Stock-specific news for NSE/BSE-listed companies only; no market commentary, opinions or index analysis.
- End with a **Daybook Summary** giving the count of Positive, Neutral and Negative stocks.
- Include every qualifying stock found in the window (aim for 25–50 when available); never pad with stale or weak items.
- Any line that is not CONFIRMED carries its status, e.g. `(Positive) [REPORTED]`. RUMOUR items are excluded from the Daybook by default.

---

# 4. NEWS CATEGORIES

## Corporate Actions

Track at least:

- M&A
- Acquisition
- Merger
- Demerger
- Stake purchase/sale
- Joint venture
- Stock split
- Bonus issue
- Dividend
- Special dividend
- Buyback
- Rights issue
- Preferential issue
- QIP
- Fund raising
- Promoter activity

## Business Events

Track:

- Big orders
- Major contracts
- Government orders
- Export orders
- Order losses / cancellations
- MoUs
- New projects
- New plants
- Expansion
- Capex
- Partnerships
- Strategic investments
- New products
- Major customers
- Production changes
- Management changes

## Market / Regulatory

Track:

- NSE announcements
- BSE announcements
- SEBI
- RBI
- Government policy
- Tax changes
- Regulatory decisions
- Court/legal decisions
- Industry regulations
- Regulatory approvals (e.g. drug approvals, licences, clearances)
- Credit rating changes
- Tax notices, demands and refunds
- Insolvency / NCLT matters
- Exchange clarification requests and company replies

## General Market News

Track:

- Sector news
- Macro-economic news
- Interest rates
- Inflation
- Currency
- Commodities
- Global markets
- Geopolitical developments
- Economic indicators

## Unofficial / Rumour News

Track public information that has not been officially confirmed.

Every such item must be clearly labelled.

Use these confirmation statuses (the first four run from strongest to weakest; `DENIED` is a resolution):

- `CONFIRMED`
- `REPORTED`
- `UNCONFIRMED`
- `RUMOUR`
- `DENIED`

### Status rules

`CONFIRMED`
- Official NSE/BSE filing
- Official company announcement
- Authoritative primary source

`REPORTED`
- One or more credible, established news organizations report it
- No official confirmation yet
- More credible outlets raise importance but never turn it into CONFIRMED

`UNCONFIRMED`
- A specific claim from an identifiable but less-established public source (smaller websites, newsletters, named individuals)
- Not yet reported by a credible outlet or confirmed officially

`RUMOUR`
- Anonymous or social-media speculation, forwarded messages, or weak/unverifiable claims

`DENIED`
- The company or exchange has officially denied or refuted the report (e.g. a company's reply to an exchange clarification request)
- Keep the original report and the denial linked in the same event

### Status transitions

Status changes as evidence arrives (e.g. RUMOUR → REPORTED → CONFIRMED, or REPORTED → DENIED). Store every change in a status-history record with its own timestamp and the source that caused it. Never overwrite earlier statuses.

Exchange clarification requests about news reports, and the company replies, must be tracked as their own official events and linked to the original report. They are the most common way a REPORTED item gets resolved.

Never present a rumour as a confirmed fact.

### Sentiment

Separately from status, tag each event `Positive`, `Neutral` or `Negative` for the company concerned. Assign it deterministically from event type and direction first (order win = Positive, order loss = Negative, rating downgrade = Negative, routine board-meeting notice = Neutral), and use optional local AI only for ambiguous cases. Sentiment describes the news; it is not a price prediction.

---

# 5. SOURCE HIERARCHY

## Highest priority

- NSE official announcements
- BSE official announcements
- Company investor-relations pages
- Company exchange filings
- Official regulatory sources

Prefer the exchanges' officially published feeds and downloadable archives (RSS feeds, announcement archives, equity lists) where available. If an official source can't be accessed without bypassing protections, mark it unavailable in source status rather than working around it.

## News sources

Use legitimate public access such as:

- RSS feeds
- Public category pages
- Structured metadata
- Sitemaps
- Publicly accessible pages where permitted

Potential sources include:

- Business Standard
- Economic Times
- Mint
- Financial Express
- Other legitimate financial/news sources

## Unofficial/public sources

May include legitimate publicly accessible social/public-web information where technically and legally permitted.

Never ask the user for passwords.

Never bypass:

- CAPTCHA
- Login restrictions
- Paywalls
- Anti-bot protections
- robots.txt restrictions
- Terms-of-service restrictions

Unofficial sources are leads, not truth.

---

# 6. PRE-MARKET WINDOW FUNCTION

Implement a dedicated function such as:

`get_premarket_window(trading_date)`

It must return:

### Normal trading weekday

Previous trading day:

`15:00 IST`

to current trading day:

`08:30 IST`

### Monday

Previous Friday:

`15:00 IST`

to Monday:

`08:30 IST`

Do not use a simple calendar-day subtraction.

Use an exchange trading calendar/configurable holiday calendar so the system understands:

- Weekends
- NSE/BSE holidays
- Previous trading day
- Long weekends
- Special sessions where applicable

Keep the holiday calendar in a user-editable file (e.g. `config/holidays.yaml`) seeded from the exchange's published holiday list, since library holiday lists can lag the exchange circular. Model Muhurat trading and other special sessions as explicit entries with their own session times.

Store the exact window used for every report:

```text
PRE-MARKET WINDOW
Start: Friday 15:00 IST
End: Monday 08:30 IST
```

---

# 7. LIVE STOCK MOVEMENT SCANNER

Monitor NSE/BSE stocks during market hours.

The explicit trigger is:

> Detect a stock that starts moving and reaches approximately **+7% within 1–2 hours on that trading day**.

Also support configurable acceleration triggers:

- +3% within 30 minutes
- +5% within 60 minutes
- +7% within 120 minutes
- Abnormal volume
- Volatility expansion
- Rapid price acceleration

Example:

```yaml
movement_alerts:
  windows:
    - minutes: 30
      price_change_pct: 3
    - minutes: 60
      price_change_pct: 5
    - minutes: 120
      price_change_pct: 7

  volume_multiplier:
    enabled: true
    threshold: 3.0
```

Avoid duplicate identities between NSE and BSE listings.

### Reference point

Measure moves from a configurable reference. Default to the lowest traded price within the trailing window (`rolling_low`), which matches "a stock that starts moving". For every alert, also record the change from previous close and from the day's open, so gap-ups are visible: a stock that gapped up 5% and drifted to +7% is a different event from one that climbed 7% off an intraday low.

```yaml
movement_alerts:
  reference: rolling_low   # rolling_low | day_open | prev_close
  direction: up            # up | down | both
```

### Price bands / circuits

Many stocks trade in fixed price bands (2%, 5%, 10% or 20%) and cannot reach +7% at all.

- Load each stock's current price band daily.
- Treat an upper-circuit hit, or an approach within a configurable distance of it, as its own trigger.
- Skip or scale any % threshold that exceeds a stock's band.
- Stocks without a fixed band (e.g. F&O stocks) use the normal thresholds.

### Downside moves

Support sharp falls with the same window logic (e.g. −7% within 120 minutes, lower-circuit hits), switchable with `direction`.

### Scan universe

Live feeds may limit how many symbols can be streamed at once. Make the scan universe configurable (e.g. NIFTY 500 + F&O stocks by default) and show which stocks are and aren't covered. Every Hot Stocks watchlist stock must always be included, regardless of universe or limits.

---

# 8. "WHY IS THIS STOCK MOVING?" ENGINE

Whenever an unusual movement triggers, automatically investigate.

Example:

```text
WHY IS RELIANCE MOVING?

Price:
+7.12%

Window:
10:14 AM → 11:43 AM

Volume:
3.8x normal

News:
1 confirmed announcement
2 reported articles
1 unconfirmed public lead

Possible related events:
- Company announcement
- Sector development
- Order/contract
- Regulatory development
- Market-wide movement

Status:
Multiple possible explanations
```

Investigate:

1. NSE
2. BSE
3. Company announcements
4. News sources
5. Sector news
6. Regulatory sources
7. Legitimate public/unofficial sources

Use evidence-based language:

- "Possible catalyst"
- "Related news detected"
- "Official confirmation found"
- "No obvious news catalyst found"
- "Movement preceded the news by X minutes"

Do not claim causation unless supported.

---

# 9. NEWS ↔ PRICE TIMING

Store enough timestamped data to determine:

- When the stock movement started
- When acceleration occurred
- When news was published
- When company/exchange announcement occurred
- When the system detected the news

Example:

```text
Stock movement began: 10:14:20
News published:        10:27:45
System detected news:  10:28:03
Official filing:       10:41:12
```

Classify relationships such as:

- News before movement
- Movement before news
- Near-simultaneous
- No identifiable catalyst

Do not automatically conclude that news caused the movement.

For exchange filings, compare against `exchange_disseminated_at` and keep `exchange_received_at` as well; a move that began between receipt and dissemination is worth flagging.

---

# 10. PRE-MARKET ANALYSIS

Before 08:30 AM, process the complete overnight window.

Identify:

## Company catalysts

- M&A
- Orders
- Contracts
- Results
- Guidance
- Dividends
- Buybacks
- Bonus
- Splits
- Fund raising
- Management changes
- Expansion
- Capex
- Regulatory events

## Sector catalysts

Identify sectors receiving multiple important developments.

Example:

```text
IT
- Company A: major contract
- Company B: acquisition
- Company C: regulatory development

Banking
- Company D: RBI-related development
- Company E: fundraising
```

## Market-wide catalysts

- Global indices
- US market close
- Asian markets
- Oil
- Gold
- USD/INR
- Interest rates
- Macro data
- Major geopolitical developments

The output must be **scenario/context analysis**, not certainty.

Example:

```text
MARKET CONTEXT

Positive factors:
- ...

Negative factors:
- ...

Neutral/mixed factors:
- ...

Sectors with significant overnight developments:
- IT
- Banking
- Energy

Stocks with company-specific catalysts:
- ...

Key risks for today's session:
- ...
```

Do not claim that the market will definitely open up/down.

---

# 11. HISTORICAL DATABASE

Persist enough data for future research and backtesting.

Store:

- Source
- URL
- Original headline
- Display headline
- Published timestamp
- Announcement timestamp
- Detection timestamp
- Stock/company
- NSE symbol
- BSE code
- ISIN (canonical security key)
- Sector
- Industry
- Category
- Status
- Event type
- Related stocks
- Related sectors
- Price at event time when available
- Price movement after event
- Volume
- Event cluster ID
- Importance score
- Sentiment
- Status history
- Whether the stock was on the Hot Stocks watchlist at the time

Eventually support questions such as:

- What happened historically after similar announcements?
- How did a stock react to similar events?
- Which news types produced unusual volume?
- How often did movement begin before news?
- How long did major moves take to develop?

Never fabricate historical statistics. Calculate them only from stored data.

---

# 12. DEDUPLICATION

The same event may appear on:

- NSE
- BSE
- Company website
- Economic Times
- Business Standard
- Mint
- Financial Express
- Public/social sources

Do not simply delete duplicates.

Group articles into one event while retaining all sources.

Use local methods such as:

- sentence-transformers
- TF-IDF fallback
- rapidfuzz
- entity overlap
- date proximity
- financial-value overlap
- category overlap

Example:

```text
event_id
canonical_event
sources[]
first_seen
last_seen
confirmation_status
```

---

# 13. ENTITY RECOGNITION

Extract and normalize:

- Company names
- NSE symbols
- BSE codes
- Industries
- Sectors
- People
- Countries
- Financial amounts
- Percentages
- Dates
- Contract values
- Order values

Normalize:

- ₹
- Rs
- crore
- lakh
- million
- billion
- %
- USD
- EUR

Map aliases to canonical security identities.

Example:

```text
Reliance Industries
RELIANCE
500325
```

should resolve to one internal company/security identity.

Use **ISIN** as the canonical security key that links the NSE symbol and BSE scrip code (e.g. Reliance Industries → INE002A01018). Seed the security master from the exchanges' published equity lists, and keep a symbol-history table so renamed symbols, mergers and demergers don't break historical records.

Use NSE's industry classification (macro-economic sector → sector → industry → basic industry) as the default sector taxonomy. Store the security-to-sector mapping in an editable file so the user can adjust assignments.

---

# 14. IMPORTANCE RANKING

Create a deterministic importance score using factors such as:

- Official confirmation
- Number of independent sources
- Financial value
- Market relevance
- Company size
- Sector importance
- National relevance
- Event type
- Recency
- Materiality
- Abnormal price/volume reaction

Keep the original article headline unchanged in storage.

A display headline may be normalized/shortened, but never overwrite the original.

Watchlist membership affects display priority and alerting only; it must not change the stored importance score.

---

# 15. DASHBOARD

Create a local dashboard with separate sections.

## 1. PRE-MARKET

Show:

- Exact overnight window
- Market context
- Important sectors
- Stock-specific news
- Global factors
- Confirmed events
- Reported events
- Unconfirmed/rumour section
- Key risks
- Important stocks

The primary news layout must be:

```text
SECTOR
  STOCK A — NEWS — TIMESTAMP
  STOCK B — NEWS — TIMESTAMP

SECTOR 2
  STOCK A — NEWS — TIMESTAMP
  STOCK B — NEWS — TIMESTAMP
```

## 2. LIVE MARKET

Show:

- NSE/BSE stocks
- Price
- Change %
- Volume
- Volume anomaly
- Volatility
- Alerts
- Related news

## 3. CORPORATE ACTIONS

Separate:

- M&A
- Split
- Bonus
- Dividend
- Buyback
- Rights
- Preferential
- QIP
- Fund raising

## 4. BIG ORDERS / BUSINESS EVENTS

- Orders
- Contracts
- Government orders
- Projects
- Expansion
- Capex
- Partnerships

## 5. OFFICIAL ANNOUNCEMENTS

- NSE
- BSE
- Company filings
- Regulatory announcements

## 6. UNOFFICIAL / RUMOURS

Clearly separated from confirmed information.

## 7. STOCK MOVERS

Show unusual movements and investigation status.

## 8. WHY IS THIS STOCK MOVING?

Detailed investigation page.

## 9. HISTORY

Search previous events, news and price reactions.

## 10. HOT STOCKS

The user's watchlist tab (see the Hot Stocks Watchlist section). Every stock row on the other tabs must offer an "Add to Hot Stocks" action.

---

# 16. ALERT SYSTEM

Alerts should be configurable.

Example:

```text
🚨 STOCK MOVEMENT

ABC LTD
+7.08% in 97 minutes

Volume:
4.2x normal

News:
No official catalyst found yet.

Investigation started...
```

Then:

```text
UPDATE

ABC LTD

Official BSE filing detected at 11:42 AM.

Event:
Major order announcement

Movement began:
10:14 AM

Announcement:
11:42 AM

Relationship:
Movement preceded announcement.
```

Possible notification channels:

- Desktop notifications
- Browser notifications
- Telegram
- Email
- Other free integrations

Do not make paid notification services mandatory.

Alert rules can be global or per stock. Hot Stocks alert rules are defined in the Hot Stocks Watchlist section.

---

# 17. HOT STOCKS WATCHLIST

The user must be able to keep a list of "hot stocks" to track closely, with its own dashboard tab.

## Adding and removing

- Add a stock by NSE symbol, BSE code or company name. Resolve it to one security (ISIN) through the entity layer. If the input is ambiguous, show the matching candidates and let the user choose; never silently guess.
- Add from anywhere: every stock row on the other tabs (pre-market, live market, stock movers, announcements, investigations) has an "Add to Hot Stocks" action.
- Edit, pin or remove entries from the Hot Stocks tab.
- Bulk import/export via CSV.
- Expose the same operations through the API (e.g. `GET/POST/DELETE /api/watchlist`).

Each entry stores:

- Security (ISIN, NSE symbol, BSE code)
- Date/time added
- User note (why it's on the list)
- Optional tags (e.g. `results-week`, `order-flow`)
- Pinned flag
- Optional expiry (auto-remove after N days unless pinned), off by default
- Optional per-stock alert settings

Removing a stock sets `removed_at` rather than deleting the row, so later research can ask how watched stocks behaved after being added.

## What watched stocks get

- **Always monitored live**, even when outside the scan universe or when the live feed's symbol limit is reached; watchlist stocks take priority.
- **Every new item alerts**: any new filing, news item, status change (e.g. REPORTED → CONFIRMED or DENIED), corporate action or movement alert for a watched stock triggers a notification, regardless of importance score.
- **Tighter, per-stock thresholds**, falling back to watchlist defaults:

```yaml
hot_stocks:
  defaults:
    windows:
      - minutes: 15
        price_change_pct: 2
      - minutes: 60
        price_change_pct: 4
    volume_multiplier: 2.0
  overrides:
    ABC:
      price_above: 1250
      price_below: 1100
```

- **A pinned block at the top of the pre-market report** (see the pre-market format section).

## Hot Stocks tab

One row or card per watched stock showing:

- Price, change % vs previous close and vs open, day range
- Volume and volume ratio vs normal
- Price band and distance from the circuit limit
- Latest news and filings with source, timestamp and status (rumours visually separated)
- Upcoming events: board meetings, results dates, record/ex-dates
- Active alerts and a link to any "Why is this stock moving?" investigation
- User note and tags

Clicking a stock opens a timeline that plots intraday price and volume with news, filings and status changes marked at their exact timestamps, so the user can see whether news came before or after the move.

Sort by change %, volume ratio, latest news or date added. Stale-data warnings apply here as everywhere else.

---

# 18. FREE-FIRST TECH STACK

Use Python as primary language.

Suggested backend:

- Python
- FastAPI
- asyncio
- httpx
- feedparser
- BeautifulSoup
- lxml
- dateparser
- pandas
- numpy
- SQLite
- APScheduler

Local NLP:

- spaCy
- scikit-learn
- rapidfuzz
- sentence-transformers

Optional local AI:

- Ollama

The core system must work without Ollama.

Frontend:

- React
- TypeScript
- Vite

Start with a plain HTML/JS dashboard served directly by FastAPI, so `python run.py` is the only command needed. If React/TypeScript/Vite is added later, FastAPI must serve the prebuilt frontend so the single-command run still works.

Database:

- SQLite initially
- Design repository layer so PostgreSQL can be added later

Do not add Redis unless genuinely necessary.

---

# 19. MARKET-DATA ABSTRACTION

Create a provider interface such as:

```python
class MarketDataProvider:
    def get_quotes(self, symbols): ...
    def get_quote(self, symbol): ...
    def get_intraday(self, symbol, start, end): ...
    def get_volume(self, symbol): ...
```

Do not hard-code the whole application around one provider.

Free sources may have:

- Delays
- Rate limits
- Incomplete BSE coverage
- Unreliable intraday access

Detect and report source limitations rather than inventing data.

### Default free live-data route

Public exchange websites are not sanctioned live-data feeds, and scraping them conflicts with the no-bypass rules. The primary live provider should therefore be a broker API that the user's own trading account gives free access to (several Indian brokers offer free REST + WebSocket market data to account holders; check current terms and streaming symbol limits).

- Implement at least one broker adapter behind `MarketDataProvider`.
- The user completes the broker's own login/token step; the system reads only the resulting API key/session token from `.env` (or local secure storage) and never stores the broker password.
- Document the daily token-refresh step in the README.
- Provide a delayed/polled fallback provider, clearly labelled DELAYED in the dashboard.

---

# 20. NEWS-SOURCE ABSTRACTION

Create:

```python
class NewsSource:
    def fetch(self): ...
    def parse(self, response): ...
    def normalize(self, item): ...
```

Each source should be an adapter.

When a source fails, the pipeline should continue.

Record:

- Source name
- Fetch time
- HTTP status
- Parsing status
- Item count
- Errors
- Last successful fetch

---

# 21. DATABASE SCHEMA

Create tables similar to:

```text
sources
articles
events
article_events
entities
article_entities
securities
sectors
categories
market_ticks
market_bars
movement_alerts
investigations
corporate_actions
announcements
jobs
review_queue
settings
pre_market_reports
watchlist
status_history
source_coverage
symbol_history
```

Important article fields:

```text
id
source_id
url
original_headline
display_headline
published_at
announcement_at
detected_at
source_updated_at
exchange_received_at
exchange_disseminated_at
status
sentiment
category
sector
raw_metadata
created_at
```

Important event fields:

```text
id
event_type
canonical_headline
first_seen_at
last_seen_at
confirmation_status
sentiment
importance_score
created_at
```

Important movement-alert fields:

```text
id
security_id
trigger_type
direction
reference_type
start_time
trigger_time
price_start
price_trigger
change_pct
change_from_prev_close_pct
change_from_open_pct
volume_ratio
investigation_id
created_at
```

Important watchlist fields:

```text
id
security_id
added_at
removed_at
note
tags
pinned
expires_at
alert_settings_json
```

---

# 22. PRE-MARKET REPORT STORAGE

Store every generated report.

Example:

```text
pre_market_reports

id
trading_date
window_start
window_end
generated_at
market_context
report_json
report_html
daybook_text
coverage_json
```

Reports must be reproducible from the underlying database.

---

# 23. DATA-QUALITY RULES

Never:

- Invent news
- Invent timestamps
- Invent prices
- Invent confirmation
- Present rumours as facts
- Claim causation without evidence
- Hide missing data

Always:

- Preserve original source URL
- Preserve original headline
- Preserve source timestamps
- Log failed sources
- Log missing market data
- Show stale-data warnings
- Show source/status labels
- Show per-source window coverage and gaps

Example:

```text
SOURCE STATUS

NSE:
Available

BSE:
Available

Business Standard:
Unavailable since 07:18 AM

Economic Times:
Available
```

---

# 24. SCHEDULER

Create configurable jobs.

Example:

```text
On startup
Run catch-up backfill for every source and record coverage

07:00 AM
Start overnight processing

07:30 AM
Collect/process overnight news

08:00 AM
Refresh official announcements

08:15 AM
Build sector/stock event map

08:25 AM
Generate final pre-market report

08:30 AM
Pre-market dashboard ready

Market open
Start live monitoring

03:00 PM
Continue after-market collection

System shutdown
Persist all data safely
```

The exact schedule must be configurable.

The 08:30 AM final cutoff is important.

---

# 25. OPTIONAL LOCAL AI

If Ollama is installed, it may assist with:

- Ambiguous categorization
- Entity normalization
- Similar-event review
- Headline shortening
- Event summarization
- Conflict detection

Do not send every article to an LLM.

Prefer deterministic/local processing first.

---

# 26. SECURITY

Never ask the user for:

- X/Twitter password
- NSE/BSE login
- Email password
- Broker password
- API secrets in plain text

Use environment variables for legitimate API keys.

Do not bypass authentication or anti-bot systems.

---

# 27. PROJECT STRUCTURE

Use a modular structure such as:

```text
stock_intelligence/
│
├── backend/
│   ├── api/
│   ├── config/
│   ├── database/
│   ├── sources/
│   │   ├── news/
│   │   ├── nse/
│   │   ├── bse/
│   │   └── company/
│   ├── market_data/
│   ├── extraction/
│   ├── normalization/
│   ├── filtering/
│   ├── categorization/
│   ├── entities/
│   ├── deduplication/
│   ├── event_engine/
│   ├── movement_scanner/
│   ├── investigation/
│   ├── premarket/
│   ├── ranking/
│   ├── alerts/
│   ├── watchlist/
│   ├── scheduler/
│   ├── rendering/
│   └── models/
│
├── frontend/
├── data/
│   ├── raw/
│   ├── processed/
│   ├── historical/
│   └── reports/
├── assets/
├── tests/
├── requirements.txt
├── .env.example
├── README.md
└── run.py
```

---

# 28. DEVELOPMENT PHASES

Work one phase at a time. At the end of each phase, run the tests and report what was built, what passed and any limitations found, then **stop and wait for the user's go-ahead** before starting the next phase.

## Phase 1 — Foundation

- Project structure
- SQLite
- Configuration
- Logging
- Scheduler
- Source interfaces

## Phase 2 — News

- RSS/public sources
- Article extraction
- Timestamp normalization
- Filtering
- Deduplication
- Per-source backfill and window coverage

## Phase 3 — Official Information

- NSE
- BSE
- Company announcements
- Confirmation-status engine

## Phase 4 — Entity/Event Engine

- Company mapping
- Sector mapping
- Corporate-action classification
- Event grouping
- ISIN-based security master and symbol history
- Hot Stocks watchlist storage and API

## Phase 5 — Pre-Market Engine

Implement exactly:

**03:00 PM → 08:30 AM**

and:

**Friday 03:00 PM → Monday 08:30 AM**

Generate:

**Sector → Stock → News + Timestamp**

plus the pinned Hot Stocks block, the India Daybook output and the per-source window coverage report.

## Phase 6 — Market Engine

- Live quotes
- Intraday data
- Volume
- Movement detection
- Price-band/circuit triggers and downside moves
- Watchlist priority in the live feed and per-stock alerts

## Phase 7 — Why-Is-Stock-Moving Engine

- Trigger investigation
- Search news
- Search official sources
- Correlate timestamps
- Generate evidence-based explanation

## Phase 8 — Dashboard

- Pre-market
- Live market
- Corporate actions
- Official announcements
- Rumours
- Stock movers
- Investigations
- History
- Hot Stocks

## Phase 9 — Historical Analytics

- Event reaction database
- Backtesting
- Similar-event analysis
- Historical statistics

## Phase 10 — Optional Local AI

- Ollama
- Local summarization
- Ambiguous classification
- Improved entity resolution

---

# 29. TESTING REQUIREMENTS

Write automated tests for:

## Time windows

- Tuesday morning
- Wednesday morning
- Friday morning
- Monday weekend window
- Market holiday
- Long weekend
- Previous trading-day calculation

## News

- Timestamp parsing
- Missing timestamp
- Duplicate news
- Same event from multiple sources
- Rumour status
- Official confirmation
- Status transitions (REPORTED → CONFIRMED, REPORTED → DENIED) with history preserved

## Market

- +3% / 30m
- +5% / 60m
- +7% / 120m
- Volume anomaly
- No false trigger below thresholds
- Upper-circuit trigger for a stock in a 5% band
- Downside trigger when `direction` allows it

## Investigation

- News before movement
- Movement before news
- Near-simultaneous news/movement
- No catalyst found

## Watchlist

- Adding by NSE symbol, BSE code and company name resolves to the same security
- An ambiguous name returns candidates instead of guessing
- A watched stock stays subscribed when the live-feed symbol limit is reached
- A new filing for a watched stock always alerts
- A watched stock with no overnight news appears in the "No new items" line
- Removing a stock keeps its history

## Coverage

- A Monday report flags a gap when an RSS source no longer holds Friday-evening items

## Output

Verify that the pre-market report produces:

```text
Sector
  Stock
    News
    Timestamp
    Source
    Status
```

and that the India Daybook output sorts Positive → Neutral → Negative, tags non-confirmed lines with their status, and ends with correct Daybook Summary counts.

---

# 30. CORE ARCHITECTURE

Do not build merely a news scraper.

Build an **event-driven market intelligence system**.

Core relationship:

```text
NEWS
  ↓
EVENT
  ↓
COMPANY / SECTOR
  ↓
MARKET REACTION
  ↓
PRICE + VOLUME
  ↓
INVESTIGATION
  ↓
HISTORICAL RECORD
```

Pre-market pipeline:

```text
PREVIOUS TRADING DAY 03:00 PM
             ↓
      OVERNIGHT COLLECTION
             ↓
      OFFICIAL + NEWS + PUBLIC
             ↓
       DEDUPLICATION
             ↓
      EVENT CLASSIFICATION
             ↓
       SECTOR / STOCK MAP
             ↓
       08:30 AM SNAPSHOT
             ↓
       PRE-MARKET REPORT
```

---

# 31. FINAL DELIVERABLE

Build the application so the user can eventually run:

```bash
python run.py
```

and access a local dashboard.

Provide:

- Complete source code
- requirements.txt
- .env.example
- README
- Database initialization
- Configuration
- Scheduler
- News source adapters
- Market-data abstraction
- NSE/BSE/company adapters where legally/publicly accessible
- Pre-market engine
- Live movement scanner
- Hot Stocks watchlist and tab
- India Daybook output
- Investigation engine
- Dashboard
- Tests
- Logging
- Error handling

README must explain:

1. Installation
2. Running
3. Configuration
4. Free data sources
5. Data limitations
6. Source status
7. Pre-market windows
8. 7% movement alert
9. Rumour handling
10. Adding a news source
11. Adding a market-data provider
12. Adding an exchange/company source
13. Broker API setup and daily token refresh
14. Managing the Hot Stocks watchlist
15. Window coverage and gaps

---

# 32. NON-NEGOTIABLE REQUIREMENTS

Do not omit these:

- Python-first
- ₹0-first
- No paid API required for normal operation
- NSE + BSE coverage
- Live market monitoring
- Live news monitoring
- Official NSE/BSE/company announcements
- M&A
- Stock split
- Big orders/deals
- Bonus issue
- Dividend
- Buyback
- Other important corporate actions
- Unofficial/rumour news
- Clear confirmation status
- Never mix rumours with confirmed news
- Every news item has a timestamp
- Preserve published/announcement/detection timestamps where possible
- Pre-market = previous trading day 03:00 PM → current day 08:30 AM
- Monday = Friday 03:00 PM → Monday 08:30 AM
- System may be shut down after the user's market session
- Persist all collected data before shutdown
- Pre-market output = Sector → Stock → News + Timestamp
- Detect approximately +7% within 1–2 hours
- Detect earlier acceleration signals
- Automatically investigate why stocks are moving
- Compare movement timing with news timing
- Preserve source and status
- Do not claim causation without evidence
- Store historical data for future analysis/backtesting
- Local processing wherever possible
- Respect robots.txt, rate limits and terms
- Never bypass CAPTCHA, paywalls, login restrictions or anti-bot systems
- Never require passwords
- Core system works without Ollama or a cloud LLM
- Hot Stocks watchlist with its own tab; watched stocks always monitored and always alerted
- Per-source window coverage shown in every report; gaps never hidden
- ISIN as the canonical security key
- DENIED status and time-stamped status history
- Price-band/circuit-aware movement triggers
- India Daybook output format
- Stop after each phase for review

If an existing project/files are provided, inspect them first. Reuse useful architecture where appropriate; do not blindly rewrite working components. Clearly identify what can be reused, what must be modified, and what is missing.

Then implement incrementally and test every phase.
