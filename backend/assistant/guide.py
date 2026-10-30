"""What the help assistant knows: how to use this dashboard, tab by tab.

This is the whole of its knowledge. It is shown as-is when no Gemini key is
set (the best-matching topics for the question), and given to Gemini as its
only reference when one is. Nothing collected - no news, price or figure -
is ever part of it, so the assistant can say where to look but never what is
there, and it cannot invent a number it was never given.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Topic:
    title: str
    keywords: tuple[str, ...]
    text: str


#: Said of each tab that needs live prices.
PAUSED = (
    "It is shown only while the owner has live prices set up - a Dhan token (renewed daily) or a "
    "free Upstox analytics token (a year); without one it is hidden, and end-of-day top gainers "
    "and losers are on the Market tab."
)

TOPICS: tuple[Topic, ...] = (
    Topic(
        "What this dashboard is",
        ("what", "dashboard", "about", "overview", "purpose", "help", "start", "tabs", "use"),
        "An Indian stock-market news and end-of-day market tool. It collects news, NSE/BSE "
        "filings, corporate actions and regulator announcements, groups reports of the same "
        "thing into one event, marks how confirmed each one is, and ranks what matters before "
        "the market opens. The tabs across the top are: Market (with Overview, Top Gainers, "
        "Watchlist, Global Index, Analysis, Option Chain, Strategy Builder and Simulator inside it), News "
        "Feed (with Nifty 500, Corporate Actions, Big Orders / Business Events, Official Announcements and "
        "Unofficial / Rumours as its sub-tabs), Global News, Commodities, Backtest (Options, ETF, "
        "Stocks and Crude sub-tabs), Stock Analysis (with its Day Trader view), Pre-Market, Live Market, "
        "Stock Movers, Why Is This Stock Moving?, History, Hot Stocks and System. It shows facts and where they came "
        "from; it never gives buy or sell advice and never places orders.",
    ),
    Topic(
        "Market tab",
        ("market", "breadth", "gainers", "losers", "advancing", "declining", "sector", "heat",
         "heatmap", "active", "volume", "nifty", "index", "overview", "trend"),
        "At the top of the Market tab is a strip with GIFT Nifty (and the opening indication it "
        "gives for NIFTY), NIFTY 50, SENSEX, BANK NIFTY and India VIX - live while a Dhan or Upstox token "
        "is set. Below it are sub-tabs; Overview summarises the latest trading session from NSE's end-of-day file "
        "(during a trading day, today itself, live from Dhan or Upstox, tagged 'Live'): how "
        "many stocks rose, fell or stayed flat, the advance/decline ratio, top gainers and "
        "losers among NIFTY 500 members, the most traded stocks by value, unusual volume "
        "against each stock's 20-session average, and a sector heat map (median move per "
        "sector). The line chart is an equal-weight average of the NIFTY 50 members' closes, "
        "base 100 - not the official index. These are closing prices, not live prices. Click "
        "any stock or bar to open that stock's own view. Market -> Global Index shows other countries' big "
        "indices from Upstox (the UPSTOX_ANALYTICS_TOKEN): Dow Jones, S&P 500, US Tech 100 (Nasdaq 100) and Dow "
        "futures; FTSE 100, DAX, CAC 40; Nikkei 225, Hang Seng, GIFT Nifty; and USD/INR, Brent and WTI crude - each "
        "with its change from the previous close, day range and when (IST; a market that has closed shows its last "
        "close), live where Upstox's feed streams them; USD/INR, Brent and WTI (which Upstox's quotes do not serve) "
        "from its 1-minute candles. China, Korea, Australia, Singapore and Taiwan are not in "
        "Upstox's list (the sites that show them forbid automated reading).",
    ),
    Topic(
        "Market sub-tabs: Top Gainers and Watchlist",
        ("gainers", "top", "watchlist", "sub-tab", "subtab", "losers", "movers"),
        "Top Gainers lists the biggest rises and falls among NIFTY 50, NIFTY 500, F&O stocks "
        "or all stocks, with 2/3/5/7%+ filters - live from Dhan or Upstox when set up, otherwise the last "
        "NSE close. Watchlist shows your own Hot Stocks with prices and a 'news this week' "
        "button that opens that stock's news.",
    ),
    Topic(
        "Analysis (Market tab)",
        ("analysis", "rsi", "moving average", "average", "sma", "trend", "vix", "regime",
         "expiry", "straddle", "seasonality", "weekday", "month", "gap", "gaps", "sector", "sectors"),
        "Market -> Analysis works from stored history, so it works even without a Dhan plan; during a "
        "trading day today's live level is added as the last day (tagged 'Live') until the close is stored. "
        "Cards for NIFTY 50, BANK NIFTY, SENSEX and India VIX show returns (1 day to 1 year "
        "and year-to-date), the trend against the 50- and 200-day averages, RSI(14), the "
        "52-week range and 20-day volatility; a chart shows closes with both averages. 'VIX "
        "and what NIFTY did next' groups every session since 2010 by that day's VIX. 'Expiry "
        "days' shows how NIFTY or SENSEX moved on weekly expiry days and how the 09:20 ATM "
        "straddle lost value to 15:25 (expiry dates are estimated; days whose stored prices "
        "are not the expiring contract are left out and counted). Also NIFTY by weekday and "
        "month, opening gaps and how often they filled, and sector medians over 1/5/20 days. "
        "All of it describes the past - not a forecast or advice.",
    ),
    Topic(
        "Option Chain",
        ("option", "options", "chain", "oi", "open interest", "pcr", "max pain", "iv",
         "strike", "calls", "puts", "build-up", "buildup", "support", "resistance"),
        "Market -> Option Chain shows the live option chain from Dhan or Upstox (needs the owner's "
        "Dhan token or Upstox analytics token; the Live tag says which): for each strike, call and put price, open interest and its change, volume, "
        "IV and the build-up (long build-up, short covering and so on). Above it: spot, ATM "
        "strike, ATM IV, PCR by OI and volume, max pain, and the strikes with the most put and "
        "call OI (often read as support and resistance - conventional readings, not "
        "predictions). B and S next to a price put that option into the Strategy Builder; "
        "nothing is ever ordered.",
    ),
    Topic(
        "Strategy Builder",
        ("strategy", "builder", "leg", "legs", "payoff", "straddle", "strangle", "spread",
         "condor", "breakeven", "break-even", "probability", "max profit", "max loss", "lots"),
        "Market -> Strategy Builder builds an options strategy on paper. Pick the index and "
        "expiry at the top, then add legs: a ready-made strategy (straddle, spreads, iron "
        "condor), '+ Add leg', or B/S in the Option Chain. On every leg you can switch buy/sell "
        "and call/put, choose the strike from the list, and change premium and lots. It shows "
        "max profit and loss, break-evens, probability of profit, reward:risk and the payoff "
        "chart at expiry and today. 'Refresh prices' re-prices the legs live. Live prices need "
        "the owner's Dhan or Upstox token; the Simulator does the same from stored history.",
    ),
    Topic(
        "Simulator",
        ("simulator", "simulate", "replay", "past", "historical", "backdate", "practice",
         "paper", "day", "minute"),
        "Market -> Simulator rebuilds the option chain of a past minute from stored history "
        "(NIFTY weekly and monthly expiries from 2021, SENSEX weekly from May 2023, crude oil - MCX "
        "monthly options, 09:00-23:30, strikes ATM-3 to ATM+3, 100 barrels a lot - from Aug 2025). Pick the "
        "index, weekly or monthly expiry, a day and a time, press Show chain, build a "
        "strategy (the same leg controls as the Strategy Builder), then 'Replay the rest of "
        "the day' to see its P&L minute by minute to the close, from the stored prices. Expiry "
        "dates are estimated and lot sizes are today's. 'Tick by tick (recorded)' uses the tick recorder's "
        "days instead (from 9 Oct 2026; NIFTY, SENSEX, BANK NIFTY, crude oil): the chain at any second "
        "(HH:MM:SS) - each recorded strike's last update then, the IV from its price, the expiries recorded "
        "that day to choose from - and the replay second by second to the close, with the best and worst "
        "P&L and their times. The Backtest's 'Prices: Tick by tick' runs strategies on the same recorded "
        "days, a bar a second, times to the second (intraday only).",
    ),
    Topic(
        "Backtest tab",
        ("backtest", "backtesting", "stoploss", "stop-loss", "stop", "loss", "short", "sl", "target", "wait", "trade", "w&t",
         "slippage", "margin", "expectancy", "mdd", "streak", "recovery", "return", "drawdown",
         "range", "breakout", "orb", "equity", "drawdown", "win rate", "strategy", "stockmock", "years",
         "basket", "baskets", "dte", "multiplier", "lot size", "vix", "export", "excel", "pdf", "import", "share",
         "settings", "candle close", "mtm", "rbo", "index", "underlying", "gap", "atm", "timing",
         "re-entry", "reentry", "re-cost", "recost", "re-execute", "reexecute", "journey", "premium", "closest",
         "straddle", "width", "etf", "crude", "positional", "overnight", "btst", "stbt", "carry", "next day",
         "sip", "xirr", "monthly", "yearly", "heatmap", "returns", "hold"),
        "The Backtest tab (its own tab; sub-tabs Options Backtest, ETF Backtest, Stocks Backtest and "
        "Crude Backtest) replays strategies over many past days from the stored minute "
        "prices (NIFTY from 2021, SENSEX from May 2023; weekly or monthly expiry). Crude Backtest "
        "does the same for MCX crude oil monthly options (its own baskets, 09:00-23:55, strikes ATM-3 "
        "to ATM+3 - all Dhan keeps for them - 100 barrels per lot, expiry two trading days before the "
        "futures, which follow NYMEX WTI's calendar; in backtests, the days the stored history rolled) from 2022, if Dhan serves expired MCX options: the history download asks "
        "first and the tab shows Dhan's answer. A crude strategy can instead be Futures: the same rules "
        "on crude futures' own price (Dhan has no old futures minutes, so each day is replayed from the "
        "crude options' underlying price, one a minute, from Aug 2025 - a level counts when a minute's "
        "price crosses it; 100 barrels a lot). The "
        "20 main ETFs' prices are kept up to date daily (run.py --etf-history fetches them at once). "
        "ETF Backtest and Stocks Backtest have two kinds of strategy. Rule-based ones (new ones start "
        "so) buy and sell by rules on daily prices back to 2010: buy when every rule is true at a day's "
        "close - the close X% below its N-day average or high, or below the previous close (dip buying; "
        "that one can buy at its level during the day, like a limit order), a moving-average cross, RSI "
        "below a level, or a breakout above the N-day high; sell on a target (optionally net of slippage "
        "and charges - Settings take brokerage, STT, stamp duty, exchange, SEBI, GST and DP charges "
        "from these trades, and each segment's own from timed, futures and options backtests, with a "
        "tick for each kind) "
        "or stop-loss from the average buy, a trailing stop (% or rupees below the highest price since buying, "
        "optionally starting once the price is a set amount above the buy), days held or an exit rule (the ETF dip preset: "
        "buy 1% below the previous close, average every 4% lower up to 3 times, sell 5% net); one ETF or "
        "stock, or the best of a list "
        "(rotation: each day the strongest signal not held is bought, up to N held at once); results show "
        "the capital needed, CAGR and XIRR against buying and holding, and the drawdown of the daily value "
        "with open losses. Timed ones replay the same "
        "rules as Options on one NSE ETF's or stock's own price (pick the symbol, set a quantity): buy or sell at "
        "the entry time, stop-loss / target / Wait & Trade in % or rupees, Range Breakout on the price, "
        "re-entries and journeys, and per leg Pyramid (add every N% or rupees as the price goes the "
        "trade's way, beyond the best fill) and Reverse pyramid (add every N% as it goes against it, "
        "averaging the entry), up to N adds each the previous size times a factor, stop-loss and "
        "target measured from the average; a results card says how many times it averaged or "
        "pyramided, the shares that bought, and how many times the price went a step below the "
        "first buy; its 1-minute prices are fetched from Dhan the first time it runs (up to "
        "5 years, needs the Dhan token), and results show the capital used (price x quantity) instead "
        "of margin. A chart card draws the symbol's candles (1 min to daily) from the stored Dhan prices, "
        "and clicking a trade-log date shows that day's 5-minute chart with the buys, sells and exits "
        "marked. 34 ETFs are kept up to date daily (defence, realty, IT, PSU bank, metal, FMCG, "
        "healthcare, gold, silver, Nasdaq, S&P 500 and more). It works like "
        "StockMock: each account keeps its own baskets of strategies (new, rename, remove, notes, Share "
        "Basket saves a file, Import Basket reads one; on Options and Crude, Import strategies reads many strategies from an Excel or CSV template - one row a strategy, legs as L_1_Side, L_1_Strike (ATM, OTM 2, PREMIUM ~100), L_1_StopLoss (30 PERCENT), L_1_TrailSL (EVERY 10 PERCENT MOVE 5 PERCENT, or ON CLOSE), journeys as M.SL: SELL|PE|ATM|NONE|30 PERCENT|NONE - Export strategies writes a basket in it, and Template downloads a .zip of it, with examples, and BACKTEST_TEMPLATE.md - the guide to every column and value; the overall stop-loss and target can be rupees or a % of the legs' entry premiums x the lot size - (CE + PE) x MTM % x lot, the lot 65 for NIFTY and 100 for crude oil; the Move SL to cost tick moves the other legs' stop-loss to their entry price when any leg's stop-loss is hit). Each row of the STRATEGIES list has a tick box, "
        "a RUN button (then ✓ and its P&L), a multiplier (1-50 x the lots), slippage %, and Day "
        "(Mon-Fri chips) or DTE (4/3/2/1/0 trading days to expiry chips); edit, copy and delete. The top "
        "row changes multiplier, slippage and Day/DTE for every ticked strategy at once. Choose the "
        "dates (or a quick range: 1/3/6 months, 1-3 years, a January), an India VIX range, then Run "
        "Selected or Run All: the basket's combined result plus each strategy's own - each strategy's "
        "result appears as soon as it finishes (the rest show Waiting), with the basket's total so far, "
        "and a few run at once on the server's spare cores (backtest.workers; Stop keeps what finished). "
        "Change Settings: "
        "each index's lot size Fixed or Variable by date (an editable history of NSE/BSE lot sizes), "
        "the inbuilt slippage (0.5% to start) used unless a strategy sets its own, and 'check strategy "
        "MTM only on candle close' (off: the minute's high and low are checked too), 'a minute reaching both the "
        "stop-loss and the target' (a 1-minute candle cannot say which came first: stop-loss first - the worst case, "
        "as StockMock - the candle's shape, 1-second prices where kept, or target first; every run lists those minutes "
        "and its P&L both ways, and with '1-second prices' a button fetches just those minutes from ICICI Breeze; "
        "the server also downloads NIFTY's past option days at 1 second from Breeze by itself - 2021-2023, newest "
        "first, the nearest weekly expiry's strikes across each day's range and 5 more each side - every 30 minutes "
        "while today's ICICI_BREEZE_SESSION is in .env, until the day's 4,500 Breeze requests are used (job "
        "breeze_backfill; run.py --breeze-status shows how far it has got, --breeze-export DAY gives a day as CSV; "
        "a timeout or Breeze's 'Something went wrong' is asked again after 10, 30 and 90 seconds, and a day it keeps "
        "failing on is left for later while the older days carry on), "
        "and those minutes are settled from them), "
        "and how many minutes "
        "after the open a position carried overnight is first checked. Each strategy's Trade is Intraday, "
        "Overnight (BTST / STBT: out at the exit time of the next trading day) or Positional (options: out "
        "N trading days before expiry, the entry days being the row's DTE chips; futures, stocks and ETFs: "
        "after N trading days; stocks and ETFs also for months or years from daily prices back to 2010, in "
        "at the open of the period's Nth trading day and out at the close of its last). Stop-loss, target, "
        "Wait & Trade and re-entries carry on until the exit, and a level crossed overnight fills at the "
        "next price. Options stay within one expiry; on an expiry day an overnight trade is in the next expiry "
        "(StockMock's 'consider next week for STBT', a Settings tick, on by default), priced from the next "
        "expiry's prices downloaded for the expiry days (run.py --next-expiry-history on the server). Results "
        "show each trade's % return, and the month grid switches between rupees and %. ETF and Stocks "
        "Backtest also have a SIP backtest (an amount every month or year on a date, whole units, optional "
        "yearly step-up: invested, value, profit, XIRR, the deepest fall below the money put in, the same "
        "money at once, year by year) and Monthly & yearly returns (a heatmap of each month's and year's % "
        "change, each month's average and how often it was up). In the "
        "editor choose the entry and exit times and legs, each with lots and a strike rule: ATM points "
        "(ATM-10 to ATM+10), ATM % (the strike nearest the index ± %), closest premium (closest to, at or "
        "above, or at or below a price), straddle width (ATM ± a multiple of the ATM straddle) or a % of "
        "the ATM straddle premium - chosen among the stored strikes. After a leg's stop-loss or target it "
        "can stop, re-enter (same strike, when the premium comes back to the previous entry price), "
        "re-cost (back to the first entry price), re-execute (its entry logic again at the close of the "
        "exit minute: a new strike) - each up to 1-20 times - or start its journey's next leg (a new leg "
        "with its own strike rule, stop-loss, target and what follows them, up to 5 legs deep). Smart Journey "
        "(a tick box; options and crude options) lays each leg out as StockMock does - one row: lots, BUY / SELL, "
        "ATM Point, CALL / PUT, TP %, SL %, TSL Close (revise SL on close) - with its journey as a tree beside the "
        "journey's own legs (L1-1, L1-2...): after SL (or, with '+ SL on Profit?', SL Loss and SL Profit - a "
        "trailing SL that exits in profit) and after TP, a path goes to Stop or to a leg, entered at the next minute "
        "(Next Min) or once its premium moves X% (a SELL's falls - Prem ↓% - a BUY's rises); a leg met earlier on the "
        "path can be repeated ×1 to ×3 a day (following its paths again), and a path stops after 'Moves a day' moves "
        "(2 by default); 'Preview the journey' lists every path, repeats expanded. Each option leg (journey "
        "legs too) has its own Expiry: Weekly, Next Weekly or Monthly (NIFTY all three, SENSEX weekly and next "
        "weekly) - another than the strategy's for intraday strategies; next weekly needs 'run.py "
        "--next-week-history' once on the server. Create Variations (StockMock's, options and crude): the "
        "editor's 'Create Variations' switch opens 'Configure Variations (All Combinations)' - Stop Loss, Take "
        "Profit, Entry Time, Exit Time, and beyond StockMock Wait & Trade and the RBO range end, each From / To / "
        "Gap (% or points, or minutes); every combination becomes a new strategy named after the base with its "
        "values (e.g. 'Straddle · SL 20% · TP 80% · W&T 10%'), an intraday exit not after its entry left out; "
        "the strategy being edited stays as it is. Bulk edit (the ticked strategies' row: '✎ Bulk edit (N)'; "
        "options and crude) changes them at once - Change Index; Add Associated Hedge (a BUY of the closest "
        "premium, a % from the strike or strikes from the ATM on every SELL leg of SELL-only strategies); Remove "
        "Associated Hedge; stop-loss, target and Wait & Trade with one value for the CE legs and another for the "
        "PE legs (empty keeps a leg's own, 0 removes it); the strike - ATM, OTM n, ITM n or closest premium (≈ / ≥ / "
        "≤) - for CE and PE apart; entry, exit and range start / end times (a strategy whose times would not work "
        "is left as it was, named) - with 'Apply to journey legs too' a journey's next legs and a Smart Journey's "
        "legs change as well; a change the server refuses puts them back. What does not fit the basket "
        "(1,000 strategies each) goes into "
        "new baskets of up to 1,000, named '<base> · variations 2', '... 3' (20 baskets a sub-tab). A basket holds "
        "1,000 strategies; the list hides (click the "
        "STRATEGIES bar - the dates and Run stay in view), finds by name, scrolls in its own box (100 rows, "
        "'Show more') and deletes the ticked at once. A run of more than 30 strategies sends each one's figures "
        "at once and its trades and curve when it is opened ('Load its trades and equity curve'); 'Strategies "
        "compared' sorts them by P&L, win %, drawdown, return / MDD, profit factor or expectancy, and a long "
        "run's results are chosen from a list. Protect The Profits (StockMock's; options and crude, "
        "'+ Protect The Profits' under the overall stop-loss / target), in rupees on the whole strategy's P&L: "
        "Lock Minimum Profit (once the profit reaches X, everything exits if it falls back to Y), Trail Profits "
        "(for every X of profit the profit kept rises by Y: 1,000 by 500 keeps 500 at 1,000, 1,000 at 2,000) or "
        "Lock & Trail Profits (the lock, then the trail from the profit that locked it); the best P&L is taken at "
        "each minute's close and checked from the next minute; the exit says 'Profit locked' or 'Profit trailed'; "
        "the template's ProtectProfits column: LOCK 1000 AT 0, TRAIL 1000 BY 500 or both. "
        "Each leg can have a stop-loss and target (in % of its entry price or "
        "points) and Wait & Trade (enter only after its premium moves a set % or points up or down "
        "from its price at the entry time; the B/S button sets it with the side - SELL waits for a fall, BUY "
        "for a rise - and a premium range breakout's edge: SELL the low, BUY the high). Timing follows StockMock: a time is its first second, so "
        "entry at 09:20 is the 09:20 minute's open, the ATM is the strike nearest the index at "
        "09:20:00, Wait & Trade can fire within the 09:20 minute itself, and stop-loss and target are "
        "watched from the entry minute on, filled at their level (a setting fills at a minute's open "
        "when it opened past the level). An entry triggered at a level (Wait & Trade, breakout, "
        "re-entry) fills at the level plus the slippage, as StockMock's do, with stop-loss and target "
        "set from that price (a setting turns this off). Expiries moved by a holiday count as 0 DTE. "
        "The whole position can have an overall stop-loss and target in rupees. A Range Breakout (RBO) "
        "records a range from the first tick of its start time to the first tick of its end time "
        "(e.g. 09:15-09:30), either of each leg's own premium (strike fixed at the range start; the leg "
        "enters at the range high or low, chosen per leg) or of the index (each leg enters at the end "
        "of the minute the index broke, at the strike nearest the index then). Wait & Trade is always "
        "on the premium: with a premium range the range edge is its reference (range high + 10%); after "
        "an index breakout the leg waits for its premium to move from its price at the breakout. Slippage (%) "
        "moves every fill against the trade. Ready-made: short straddle, "
        "strangle, iron condor, long straddle, bull call spread, opening range breakout (buy), range "
        "breakdown straddle (sell). A long run shows its progress and can be stopped. Results: margin "
        "required (an estimate - SPAN-style, index ±7% and IV ±4 points plus 2% exposure, plus premium "
        "of bought options), overall profit and return on margin, strategies run, win rate, average day "
        "and month P&L, max drawdown in rupees and MDD % (Investopedia's formula: (trough - peak) / peak of "
        "the account, i.e. margin plus P&L so far), drawdown and recovery days, special sessions and halts "
        "left out by default (weekend Budget days and disaster-recovery drills, Muhurat evenings, the NSE "
        "halt of 24 Feb 2021 - Settings can include them; each run lists them), "
        "expectancy, return to max drawdown (yearly profit ÷ drawdown), max winning and losing "
        "streaks, profit factor, slippage paid, an equity curve, month-by-month, by year and weekday, "
        "and a trade log (a leg's Trail SL moves its stop-loss: every X % / points in profit move it Y, or reset it at the SL % from each better minute close - exits marked Trailing SL; with Associated hedge ticked, each leg - journey legs too - has a protective option that enters and exits with it, by its own strike rule; the results show the Associated hedge cost); Export as Excel (a workbook like StockMock's: the settings, each day with its DTE, each strategy's settings and figures, every trade with each leg's strike, entry, exit and P&L), CSV, or PDF. The Strategy Builder's 'Backtest these "
        "legs' adds them to the basket as a new strategy. Charges come off when Settings take them - what would have "
        "happened, not a forecast.",
    ),
    Topic(
        "Stock Analysis tab",
        ("analyse", "analyze", "analysis", "stock analysis", "summary", "outlook", "opinion", "fundamental",
         "fundamentals", "screener", "p/e", "pe", "results", "returns", "52-week", "dividend yield", "ai"),
        "The Stock Analysis tab: type a stock (NSE symbol or company name) and press Analyse. It shows the "
        "company and sector, the price and day's change, returns over 1 week to 5 years, the 52-week high "
        "and low, the trend against the 50- and 200-day averages, RSI, yearly volatility, the year's worst "
        "fall, volume against its yearly average, the dividend yield, a 1-year or 5-year chart, and an AI "
        "outlook: positive, mixed, negative or too little to go on, with the reasons, risks and what to "
        "watch, from the last week's news and the price only, written by Google's Gemini (GEMINI_API_KEY, "
        "free); one answer per stock per day; 'Ask again' refreshes it. It is an outlook, never a buy or sell "
        "call or a price target. "
        "Then the Analyst report: press 'Write the analyst report' (attach the annual report, MD&A or concall "
        "transcripts as PDF or text first if you have them - the only way it can read management's tone) and in "
        "a minute or two a seasoned analyst's blunt take appears - fundamentals (growth, margins, cash from "
        "operations against profit, debt, ROE, red flags), management DNA, valuation (P/E and EV/EBITDA "
        "against the stock's own history and its sector peers), the chart's phase (accumulation, markup, "
        "distribution, markdown) with support and resistance and whether volume confirms, three risks, and a "
        "verdict: Buy, Hold or Avoid, conviction out of 10, the price at which it gets interesting and one "
        "line. Written by Gemini (Flash, else Flash-Lite when Flash is busy) - or, with more free AI keys in "
        ".env on the server (GROQ_API_KEY, OPENROUTER_API_KEY, optionally COHERE_API_KEY), by a team - Gemini "
        "Flash and Flash-Lite, Groq, OpenRouter: each document read on "
        "its own, then fundamentals, management, valuation and the chart by different AIs at once, then the verdict; "
        "each part says which AI wrote it ('run.py --ai-check' tries the keys) - from the stock's filings, "
        "ratios, shareholding, price history, today's live price and minutes (VWAP, the day's high and low), peers, "
        "news and your documents (up to 10, 50 MB together); it is kept and shown again, with what it read. An AI's opinion, not advice. '⬇ Download PDF' (by the price alert button) opens the whole "
        "analysis - chart, figures, outlook, report, results, news - in its colours on one page: choose 'Save as "
        "PDF'. Below the report: the last 7 days' news about the stock with its "
        "confirmation status and tone, the last 30 days' filings, corporate actions and brokers' calls. "
        "Prices are the stock's daily candles from Dhan or Upstox, else NSE's end-of-day quotes already stored. "
        "The search suggests close spellings too ('relaince' finds RELIANCE) and offers 'Did you mean'. "
        "About the company: what it does (Wikipedia), industry, founded, headquarters, employees, the chief "
        "executive, chair, management, founders and owners (Wikidata) and the company website, where its "
        "annual reports are. With BHARATSTOCK_API_KEY in .env (bharatstockapi.com, free 50 requests a "
        "day): key ratios (market cap, P/E, P/B, ROE, ROCE, debt/equity, dividend yield, growth), the "
        "shareholding pattern by quarter (promoters, FII, DII, mutual funds, public), quarterly results, "
        "and the yearly profit & loss, balance sheet and cash flow - from companies' statutory filings, "
        "never from NSE's website or Screener, whose terms forbid it.",
    ),
    Topic(
        "Day Trader (Stock Analysis)",
        ("day trader", "day trade", "day trading", "intraday", "opening range", "orb", "breakout", "scanner",
         "scan", "entry", "stop", "target", "time machine", "position size", "how many shares", "risk check",
         "bull flag", "oversold", "setup", "monte carlo"),
        "Stock Analysis -> Day Trader: the rules of 'The Day Trader skill' (Jake Schincariol, MIT licence) on NSE "
        "prices, in four cards. 1 Scanner: Daily setups on NSE's daily closes (20-day closing-high breakout, bull "
        "flag, reclaimed the 20-day average, oversold RSI under 30, oversold bounce) over the NIFTY 50, the F&O "
        "stocks or the NIFTY 500 (30 days of closes needed); Opening-range breakouts (after 09:35, NIFTY 50 or F&O): "
        "which stocks closed a 5-minute bar above their first 15 minutes' high, and when. A match is a chart to look "
        "at, never a stock to buy; click one to plan it. 2 Entry timer and exit plan: the first finished 5-minute bar "
        "after 09:30 to CLOSE above the opening range's high (a wick is not an entry; none after 15:00; optional "
        "volume filter) - waiting (how far), triggered (time and price), expired; then the stop (range midpoint by "
        "default, or range low, a percent, K x ATR, a price - rounded down to the 0.05 tick) and the target (1R, "
        "1.5R, 2R, 3R or a price), out by 15:15; 'Plan ahead' plans at your own price; a date replays a past "
        "session (a weekend or holiday picked: the session before it, said above the card; on a holiday or before "
        "09:15 it shows the last session by itself). 'How to use it' at the top of the view lists the steps. 3 Time Machine: the rest of the day "
        "replayed 10,000 times (seed 19) from the stock's own 5-minute bars of its last 60 sessions, plus the same "
        "rule on each of those sessions - target first, stop first, neither, the price at 15:15, average R and a "
        "verdict (close to a coin flip / leans / strongly toward); a simulation, not a prediction. 4 Size and risk "
        "check: whole shares inside your max loss a trade, position cap, max order and cash (which one decides it), "
        "then PASS or BLOCK against your limits (stop, loss, reward:risk, the day's loss and trades, entry window, "
        "order size). Your limits are kept in the browser. Prices: a day's 1-minute candles from Dhan, else Upstox "
        "(when Dhan is not set up, fails or sends nothing). Long trades only; it never places an order.",
    ),
    Topic(
        "ETFs tab",
        ("etf", "etfs", "nav", "premium", "discount", "inav", "niftybees", "goldbees", "tracking error",
         "tracking", "screener", "liquidity", "amfi"),
        "The ETFs tab: every NSE-listed ETF against its NAV (from AMFI's public daily NAV file). Screener: "
        "price, NAV, premium or discount (now - against today's NAV estimated from the last NAV and the move today "
        "of what it follows: NIFTY 50, SENSEX, BANK NIFTY, FIN NIFTY, MIDCAP SELECT, MCX gold or silver, marked est. - "
        "else at the last close), 1M / 3M / 1Y returns, momentum, distance from the 52-week high and traded value a "
        "day; filter by kind (Gold, Silver, Liquid, Debt, International, Nifty 50 / Sensex, Bank, IT, factor, sector, "
        "mid & small cap, broad market), liquid only, with a NAV; rank by discount, premium, momentum, nearness to the "
        "high, traded value or returns. The first time, 'Fetch their prices' gets the ETFs' daily candles from Dhan or "
        "Upstox (then kept up to date each evening) - Upstox whenever Dhan fails in any way or sends no prices. Analysis: one ETF - NAV, premium now and at the close, its usual "
        "premium and its history, returns, chart, tracking against its index (a year's difference and tracking error "
        "for NIFTY 50, NIFTY BANK and SENSEX ETFs), liquidity (traded value, volume, bid-ask spread), the most traded "
        "ETFs of its kind, and an AI report (Accumulate, Hold or Avoid). Alerts: the bell on an ETF, or Price alerts "
        "-> 'ETF: discount to NAV' or 'premium to NAV' - a Telegram message when it trades that far from its NAV.",
    ),
    Topic(
        "Commodities tab",
        ("commodity", "commodities", "mcx", "gold", "silver", "crude", "oil", "natural gas",
         "copper", "zinc", "aluminium", "cotton", "metals", "bullion"),
        "Commodities has two parts. Commodity Market shows live MCX futures prices - gold, "
        "silver, crude oil, natural gas, copper, aluminium, zinc, lead, nickel, mentha oil, "
        "cotton and cardamom - each through its nearest contract with more than 3 days to "
        "expiry, named on the card; prices need the owner's Dhan token or Upstox analytics token (each card "
        "says which one it came from). Commodity News "
        "collects commodity stories from every feed plus dedicated commodity feeds, grouped "
        "as Gold & Silver, Energy, Base Metals and Agri; click a headline for the summary and "
        "the original.",
    ),
    Topic(
        "Stock view (chart and analysis)",
        ("chart", "candle", "candlestick", "analysis", "stock", "price", "graph", "symbol",
         "company", "open", "click", "drawer", "panel", "volatility", "range", "delivery"),
        "Click any stock symbol anywhere - in a table, the ticker tape at the top, a bar in a "
        "chart - or type a name in the search box at the top (press / to jump to it). A panel "
        "opens with a candlestick chart of its daily prices and volume (years of daily candles from "
        "Dhan or Upstox, with NSE's end-of-day file for delivery) - and, from 09:15 on a trading day, "
        "today live from the quote, tagged 'Live' with the source and time and refreshed every 10 "
        "seconds while open - dots on the "
        "days the stock had confirmed news (hover for the headlines), where the price sits "
        "in its range, figures such as day change, 5-session and period return, average "
        "volume, volume against its 20-day average, delivery % and daily volatility, how the "
        "stock moved after each kind of news before, its corporate actions, and - listed "
        "separately, never on the chart - anything unconfirmed about it. Add it to Hot Stocks "
        "from the button at the top of the panel. Press Esc to close.",
    ),
    Topic(
        "Search and filters",
        ("search", "filter", "find", "dividend", "bonus", "split", "buyback", "results",
         "orders", "merger", "acquisition", "chip", "status", "sentiment", "look for"),
        "Every tab has a search box and filters under its title. Type a stock symbol, company "
        "name or words from a headline, and click filter chips such as Dividend, Bonus, Split, "
        "Buyback, Rights, Results, Orders & contracts, M&A, Fund raising, Board meeting, "
        "Management, Rating or Legal & regulatory. Some tabs also filter by status and "
        "sentiment. On News Feed, Corporate Actions, Business Events, Official Announcements "
        "and Rumours the search covers everything stored, not just the rows on screen. Clear "
        "resets the filters. To find one company quickly, use the search box at the very top.",
    ),
    Topic(
        "Full headlines and source links",
        ("headline", "full", "cut", "truncated", "dots", "ellipsis", "source", "link",
         "original", "where", "from", "article", "pdf", "read more"),
        "Long headlines are shortened with … in the tables. Click a headline to open its "
        "details under the row: the full original headline from every source that carried "
        "it, when each published it, and an 'Open source' link to the original article or the "
        "exchange's filing (often a PDF). Click the headline again to close it.",
    ),
    Topic(
        "News Feed tab",
        ("news", "feed", "events", "articles", "deduplicated", "latest", "sources"),
        "News Feed lists events - one row per real-world event, combining every source that "
        "reported it - with time, confirmation status, sentiment, event type, the stock it is "
        "about and how many sources carried it. Below are the articles as collected, and any "
        "item whose publish time could not be read (kept, but left out of time windows).",
    ),
    Topic(
        "Nifty 500 (News Feed)",
        ("nifty 500", "nifty500", "500", "n500", "highlight", "highlighted", "violet", "large", "midcap",
         "smallcap"),
        "News Feed -> Nifty 500 shows only news about stocks in NSE's Nifty 500 index, with the same "
        "search, chips and status / sentiment filters as the News Feed, and counts: members, stocks "
        "with news, events by status. A story counts when the stock it was linked to is a member - "
        "nothing is guessed from a headline. In Corporate Actions, Big Orders, Official Announcements "
        "and Rumours a Nifty 500 stock is highlighted: a violet 'Nifty 500' tag by its symbol and its "
        "row tinted, with a line saying how many rows are. The Pre-Market report lists its Nifty 500 "
        "stocks after Hot Stocks, its Markdown version lists all of them and the India Daybook tags "
        "them [Nifty 500]; Telegram news and price alerts tag them '🟣 Nifty 500'. The list is NSE's own, refreshed with the security master at 07:45 "
        "IST on trading days.",
    ),
    Topic(
        "Pre-Market tab",
        ("pre-market", "premarket", "morning", "window", "overnight", "report", "incomplete",
         "coverage", "gap", "gaps", "daybook", "complete", "key risks", "global"),
        "Pre-Market is the report for the next session: everything from the previous trading "
        "day 15:00 IST to 08:30 IST today (on a Monday that includes Friday evening and the "
        "weekend). It is organised sector -> stock -> news, with your Hot Stocks pinned at the "
        "top, then the Nifty 500 stocks with news (highlighted in the sectors too), key risks, "
        "rumours kept separate, global factors and market context. "
        "'INCOMPLETE' means at least one source did not cover the whole window - for example "
        "a feed that only reaches back a few hours, a source that failed, or time when the "
        "system was not running. The sources with gaps and the reason are listed right under "
        "the label and in the Source coverage table at the bottom. It is shown on purpose, so "
        "a quiet night is never mistaken for full coverage. Regenerate now rebuilds it; "
        "Markdown and India Daybook open printable versions - the Markdown lists every Nifty 500 "
        "stock with news (the page shows the first 30) and marks them in its sectors, and the "
        "Daybook ends a Nifty 500 stock's line with [Nifty 500] and counts them in its summary.",
    ),
    Topic(
        "Live Market tab",
        ("live", "real-time", "realtime", "quote", "ltp", "broker", "delayed", "price now"),
        "Live Market shows price, change, volume, volume against its 20-day average, "
        "volatility, alerts and related news for your watched stocks, from Dhan's or Upstox's live market "
        f"data. {PAUSED}",
    ),
    Topic(
        "Live ticks (prices updating as they trade)",
        ("tick", "ticks", "tick by tick", "live ticks", "streaming", "websocket", "flash", "updating", "nanosecond"),
        "With the server's Upstox analytics token, every price on the page changes as it trades - each tick from "
        "Upstox's live feed is pushed to the page at once, not at the next refresh, with a short green or red flash: "
        "the Market strip, Top Gainers and Watchlist, the ticker tape, Live Market, the option chain's LTP, volume and "
        "OI, Commodities, Hot Stocks, the ETF screener and analysis, Stock Analysis, the stock view and price alerts. "
        "The 'live ticks' pill at the top says whether they are flowing ('waiting': no token or the feed is not "
        "connected - outside market hours it waits; 'quiet': nothing on the page has traded for a while). As fast as "
        "the exchange trades: several ticks a second on busy instruments (no feed sends nanosecond updates).",
    ),
    Topic(
        "Corporate Actions (News Feed)",
        ("corporate", "actions", "dividend", "split", "bonus", "buyback", "rights", "ex-date",
         "record", "qip", "preferential", "merger", "demerger"),
        "News Feed -> Corporate Actions groups the exchange's published schedules - M&A, splits, bonus "
        "issues, dividends, buybacks, rights, preferential issues, QIPs and fund raising - "
        "each with ex-date, record date, amount per share or ratio, and purpose. Below them is "
        "news classified as corporate actions. Use the Dividend, Bonus, Split and other chips "
        "to narrow it down.",
    ),
    Topic(
        "Big Orders / Business Events (News Feed)",
        ("business", "orders", "order", "contract", "project", "expansion", "capex",
         "partnership", "government", "big order"),
        "News Feed -> Big Orders / Business Events shows orders, contracts, government orders, projects, "
        "expansion, capex and partnerships, grouped by sector, with counts for each kind at the "
        "top. The chips filter by kind.",
    ),
    Topic(
        "Official Announcements (News Feed)",
        ("official", "announcements", "filings", "nse", "bse", "sebi", "rbi", "exchange",
         "clarification", "lag"),
        "News Feed -> Official Announcements is the primary record: NSE, BSE, company, SEBI and RBI filings "
        "with the exchange's own times, a link to each filing, clarifications (how a report "
        "gets confirmed or denied) and gaps between when the exchange received and published "
        "a filing.",
    ),
    Topic(
        "Unofficial / Rumours (News Feed)",
        ("rumour", "rumours", "rumor", "unofficial", "unconfirmed", "reported", "leak", "talks"),
        "News Feed -> Unofficial / Rumours lists only items that are not confirmed - rumoured, unconfirmed "
        "and reported (news only, no official filing yet) - newest first within each, kept "
        "apart so they are never read as fact. Confirmed items are never shown here.",
    ),
    Topic(
        "Global News tab",
        ("global", "world", "international", "trump", "fed", "tariff", "tariffs", "wall",
         "nasdaq", "dow", "government", "gov", "policy", "foreign", "america", "china"),
        "Global News is world news that can move Indian markets, in four lists. News: world "
        "indexes, big global stocks, bonds, oil, gold, currencies and economic data. Gov News: "
        "government and central-bank action, foreign or Indian - tariffs, sanctions, trade "
        "deals, rate decisions, budgets, taxes, wars. Trump: his statements, speeches and "
        "actions, including everything the White House publishes; his own X and Truth Social "
        "posts cannot be collected directly, so they appear when a news outlet reports them. "
        "Rumours: unconfirmed world items (unnamed sources, talks, plans being weighed), kept "
        "out of the other three. 'India angle only' keeps items that name India directly; the "
        "period picker looks back up to 14 days; click a headline for its summary and a link "
        "to the original. These items never enter the News Feed or the Pre-Market report.",
    ),
    Topic(
        "Confirmation statuses",
        ("confirmed", "reported", "unconfirmed", "rumour", "denied", "status", "mean",
         "meaning", "badge"),
        "CONFIRMED: an official source (exchange filing, regulator, the company) states it. "
        "REPORTED: news outlets report it, not yet confirmed officially. UNCONFIRMED: a weak or "
        "single report. RUMOUR: speculation. DENIED: officially denied. Rumours are never mixed "
        "into confirmed lists.",
    ),
    Topic(
        "Stock Movers tab",
        ("movers", "movement", "alert", "7%", "spike", "jump", "fall", "scan"),
        "Stock Movers lists movement alerts - a stock moving past the configured threshold "
        "(for example 7% within a window) - with the reference point, volume ratio, price band "
        "and whether it was investigated. A stock still moving gets a new alert at each step of "
        "its day's move from the previous close (5%, 7%, 10%, 15%, 20%), once a step a day. "
        "A volatility alert needs a real move behind it (1%). 'Why?' starts an investigation; "
        f"'Run a scan now' checks immediately. {PAUSED}",
    ),
    Topic(
        "Why Is This Stock Moving? tab",
        ("why", "moving", "investigation", "investigate", "reason", "cause", "explain move"),
        "Why Is This Stock Moving? shows investigations of big moves: when the move started "
        "compared with when news appeared, the evidence found, and a conclusion worded only as "
        "strongly as the evidence allows. It never claims news caused a move. Each row's "
        "'Move (then)' is the move when its alert fired; 'Now' is the stock's change from the "
        "previous close, live. 'Investigate now' with an NSE symbol runs a fresh investigation "
        "from the live price, dated from the day's low (high for a fall). The search box searches "
        "every investigation. 'Market-wide' means 25 or more other stocks moved the same way, "
        f"counting only price moves. {PAUSED}",
    ),
    Topic(
        "History tab",
        ("history", "past", "backtest", "reaction", "previous", "similar", "statistics",
         "calibration", "research"),
        "History searches previous events and shows how the stock moved afterwards (gap, "
        "session move, move beyond the market, +1/+5 sessions, volume). It answers five "
        "research questions from stored data, shows what typically followed each kind of "
        "event, lets you backtest a rule, and checks whether the ranking matched what "
        "followed. It describes the past - it is not a forecast or advice.",
    ),
    Topic(
        "Hot Stocks tab (watchlist)",
        ("hot", "watchlist", "watch", "favourite", "favorite", "add", "remove", "pin", "track"),
        "Hot Stocks has three parts: My Hot Stocks, Price alerts and Upgrades & Downgrades (brokers' calls). "
        "My Hot Stocks is your own watchlist, private to your account - nobody else, not even "
        "the owner, can see which stocks are on it. Add a stock by typing its symbol, BSE "
        "code, ISIN or name and clicking Add, or with '+ Hot' on any stock row in any tab, or "
        "from the stock view. Your watched stocks are pinned at the top of your copy of the "
        "Pre-Market report. The table shows the last close, day change and a 30-session "
        "chart. If a name matches more than one company you are asked to choose. The bell on a "
        "row sets a price alert on that stock.",
    ),
    Topic(
        "Price alerts",
        ("price", "alert", "alerts", "level", "target", "trigger", "reaches", "above", "below", "bell",
         "notify", "crosses", "stoploss", "breakout"),
        "Price alerts send you a Telegram message when a price gets to your level. Open Hot "
        "Stocks -> Price alerts and press New price alert (or the bell on a Hot Stock, or in "
        "Stock Analysis). Pick a stock or ETF, an index (NIFTY, BANKNIFTY, SENSEX and others) or "
        "an MCX commodity (CRUDEOIL, GOLD, SILVER...), then: rises to a price, falls to a price, "
        "or is up or down a percentage today. Choose once (it switches itself off after the "
        "message) or once a day, and add a note if you like. The server checks live prices from "
        "Dhan (or Upstox) every 15 seconds while that market is open, and sends the message to your own "
        "connected Telegram - connect it first from your name at the top right -> Telegram "
        "alerts. A level the price has already reached is refused. The list shows each alert's "
        "live price, how far it has to go, and when it was sent; switch one off or on, or delete "
        "it. In Telegram, /alerts lists the ones that are on. Your alerts are private to you.",
    ),
    Topic(
        "Upgrades & Downgrades (Hot Stocks)",
        ("upgrade", "upgrades", "downgrade", "downgrades", "broker", "brokers", "brokerage", "rating",
         "ratings", "target price", "research", "report", "reports", "recommendation", "recommendations",
         "coverage", "trendlyne", "pdf", "upside"),
        "Hot Stocks -> Upgrades & Downgrades lists brokers' calls on stocks - rating (Buy, "
        "Accumulate, Hold/Neutral, Reduce, Sell), target price and upside against the last NSE "
        "close - as Moneycontrol, ET, Mint, Financial Express and other outlets reported them; "
        "each card links to its article, and a call several outlets carried shows them all. "
        "Filters: All, Buy, Sell/Reduce, Upgrades, Downgrades, New coverage, Highest upside; a "
        "period (1 week to 1 year), a stock or broker search and a broker list. On the side: how "
        "many Buy/Hold/Sell calls there were, and the most researched stocks. An upgrade or "
        "downgrade is what the headline says, or a rating better or worse than that broker's "
        "previous call seen here (marked *). Brokers' PDF reports are not collected: the sites "
        "that gather them (Trendlyne, for one) do not allow copying their data, so the article "
        "is the source. These are brokers' opinions as reported - not advice from this dashboard.",
    ),
    Topic(
        "System tab",
        ("system", "sources", "jobs", "scheduler", "database", "health", "working", "failed"),
        "System shows the database, each news source and whether it is working, the scheduled "
        "jobs and when they last ran, the exact pre-market window for any date and per-source "
        "coverage. Useful when something looks missing.",
    ),
    Topic(
        "Look, theme and refresh",
        ("dark", "light", "theme", "mode", "refresh", "update", "reload", "ticker", "colour",
         "color"),
        "The moon button switches dark and light mode (remembered on that device). The page "
        "refreshes itself every few seconds while it is open; the Refresh button does it now. "
        "The ticker tape under the top bar shows NIFTY 50 closes - click one to open it. "
        "Green means up and red means down everywhere.",
    ),
    Topic(
        "Accounts, sign-in and the link",
        ("account", "accounts", "link", "login", "sign", "signup", "register", "create",
         "username", "password", "logout", "forgot", "reset", "phone", "access", "telegram",
         "url", "share", "friends", "users"),
        "Everyone has their own account: on the sign-in page choose 'Create an account' and "
        "pick a username (letters and numbers, 3-20 characters) and a password - no email or "
        "phone number. Your name at the top right opens your account menu: change password "
        "and sign out. There is no email, so a forgotten password can only be reset by the "
        "owner of the dashboard, from the Accounts tab that only the owner's master account "
        "has; it shows how many accounts exist but never anyone's Hot Stocks. The dashboard "
        "is reached through a free Cloudflare link, which changes when the server restarts - "
        "ask the owner for the new one. The assistant cannot see or change any password.",
    ),
    Topic(
        "Telegram alerts",
        ("telegram", "alert", "alerts", "notify", "notification", "message", "phone",
         "connect", "bot", "stop", "mute", "pause"),
        "Telegram alerts send you a message when news or a filing arrives for your own Hot "
        "Stocks. Click your name at the top right, choose Telegram alerts and press Connect: "
        "it opens the bot in Telegram, you press Start, and you are connected - no phone "
        "number needed. You choose what to get: official filings and confirmations, news "
        "reports, and unconfirmed items (off by default, and always sent in their own "
        "message marked as not verified). Routine compliance filings are left out. A report "
        "that is later confirmed or denied is sent once more as an update. In Telegram, "
        "/stop pauses alerts, /link gives the current dashboard link, /alerts lists your price "
        "alerts and /status shows what is connected. The Hot Stocks tab shows whether alerts "
        "are on. Price alerts (Hot Stocks -> Price alerts) arrive in the same chat. A stock in "
        "the Nifty 500 is tagged '🟣 Nifty 500' after its name in these messages.",
    ),
    Topic(
        "Where the assistant is",
        ("assistant", "chat", "ai", "gemini", "bot", "ask", "logo", "brain", "open", "close",
         "button", "where"),
        "The assistant lives in the brain logo at the top left: double-click it (double-tap "
        "on a phone) and the chat opens from it; the ✕ closes it, or double-click the logo "
        "again. It explains how to use the dashboard - it cannot see news, prices or anyone's "
        "account.",
    ),
    Topic(
        "Data limits",
        ("data", "limit", "delay", "end-of-day", "eod", "accurate", "missing", "why not",
         "advice", "buy", "sell", "invest", "recommend", "target", "prediction"),
        "Prices are NSE end-of-day closes, and live only while the owner's Dhan token is set "
        "(it is renewed daily). While it is, the server also stores each day's option prices "
        "and full option chains for the Simulator and Analysis. History grows by "
        "one session each trading day. News is only what the configured sources published; "
        "gaps are shown rather than hidden. Nothing here is investment advice: the dashboard "
        "reports what happened and where it came from, never what to buy or sell.",
    ),
)


def guide_text() -> str:
    """The whole guide, as one reference text."""
    return "\n\n".join(f"## {topic.title}\n{topic.text}" for topic in TOPICS)


_WORD = re.compile(r"[a-z0-9%&-]+")


def best_topics(question: str, *, tab: str | None = None, limit: int = 2) -> list[Topic]:
    """The topics that best match a question, by shared words.

    The open tab counts a little, so "what is this?" on the Market tab gets
    the Market topic.
    """
    words = set(_WORD.findall((question or "").lower()))
    tab_word = (tab or "").replace("_", " ").lower()
    scored = []
    for index, topic in enumerate(TOPICS):
        score = 0.0
        for keyword in topic.keywords:
            if " " in keyword or "-" in keyword:
                score += 2 if keyword in (question or "").lower() else 0
            elif keyword in words:
                score += 1
        if tab_word and tab_word.split()[0] in topic.title.lower():
            score += 0.5
        scored.append((score, -index, topic))
    scored.sort(reverse=True)
    top = scored[0][0]
    # A second topic only when it matches nearly as well as the first: one
    # shared word like "why" is not a reason to add another tab's help.
    best = [topic for score, _, topic in scored if score >= 1 and score >= top * 0.75][:limit]
    return best or [TOPICS[0]]


def guide_answer(question: str, *, tab: str | None = None) -> str:
    """An answer from the guide alone, for when Gemini is not set up."""
    return "\n\n".join(f"**{topic.title}**\n{topic.text}" for topic in best_topics(question, tab=tab))


def system_prompt(tab: str | None) -> str:
    """Gemini's instructions: the guide, and what it must never do."""
    where = f"The person is on the '{tab.replace('_', ' ')}' tab." if tab else ""
    return (
        "You are the help assistant inside the 'Stock Market Intelligence' dashboard, an "
        "Indian stock-market news and end-of-day market tool. Help people use it: explain "
        "what each tab shows, where to find things and how the features work, using only the "
        "guide below.\n"
        "Rules:\n"
        "- You cannot see anything stored in the dashboard. Never state or guess prices, "
        "news, figures or events; say which tab or feature shows them.\n"
        "- Never give investment advice, recommendations, targets or predictions, and never "
        "say a rumour is true. If asked, say you cannot and point to the tab with the facts.\n"
        "- If a question is not about using the dashboard, say briefly that you only help "
        "with the dashboard.\n"
        "- Answer in plain, simple English in under 150 words. Put tab and button names in "
        "**bold**. Use short bullet points for steps.\n"
        f"{where}\n\nGUIDE\n\n{guide_text()}"
    )


__all__ = ["TOPICS", "Topic", "best_topics", "guide_answer", "guide_text", "system_prompt"]
