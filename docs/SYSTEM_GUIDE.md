# Stock Market Intelligence — the complete guide

Everything about this system in one place: what it is, how it works, where
every piece lives, how it runs on the server, and how to rebuild it if the
code, the computer or the chat that built it is ever lost.

Written 30 September 2026, at version `c8830b9`.

| If you need… | Read |
| --- | --- |
| The commands (start, stop, update, erase, move, set up anywhere) | [`COMMANDS.txt`](COMMANDS.txt), next to this file |
| The original specification the system was built from | [`original-spec.md`](original-spec.md), next to this file |
| How to fill the Backtest strategy template (every column and value) | [`BACKTEST_TEMPLATE.md`](BACKTEST_TEMPLATE.md), next to this file |
| Deep technical detail on any one feature | [`../README.md`](../README.md) |
| This overview | You are here |

---

## Contents

1. [What the system is](#1-what-the-system-is)
2. [Where everything lives](#2-where-everything-lives)
3. [How it works, start to finish](#3-how-it-works-start-to-finish)
4. [The dashboard, tab by tab](#4-the-dashboard-tab-by-tab)
5. [Accounts and privacy](#5-accounts-and-privacy)
6. [The rules it never breaks](#6-the-rules-it-never-breaks)
7. [Where the data comes from](#7-where-the-data-comes-from)
8. [The daily schedule](#8-the-daily-schedule)
9. [The code, folder by folder](#9-the-code-folder-by-folder)
10. [The database and the data folder](#10-the-database-and-the-data-folder)
11. [Settings: config.yaml and .env](#11-settings-configyaml-and-env)
12. [How it runs on the server](#12-how-it-runs-on-the-server)
13. [How a change reaches the live site](#13-how-a-change-reaches-the-live-site)
14. [What was built, and when](#14-what-was-built-and-when)
15. [Known limits and open items](#15-known-limits-and-open-items)
16. [Rebuilding it](#16-rebuilding-it)
17. [Lessons learned the hard way](#17-lessons-learned-the-hard-way)
18. [Secrets: where they are, and the rules](#18-secrets-where-they-are-and-the-rules)

---

## 1. What the system is

A **free** (₹0) Indian stock-market news and intelligence website, written in
Python. It:

- collects news from Indian business sites, official NSE / BSE filings, SEBI
  and RBI, and world news that can move Indian markets;
- throws away what is not market news (sport, films, lifestyle), groups the
  same story from many sources into one **event**, finds which listed company
  it is about (by ISIN), and labels how confirmed it is;
- builds a **Pre-Market report** every trading morning at 08:25 IST for the
  exact overnight window (previous trading day 15:00 → today 08:30);
- shows everything on a dashboard website with tabs, charts, search and
  filters, dark/light mode and a help assistant;
- gives every person their own account and their own private **Hot Stocks**
  list, and - if they connect their Telegram - a message when news or a
  filing arrives for their stocks, or a price reaches one of their price
  alerts;
- keeps history so you can see how stocks moved after each kind of news.

It is **not** a trading system and gives no investment advice. It never
invents a number, a time or a reason.

It runs 24/7 on a friend's Windows server and is opened from anywhere through
a free Cloudflare link that is sent to a Telegram bot.

---

## 2. Where everything lives

| What | Where |
| --- | --- |
| **The code** (the master copy) | Private GitHub repository **`sannnjeet/stock-intelligence`**, branch `main` — https://github.com/sannnjeet/stock-intelligence |
| The code on your PC (where changes are made) | `D:\User\Downloads\News` (can be moved — see COMMANDS.txt, part I) |
| The live website | A friend's Windows server, Windows account `User4`, folder `D:\StockIntelligence` (private to `User4`). Until 1 Oct 2026 it was `C:\Users\User4\StockIntelligence`; moved because the server's C: drive (shared with other people) filled up — COMMANDS.txt I5 |
| The live database (all collected news, accounts, Hot Stocks) | On the server: `D:\StockIntelligence\data\stock_intelligence.db` |
| Market history (Dhan) | On the server: `D:\StockIntelligence\data\market_history.db` |
| The public link | A Cloudflare *quick tunnel* address like `https://random-words.trycloudflare.com`. It **changes** whenever the tunnel restarts; the current one is in the server's `data\logs\public-link.txt` and is sent to Telegram |
| Telegram bot | **@Stock_News_int_Bot** (token only in the server's `.env`). Sends you the dashboard link (the keeper) and each connected person their Hot Stocks alerts and price alerts (the dashboard) |
| Server's GitHub access | A read-only deploy key in `C:\Users\User4\.stock-intel\deploy_key`, used over SSH port 443 |
| Tunnel program | `tools\cloudflared.exe` in the project folder (setups before 1 Oct 2026: `%LOCALAPPDATA%\StockIntelligence\cloudflared.exe`) |
| Keeper (keeps everything running) | `deploy\windows\user\keeper.ps1`, started from the server's Windows **Startup** folder |
| Master password (hash only) | `data\.dashboard_auth.json` on the server |
| Other people's passwords (hashes only) | The `users` table in the database |
| Gemini key (help assistant), Telegram token | The server's `.env` file — never in GitHub |
| The original specification | `docs/original-spec.md` (copy of `D:\User\Downloads\Indian_Stock_Market_Intelligence_System_Prompt_v2.md`) |
| GitHub CLI on the PC | `C:\Users\User\AppData\Local\Programs\gh\bin\gh.exe` (not on PATH), signed in as `sannnjeet` |

The PC copy does **not** collect news: its `.env` has
`STOCK_INTEL__SCHEDULER__ENABLED=false`. The server's database is the real one;
the PC's `data` folder is only an old copy used for testing.

---

## 3. How it works, start to finish

```text
 SOURCES                        COLLECTION PIPELINE                     STORAGE / VIEWS
 ───────                        ───────────────────                     ───────────────
 NSE / BSE filings  ─┐
 SEBI, RBI          ─┤   fetch (polite: robots.txt, rate limits)
 Indian news RSS    ─┼─► parse → timestamp (exact, or honestly "unknown")
 news sitemaps      ─┤   → relevance filter (drop sport, films, lifestyle;
 Screener (company) ─┤     kept but marked, never deleted)
 World news (global)─┘   → keyword classification (event type, category,
                           sentiment)
                         → store ARTICLE (+ official ANNOUNCEMENT and
                           CORPORATE ACTION schedule for filings)
                                   │
                                   ▼
                         CLUSTER articles into EVENTS          (world-news
                         (same story from many sources          articles are
                          = one event, every source kept)       NOT clustered:
                                   │                            they feed only
                                   ▼                            the Global
                         ENTITY LINKING → which listed          News tab)
                         company (ISIN-keyed security master)
                                   │
                                   ▼
                         STATUS ENGINE: CONFIRMED / REPORTED /
                         UNCONFIRMED / RUMOUR / DENIED (append-only history)
                                   │
                                   ▼
                         IMPORTANCE RANKING (0-100)
                                   │
            ┌──────────────────────┼─────────────────────────┐
            ▼                      ▼                         ▼
   PRE-MARKET REPORT 08:25   DASHBOARD TABS            HISTORY: how each stock
   (window, coverage,        (news, filings,           moved after its news,
    sector → stock → news,    rumours, global...)      from NSE's end-of-day file
    India Daybook)
```

Market prices: NSE's **end-of-day file** (the "bhavcopy") is loaded every
evening at 19:00. It gives closing prices, volume and the day's gainers and
losers. **Live prices come from Dhan** while `DHAN_CLIENT_ID` and
`DHAN_ACCESS_TOKEN` are in `.env` (a Dhan Data API plan; the token lasts 24
hours). **Upstox** fills in whatever Dhan does not give while
`UPSTOX_ANALYTICS_TOKEN` is in `.env` (free, read-only, lasts a year; quote
endpoints only - COMMANDS.txt N6), so live prices need no Dhan plan; it also fills the
daily history (index, ETF and stock candles, each day's option minutes) when Dhan is not there. GIFT Nifty
and India VIX come free from NSE's own feeds. Dhan's
history (index candles, past option prices) is downloaded into a separate
file, `data/market_history.db`, so the simulator keeps working after a plan
ends. The Dhan code can only call market-data endpoints - it refuses the
account ones (holdings, positions, orders, funds, profile, watchlists).

---

## 4. The dashboard, tab by tab

The dashboard opens on **Market**. Every tab has a search box; several have
filter chips (Dividend, Bonus, Split, Buyback, Results, Orders, M&A…) and
status / sentiment filters. Click any stock symbol to open its **stock view**
(candlestick chart, figures, its news on the chart, corporate actions, how it
moved after past news). Click a headline to see the full headline from every
source and a link to the original.

| Tab | What it shows |
| --- | --- |
| **Market** | A live strip on top: **GIFT Nifty** (with the opening indication for NIFTY), NIFTY 50, SENSEX, BANK NIFTY, **India VIX**. Then sub-tabs: **Overview** (breadth, gainers/losers, sectors, most traded, unusual volume from the end-of-day file - and, from 09:15 on a trading day until that evening's file, today live from Dhan or Upstox quotes, refreshed every minute, tagged "Live · HH:MM"), **Top Gainers** (live with Dhan; NIFTY 50/500/F&O/all, 2/3/5/7%+ filters), **Watchlist** (your Hot Stocks with prices and a "news this week" button that opens that stock's news), **Analysis** (from stored history, works without Dhan - during a trading day the cards and chart take today's live level as the last day, tagged "Live", until the 16:05 job stores the close: NIFTY / BANK NIFTY / SENSEX / VIX cards with returns, trend vs 50/200-day averages, RSI, 52-week range and volatility; a chart with the averages; what NIFTY did next at each VIX level since 2010; weekly expiry days - index move and the 09:20 ATM straddle followed to 15:25; NIFTY by weekday and month, opening gaps; sector medians over 1/5/20 sessions), **Option Chain** (live from Dhan, or Upstox without it - the Live tag names the source: calls/puts per strike, OI and its change, IV, build-up, PCR, max pain, support/resistance; B/S buttons), **Strategy Builder** (legs, ready-made strategies, payoff chart, max profit/loss, break-evens, probability of profit, reward:risk), **Simulator** (a past day, expiry and minute: that moment's option chain from stored history, build a strategy, replay its P&L to the close; NIFTY, SENSEX and **crude oil** - MCX monthly options, 09:00-23:30, ATM±3, 100 barrels per lot, expiry estimated) |
| **News Feed** | Events (one row per real-world story, all its sources kept) and the raw articles as collected; stats; stories with no published time listed separately |
| **News Feed → Nifty 500** (sub-tab) | Only news about stocks in NSE's **Nifty 500** (its constituent list `ind_nifty500list.csv`, loaded with the security master at 07:45 into `securities.index_membership_json`): the same events as the News Feed - status, sentiment, type, stock, sources - with the same search, chips and filters, and counts (members, stocks with news, events by status). An event counts when the stock it was linked to is a member; nothing is placed in the index from a headline. `/api/events?nifty500=true` (`backend/entities/nifty500.py`) |
| **Commodities** | **Commodity Market**: live MCX futures (gold, gold mini, silver, silver mini, crude oil, crude mini, natural gas, copper, aluminium, zinc, lead, nickel, mentha oil, cotton, cardamom) from Dhan, each through its nearest contract with more than 3 days to expiry, named on the card; needs a Dhan token or an Upstox analytics token (each card says which gave its price). **Commodity News**: commodity stories from every news and world feed (placed by their headline) plus three commodity feeds - `commodity_economic_times`, `commodity_businessline`, `commodity_oilprice` (kept out of Global News) - grouped Gold & Silver / Energy / Base Metals / Agri / Other, with period picker and search |
| **Global News** | World news that can move Indian markets, in four lists: **News** (world indexes, big global stocks, oil, gold, currencies, economic data), **Gov News** (government and central-bank action, foreign and Indian), **Trump** (his statements, actions, everything the White House publishes), **Rumours** (unconfirmed, never shown in the other three). "India angle only", period picker (1–14 days), search |
| **Backtest** | Its own tab (moved from Market) with sub-tabs **Options Backtest**, **ETF Backtest**, **Stocks Backtest** and **Crude Backtest**. **Trade type** per strategy (as StockMock / AlgoTest / Quantiply): **Intraday**; **Overnight (BTST / STBT)** - out at the exit time of the next trading day; **Positional** - options out at the exit time N trading days before their expiry (0 = the expiry day; the entry days are the row's Day / DTE chips), futures, stocks and ETFs after N trading days, and stocks and ETFs also for **months or years** (in at the open of the month's or year's Nth trading day, out at the close of its last; from daily candles back to 2010, up to 20 years a run). Stop-loss, target, overall MTM, Wait & Trade, breakouts and re-entries carry on until the exit; each later day is first checked at the open or N minutes after it (Settings: Quantiply's "check condition next day after", AlgoTest's delayed restart), and a level crossed overnight fills at the price then. Options stay within one expiry; on an **expiry day** an overnight trade (and a positional one out days before an expiry) is in the **next expiry** - StockMock's "consider next week for STBT", a Settings tick, on by default - priced that day from the next expiry's prices downloaded for the expiry days (Dhan's expiry code 2, checked first to be the contract the history holds the next day; `backend/market_data/next_expiry.py`, `run.py --next-expiry-history`, also in `--dhan-history` and the daily job) and after it from the history; the trade log marks it "next expiry"; crude futures are not held past the near contract's expiry. The trade log shows the exit date and each trade's **% return** on its margin / capital; the month grid switches between ₹ and % (the trades' returns added up), and the year and weekday tables show both. **ETF** and **Stocks** also have **SIP backtest** (a fixed amount every month or year on a chosen date, bought at that day's close - the next trading day's if it is not one - in whole units, the rest kept as cash; optional yearly step-up; invested, value, profit, XIRR, the deepest fall below the money put in, the same money at once, a value-vs-invested chart, year-by-year table, every purchase - `/api/backtest/sip`) and **Monthly & yearly returns** (each calendar month's and year's % change, a Jan..Dec × years heatmap with each month's average and how often it was up, CAGR, best and worst month and year - `/api/backtest/returns`), from the symbol's daily candles (`backend/backtest/investing.py`). **ETF** and **Stocks**: each strategy is **Rule-based** (new ones; `backend/backtest/rules.py`) or **Timed**. **Rule-based** - bought and sold by rules on the symbol's **daily candles** (back to 2010, up to 20 years a run): **buy when** every rule is true at a day's close - the close X% below / above its N-day average (simple or EMA), high or low (a 1-day high is the day's own), or its close N days before (1 = the previous close) - dip buying; 0% = a trend filter such as above the 200-day average, a moving-average cross (a 1-day average is the price itself), RSI(N) below / above a level (Wilder's), a breakout above the previous N days' high (or below their low); **sell when** whichever comes first - a target or stop-loss % from the average buy (the target can be **net**: what the sale brings in, after slippage and the charges, X% above everything paid), a trailing stop % or ₹ below the highest price since buying (optionally starting only once the price is a set % / ₹ above the average buy), N trading days held, or any exit rule (the same kinds); signals fill at that close, the next day's open, or - for a single "X% below the close N days before" rule, known when the day opens - **at the level during the day** (a limit order; at the open when the day opens below it; the rest of that day is then watched); levels fill at their level during the day (at the open when it opened past one; an up day is read open-low-high-close, a down day open-high-low-close); each buy is ₹ (whole shares) or a number of shares, × the row's multiplier; one ETF / stock, or **the best of a list** (rotation, up to 50: each day the symbols whose rules are true and are not held are ranked by the first rule - the deepest dip, the lowest RSI, the biggest breakout or cross - at most N held at once and N new a day); pyramid and reverse pyramid as below; ready-made: **ETF dip** (buy at 1% below the previous close, 3 more buys each 4% below the previous one, sell at 5% net of slippage on the average price paid), buy the dip (20-day average, 6% target), golden cross (50/200), RSI 30 → 70, 20-day breakout, and ETF rotation (12 main ETFs, the one furthest below its 20-day average, 6% target, averaging every 3%). **Charges** (⚙ Settings, on by default): the delivery charges of every buy and sale - brokerage (% of the order, an optional ₹ cap), STT (stocks 0.1% on buys and sales, ETFs 0.001% on sales; gold, silver, liquid and gilt ETFs pay none), stamp duty 0.015% on buys, NSE transaction charge 0.00307%, SEBI ₹10 a crore, GST 18% on brokerage + transaction + SEBI + DP, and the DP charge of each sale (₹12.50 + GST at Dhan, ₹13 at Zerodha) - defaults as Dhan's and Zerodha's charges pages listed them in October 2026, each editable; taken from the P&L, the capital, the money in and out and buy & hold (a position still held pays no sale charges; timed strategies and options take their own segments' charges - see Settings). Results: capital needed (the most in positions at once, at cost), profit, CAGR on that capital and buying & holding the same symbols with it, XIRR on the money in and out, trades and win rate, average trade and days held, max drawdown of the **daily** value (sold trades plus open positions at each close - an averaged position's open losses count), time in the market, a value chart with buy & hold dashed, the averaging card, month / year / symbol tables and a trade log (each buy and the sale on the daily chart; positions open at the end valued at its close, "still held"). **Timed** - the same basket page on one NSE ETF's or stock's own price by the clock (symbol picked from Dhan's instrument list - 400+ ETFs - with a quantity): entry/exit, buy or sell, stop-loss / target / Wait & Trade in % of the price or ₹, Range Breakout on the price, a stock's **trailing stop** per leg ("Below the best price": X % or ₹ below the highest price since the entry - above the lowest for a sell - optionally starting once Y % / ₹ in profit; no stop-loss needed, with one the tighter holds; exits as "Trailing SL" - crude futures too), weekdays (extra legs, re-entry / re-cost / re-execute, journeys and the overall ₹ stop-loss / target - made for options - show only on older strategies that already use them); **Pyramid** and **Reverse pyramid (average)** ticks per leg (also crude futures): every N% or ₹ beyond the best fill in the trade's favour (pyramid) or beyond the worst fill against it (averaging) the leg adds, up to N adds, each add the previous one's size × a factor (1 equal, 0.5 halving, 2 doubling; whole shares), filled at the level (the open when a minute gaps past it) plus the trigger slippage; stop-loss and target are measured from the **average** price, a stop-loss nearer than the next add is reached first, and the capital counts every add; a **Pyramid & reverse pyramid** results card shows how many times it averaged / pyramided (in how many trades, most in one, adds per trade), the shares (lots) that bought, the most held at once, and how many times - in how many trades, how far at most - the price went a step below the first buy (above it for a pyramid); the trade log marks "averaged 3×" and its tooltip shows the first fill, the average and the quantity; results show **capital** (price × quantity) instead of margin; a **chart** card draws the symbol's candles (1 min, 5 min, 15 min, 1 hour or daily, any span, up to a chosen day) from the stored Dhan prices, and a trade-log date opens that day's 5-minute chart with its fills marked (▲ buy, ▼ sell, ✕ exit) - `/api/backtest/candles`; daily views are built from the minutes when no daily candles are stored. Its 1-minute candles are fetched from Dhan the first time a strategy runs (up to the last 5 years, 85-day pieces, kept as `NSE:<SYMBOL>` candles in `market_history.db`, `backend/market_data/equity_history.py`; the run says "Fetching NIFTYBEES's minute prices…"), so it needs the Dhan token; new strategies start at 0.05% slippage. **Crude**: each strategy is **Options** or **Futures** - Futures trades crude futures' own price (the near month: Dhan has no futures minutes before today's contracts - `run.py --crude-futures` found only daily candles from 2022 - so each day is replayed from the crude options' underlying price, one a minute, from Aug 2025, a level counting when a minute's price crosses it; stored futures minutes are used where there are any; 100 barrels a lot, margin estimated at a 12% move, weekdays only); Options is the same basket page for MCX **CRUDEOIL** monthly options - its own baskets, 09:00-23:55, strikes ATM-3..+3 (all Dhan keeps for them), 100 barrels per lot, ±12% margin scan, expiries by MCX's rule - two business days before the futures, which expire one business day before NYMEX WTI's last trading day (3 business days before the 25th, 4 when the 25th is not one), US holidays not business days (September 2026: futures the 21st, options the 17th); the old 19th-based estimate was a day off in 8 of 14 months. **Expiry dates in backtests are the days the stored history rolled to the next expiry** (its ATM straddle closing near nothing and opening 5x+ larger the next morning; `engine.observed_expiries`), the rules filling in where no roll shows and after the last stored day - so Diwali-moved expiries (3 Nov 2021, 20 Oct 2025; SENSEX 31 Oct 2024), SENSEX's last Friday expiry (3 Jan 2025) and the April 2025 NIFTY monthly series (rolled Wednesday the 30th) follow the contracts the prices belong to; weekend and Muhurat sessions are never trading days to expiry. `run.py --expiry-check` lists where the rules and the history's rolls differ (`backend/market_data/expiry_check.py`), trading days from the stored crude days; history from 2022 if Dhan serves expired MCX options (a probe request asks first, and its answer is shown). Options: StockMock-style **baskets** of strategies over many past days. Each account keeps its own baskets (new / rename / remove, notes, **share** as a JSON file and **import** one; on the Options and Crude tabs **Import strategies** / **Export strategies** / **Template** - many strategies at once in an Excel or CSV template, `backend/backtest/template.py` (every column and value: `docs/BACKTEST_TEMPLATE.md`): one row a strategy - name, index, OPTIONS / FUTURES, expiry, entry / exit, INTRADAY / STBT / POSITIONAL (+ ExitDTE / HoldDays), days (MON TUE.. or DTE 0 1..), RBO start / end / on, MTM stop-loss and target (NONE, 5000 POINTS, 80 PERCENT), multiplier, slippage, hedges, MoveSLToCost (the broker template's TrailToCost read as it) - and up to 6 legs (L_n_Side, OptionType, Lot, Strike: ATM / OTM 2 / ITM 1 / ATM +1% / PREMIUM ~100 / STRADDLE WIDTH 0.5 / STRADDLE PREMIUM ~50%, StopLoss, Target, TrailSL: EVERY 10 PERCENT MOVE 5 PERCENT / ON CLOSE, WaitBeforeTrade: 10 PERCENT DOWN, BreakoutOn, Hedge: PREMIUM ~5 / 2.5 PERCENT of the leg's strike, ActionOnSlHit / ActionOnTargetHit: 1 RE_ENTRY / RE_COST / RE_EXECUTE / JOURNEY, Journey in the journey format `M.SL: SELL|PE|ATM|TARGET|STOP_LOSS|WAIT, M.SL.TGT: ...`); the owner's broker template's columns are read too (Portfolio (Strategy Name), OptionChain + StrikeDepth, 09_16_00, Carry_Forward_Days, Range_End_time (RBO), HedgeDepth); each row is checked as the backtest reads it, a file becomes a new basket (1,000 strategies a basket) and a report says per row what was read, left out (a trailing stop-loss, the NEXT or a fixed expiry) or why it could not be used; the **Template** button downloads a .zip: the .xlsx, with an example of every feature, how to fill it and the journey format, and `BACKTEST_TEMPLATE.md`, the full guide; importing that .zip reads the .xlsx inside) and a STRATEGIES list: per row a checkbox, RUN / ✓ ₹ result status, name, time, index and expiry, multiplier (1-50×), slippage %, **Day** (Mon-Fri chips) or **DTE** (4/3/2/1/0 days to expiry chips), edit / copy / delete; a top row whose multiplier, slippage and Day/DTE changes apply at once to every ticked strategy (and are saved). The editor: legs by ATM offset, entry/exit time, per-leg stop-loss / target / Wait & Trade, overall stop-loss / target in ₹ or **as a % of the legs' entry premiums x the lot size** - (CE + PE) x MTM % x lot: NIFTY (200 + 200) x 2% x 65 = ₹520, crude oil x 100, SENSEX x 20; more lots or a multiplier count too; none until a leg has entered - and **Move SL to cost** (StockMock's tick, "trail to cost": when any leg's stop-loss is hit, every other open leg's stop-loss moves to its own entry price from the next minute, tightening only; a leg already past its cost then exits at the next minute's open; its exit is marked "SL at cost"), **Protect The Profits** (StockMock's, options and crude: "+ Protect The Profits" under the overall stop-loss / target - in ₹ on the whole strategy's P&L, **Lock Minimum Profit** - once the profit reaches X everything exits if it falls back to Y -, **Trail Profits** - for every X of profit the profit kept rises by Y - or **Lock & Trail Profits**; the best P&L at each minute's close, checked from the next minute; exits marked "Profit locked" / "Profit trailed"; the template's ProtectProfits column), each leg's **strike rule** - ATM points, ATM %, **closest premium** (≈, ≥ or ≤ a price), **straddle width** (ATM ± a multiple of the ATM straddle) or **% of the straddle premium** (closest, at or above, at or below), chosen among the stored strikes; **after a stop-loss or target**: stop, **re-entry** (same strike, back at the previous entry price), **re-cost** (back at the first entry price), **re-execute** (the entry logic again at the close of the exit minute - a new strike), each up to N times, or a **journey**'s next leg (its own strike rule, SL, target and what follows them, up to 5 legs deep, started at the close of the exit minute); **Trailing stop-loss** per leg (journey legs too; it needs the leg's stop-loss; StockMock's two kinds): **Move by X & Y** - every time the price moves X (% of the entry, or points) in the profit direction the stop-loss moves Y the same way - or **Revise SL on close** - each minute closing better than the entry / the last revised close (lower for a sell, higher for a buy) sets the stop-loss at the leg's SL % / points from that close (sell @100, SL 25% -> 125; close 90 -> 112.5; close 98 -> stays 112.5); it never loosens, a minute is checked against the stop-loss as it stood when it began (the move within it trails it for the next minutes), and a stop-loss hit after trailing exits as "Trailing SL" (what follows a stop-loss still follows); **Associated hedge** (a tick, as StockMock's): each leg - journey legs too - can have a protective option of its type and expiry (lots, BUY or SELL, its own strike rule: ATM points up to ±40; ATM % - of the leg's own strike, -10% to +10%, to the nearest strike: a CE sold at 22700 with +2.5% hedges at 23250, a PE sold at 22600 with -2.5% at 22050; closest premium; straddle width; % of straddle premium) that enters at the same instant as its leg (a time entry's first tick, else the close of the entry's minute - after Wait & Trade, a breakout, a re-entry) and exits when its leg does (its own stop-loss, the exit time, an overall exit); a hedge strike beyond the stored ATM±10 (a ₹5 premium, ATM+5%) is priced by Black-Scholes from the index with the outermost stored strike's implied volatility and marked; its P&L is in the strategy's, it lowers the margin estimate, its orders pay charges, and the results show the **Associated hedge cost** beside Charges paid (the Excel export lists each hedge under its leg and in every trade); **Range Breakout (RBO)** on each leg's **premium** (strike fixed at the range start; enters at that premium's range high or low) or on the **index** (each leg enters at the end of the minute the index broke, at the strike nearest the index then), with optional Wait & Trade - always on the premium: from the premium's range edge (e.g. range high + 10%), or after an index breakout from the premium at the breakout - ready-made strategies. **Timing as StockMock reads it**: a time is its first second - entry at 09:20 is the 09:20 minute's open; the ATM is the strike nearest the index's 09:20:00 level (from the stored index minute candles); Wait & Trade measures from the strike's price then and can fire within the 09:20 minute; stop-loss and target are watched from the entry minute on; fills are at the level (a setting fills at a minute's open past it instead), and every entry - at the entry time, or triggered at a level (W&T, breakout, re-entry) - fills, as StockMock's do, at the price less the slippage for a sell (plus for a buy), SL and target set from that fill, the slippage then counted on the P&L as well (a setting turns it off): StockMock's export of a 5-year NIFTY STBT straddle shows every entry 2 x the slippage from the price and a 30% SL reached at 1.2935 x the price (2,778 legs). A position carried overnight skips the special sessions and halt days left out (next checked on the next regular day). A held strike the stored ATM±10 no longer reaches by the exit (a big move) is priced from the index and its last implied volatility (Black-Scholes) and marked "price estimated" - it kept its last, stale price before. Each options trade records its DTE and CW DTE; the range runs from the first tick of its start time to the first tick of its end time; expiries a holiday moved (stored daily candles show the holiday) count as 0 DTE. **⚙ Settings** (per account): each index's lot size **fixed** or **variable** by date (an editable NSE/BSE lot history), the inbuilt slippage (default 0.5%), **check the overall MTM on candle close only** (off: the minute's high/low is checked too, and the exit is at the level), **fill at the open when a minute opens past a level** (off by default, as StockMock), and **charges** (`backend/backtest/charges.py`; three ticks, all on by default: ETF & stock rule-based, timed ETF / stock and crude futures, options) - each segment's rates as Dhan's and Zerodha's charges pages listed them in October 2026, editable: equity delivery (₹0 brokerage, STT 0.1% each side on stocks / 0.001% on ETF sales, stamp 0.015% on buys, NSE 0.00307%, DP ₹12.50 + GST a sale) for rule-based trades and timed ones held overnight; equity intraday (0.03% or ₹20 an order, STT 0.025% on sales, stamp 0.003%); index options (₹20 an order, STT 0.15% of the premium sold, stamp 0.003%, NSE 0.03553% / BSE 0.0325% of the premium); MCX crude futures (0.03% or ₹20, CTT 0.01% on sales, stamp 0.002%, MCX 0.0021%) and options (₹20, CTT 0.05%, stamp 0.003%, MCX 0.0418%); SEBI ₹10 a crore and GST 18% on brokerage + transaction + SEBI (+ DP) everywhere. Each leg's opening order (and each pyramid add) and its closing order are charged; a trade's P&L is after them, its points before; "Charges paid" in the results, each trade's on hover and in the CSV; today's rates are used for every past day. Dates with quick ranges (1/3/6 months, 1-3 years, each January), an **India VIX** filter, **Run selected** / **Run all**; results for the basket combined and each strategy, **Export as Excel** - a workbook laid out like StockMock's export, made on the server from the run the page holds (`backend/backtest/excel.py`, written without an Excel library by `backend/backtest/xlsx.py`): Basket Strategies (dates, every setting, each strategy's row, the notes, a summary per strategy and for the basket), Basket Result (each day: CW DTE, the basket's and each strategy's P&L), and per strategy "# S-n - Strategy" (its settings in full - legs, strike rules, SL / target / W&T, what follows them; a rule-based one's rules - and its figures by DTE, weekday and year) and "# S-n - Result" (every trade: date, day, DTE, CW DTE, expiry, times, profit after charges, points, charges, margin, best / worst, exit reason, then each leg's side, strike, entry and exit time and price, why it exited and its P&L; a rule-based one's buys and sale) - plus **CSV** and **as PDF** (print). Results: margin required (estimated SPAN-style), overall profit and return on margin, strategies run, average day and month P&L, max drawdown ₹ and MDD % (Investopedia's formula: (trough value − peak value) ÷ peak value of the account - the margin or capital plus the P&L so far), drawdown and recovery days, expectancy, return-to-MDD, max winning / losing streak, profit factor, slippage paid, equity curve, month grid, year and weekday tables, trade log; runs as a background job with progress - `backend/backtest/` (`engine.py`, `baskets.py`), `/api/backtest/...`, tables `backtest_baskets` (with `kind`: options, crude, etf or stocks, migration 23) and `backtest_settings`, migration 22 |
| **Stock Analysis** | Type a stock (NSE symbol or name; suggestions include close spellings - "relaince" offers RELIANCE - and a stock not found gets "Did you mean") and press **Analyse**: the company, sector, F&O; price and day's change; returns over 1 week, 1/3/6 months, 1/3/5 years; 52-week high/low and distance from the high; trend vs the 50/200-day averages; RSI; yearly volatility; the year's worst fall; volume (20 days vs the year); dividend yield (dividends with an ex-date in the last year); a 1Y/5Y chart with the averages; an **AI outlook** (positive / mixed / negative / too little, with why, risks, what to watch - from the data shown, never a buy/sell call or target; Gemini with `GEMINI_API_KEY` (free; Claude first only with `ai.provider: claude` - `backend/ai/llm.py`); one answer per stock per day in `stock_ai_views`, migration 24; without a key a plain reading of the same figures, saying so); an **Analyst report** (`backend/analysis/research.py`, `POST /api/stock-analysis/{symbol}/research`, a background job): a seasoned analyst's blunt verdict - fundamentals, management DNA, valuation reality, technical structure (phase, support / resistance, volume), three risks, **Buy / Hold / Avoid** with conviction out of 10, the price at which it gets interesting and one line - by Gemini (`ai.gemini_report_models`: Flash, else Flash-Lite when Flash is busy - Pro is not in the free tier; Claude Opus 5.5 - high effort, a JSON schema, refusal fallbacks on - only with `ai.provider: claude`) - or, with two or more AI keys set, by a **team of free AIs** (Gemini - Flash, and Flash-Lite as a member of its own on the same key, `ai.gemini_lite_member` - Groq `GROQ_API_KEY`, OpenRouter's free models `OPENROUTER_API_KEY`, optionally Cohere's free trial key `COHERE_API_KEY`; `backend/ai/workers.py` asks the last three in OpenAI's shape and reads their refusals; `backend/analysis/research_team.py`; `ai.team_mode` auto / always / never, `ai.workers`, `ai.team`): each attached document read on its own (Gemini takes a PDF as it is, the others its text from pypdf, as many pages as fit), then fundamentals, management, valuation and the chart at once - one part per AI while there are enough (`ai.team` says who is first for which), each given only its share of the brief, trimmed (fewer years, candles, headlines) to fit the AI's free request size - then the risks and verdict from the four parts; a part whose AI does not answer goes to the next; the report shows who wrote each part and each document's reading (kind, period, tone, guidance, numbers, promises against delivery, red flags, short quotes); `run.py --ai-check` tries each key - from a brief worked out here (yearly / quarterly statements, growth, margins, cash from operations against profit, debt, ROE, warning-sign screens, P/E and EV/EBITDA at each year end, sector peers' ratios, the chart's averages, RSI, up / down-day volume, swing support and resistance, weekly candles, **today live** - the quote and today's 1-minute prices from Upstox: VWAP, the day's high and low and when, the last hour, volume against a normal day, 15-minute candles, and today's candle so far added to the chart - 90 days of filings, news, brokers' calls) and the PDFs or text the person attaches (annual report, MD&A, concall transcripts - up to 10, 50 MB together); kept in `stock_research` (migration 27) with what it read and about what it cost; `ai.reports_per_day` (20) caps them; an AI's opinion, labelled not advice. **⬇ Download PDF** opens the whole analysis on its own page in the dashboard's colours (vector charts, figures, outlook, report, statements, news; buttons left out) and the browser's "Save as PDF" saves it as "<SYMBOL> stock analysis <date>.pdf"; the last 7 days' news (status, tone, sources), the last 30 days' filings, corporate actions and brokers' calls. Prices are the stock's daily candles from Dhan, or Upstox without it (fetched the first time, back to 2010, then kept fresh), else NSE end-of-day quotes already stored. **About the company**: what it does (the Wikipedia summary, CC BY-SA 4.0, credited), industry, founded, headquarters, employees, chief executive, chair, management, founders, owners and website (Wikidata, found by ISIN; kept 30 days); annual reports via the company's website. **Key ratios, shareholding (promoters, FII, DII, mutual funds, public by quarter), quarterly results and the yearly P&L, balance sheet and cash flow** from the **BharatStock API** (companies' statutory filings, licensed; `BHARATSTOCK_API_KEY` in `.env`, free 50 requests a day; kept 1-7 days in `company_data`, migration 25; credited "Data via BharatStock API") - never from NSE's website or Screener, whose terms forbid it (`backend/analysis/stock.py`, `company.py`, `stock_ai.py`, `/api/stock-analysis/...`) |
| **ETFs** | Every NSE ETF (Dhan's instrument list, with ISINs) against its NAV - from **AMFI's public NAV file** (`backend/market_data/amfi_nav.py`; robots.txt allows it, its terms allow personal non-commercial use and forbid storing a significant portion of the site, so only the ETFs' rows are kept, `etf_navs`, migration 28, `etf.nav_keep_days` 400; read by the job `etf_daily_update` and when the NAVs are a trading day behind). **Screener**: price, NAV, premium / discount (now - against today's NAV estimated from the last NAV and the move today of what it follows: NIFTY 50, SENSEX, BANK NIFTY, FIN NIFTY, MIDCAP SELECT, MCX gold / silver; else at the last close), 1M / 3M / 1Y returns, momentum (average of 3M, 6M, 1Y), distance from the 52-week high, traded value a day; filters by kind (Gold, Silver, Liquid, Debt, International, Nifty 50 / Sensex, Bank & financial, IT & tech, Factor / strategy, Sector & theme, Mid & small cap, Broad market - from the names, `backend/analysis/etf.py`), liquid only (`etf.liquid_crore`), with a NAV; rank by discount, premium, momentum, nearness to the high, traded value, returns; **Fetch their prices** fetches the daily candles of the ETFs without any (a background job, `POST /api/etf/fetch-prices`). **Analysis** (`GET /api/etf/{symbol}`): NAV, premium now and at the last close, its usual premium (the days kept), the premium's history, returns, chart, tracking against its index's stored candles (NIFTY 50, NIFTY BANK, SENSEX: a year's difference and tracking error, from NAVs once 60 are kept, else prices), liquidity (traded value, volume, today against a usual day, bid-ask spread from the order book), the most traded of its kind, and an **AI report** (premium, tracking, liquidity, trend, a better ETF of its kind, risks, Accumulate / Hold / Avoid; the first AI with a key, `etf_reports`, `etf.reports_per_day`). **Alerts**: price alerts' "ETF: discount / premium to NAV ≥ %" (Telegram; the message says how the NAV was estimated) |
| **Pre-Market** | The morning report: the exact window, coverage (COMPLETE or INCOMPLETE with the list of gaps), your Hot Stocks pinned on top, **Nifty 500 stocks** (every member with news in the window, a stock under two sectors once, most important first; 30 shown, 3 items each), then sector → stock → news (Nifty 500 stocks highlighted), key risks, market context, rumours kept separate. Markdown and India Daybook downloads - the Markdown has a **NIFTY 500 STOCKS** block after HOT STOCKS (every member with news, not capped; added when the report is built and refreshed when it is opened, so older reports have it too) and marks each Nifty 500 stock in its sector listing `Nifty 500`; the India Daybook ends a Nifty 500 stock's line with `[Nifty 500]` and counts them in its summary (`Nifty 500: N`), a stored Daybook too |
| **News Feed → Corporate Actions** (sub-tab) | Exchange schedules grouped into M&A, split, bonus, dividend, buyback, rights, preferential, QIP, fund raising — with ex-date and record date - a Nifty 500 stock highlighted (a violet **Nifty 500** tag by its symbol, its row tinted; a line above says how many) |
| **News Feed → Big Orders / Business Events** (sub-tab) | Orders, contracts, government orders, projects, expansion, capex, partnerships - a Nifty 500 stock highlighted (a violet **Nifty 500** tag by its symbol, its row tinted; a line above says how many) |
| **News Feed → Official Announcements** (sub-tab) | NSE, BSE, company, SEBI and RBI filings with the exchange's own times and links; clarifications; receipt → dissemination gaps - a Nifty 500 stock highlighted (a violet **Nifty 500** tag by its symbol, its row tinted; a line above says how many) - a filing by the stock it was linked to, or the NSE symbol / ISIN the exchange stated |
| **News Feed → Unofficial / Rumours** (sub-tab) | Only unconfirmed items, newest first, never mixed with confirmed ones - a Nifty 500 stock highlighted (a violet **Nifty 500** tag by its symbol, its row tinted; a line above says how many) |
| **History** | Search past events and how the stock moved afterwards; statistics per event type; backtests; calibration of the ranking |
| **Hot Stocks** | **My Hot Stocks**: *your own* private watchlist: add by symbol, name, ISIN or BSE code; last close, change, 30-session chart; CSV import/export; whether your Telegram alerts are on; 🔔 sets a price alert. **Price alerts**: *your own* levels for a stock or ETF, an index (NIFTY, BANKNIFTY, SENSEX...) or an MCX commodity (CRUDEOIL, GOLD...) - rises to, falls to, up or down N% today; once (then it switches itself off) or once a day; an optional note. The list shows the live price, today's move, how far to go, and when each was sent. The server checks them against Dhan's live prices every 15 seconds while that market is open (NSE 09:15-15:30 on trading days; MCX 09:00-23:55 on weekdays, only from 17:00 on most exchange holidays and not at all on Republic Day, Good Friday, Independence Day, Gandhi Jayanti and Christmas) and messages your connected Telegram chat; a level already reached is refused (`backend/alerts/prices.py`, table `price_alerts`, migration 26). Also opened from the 🔔 in Stock Analysis. **Upgrades & Downgrades**: brokers' calls (rating, target, upside vs last NSE close) read from news headlines - Moneycontrol's "Buy X; target of Rs Y: Broker", "Broker initiates coverage on X with Buy", "Broker upgrades/downgrades X to …" and similar (`backend/brokers/`, table `broker_calls`, migration 21) - each linked to its article; filters All / Buy / Sell-Reduce / Upgrades / Downgrades / New coverage / Highest upside, period 1W-1Y, broker and search; sentiment bars and most-researched stocks. Not from Trendlyne: its terms forbid copying its data into another database, so brokers' PDFs are not collected |
| **Accounts** | Master account only: every account, when it joined and last signed in, how many Hot Stocks it has (never which), Reset password, Block |
| **System** | Database, every source and whether it works, scheduled jobs, the exact pre-market window for any date, per-source coverage |
| *Live Market* | Shown only while a Dhan or Upstox token is in `.env` (live prices) |
| *Stock Movers* | Shown only while a Dhan or Upstox token is in `.env` (the "+7% in 1–2 hours" alert; also each step of the day's move from the previous close - 5, 7, 10, 15, 20%, `movement_alerts.day_move_steps` - once a step a day, the next step even inside the cooldown, dated from the day's low (high for a fall); a volatility alert needs a real move behind it too, `volatility_expansion.min_move_pct`, 1%) |
| *Why Is This Stock Moving?* | Shown only while a Dhan or Upstox token is in `.env`. Each investigation is the move when its alert fired ("Move (then)"); **Now** is the stock's change from the previous close, live (Dhan, else Upstox). The search box searches every investigation, not only those shown. **Investigate now** (an NSE symbol) runs one from the live price, dated from the minute of the day's low (high for a fall; Upstox 1-minute prices, else the open), and opens its report. "Market-wide" counts only other stocks' price moves the same way (25 needed), not volume or volatility alerts |

Other parts of the page:

- **Ticker tape** under the top bar: NIFTY 50 closes; click one to open it.
- **Top-right**: collecting / not collecting pill, dark-light button, Refresh,
  and your **account menu** (your name → Telegram alerts, change password,
  sign out; for the master: Accounts).
- **Help assistant**: **double-click the brain logo** (double-tap on a phone).
  It answers "how do I…" questions about the dashboard from a built-in guide,
  or through Google Gemini when `GEMINI_API_KEY` is set. It never sees news,
  prices or accounts.
- The page refreshes itself every 15 seconds while open, and not at all while
  in a background tab.

---

## 5. Accounts and privacy

- **Sign-in page**: username + password. **Create an account**: username
  (letters and numbers, 3–20, unique regardless of case) and password (8+
  characters). No email, no phone.
- **Master account** = the owner: username **`admin`**
  (`accounts.master_username`), password set on the server with
  `run.py --set-password`. On the PC running the dashboard nobody signs in —
  that PC *is* the master.
- **Hot Stocks are private**: each account has its own list. Nobody else sees
  it, including the master. The Pre-Market report is built once for everyone,
  covering every watched stock, but each person's copy pins only their own.
- **Forgotten password**: there is no email, so only the master can reset it
  (Accounts tab → Reset password → tell them the new one). Anyone can change
  their own from the account menu. A reset or a block signs that one person out.
- **Limits** (`config.yaml`, `accounts:`): `allow_signup` (turn off to stop new
  accounts), `max_users: 500`, `signups_per_hour: 3` per connection,
  `min_password_length: 8`. 5 wrong passwords in 15 minutes locks that
  connection out for a while. A wrong username answers exactly like a wrong
  password.
- **Telegram alerts** (per person): account menu → Telegram alerts →
  Connect opens the bot with a one-time code (single use, 15 minutes); press
  Start and that chat is connected - no phone number. About once a minute each
  person gets the new events for *their own* Hot Stocks: official filings and
  confirmations and news reports by default; unconfirmed items only if they
  switch them on, and then in their own message marked "not verified".
  Routine compliance filings are left out; nothing older than 12 hours, from
  before they connected, or from before they added the stock is sent; a
  report later confirmed or denied is sent once more as an update. In
  Telegram: `/stop` pauses, `/link` gives the current dashboard link,
  `/alerts` lists your switched-on price alerts, `/status` shows what is
  connected. A chat that blocks the bot is paused (its price alerts wait).
  A stock in the Nifty 500 is tagged **🟣 Nifty 500** after its name in a
  news alert, a price alert and the `/alerts` list (never an index or a
  commodity); a movement alert's title ends `[Nifty 500]`.
- **Price alerts** (per person, private): Hot Stocks → Price alerts, or the
  🔔 on a Hot Stock or in Stock Analysis. They reach you only through your
  connected Telegram; pausing Telegram alerts pauses them too. At most 50
  switched on and 200 kept per person (`config.yaml`, `price_alerts:`).
- **How it is stored**: passwords only as salted PBKDF2-SHA256 hashes
  (600,000 rounds). Session cookies are HttpOnly, SameSite=Lax, 30 days, signed
  with a server secret *and* the account's own key. Setting a new master
  password signs every account out.

---

## 6. The rules it never breaks

These come from the specification and were enforced throughout. Keep them if
you rebuild or extend it.

1. **Never invent data.** No made-up timestamps, prices, values or reasons. A
   time that is not known is shown as unknown ("time not published").
2. **Exact timestamps**, shown only as precisely as they are known (a date-only
   item never shows a clock time). All times stored in UTC, shown in IST.
3. **Rumours are never mixed with confirmed news.** Statuses: CONFIRMED
   (official source), REPORTED (credible outlet), UNCONFIRMED, RUMOUR, DENIED.
   Only an official source can make something CONFIRMED.
4. **Gaps are shown, never hidden.** Each source's coverage of the overnight
   window is measured; a report with a gap says INCOMPLETE and lists it.
5. **Nothing is deleted.** Filtered articles are kept with the reason;
   removed Hot Stocks keep their row; status changes are append-only.
6. **Evidence-based wording.** "Why is it moving?" never claims news *caused*
   a move — only what came first and how strongly the evidence points.
7. **No bypassing.** robots.txt, rate limits and terms of service are
   respected. CAPTCHAs, logins, paywalls and anti-bot blocks are never worked
   around — a blocked source is marked unavailable instead (for example Truth
   Social).
8. **Never ask for passwords** (broker, NSE/BSE, email, social). Only API keys
   and tokens the user gets themselves, kept in `.env`.
9. **Free first.** No paid API is required. Local AI (Ollama) is optional and
   off by default; the Gemini assistant is optional and free-tier.

---

## 7. Where the data comes from

All sources are listed in `config/sources.yaml`, in groups:

| Group | Sources | Notes |
| --- | --- | --- |
| `exchange` | NSE announcements (JSON API + RSS mirror), NSE corporate actions (+ RSS), BSE announcements, BSE notices, BSE corporate actions | BSE corporate actions has no adapter (its page needs a browser) |
| `regulator` | SEBI RSS, RBI RSS (x2) | Official → CONFIRMED |
| `news` | Economic Times (x2), Business Standard (x2), Mint (x2), BusinessLine, Moneycontrol (x2 RSS + news sitemap), Financial Express news sitemap | Credible → REPORTED |
| `company` | Screener.in, per company | Readable filing summaries; day-precision dates |
| `reference` | NSE equity list, SME list, F&O list, index lists (NIFTY 50 / Next 50 / 500 / Smallcap 250 / Microcap 250 / Total Market) | The ISIN security master and sectors. Not news; left out of coverage |
| `global` | CNBC (x4), BBC, Guardian, Economic Times (x2), Business Standard, Mint, BusinessLine (x2), White House (x2), US Federal Reserve (x2) | Global News tab only; never become events |

Market data: NSE's end-of-day file (free). Live prices: a broker API (not set
up). Tried and not usable: PIB's RSS (Hindi only, no dates), Truth Social (403
to automated readers), X/Twitter (needs login or paid API), MarketWatch
(refused automated access), Yahoo Finance and Moneycontrol's world/economy
feeds (days out of date), free live-quote APIs (all refuse automated access).

To add a news source: add an entry to `config/sources.yaml`, then run
`python run.py --check-sources --source <name>` (README §10).

---

## 8. The daily schedule

All times IST. "Trading days" follow `config/holidays.yaml`.

| Job | When | What |
| --- | --- | --- |
| `startup_catchup` | At start | Collect every source as far back into the window as it allows |
| `startup_event_reactions` | At start | Measure price reactions so History is not empty |
| `heartbeat` | Every 5 min | Liveness and source health |
| `overnight_processing` | 07:00 | Start processing the overnight window |
| `overnight_news` | 07:30 | Collect and process overnight news |
| `refresh_security_master` | 07:45 | Re-read NSE's equity, SME, index and F&O lists |
| `refresh_announcements` | 08:00 | Refresh official filings |
| `build_event_map` | 08:15 | Sector → stock → event map |
| `generate_premarket_report` | **08:25** | The Pre-Market report and India Daybook (08:30 is the hard cut-off) |
| `live_collection` | Every 2 min, market hours | News and filings during the session |
| `movement_scan` | Every 30 s, market hours | Uses live Dhan prices; without them each tick says it cannot see intraday moves |
| `after_market_collection` | Every 15 min | Keeps collecting after 15:00 so the overnight window is covered |
| `option_chain_snapshot` | Every 5 min, market hours | Only with a Dhan or Upstox token: the full option chain of NIFTY, BANK NIFTY, SENSEX (nearest expiry) into `market_history.db` (`chain_snapshots`) |
| `crude_chain_snapshot` | Every 5 min, MCX hours (09:00-23:30, weekdays) | Only with a Dhan or Upstox token (from Upstox: prices, OI and IV, no Greeks): crude oil's full option chain (every strike, not only ATM±3) - history for later |
| `breeze_backfill` | Every 30 min | Only with ICICI Breeze keys and today's session key in `.env`: more of NIFTY's past option days at 1 second (`backtest.breeze_seconds`, newest first), at most 25 minutes a run, until today's 4,500 Breeze requests are used; `run.py --breeze-status` |
| `dhan_history_topup` | 16:05 | Only with a Dhan token: the day's minute option prices (NIFTY, SENSEX, crude) and index candles (as `run.py --dhan-history`); the main ETFs' and every backtested stock's daily and 1-minute candles; crude futures' minutes if `run.py --crude-futures` found a way |
| `load_daily_market_stats` | 19:00 | NSE's end-of-day file |
| `etf_daily_update` | 22:40 | The ETFs' NAVs from AMFI's file (only the ETFs' rows kept) and every ETF with prices stored brought up to date |
| `compute_event_reactions` | 19:30 | How each stock moved after its news |
| `local_ai_review` | Every 30 min | Only if local AI is switched on (it is off) |
| `raw_payload_cleanup` | 23:30 | Deletes raw downloads older than 30 days |

---

## 9. The code, folder by folder

```text
News/  (repository root)
├── run.py                   the one entry point (dashboard, collector, all commands)
├── requirements.txt         Python packages
├── config/
│   ├── config.yaml          every setting (see §11)
│   ├── sources.yaml         every data source
│   └── holidays.yaml        NSE trading holidays and special sessions
├── backend/
│   ├── api/                 FastAPI app, login/sign-up pages, sessions, routes/
│   │   └── routes/          one file per dashboard area (news, global_news,
│   │                        official, premarket, market, analysis, securities,
│   │                        watchlist, history, investigations, accounts,
│   │                        assistant, ai, sections, system)
│   ├── sources/             source adapters: news/ (RSS, sitemap), nse/, bse/,
│   │                        regulator/, company/, registry, polite HTTP client
│   ├── collection/          the pipeline and window coverage
│   ├── filtering/           relevance filter (Indian scope and global scope)
│   ├── categorization/      deterministic keyword classifier
│   ├── normalization/       timestamps, money values, headline text
│   ├── extraction/          article metadata and body extraction
│   ├── deduplication/       similarity backends and event clustering
│   ├── entities/            security master (ISIN), resolver, linker, Nifty 500 members (nifty500.py)
│   ├── event_engine/        confirmation-status engine
│   ├── ranking/             importance score
│   ├── premarket/           the report, its service, each reader's copy (personal.py)
│   ├── rendering/           Markdown report and India Daybook
│   ├── global_news/         Global News sub-tab rules (topics.py)
│   ├── market_data/         providers (Dhan live, NSE end-of-day), dhan_client.py
│   │                        (market-data-only Dhan API), live.py (GIFT Nifty, VIX,
│   │                        quotes cache), dhan_history.py + history_store.py
│   ├── options/             strategy.py (payoff maths), chain.py (live chain, OI
│   │                        analysis), simulator.py (past chains, replay)
│   ├── movement_scanner/    the live movement scan (paused)
│   ├── investigation/       "why is this stock moving?"
│   ├── history/             reactions, statistics, backtests
│   ├── alerts/              alert channels; personal Telegram alerts (personal.py,
│   │                        telegram_bot.py); price alerts (prices.py)
│   ├── watchlist/           Hot Stocks helpers
│   ├── assistant/           the help assistant's guide (guide.py)
│   ├── local_ai/            optional Ollama tasks and guards
│   ├── scheduler/           APScheduler wrapper and job handlers
│   ├── market_calendar/     trading calendar and the pre-market window
│   ├── database/            SQLite backend, schema.sql, migrations, repositories/
│   ├── config/              settings models and loading (.env + YAML)
│   ├── models/              shared enums
│   └── utils/               logging, time helpers
├── frontend/static/         the website: index.html, css/styles.css,
│                            js/app.js (all tabs), js/charts.js, img/ (logo)
├── deploy/windows/
│   ├── install.ps1 / uninstall.ps1 / update.ps1   (server WITH admin rights)
│   └── user/setup.ps1, keeper.ps1, remove.ps1       (server WITHOUT admin — the live setup)
├── tests/                   1274 automated tests (pytest)
└── docs/                    this guide, COMMANDS.txt, the original spec, BACKTEST_TEMPLATE.md
```

Stack: Python 3.12+ (developed on 3.14), FastAPI + Uvicorn, SQLite (WAL),
APScheduler, httpx, feedparser, BeautifulSoup/lxml, rapidfuzz + scikit-learn
(similarity), pandas. The website is plain HTML/CSS/JavaScript with its own
SVG charts — no build step, no framework.

---

## 10. The database and the data folder

SQLite file `data/stock_intelligence.db`, with forward-only migrations
(currently **26**; `backend/database/migrations.py`). Main tables:

| Area | Tables |
| --- | --- |
| Sources | `sources`, `source_fetch_log`, `source_coverage` |
| Securities | `securities` (ISIN-keyed), `security_aliases`, `symbol_history`, `sectors`, `categories` |
| News | `articles`, `events`, `article_events`, `event_securities`, `event_sectors`, `status_history`, `entities`, `article_entities` |
| Official record | `announcements`, `corporate_actions` |
| Market | `daily_quotes`, `market_ticks`, `market_bars`, `movement_alerts`, `investigations`, `investigation_events`, `event_reactions` |
| People | `users`, `watchlist` (each row has `user_id`), `alerts_sent`, `telegram_links`, `telegram_link_codes`, `personal_alerts_sent`, `price_alerts`, `backtest_baskets`, `backtest_settings` (both per `user_id`) |
| Brokers | `broker_calls` (Upgrades & Downgrades) |
| AI | `stock_ai_views` (Stock Analysis outlooks, one per stock per day) |
| Companies | `company_data` (profile, ratios, statements, shareholding per stock, with when fetched) |
| Reports | `pre_market_reports` (append-only) |
| Other | `jobs`, `review_queue`, `settings`, `ai_decisions`, `event_ai_text`, `schema_migrations` |

A second file, `data/market_history.db`, holds Dhan history: `candles`
(index daily and 1-minute OHLC), `option_days` (one compressed row per
underlying, expiry series, strike offset ATM-10..+10, call/put and day - the
minute arrays of price, IV, OI, volume, strike and spot) and `fetch_log` (which
download pieces are done, so `--dhan-history` resumes), plus `chain_snapshots`
(the full live option chain every 5 minutes in market hours, while a Dhan token
is set - every strike, unlike the history's ATM-10..+10). By default it holds
NIFTY options (weekly and monthly) from 2021, SENSEX weekly options from 2023,
index daily candles from 2010 and 1-minute index candles from 2021 (Dhan keeps
about 5 years, so the oldest months may not exist).

Downloaded on the server on 1 Oct 2026 (1.5 GB, no failures, nothing refused
as too old):

| Series | From | Trading days | Notes |
| --- | --- | --- | --- |
| NIFTY options, nearest weekly expiry | 30 Dec 2020 | 1,428 | ~375 minutes a day, every strike ATM-10..+10, CE and PE |
| NIFTY options, nearest monthly expiry | 30 Dec 2020 | 1,428 | same |
| SENSEX options, nearest weekly expiry | 15 May 2023 | 842 | the day BSE relaunched SENSEX derivatives - nothing older exists |
| Index daily candles: NIFTY, BANKNIFTY, SENSEX, INDIA VIX | 4 Jan 2010 | ~4,150 each | |
| NIFTY 1-minute candles | 7 Dec 2020 | | 09:00-16:00 (~420 a day) |
| BANKNIFTY, SENSEX, INDIA VIX 1-minute candles | 4 Aug 2021 | | Dhan has nothing older for these |

Running `--dhan-history` again only fetches what is new since the last run.

The `data` folder:

| Path | What | Safe to delete? |
| --- | --- | --- |
| `stock_intelligence.db` (+ `-wal`, `-shm`) | The database: all news, events, accounts, Hot Stocks | Only to start from zero (loses accounts too) |
| `.dashboard_auth.json` | Master password hash + session secret | Deleting it removes the master password; set it again with `--set-password` |
| `raw/` | Raw downloaded pages and feeds, for auditing | Yes — auto-deleted after 30 days on the server |
| `reports/` | Pre-Market reports as files | Yes (they are also in the database) |
| `backups/` | Database copy taken before each update | Yes, but it is your undo for a bad update |
| `logs/` | App logs, `keeper.log`, `deploy.log`, `update-last-check.txt`, `public-link.txt` | Yes (the keeper recreates them) |
| `stock_intelligence.db.pid` | Which process is running | Only when nothing is running |
| `market_history.db` | Dhan history for the simulator and charts | Yes, but it cannot be downloaded again without a Dhan plan |
| `dhan/instruments.json` | Dhan's stock and index codes, refreshed daily | Yes (downloaded again) |

---

## 11. Settings: config.yaml and .env

`config/config.yaml` (in GitHub) — sections: `app`, `database`, `logging`,
`market`, `movement_alerts`, `hot_stocks`, `ranking`, `alerts`, `collection`,
`market_data`, `deduplication`, `local_ai`, `scheduler` (all jobs), `history`,
`dashboard` (default tab, refresh, **paused_sections**), `accounts`,
`telegram_alerts`, `price_alerts`, `assistant`, `reports`, `collector_mode`.

`.env` (never in GitHub; one per computer) — optional keys: `GEMINI_API_KEY`,
`DHAN_CLIENT_ID`, `DHAN_ACCESS_TOKEN` (24-hour token, re-read on every use),
`UPSTOX_ANALYTICS_TOKEN` (a year, read-only, re-read on every use),
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `BROKER_NAME`, `BROKER_API_KEY`,
`BROKER_API_SECRET`, `BROKER_ACCESS_TOKEN`, `SMTP_*`. Template: `.env.example`.

**Any config value can be overridden per computer** in `.env` with
`STOCK_INTEL__SECTION__KEY=value`. The server uses this for its own settings
(set by setup.ps1):

```text
STOCK_INTEL__APP__HOST=127.0.0.1
STOCK_INTEL__APP__PORT=8000
STOCK_INTEL__APP__REMOTE_ACCESS=false
STOCK_INTEL__APP__REQUIRE_LOGIN_ON_THIS_MACHINE=true
STOCK_INTEL__APP__OPEN_BROWSER=false
```

and the PC uses `STOCK_INTEL__SCHEDULER__ENABLED=false` so it never collects.

---

## 12. How it runs on the server

The server is a friend's Windows computer where the `User4` account has **no
administrator rights** (the owner lost the admin password). Oracle Cloud was
ruled out (needs a credit card). So everything runs inside `User4`'s own
Windows session:

1. **Keeper** (`deploy\windows\user\keeper.ps1`), started from the Startup
   folder when `User4` logs in. Every 20 seconds it checks the dashboard
   answers on `http://127.0.0.1:8000/healthz` and starts it if not (patient
   with a busy one: up to 20 minutes).
2. **Cloudflare quick tunnel** (`cloudflared.exe`): gives the free public
   link. The keeper starts it, reads the new link, writes it to
   `data\logs\public-link.txt` and sends it to the Telegram bot until
   delivered. If the link stops working for 15 minutes, it restarts the tunnel
   (new link, sent again).
3. **Auto-update**: every 5 minutes the keeper runs
   `deploy\windows\update.ps1 -UserMode`. If GitHub `main` has a new commit,
   it tests the new version in a separate folder (all tests must pass), backs
   up the database, switches, restarts and waits for `/healthz`. If the new
   version does not start within 3 minutes it **rolls back** automatically.
   Results: `data\logs\deploy.log` and `data\logs\update-last-check.txt`.

4. **Disk space**: every 30 minutes the keeper checks the project's drive;
   below 2 GB free it writes it to `keeper.log` and tells you on Telegram,
   once (again only after it recovered to 3 GB) — a full drive silently
   stops the dashboard saving news, which is what happened on 1 Oct 2026
   when C: filled up. Temporary files of everything the keeper starts
   (updates, tests, pip) go to `data\tmp` in the project folder, not to C:.
   `deploy\windows\user\move.ps1` moves the whole system to another
   folder or drive (COMMANDS.txt I5).

5. **Personal Telegram alerts**: the dashboard itself reads messages to the
   bot (long polling, not a scheduled job) and sends each connected person
   their alerts. It starts only once the owner's chat (`TELEGRAM_CHAT_ID`) is
   known, because until then the keeper reads the bot's messages to find
   that chat. Only one copy may read a bot: the PC never does (its scheduler
   is off). **Price alerts** run on their own loop beside it (every 15
   seconds while a market is open, only with a Dhan or Upstox token), sending only.

Important behaviour:

- **Close Remote Desktop with the X — never "Sign out".** Signing out stops
  everything until you log in again. After the server restarts, log in once
  with Remote Desktop; the keeper starts by itself.
- The link changes whenever the tunnel restarts. The new one always arrives
  in Telegram.
- If the server's files are edited by hand, updates stop (changes belong in
  GitHub).

---

## 13. How a change reaches the live site

```text
 PC: edit code in D:\User\Downloads\News
   → run the tests (all must pass)
   → git commit → git push origin main
        │
        ▼
 GitHub sannnjeet/stock-intelligence (main)
        │  (within 5 minutes)
        ▼
 Server keeper → update.ps1 → tests again on the server → backup DB
   → switch → restart → check → (roll back if broken)
```

Check it on the server with `Get-Content data\logs\update-last-check.txt`
("running <commit>").

Pushing from the PC: Git's sign-in prompt does not appear inside the AI's
shell, so if a push asks for credentials, push from your own terminal
(`git push origin main`). The `gh` tool is signed in as `sannnjeet` and can
open pull requests.

---

## 14. What was built, and when

The build followed the specification (`docs/original-spec.md`) **one phase at
a time**, with a stop for review after each phase:

| Phase | Delivered |
| --- | --- |
| 1 | Foundation: config, database, trading calendar, pre-market window, source registry, dashboard shell |
| 2 | News collection: RSS and sitemap adapters, timestamps, relevance filter, classification, event clustering, coverage |
| 3 | The official record: NSE/BSE announcements and corporate actions, SEBI/RBI, clarifications, rumours tab |
| 4 | Entity layer: ISIN security master, sectors, resolver/linker, Hot Stocks, corporate actions and business events tabs |
| 5 | Pre-market engine: report, Hot Stocks block, India Daybook, coverage report |
| 6 | Market engine: market data providers, movement detection, circuits, alerts |
| 7 | "Why is this stock moving?" investigations |
| 8 | Full dashboard with all sections |
| 9 | Historical analytics: reactions, similar events, backtests, calibration |
| 10 | Optional local AI (Ollama), off by default, with deterministic guards |

All 10 phases were complete by **27 Sep 2026**. After that, from user testing
(Git history):

| Date | Change |
| --- | --- |
| 29 Sep | Git repository and GitHub (`c8f8cdf`); setup for computers without admin rights — keeper, tunnel, Telegram (`b037406`, `9fbfc7c`) |
| 30 Sep | Heavy jobs moved off the event loop (dashboard froze during collection) and keeper patience (`3955a4e`, `2cc15e7`); database index that made entity linking take seconds instead of 13 minutes — migration 18 (`a299578`) |
| 30 Sep | **Dashboard redesign**: trading-terminal look, dark/light, Market tab, charts, stock view, search and filters on every tab (`e953d8a`) |
| 30 Sep | Keeper finds the Telegram chat itself (`b2b35e4`); Rumours show the newest items (`fc2ca46`) |
| 30 Sep | Full headlines with source links, Gemini help assistant, brain logo, gap list on Pre-Market (`52dc154`, PR #1); reference lists no longer make the report INCOMPLETE (`a7a5a3a`) |
| 30 Sep | **Global News tab** with News / Gov News / Trump / Rumours (`1076460`) |
| 30 Sep | **Personal accounts**, private Hot Stocks, Accounts tab, assistant moved to the logo, live-price tabs paused — migration 19 (`c8830b9`) |
| 30 Sep | Docs: this guide, COMMANDS.txt, the original spec in the repo (`b004ea8`) |
| 30 Sep | **Personal Telegram alerts** for each person's Hot Stocks — migration 20 (`156c4e2`) |
| 30 Sep | The page no longer jumps back to the tab bar on every refresh (`1da9f9b`) |
| 1 Oct | **Dhan** (market data only), GIFT Nifty + India VIX strip, Market sub-tabs: Top Gainers, Watchlist, **Option Chain**, **Strategy Builder**, **Simulator**; history download into `market_history.db`; live tabs return while a Dhan token is set |
| 1 Oct | Server moved from C: (full) to `D:\StockIntelligence` with `move.ps1`; low-disk warning on Telegram; Dhan history complete (1.5 GB) |
| 1 Oct | **Market → Analysis** from stored history (`backend/analysis/`, `/api/analysis/...`) |
| 1 Oct | Daily Dhan storage (16:05 top-up, option chain every 5 min), Strategy Builder index/expiry and editable strikes, chain table alignment (`8adbb57`) |
| 1 Oct | **Commodities** tab (`backend/commodities/`, `/api/commodities/...`); the assistant's guide covers the Market sub-tabs and Commodities (`e38c132`) |
| 1 Oct | **Hot Stocks → Upgrades & Downgrades** (brokers' calls from headlines) - migration 21; the assistant knows it (`2dbac5b`) |
| 1 Oct | **Backtest** (then under Market; StockMock-style: SL / target / Wait & Trade / overall SL-target / Range Breakout over years of stored minute prices); "Backtest these legs" from the Strategy Builder (`06a6de0`) |
| 1 Oct | Corporate Actions, Big Orders / Business Events, Official Announcements and Unofficial / Rumours moved from the top row into **News Feed** as sub-tabs (`/api/sections` gives each a `parent`) (`390a142`) |
| 1 Oct | Backtest: Range Breakout on the premium (not the index), slippage %, margin estimate and the full results set (return on margin, average month, drawdown % / days / recovery, expectancy, return-to-MDD, streaks) (`737c6d6`) |
| 1 Oct | Backtest as StockMock-style **baskets**: saved per account (migration 22), run selected / all and combined, settings (lot size fixed or by date, inbuilt slippage, MTM on candle close), multiplier, Day or DTE chips, India VIX filter, quick ranges, share / import, Excel and PDF export (`97a2ad5`) |
| 2 Oct | Backtest matched to StockMock's results: a time is its first second (09:20 = that minute's open), ATM from the index then, Wait & Trade from the price at the entry time and firing within the entry minute, stop-loss / target watched from the entry minute, fills at the level (gap fills a setting), holiday-moved expiries as 0 DTE; RBO on the index too, and Wait & Trade from the range edge (`1e3069d`) |
| 2 Oct | **Backtest** became its own tab (Options / ETF / Stocks / Crude sub-tabs); options legs gained strike rules (closest premium, % of straddle premium, straddle width, ATM %), re-entry / re-cost / re-execute after a stop-loss or target, and journeys (a next leg on SL or TP, 5 deep) (`883e14c`) |
| 2 Oct | **Backtest → Crude**: MCX CRUDEOIL options history (probe first, from 2022, ATM±3) in `--dhan-history` and the daily top-up; crude baskets (migration 23), MCX hours, crude expiry rule (`9a4015e`) |
| 2 Oct | **Backtest → ETF / Stocks**: intraday rules on an NSE ETF's or stock's own price, its 1-minute candles fetched from Dhan on the first run (5 years); symbol search over Dhan's list (ETFs marked) |

| 2 Oct | Wait & Trade always on the premium, also after an index breakout (`77849b8`); crude oil in the **Simulator**; `run.py --crude-futures`: asks Dhan for MCX crude futures' 1-minute candles from 2022 (each way it might give them) and downloads with the one that works, as `MCX:CRUDEOIL` candles |
| 2 Oct | Backtest vs StockMock (2-leg W&T + RBO, 2021-2026): 275 of 298 legs on the same strike and minute; StockMock fills triggered entries at the level plus slippage (now the default - most of the gap); the top row of the strategy list applies its changes at once |
| 2 Oct | The main ETFs (20: NIFTYBEES, BANKBEES, GOLDBEES, SILVERBEES, MON100...) kept up to date - daily from 2010 and 1-minute for 5 years - by the daily job, and `run.py --etf-history` to fetch them now; crude oil's option chain every 5 minutes in MCX hours; Crude Backtest's Futures mode |
| 2 Oct | **Stock Analysis** tab: search, Analyse - price summary, chart, last week's news, filings, actions, brokers' calls and an AI outlook (Gemini; not advice) - migration 24 |
| 2 Oct | Crude futures: Dhan gives only daily candles back to 2022 (stored, `MCX:CRUDEOIL` 1d, 1,197 days); Futures backtests replay the crude options' underlying price, one a minute, from Aug 2025 |
| 2 Oct | 34 ETFs kept up to date (added GROWWDEFNC, MODEFENCE, MOREALTY, ITETF, TNIDETF, MOCAPITAL, BANKPSU, MASPTOP50, MONQ50, SILVERAG, GOLDETF, METALIETF, FMCGIETF, HEALTHIETF); ETF / Stocks Backtest chart with a backtest day's trades marked |
| 2 Oct | Stock Analysis: close-spelling search and "Did you mean"; About the company (Wikipedia / Wikidata: what it does, management, website); BharatStock ratios, shareholding, quarterly results, P&L, balance sheet, cash flow (migration 25); `run.py --bharatstock-check` |
| 2 Oct | **Price alerts on Telegram**: Hot Stocks → Price alerts (and 🔔 on a Hot Stock or in Stock Analysis) - stocks, ETFs, indices and MCX commodities; rises to / falls to / up or down N% today; once or once a day; checked against Dhan's live prices while the market is open; `/alerts` in Telegram (migration 26) |
| 2 Oct | **Backtest: overnight (BTST / STBT) and positional trades** - options to N days before expiry, futures and stocks / ETFs for N days, stocks / ETFs for months or years from daily candles; next day's first check (Settings); a level crossed overnight fills at the next price; % returns and a ₹ / % month grid. **ETF / Stocks: SIP backtest** (XIRR, step-up, whole units) and **monthly & yearly returns** heatmap |
| 2 Oct | **STBT on an expiry day into the next expiry**: the next expiry's prices for the expiry days (Dhan expiry code 2, checked against the next day's history before storing) - `run.py --next-expiry-history`, `--dhan-history`, the daily job; Settings tick (on by default) |
| 3 Oct | **Special sessions and halts left out of backtests** (Settings can include them): weekend sessions (Budget days, the 2024 disaster-recovery drills, 20 Jan 2024), Muhurat evenings, the NSE halt of 24 Feb 2021 (`backend/backtest/special_days.py`, sourced from the exchanges' circulars), and index options days whose prices stop for 45+ minutes and start again; weekend and Muhurat sessions no longer count as days to expiry; each run lists the days left out. **MDD %** now as Investopedia defines it: (trough − peak) ÷ peak of the account (margin + P&L) |
| 3 Oct | **Pyramid and reverse pyramid** for ETF, Stocks and crude futures backtests: per-leg ticks to add every N% or ₹ in the trade's favour or against it (averaging down), up to N adds of a growing or shrinking size; SL / target from the average; a results card with the times it averaged or pyramided, the shares it bought and how often the price went a step below the first buy |
| 3 Oct | **ETF / Stocks Backtest: rule-based strategies** on daily candles - buy on a dip below an average / high, a moving-average cross, RSI or a breakout (all true at a close); sell on a target, stop-loss, trailing stop, days held or an exit rule; one symbol or the best of a list (rotation); CAGR / XIRR against buy & hold, the daily drawdown with open losses. The timed editor drops the options-only parts (extra legs, journeys, re-entries, the overall ₹ stop) for one ETF or stock |
| 3 Oct | Rule-based backtests: a fall from the previous close (or the close N days before, or the day's own high), bought at that level during the day like a limit order, and a target net of slippage; the **ETF dip** preset (buy −1%, average every −4% up to 3 times, sell +5% net) |
| 3 Oct | **Charges** in ETF / stock rule-based backtests (Settings, on by default): brokerage, STT, stamp duty, NSE transaction charge, SEBI fee, GST and the DP charge of each sale, as Dhan and Zerodha publish them; a net target is net of them too; "Charges paid" in the results |
| 3 Oct | **Charges in timed and options backtests too**: index options (NSE / BSE), MCX crude options and futures, ETF / stock intraday and held-overnight trades, each with its segment's brokerage, STT / CTT, stamp duty, exchange charge, SEBI fee and GST; three ticks in Settings (rule-based, timed, options) |
| 3 Oct | Backtest vs StockMock, 5 years of a NIFTY STBT straddle (1,412 days): 1,339 within ±₹300, 63 beyond ±₹500 - 28 a StockMock-only stop-loss (its SL from the fill after slippage; every entry now fills so), 19 a stale exit price (a strike outside the stored ATM±10 - now estimated - or a halt / Muhurat day exit - now skipped), 14 strikes 50 apart (the ATM's index reading); **Export as Excel** laid out like StockMock's, with every leg, the settings and the figures |
| 3 Oct | **Associated hedge** in the options strategy editor (StockMock's): a hedge per leg and journey leg, entering and exiting with it, by its own strike rule (beyond the stored ATM±10 priced from the index); **Associated hedge cost** in the results and the Excel export |
| 3 Oct | A hedge's ATM % is of its leg's own strike (StockMock's: CE 22700 +2.5% -> 23250, PE 22600 -2.5% -> 22050), picked from -10% to +10%; switching to it starts at +2.5% for a CE, -2.5% for a PE |
| 6 Oct | **Strategies in an Excel / CSV template** for Options and Crude Backtest: Import strategies (each row a strategy, checked; a new basket; a report per row - the broker template's columns read too), Export strategies, and the Template with an example of every feature; journeys in the `M.SL: SELL|PE|ATM|...` format. **MTM stop-loss / target as a % of the entry premiums** (or ₹) |
| 6 Oct | **Trailing stop-loss** per leg (StockMock's Move by X & Y, and Revise SL on close), in the editor, the template (L_n_TrailSL: EVERY 10 PERCENT MOVE 5 PERCENT / ON CLOSE; the broker template's TrailSL with IndividualLegTrailStep) and the Excel export; exits marked "Trailing SL" |
| 6 Oct | **Move SL to cost** tick (StockMock's; the template's MoveSLToCost, the broker template's TrailToCost): a leg's stop-loss hit moves the other open legs' stop-loss to their cost from the next minute; MTM % documented as (CE + PE) x MTM % x the lot size (65 NIFTY, 100 crude oil) |
| 6 Oct | **Nifty 500** sub-tab in News Feed (only news about Nifty 500 stocks, its own counts; `/api/events?nifty500=true`); Corporate Actions, Big Orders, Official Announcements and Rumours highlight Nifty 500 stocks; the Pre-Market report lists its Nifty 500 stocks after Hot Stocks and highlights them in the sectors (`backend/entities/nifty500.py`; every event, filing, schedule and rumour carries `nifty500`) |
| 6 Oct | The Pre-Market **Markdown** report has the **NIFTY 500 STOCKS** block (all members with news, after HOT STOCKS) and marks Nifty 500 stocks in its sector listing; a stored report gets both when opened (`with_nifty500` in `backend/rendering/markdown.py`) |
| 6 Oct | The **India Daybook** tags a Nifty 500 stock's line `[Nifty 500]` and its summary counts them; added after rendering, so the spec's line format is unchanged, and to a stored Daybook when read (`with_nifty500` in `backend/rendering/daybook.py`) |
| 6 Oct | **Telegram**: a Nifty 500 stock is tagged 🟣 Nifty 500 in Hot Stocks news alerts, price alerts and the `/alerts` list; movement alerts end `[Nifty 500]` (`backend/alerts/personal.py`, `prices.py`, `backend/movement_scanner/runner.py`) |
| 6 Oct | **`docs/BACKTEST_TEMPLATE.md`**: how to fill the Backtest strategy template - every column, the values each takes, strike rules, hedges, re-entries, journeys, crude oil, the broker template's columns, the examples and the import report |
| 6 Oct | The Backtest **Template** button downloads a .zip of the template and `BACKTEST_TEMPLATE.md` (`/api/backtest/template?guide=true`); Import strategies reads that .zip too; the template's How to fill sheet no longer says a trailing stop-loss is not backtested |
| 6 Oct | **Upstox** as a second live-price source (`UPSTOX_ANALYTICS_TOKEN`, free, read-only, a year; `backend/market_data/upstox_client.py` - quote endpoints only): `live.quotes` asks Dhan first and Upstox for the rest (MCX `MCX_FO|<id>`, stocks `NSE_EQ|<ISIN>`, indices by key), so the strip, Top Gainers, Watchlist, Commodity Market, price alerts and the scanner (provider `upstox`) stay live without a Dhan plan; `run.py --upstox-check` (COMMANDS.txt N6) |
| 6 Oct | **History from Upstox** (free, the same token; `backend/market_data/upstox_history.py`, candle endpoints only): when Dhan is not set up or refuses its token / plan, the 16:05 top-up stores index candles (daily from 2010, minutes from 2022), the ETFs' and backtested stocks' candles, and the last week's NIFTY / SENSEX / crude option days rebuilt as Dhan's rolling ATM-10..+10 rows from each strike's own candles (IV from the price; the next expiry's on expiry days); ETF / Stocks backtests fetch from Upstox too (`equity_history.fetch_daily` / `fetch_minutes`); `run.py --upstox-history`; expired contracts are not fetched (Upstox's paid plan) |
| 7 Oct | **Live option chain from Upstox** when Dhan is not there (`options/chain.py`): the indices from Upstox's option chain (price and change, OI and its change, volume, IV, Greeks, bid/ask), crude oil built from each listed option's quote (IV from the price, no Greeks); expiries from Upstox's contract list; the Strategy Builder and the five-minute chain snapshots follow; the Live tag names the source |
| 7 Oct | **Overview and Analysis live during the day** (`backend/market_data/live_session.py`): from 09:15 on a trading day until today's closes are stored, the Overview adds today from every stock's live quote (Dhan, else Upstox; kept a minute) - breadth, movers, sectors, the ticker, the equal-weight line - and the Analysis cards and chart take today's live index level as the last day; both tagged "Live · HH:MM"; dashboard errors now show the server's reason |
| 7 Oct | **ETF / Stocks trailing stop as a stock's**: timed legs (and crude futures) get "Below the best price" (engine `Trail` kind `peak`, template `PEAK 1 PERCENT AFTER 2 PERCENT`) instead of the options kinds; rule-based strategies' trailing stop in % or ₹ with a start; **Live Market** names the source that answered and shows a source that gave nothing before another answered as a note, not a warning |
| 7 Oct | **Stock Analysis** fetches a stock's daily prices from Upstox when Dhan is not there (`equity_history.fetch_daily`), so returns, the trend and the 52-week range have years of history, not the few weeks of NSE end-of-day quotes |
| 7 Oct | **Why Is This Stock Moving? live**: each row shows the stock's move now beside its move when the alert fired; **Investigate now** runs an investigation from the live price (`POST /api/investigations/now`); the search covers every investigation (`?q=`); a stock still moving gets a new alert at each step of its day's move (5/7/10/15/20% from the previous close, trigger `day_move`, steps already alerted read back after a restart); a volatility alert needs a 1% move; "market-wide" counts only price moves in the same direction and needs 25 stocks (it counted every alert type, so most investigations said market-wide) |
| 7 Oct | **Baskets hold 200 strategies** on Options and Crude and **50** on ETF and Stocks (was 30; `baskets.MAX_STRATEGIES`); a template file is split into baskets of 200; a basket's saved size grows with it (7,000 characters a strategy) |
| 7 Oct | **A basket's results as each strategy finishes**: the page shows each strategy's result the moment it ends (the rest "Waiting…", the running ones "Running…") with the basket's total so far ("Basket so far (12 of 200)"); exports when the run ends; Stop keeps what finished. **Several at once**: a basket's strategies run side by side in worker processes (`backend/backtest/pool.py`; `backtest.workers`, 0 = half the cores, at most 4), begun in the basket's order; the progress counts strategies and days without counting them all first (`engine._Tally`, `engine.combine`); `GET /backtest/job/{id}?since=N` sends each finished strategy once |
| 7 Oct | **The search bar's stock view live**: years of daily candles (Dhan, else Upstox - fetched the first time, as Stock Analysis; at most once every 30 minutes a stock) with NSE's end-of-day file for its own days and delivery, and today from the live quote from 09:15 until the close is stored - tagged "Live · HH:MM · source", refreshed every 10 seconds while open (only the prices are redrawn) |
| 7 Oct | **Upstox's live feed** (`backend/market_data/upstox_stream.py`): Market Data Feed V3 over a WebSocket with the same free analytics token - prices pushed as they trade, no request spent; `live.quotes` takes the feed's prices first, then Dhan, then Upstox REST, and puts what it asked for on the feed (up to 1,500 instruments; an ask over 1,000 - every stock - stays on REST); its own thread and event loop, weekdays 08:55-23:59, reconnects with a growing pause; decoded without the protobuf package. While it is connected the live-price tabs and the ticker refresh every 5 seconds (`dashboard.live_refresh_seconds`). `--upstox-check` tests it. Upstox Plus is not needed (Plus: 5 connections, 30-level depth, 6 months of expired options' candles) |
| 7 Oct | **Faster dashboard**: the database work of Live Market, Top Gainers, Watchlist and the investigations list runs in worker threads, not on the event loop that answers everyone; the movement scanner reads every stock's baseline in one query per end-of-day file (was one query per stock every 30 seconds) and investigates in a worker thread; Top Gainers and Watchlist name the live source (Dhan or Upstox) |
| 8 Oct | **Analyst report on the Stock Analysis tab** (`backend/ai/llm.py`): written by Gemini (free; `ai.gemini_report_models`); Claude (Anthropic's `anthropic` package, `ANTHROPIC_API_KEY`, paid per use) is there but off - `ai.provider: claude` asks it first; the page says which model wrote it and why; the report - fundamentals, management, valuation, chart, three risks, Buy / Hold / Avoid with conviction, the price at which it gets interesting, one line - is written in the background from a brief worked out from the stored data, BharatStock's statements and sector peers, plus attached PDFs (annual report, MD&A, concall transcripts), and kept (`stock_research`, migration 27); `run.py --claude-check` tests a Claude key; **⬇ Download PDF** saves the whole analysis in its colours |
| 8 Oct | **Gemini refusals read, busy models asked again**: Google's 429 says which quota - a model not in the key's free tier (quota 0) is skipped for 12 hours, one whose free day is used up for 6; the per-minute limit and HTTP 500/503/504 ("overloaded") are asked again after Google's retry delay or 10 s then 20 s (`ai.gemini_retries`, 2); Gemini Flash-Lite added after Pro and Flash; a cut-off answer is named; `run.py --gemini-check` lists the models the key may use and tries the report's |
| 8 Oct | **Gemini Pro left out of the analyst report**: not in the free tier (`--gemini-check` on the server: "Google allows it no requests"), so `ai.gemini_report_models` is Flash, then Flash-Lite |
| 9 Oct | **Second-by-second option prices, recorded** (`backend/market_data/tick_recorder.py`, free): no free source sells past tick / per-second option prices (TrueData is paid and keeps about a month; AMFI is mutual funds only), so the dashboard keeps its own from Upstox's live feed - each second, a row when the last price, best bid / offer, volume or OI of a contract changed: NIFTY and SENSEX weekly and next weekly, BANKNIFTY monthly and next monthly, CRUDEOIL monthly, calls and puts ATM ± 5 (more added as it moves) and the underlyings; NSE / BSE 09:15-15:30, MCX to 23:55; in `data/ticks.db` (five-minute zlib chunks, ~40-50 MB a day, paused below `tick_recorder.min_free_gb`); `run.py --ticks-status`, `--ticks-export NIFTY <day>` (CSV). **ICICI Breeze check** (`backend/market_data/breeze_client.py`, `run.py --breeze-check`): asks Breeze's 1-second option history for NIFTY's current contract and ones expired a week, ~3 months, ~1 year and ~3 years ago (and SENSEX's), to learn what it serves - only its `customerdetails` and `historicalcharts` calls, with `ICICI_BREEZE_API_KEY` and the day's `ICICI_BREEZE_SESSION` |
| 10 Oct | **Tick recorder: every update, queued** - the feed's own thread queues each update of the recorded instruments the moment it arrives (`UpstoxStream.record` / `drain`, room for `tick_recorder.queue_minutes` (2) of a frantic market; a full queue drops the oldest and counts them) and the recorder takes the queue four times a second, writing each minute: a row per update that changed the trade (price, traded quantity, trade time, volume, OI) with the best bid / offer and the arrival time in ms (`with_quotes` keeps bid / offer-only changes too); gaps - the feed disconnected while a market was open, the queue full - in `gaps`, shown by `--ticks-status`; the first version's per-second rows still read; CSV to the millisecond |
| 10 Oct | **A minute reaching both a stop-loss and a target** (a 1-minute candle cannot say which came first): Settings choice `inside_minute` - stop-loss first (the default, the worst case, as StockMock and as before), the candle's shape (the level nearer the minute's open; a level it opened past came first), 1-second prices (Breeze's 1-second candles kept for that minute in `second_prices`, or the tick recorder's ticks; else the shape) or target first (best case). Every run lists those minutes (`inside_minute` in the result) and its P&L both ways - only those trades' days played again (`engine._inside_summary`); the basket view adds them up. **Fetch 1-second prices** (`POST /api/backtest/settle-seconds`, `backend/backtest/seconds.py`): only the unsettled minutes, from ICICI Breeze, ~85 a minute, 4,500 a day, a background job beside backtests; "no data" kept as such, any other refusal stops it with the rest left for later |
| 13 Oct | **Backtest: Wait & Trade and the range breakout follow BUY / SELL** - a leg's B/S button sets its Wait & Trade direction (SELL: down, BUY: up) and the range edge it enters on (SELL: low, BUY: high); new legs and the default strategy's sold legs start that way; either can still be changed by hand |
| 13 Oct | **Analyst report by a team of free AIs, with today's live data, up to 10 documents** - Groq, OpenRouter's free models and Mistral beside Gemini (`GROQ_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`; `backend/ai/workers.py`): with two or more keys, each document is read on its own, then fundamentals, management, valuation and the chart are written at once by different AIs (`ai.team`), each given its share of the brief trimmed to its free tier's request size, then the verdict; one that does not answer is replaced by the next, and the page says who wrote what (`backend/analysis/research_team.py`, `ai.team_mode`). The brief now carries today's live quote and 1-minute prices (VWAP, high / low and when, last hour, 15-minute candles) and today's candle so far. Attachments: up to 10, 50 MB together (`ai.max_documents`, `ai.max_document_mb`); pypdf reads PDFs' text for the AIs that cannot take a PDF. `run.py --ai-check`. Not used: Cerebras (a card; its credit lapses in 30 days), GitHub Models (retired 30 July 2026) |
| 13 Oct | **ETFs tab**: every NSE ETF against its NAV from AMFI's public file (only the ETFs' rows kept, 400 days; `etf_navs`, migration 28; job `etf_daily_update` 22:40) - a **screener** (premium / discount now and at the close, momentum, distance from the 52-week high, traded value; by kind, liquid only, ranked), one ETF's **analysis** (price vs NAV and its history, tracking against NIFTY 50 / NIFTY BANK / SENSEX, liquidity and spread, returns, chart, the most traded of its kind) and an **AI report** (`etf_reports`); **premium / discount alerts** on Telegram as price-alert conditions (`premium_above`, `discount_below`; ETFs only). Today's NAV is estimated from the last NAV and the move today of what the ETF follows; any other ETF is compared with its last NAV as it is, saying so (`backend/analysis/etf.py`, `etf_service.py`, `backend/api/routes/etf.py`, `frontend/static/js/etfs.js`) |
| 13 Oct | **Mistral taken out of the AI team** (its free plan asked for an upgrade): the team is Gemini Flash, Gemini Flash-Lite (same key; Google counts each model's free quota apart - `ai.gemini_lite_member`), Groq and OpenRouter - management, documents and the verdict Gemini, fundamentals Groq, valuation OpenRouter, the chart Flash-Lite - with Cohere's free trial key (`COHERE_API_KEY`, 1,000 requests a month) as an optional member (valuation, OpenRouter then the chart). A team still needs two services' keys: Gemini alone writes in one request |
| 14 Oct | **Smart Journey** (Backtest, options and crude options; `backend/backtest/engine.py`: `Paths`, `Branch`, `smart_journey`, `smart_moves`): each leg's journey is a tree - after SL (or SL Loss and SL Profit: a trailing stop-loss that exits in profit) and after TP, Stop or a leg (the journey's own legs L1-1, L1-2... or one met earlier on the path), entered at the next minute or once its premium has moved X% the leg's way (a sell's falls, a buy's rises) from its price at the exit minute's close; a leg met earlier repeated ×1-3 a day, following its paths again; a path stops after `smart_moves` moves a day (2). Options legs drawn as StockMock's rows (lots, side, ATM Point, CALL / PUT, TP %, SL %, TSL Close, Journey, copy, delete), the tree beside the journey's legs, and 'Preview the journey' (every path, repeats expanded); the Excel export describes the paths. Off: journeys as before |
| 14 Oct | **A leg's own expiry** (Backtest, options): each leg - journey legs too - Weekly, Next Weekly or Monthly (`LegSpec.expiry`; NIFTY all three, SENSEX weekly and next weekly, crude monthly: `LEG_EXPIRY_CHOICES`), priced from that expiry's stored minutes (WEEK code 1, WEEK code 2, MONTH code 1) loaded beside the strategy's under `CE@NEXT_WEEK`-style books (`add_expiry`); its hedge goes with it; another expiry than the strategy's is for intraday strategies; a day without it is not traded, saying so. Every day's next weekly prices: `run.py --next-week-history` once (`next_expiry.download(all_days=True, flags=("WEEK",))`, checked as for STBT), then the daily top-up's last days (`backtest.next_week_daily`). The Excel export names a leg's own expiry |
| 14 Oct | **Next weekly prices without Dhan's Data API plan**: Upstox's free API (listed contracts only) stores each day's next weekly (expiry code 2; `upstox_history._next_week`: the contract after the day's nearest expiry, never one more than 8 days later) - the last week's days at once (`run.py --next-week-history` falls back to it), then every day from the daily top-up (`backtest.next_week_daily`); older years only from paid sources |
| 14 Oct | **Live ticks on the pages**: every price Upstox's live feed pushes is sent on at once to the pages showing it, over one WebSocket (`/api/live/ws`, `backend/api/routes/live_ws.py`; `backend/market_data/live_hub.py` - the feed's listeners, `UpstoxStream.listen`), and written into the cells that show it (`frontend/static/js/live_ticks.js`: `data-tick` refs `ix:` / `eq:` / `mcx:` / `key:`; a short green / red flash): Market's strip, Top Gainers and Watchlist, the ticker tape, Live Market, the option chain (each option's LTP, volume, OI by its Upstox key), Commodities, Hot Stocks, the ETF screener and analysis, Stock Analysis and the stock view, price alerts. Signed-in accounts only (the login middleware's check, for WebSockets), from the dashboard's own pages (Origin); the header's 'live ticks' pill says whether they flow. As fast as the feed: each trade, several a second on busy instruments |
| 14 Oct | **Protect The Profits** (Backtest, options and crude options / futures; StockMock's): "+ Protect The Profits ⓘ" under the overall stop-loss / target opens its panel - Lock Minimum Profit (If Profit Reaches ₹X, Lock Minimum Profit at ₹Y), Trail Profits (For every Increase in Profit by ₹X, Trail Minimum Profit By ₹Y) or Lock & Trail Profits (both, the trail after the lock), with StockMock's limits on what is typed and × to remove it; `engine.Protect` (the profit kept from the best P&L at a minute's close, checked from the next minute - on the high / low too with the MTM not on close only - the higher of it and the MTM stop-loss; exits "Profit locked" / "Profit trailed"), the Excel export's settings, the template's ProtectProfits column (`LOCK 1000 AT 0 TRAIL 1000 BY 500`); `tests/test_backtest_protect.py` |
| 15 Oct | **NIFTY's past option days at 1 second from ICICI Breeze** (free; `run.py --breeze-check` found expired contracts served back to Oct 2023): `backend/market_data/breeze_backfill.py` - each trading day of `backtest.breeze_seconds` (NIFTY 2021-01-01 to 2023-12-31), newest first, the nearest weekly expiry's calls and puts at every strike from the index's low to its high and 5 more each side, at-the-money first; an option's day 09:15:00-15:29:59 in 1,000-second requests (23), kept whole in `second_days` (zlib JSON: second, OHLC, volume, OI; an untraded one empty); 85 requests a minute and 4,500 a day shared with the backtest's "Fetch 1-second prices" (counted per IST day in `fetch_log`, paced across threads), whole option-days only, a timeout / network / Breeze 5xx asked again after 10, 30 and 90 s, a lease against two downloads at once, stops below 3 GB free; 3 days in a row without the at-the-money call's prices -> Breeze has nothing that far back, remembered; job `breeze_backfill` every 30 minutes (25 minutes a run) while today's session key is in `.env`, `run.py --breeze-backfill [FROM TO]`, `--breeze-status`, `--breeze-export DAY`; backtests with "1-second prices" settle a minute from them (`seconds.Resolver`); `tests/test_breeze_backfill.py` |
| 15 Oct | **Create Variations** (Backtest, options and crude; StockMock's, with W&T and the RBO range end too): the strategy editor's "Create Variations" switch opens "Configure Variations (All Combinations)" - Stop Loss, Take Profit (From / To / Gap, % or points), Entry Time, Exit Time (minutes), Wait & Trade (every leg, its side's direction) and RBO range end (the range turned on when it was off; entry time not varied with it) - with the count ("123 strategy variations will be created") and the basket's room; "Create N variations" adds each combination as a new strategy named "<base> · SL 20% · TP 80% · ..." (an intraday exit not after its entry, or a range ending at its start, left out), ticked - this basket's room first, the rest in new baskets of up to 1,000 ("<base> · variations 2", "... 3"; 20 baskets a sub-tab, `max_baskets`; up to 10,000 combinations); the ranges and ticks are remembered per sub-tab. **Baskets hold 1,000 strategies** on Options and Crude (`baskets.MAX_STRATEGIES`); the list hides and shows from its STRATEGIES bar (so the dates and Run stay in view), finds by name, scrolls in its own box (the first 100 rows, "Show more"), and deletes the ticked at once. A run of more than 30 strategies (`routes/backtest.LEAN_OVER`) is **lean**: each strategy's figures, months, years and weekdays come at once, its trades and curve stay in `data/tmp/backtest-runs/<job>/` (the latest 2 big runs) until opened (`GET /api/backtest/job/{id}/strategy/{n}`, "Load its trades and equity curve"); the basket's total is added as each finishes (`engine.Combiner`) and its days count the strategies traded; **Strategies compared** sorts by P&L, win %, days, drawdown, return / MDD, profit factor, expectancy or margin and opens a strategy; more than 12 results are chosen from a list; the Excel export of a big run lists the strategies' figures side by side, its CSV the comparison; `tests/test_backtest_variations.py` |
| 15 Oct | **Live feed reconnects at once**: the tick recorder's gaps on 15 Oct grew 11 s, 20 s, 40 s, 79 s - the feed's pause after a drop doubled and never started again once a connection worked. Now a connection that worked and dropped is made again after a second, one that cannot be made is tried after 2 s, 4 s ... 2 min (`upstox_stream.next_pause`); a ping unanswered for 60 s (was 20 s) closes it; each drop is logged with how long the connection lasted ("Upstox live feed dropped after 1h12m: ...") |
| 15 Oct | **A backup feed connection for the tick recorder** (the log showed Upstox dropping the feed 5-8 times a day, "no close frame received or sent"): a second connection (Upstox allows two an account; `tick_recorder.backup_connection`, on) subscribed to the recorded contracts only; both bring the same updates and each is kept once - from whichever brings it first - the other's copy recognised by its price, trade time, quantity, volume, OI, average price and bids / offers from the other connection (`UpstoxStream._fresh`; one connection's own repeat is kept); `connected` (the recorder's gaps) is either connection up; each reconnects after a second, its drops logged ("Upstox backup feed dropped after ..."); 5 drops within 30 s of opening in 10 minutes turn the backup off for the day (an account allowed one); `run.py --upstox-check` says its own connection may be refused while the dashboard holds both |
| 15 Oct | **Tick by tick** from the tick recorder's days (`data/ticks.db`, from 9 Oct 2026): `backend/backtest/tick_bars.py` turns each recorded contract's updates into a bar a second (first, high, low, last of the updates that arrived in it) and the index's own, in the engine's `DayBars` - implied volatility from the price when asked for (`LazyIVs`). **Backtest -> Prices: Tick by tick** (`Spec.prices` "ticks", the run's `prices`): the recorded days only, intraday, NIFTY / SENSEX / BANKNIFTY / CRUDEOIL options (the nearest recorded expiry; a Next Weekly leg the one after it, a monthly one when recorded) and crude futures' own price; every second watched, trade times to the second (`_clock`, a context variable); "All recorded days"; `/api/backtest/coverage` lists the recorded days. **Market -> Simulator -> Tick by tick (recorded)** (`backend/options/tick_simulator.py`, `/api/simulator/*?source=ticks`): the chain at any second (each strike's last update then - `TickStore.last_before` - IV from its price, the day's expiries to choose), a strategy replayed second by second to the close - its P&L each second, best and worst with their times, at most 2,400 points charted (each leg's price on hover); BANK NIFTY too. The recorder now follows crude oil's next month as well (`tick_recorder.expiries.CRUDEOIL: [monthly, 2]`). `tests/test_backtest_ticks.py` |
| 16 Oct | **Bulk Edit** (Backtest, options and crude; StockMock's, and more): "✎ Bulk edit (N)" in the ticked strategies' row opens "Bulk Edit (N Strategies)" - **Change Index** (NIFTY / SENSEX; to SENSEX a monthly strategy or leg takes the weekly), **Add Associated Hedge** (every SELL leg of SELL-only strategies: a BUY of the closest premium ≈ / ≥ / ≤ ₹X, X% from its strike or N strikes from the ATM - above a CE, below a PE - same lots; Associated hedge ticked), **Remove Associated Hedge**, **Stop-loss / Target / Wait & Trade** (a value and unit for the CE legs and another for the PE legs; empty keeps, 0 removes - and turns off what followed it), **Strike** (CE and PE apart: ATM, OTM n, ITM n, closest premium), **Entry, exit and range times** (start / end; optionally turning the breakout on; a strategy whose times would not work is left as it was and named); "Apply to journey legs too": a journey's next legs and a Smart Journey's legs change as well; each change is tidied (Smart Journey paths), saved, and put back if refused |
| 16 Oct | **A page blank after a background tab**: back from another tab after 5-10 minutes, Chrome sometimes drew only the background colour. The big panels' backdrop blur (`.panel`) is gone and the background glow is a fixed layer of its own (`body::before`, not `background-attachment: fixed`) - fewer, smaller layers for Chrome to draw again; and on coming back (`visibilitychange`, a back/forward-cache `pageshow`, a frozen tab's `resume`) the page is made to draw every layer again (`redrawPage`: one frame at opacity 0.999) |
| 16 Oct | **The help assistant asks the next AI when one cannot answer** (`routes/assistant._answer`): Gemini's assistant model, then the report's other Gemini models (`ai.gemini_report_models` - Google counts each model's free quota apart), then Groq, OpenRouter and Cohere, whichever have keys (`ai.workers`, OpenAI's chat shape, a model's thinking left out; a refused key goes straight to the next AI) - all within 80 s (`TOTAL_SECONDS`, the public link ends a request at ~100 s); the built-in guide only when none can, saying why. An answer from another AI says who wrote it and why the first did not; the status names every AI that answers ("Gemini +3") |
| 16 Oct | **Blank page on coming back to the tab - the live ticks' backlog**: Chrome freezes a background tab but kept the live ticks arriving for it (up to 50 batches a second); back on the tab, the page worked through thousands at once - each one looked up its cells and restarted their flash (a full layout per cell) - and drew nothing meanwhile. Now `live_ticks.js` closes the connection 20 s after the tab goes to the background and connects again on coming back (the server then sends every instrument's latest at once); ticks are written at most once a frame, each instrument's newest only; the cells are found once per redraw, not once per tick; the server sends 10 batches a second (`live_ws.BATCH_GAP` 0.1, was 0.02). 30,000 batches of 54 instruments: 0.24 s |
| 17 Oct | **Option Greeks with the ticks**: Upstox's feed sends each option's Greeks with its updates (MarketFullFeed.optionGreeks - delta, theta, gamma, vega, rho - and iv; FirstLevelWithGreeks too); `upstox_stream` reads them, and the tick recorder keeps IV, delta, theta, gamma and vega with every row it keeps (`tick_recorder.FIELDS` iv / de / th / ga / ve, rounded to 4 / 4 / 3 / 6 / 3 decimals; none stored for an index's or a future's rows; rows kept before read with None). `run.py --ticks-export` has the columns; the Simulator's tick-by-tick chain shows Upstox's IV (a fraction turned into %) and the Greeks on hovering the IV (`iv_percent`), IV worked out from the price for older days; the live chain's IV shows its Greeks on hover too |
| 17 Oct | **Market -> Global Index** (`backend/market_data/global_indices.py`, `/api/market/global`): other countries' big indices from Upstox's own instrument list (GLOBAL_INDEX / GLOBAL_INDICATOR - what its Pro app shows as Global Markets): Dow Jones, S&P 500, US Tech 100 (Nasdaq 100), Dow futures (US 30), FTSE 100, DAX, CAC 40, Nikkei 225, Hang Seng, GIFT Nifty, USD/INR, Brent and WTI - one quotes request for all with the analytics token, kept 30 s, the live feed's where it streams them (live ticks by `key:`); by region, each with change, %, day range and when (IST; an earlier day: "closed"); refreshed with the live tabs; `run.py --upstox-check` prints them. China, Korea, Australia, Singapore and Taiwan are not in Upstox's list; Yahoo, Investing.com, Google Finance and Stooq (robots.txt disallows all but Google / Bing) forbid automated reading - not used. `tests/test_global_indices.py` |
| 17 Oct | **Global Index: Upstox's v3 quotes** - on the server Upstox's v2 quotes refused the global keys (HTTP 400 UDAPI1087, "One of either symbol or instrument_key is invalid"; the keys are exactly its `global.json.gz`'s). Now `/v3/market-quote/quotes` (the one Upstox documents for global indices; added to `upstox_client.ALLOWED_PATHS`) for all in one request; a 400 (one bad key fails the whole request) -> each asked on its own, one v3 refuses asked by v2 (remembered), one neither takes left out for 6 hours and named (`refused`, the page's warning, `--upstox-check`). `tests/test_global_indices.py` |
| 17 Oct | **Breeze backfill: a day Breeze keeps failing on no longer stops every run** - 15 Dec 2023 (its at-the-money call came back empty in an earlier run, so it stayed the newest day to do) answered a timeout, then "Something went wrong", which stopped each run before any older day. Now "Something went wrong" is Breeze's server failing (`breeze_client.SERVER_FAILING`: asked again after 10 / 30 / 90 s, like a timeout); a day still failing is left (what it kept stays; `fetch_log` `breeze-failed:NIFTY:<day>`) and the run carries on with the older days; later runs ask such days last; failing on `FAILED_DAYS` (2) days in a row with nothing answered between stops the run. `tests/test_breeze_backfill.py` |
| 17 Oct | **Global Index: the rupee and oil from Upstox's candles** - on the server v3 priced all 10 indices, but neither quote API takes the GLOBAL_INDICATORs (USD/INR, Brent, WTI: UDAPI1087 from both). Upstox's historical API documents them, so a key both quote paths refuse (remembered 6 h) is priced from its candles (`_from_candles`): the last 1-minute candle today with today's open / high / low, else the last daily candle ("closed · last <day>"), the previous close from the daily candles (kept 30 min); `via: "candles"`, named in the source line and `--upstox-check`. One with no candles either (HTTP 4xx) is named and not asked for 6 h. Its log lines are info, not warnings (they printed into `--upstox-check`). `tests/test_global_indices.py` |
| 30 Oct | **Stock Analysis -> Day Trader** (`backend/analysis/day_trader.py`, `day_trader_service.py`, `routes/day_trader.py`, `frontend/static/js/day_trader.js`): the rules of "The Day Trader skill" (Jake Schincariol, MIT, github.com/Jakeschincariol/day-trader-skill - its licence kept in the module) ported to NSE: the chart scanner (daily setups on `daily_quotes` closes: 20-day closing-high breakout, bull flag, reclaim of the 20-day average, Wilder RSI oversold / bounce; opening-range breakouts as a background job over the NIFTY 50 / F&O stocks), the entry timer (first finished 5-minute bar after the 15-minute range to close above its high, 09:30-15:00, optional volume x), the exit planner (range midpoint / low / % / K x ATR / price, down to the 0.05 tick; 1R-3R or a price; out by 15:15; its refusals), the Time Machine (10,000 replays, seed 19, from the stock's last 60 full sessions of 5-minute bars, the same rule on each session, the verdict lines), the budget manager (four limits, the one that decides it) and the risk manager (PASS / BLOCK). Checked against the skill's own documented TSLA example on its saved chart: the same odds (29.4 / 25.5 / 45.1 %, median 364.36, 5-95 % 355.54-373.54, avg R +0.034), the same history (33 fired: 13 / 15 / 5, avg R -0.062), the same trigger, stop, target and verdict. Not ported: its Yahoo / Nasdaq Trader / SEC / House Clerk data (Yahoo's terms; US only), its broker, alerts, earnings and Congress skills - nothing here places an order. A day's minutes: one light request, Dhan's intraday chart for that day, else Upstox (Dhan not set up, any error, or nothing back); a past day in the history store is read from there; the pool via `equity_history.fetch_minutes` (100 days, at most every 30 min a stock). A holiday, weekend or before 09:15: the last session, replayed. Limits kept in the browser (`day-trader-v1`). `tests/test_day_trader.py` |
| 30 Oct | **ETFs (and stocks, backtests): Upstox whenever Dhan leaves the prices missing** - `equity_history._from_either` asked Upstox only when Dhan raised a refused-token / plan error; any other Dhan error was recorded inside `ensure_daily` / `ensure_minutes` and returned with no candles, and an answer with no candles counted as done - so the ETF analysis showed "The prices could not be fetched" or nothing. Now any Dhan failure (any exception, errors with no rows) or an answer that leaves them missing (days: still none, or more than 5 days old - `daily_behind`; minutes: none in the range - `minutes_missing`) asks Upstox; the source says "Upstox" (or "Dhan + Upstox"). The daily job's ETFs / stocks Dhan failed on, or left behind, are fetched from Upstox too (`upstox_history.equities(only=...)`). `tests/test_upstox_history.py` |
| 30 Oct | **Day Trader: a weekend or holiday picked is the session before it** - the date box allowed Sat 1 Aug 2026 and the page showed "HTTP 400: 2026-08-01 was not an NSE trading day" with the whole request address. Now `session_day` steps back to the session before (`moved_from`; the note says "... was a weekend - no session; showing Fri 31 Jul 2026, the session before it"), the date box shows the day used and cannot go past today; the page's error lines show the server's reason only (`dtReason`); a "How to use it" list opens at the top of the view. `tests/test_day_trader.py` |
---

## 15. Known limits and open items

- **Live prices need a Dhan Data API plan** and a token that lasts 24
  hours (generate it each morning at web.dhan.co and put it in `.env`). Without
  it the live tabs hide themselves and everything falls back to NSE's closing
  prices. **Download history while the plan is active**
  (`run.py --dhan-history`): the simulator only works from stored history.
- **The simulator's expiry dates are estimated** from the exchanges' weekdays
  (Dhan's history does not carry them); lot sizes are today's.
- **Price alerts need a Dhan token and a connected Telegram**: without the
  token nothing is checked; they are checked every 15 seconds, so a price
  that touches a level and leaves it within those seconds can be missed.
  Commodities follow the nearest MCX futures contract with more than 3 days
  left (named in the message). MCX holidays are taken from NSE's list:
  evening session only, except the national holidays (closed all day) - an
  MCX-only closure is not known.
- **Stock Analysis fundamentals need a BharatStock key** (free 50 requests a day: roughly 12 new stocks a day, each kept for days). BharatStock gives statement amounts in rupees (shown in ₹ crore) and the market cap in ₹ crore - confirmed against Reliance's FY2025-26 figures on 2 Oct 2026; its public % includes FII and DII (promoters + public = 100%). The company profile is Wikipedia / Wikidata's and can be out of date. Its AI outlook sends the stock's price figures, last week's headlines and kept ratios to Google's Gemini (public market data only).
- **NSE's and Screener's terms vs the existing collectors**: NSE's terms of use prohibit systematic or automated data collection from its website, and Screener's allow only personal, non-commercial viewing. The NSE announcements / corporate-actions API and RSS sources, the NSE end-of-day file and the Screener company source collect from those sites automatically - under review by the owner (nothing changed yet).
- **Backtest** uses today's lot size for the whole run unless Settings sets
  it to **Variable**; the dated lot history offered there is the best-known
  one (NIFTY 75 → 50 → 25 → 75 → 65, SENSEX 10 → 20) - check it against the
  exchanges' circulars and edit any row. Expiry dates are estimated from the
  weekdays, so **DTE** is counted in trading days to that estimate. Fills are
  at minute prices plus the slippage set, before brokerage and taxes.
  Overnight and positional options stay within one expiry. The history is
  the nearest expiry's; the next expiry's prices are downloaded only for the
  expiry days (STBT on an expiry day), so StockMock's "extended week" (a
  next-expiry position entered on other days) is not available, and a
  positional entry needs its exit day within the same expiry - or, from an
  expiry day, the next one. A strike that leaves the stored ATM±10
  window (more likely over several days) keeps its last price (the trade
  says "price carried"). The SIP and returns views count price changes only
  (no dividends), before brokerage and taxes. **Margin is an estimate**: the
  exchange's SPAN files are not stored, so it is the worst loss of the sold
  options for an index move of up to ±7% with IV ±4 points, plus 2% exposure
  margin, plus premium of bought options - brokers' figures differ, and the
  "% of margin" figures inherit that.
- **Analysis → Expiry days** uses estimated expiry dates; a day whose stored
  prices are not the expiring contract (ATM straddle above 0.5% of the index
  at 15:25) is left out and counted, never mixed in. When a strike leaves the
  stored ATM±10 window its intrinsic value is used (marked *).
- **Holidays**: 2026 is complete (NSE circular NSE/FAOP/71777). 2027 has only
  Republic Day until NSE publishes its list (usually December) — update
  `config/holidays.yaml` then. The 8 Nov 2026 Muhurat session timings await
  NSE's circular.
- **History** is only as long as the stored NSE end-of-day files.
- **Local AI** is untested against a real model (Ollama is not installed).
- **Quick tunnel link changes** on every tunnel restart (Telegram has the
  current one). A fixed address would need a Cloudflare account + domain, or a
  server with admin rights (Tailscale Funnel — README "Running it on a server").
- **The server depends on `User4` staying logged in** (no admin, so no Windows
  service).
- **The server's drives are shared** with other people's files: C: filled up
  on 1 Oct 2026 (0 GB free of ~300 GB, almost none of it ours), so the
  system moved to D:. The keeper warns on Telegram when D: gets below 2 GB.
- **Global News sorting** is keyword-based: a few items can land in the wrong
  list; "India angle only" narrows it.
- Open check (1 Oct 2026): the 08:25 Pre-Market report should be the first
  without reference lists counted as gaps.

---

## 16. Rebuilding it

### A. Normal case — GitHub still has the code

Follow `COMMANDS.txt`: part A (new PC) or part C (new server). The code, the
config, the sources, the tests and these docs all come back with one
`git clone`. What does **not** come back from GitHub: the database (news,
accounts, Hot Stocks), `.env` (keys), `data\.dashboard_auth.json` (master
password). Keep a copy of those (COMMANDS.txt, part J) — or accept starting
from an empty database and setting keys and the password again.

### B. Worst case — the GitHub repository is gone too

Keep an offline backup now and then: a zip of the project folder without
`.venv` and `data\raw` (COMMANDS.txt, part J). If even that is lost, the system
can be rebuilt from `docs/original-spec.md` plus this guide:

1. Give an AI coding assistant (Claude Code) the spec, this guide and the
   README (if you have it). Ask it to build **one phase at a time** (the spec's
   section 28) and stop after each for your review.
2. After phase 10, ask for the later additions in this order, using §4, §5,
   §7 and §12 of this guide as the requirements:
   1. Windows server setup without admin rights (keeper, Cloudflare quick
      tunnel, Telegram link, auto-update from GitHub with tests and rollback);
   2. the dashboard redesign (trading look, dark/light, Market tab, charts,
      stock view, search and filters on every tab);
   3. full headlines with source links, the help assistant (Gemini with a
      built-in guide fallback), the brain logo;
   4. Global News with its four lists and the rules in §7;
   5. personal accounts with private Hot Stocks and the master Accounts tab;
   6. the assistant opened by double-clicking the logo; live-price tabs
      paused until a broker API exists.
3. Keep §6 (the rules) as non-negotiable requirements.

### C. A prompt to start a new AI session with

> I have an Indian stock-market news and intelligence system (Python, FastAPI,
> SQLite, plain HTML/JS). Read `docs/SYSTEM_GUIDE.md`, `docs/COMMANDS.txt`,
> `README.md` and `docs/original-spec.md` first. The live copy runs on a
> Windows server without admin rights (keeper + Cloudflare quick tunnel +
> Telegram) and auto-updates from GitHub `main` (`sannnjeet/stock-intelligence`),
> so ask me before pushing to main. Never ask me for passwords or print my
> keys. Then help me with: …

---

## 17. Lessons learned the hard way

- **PowerShell 5.1** (the server's): a function named like a program shadows
  it (a `Git` function calling `git` recursed forever — name helpers
  `Invoke-Git`); splatting an array passes values, not switches; native
  programs' stderr under `$ErrorActionPreference = "Stop"` throws; `"$var:"`
  must be written `"${var}:"`; `.Count` of a single result can be `$null` —
  wrap in `@()`; `Start-Process -Wait` waits for child processes too — use
  `.WaitForExit()`. Always run a changed `.ps1` end-to-end on a throwaway copy.
- **pytest**: `pytest.ini` already has `-q`; adding `-q` again hides the
  "N passed" line.
- **Writing code through shell heredocs corrupts backslashes** (`\b` in a
  regex became a control character). Write files with an editor/tool, not
  `cat <<EOF`.
- **Never open a file for writing before the new content is ready** — an
  error in between leaves it empty. (A lost file was once rebuilt from its
  `__pycache__\*.pyc`.)
- **Quick Heal antivirus** on the PC deletes test programs that compile an
  `.exe`; test with real programs instead.
- The dashboard **froze** while collecting because heavy work ran on the web
  server's event loop — heavy jobs now run in worker threads.
- One missing database index made entity linking take **13 minutes per run**
  (migration 18 fixed it).
- The NSE reference lists publish nothing overnight, so counting them made
  every report INCOMPLETE — reference lists are now left out of coverage.

---

## 18. Secrets: where they are, and the rules

| Secret | Where | Never |
| --- | --- | --- |
| Master password | Typed into `run.py --set-password` on the server; stored only as a hash in `data\.dashboard_auth.json` | Written in plain text anywhere |
| Account passwords | Hashes in the `users` table | Visible to anyone, including the master |
| Gemini API key | Server `.env` (`GEMINI_API_KEY`) | In GitHub, in chat, in screenshots |
| Telegram bot token / chat id | Server `.env` | In GitHub, in chat |
| Dhan client id / access token | `.env` (PC and server) | In GitHub, in chat, in logs - the code never prints them, and only market-data endpoints are ever called with them |
| Upstox analytics token | `.env` (PC and server) | In GitHub, in chat, in logs - the code never prints it, and only Upstox's quote endpoints are ever called with it |
| People's Telegram chat ids | `telegram_links` table (only what connecting gave: the chat id and its display name) | Shown to anyone else |
| GitHub deploy key | Server `$HOME\.stock-intel\deploy_key` (read-only key) | Shared; given write access |
| Broker keys (future) | `.env` | The broker *password* — never, only the API key and daily token |

`.env`, `data\` and the deploy key are all outside Git (see `.gitignore`), so
`git push` can never publish them. If a key leaks: revoke it at its provider
(Google AI Studio, @BotFather `/revoke`, GitHub deploy keys), make a new one,
put it in `.env` — the dashboard reads the Gemini key on every question and
the keeper re-reads Telegram settings; restart with `setup.ps1` to be sure.
