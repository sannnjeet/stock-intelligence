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


#: Said of each tab that needs live prices while no broker API is set up.
PAUSED = (
    "It is paused for now and not shown: it needs live prices, which only a broker API "
    "gives, and none is set up yet. End-of-day top gainers and losers are on the Market tab."
)

TOPICS: tuple[Topic, ...] = (
    Topic(
        "What this dashboard is",
        ("what", "dashboard", "about", "overview", "purpose", "help", "start", "tabs", "use"),
        "An Indian stock-market news and end-of-day market tool. It collects news, NSE/BSE "
        "filings, corporate actions and regulator announcements, groups reports of the same "
        "thing into one event, marks how confirmed each one is, and ranks what matters before "
        "the market opens. The tabs across the top are: Market, News Feed, Pre-Market, Live "
        "Market, Corporate Actions, Big Orders / Business Events, Official Announcements, "
        "Unofficial / Rumours, Stock Movers, Why Is This Stock Moving?, History, Hot Stocks and "
        "System. It shows facts and where they came from; it never gives buy or sell advice.",
    ),
    Topic(
        "Market tab",
        ("market", "breadth", "gainers", "losers", "advancing", "declining", "sector", "heat",
         "heatmap", "active", "volume", "nifty", "index", "overview", "trend"),
        "The Market tab summarises the latest trading session from NSE's end-of-day file: how "
        "many stocks rose, fell or stayed flat, the advance/decline ratio, top gainers and "
        "losers among NIFTY 500 members, the most traded stocks by value, unusual volume "
        "against each stock's 20-session average, and a sector heat map (median move per "
        "sector). The line chart is an equal-weight average of the NIFTY 50 members' closes, "
        "base 100 - not the official index. These are closing prices, not live prices. Click "
        "any stock or bar to open that stock's own view.",
    ),
    Topic(
        "Stock view (chart and analysis)",
        ("chart", "candle", "candlestick", "analysis", "stock", "price", "graph", "symbol",
         "company", "open", "click", "drawer", "panel", "volatility", "range", "delivery"),
        "Click any stock symbol anywhere - in a table, the ticker tape at the top, a bar in a "
        "chart - or type a name in the search box at the top (press / to jump to it). A panel "
        "opens with a candlestick chart of the stored end-of-day prices and volume, dots on the "
        "days the stock had confirmed news (hover for the headlines), where the last close sits "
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
        "Pre-Market tab",
        ("pre-market", "premarket", "morning", "window", "overnight", "report", "incomplete",
         "coverage", "gap", "gaps", "daybook", "complete", "key risks", "global"),
        "Pre-Market is the report for the next session: everything from the previous trading "
        "day 15:00 IST to 08:30 IST today (on a Monday that includes Friday evening and the "
        "weekend). It is organised sector -> stock -> news, with your Hot Stocks pinned at the "
        "top, key risks, rumours kept separate, global factors and market context. "
        "'INCOMPLETE' means at least one source did not cover the whole window - for example "
        "a feed that only reaches back a few hours, a source that failed, or time when the "
        "system was not running. The sources with gaps and the reason are listed right under "
        "the label and in the Source coverage table at the bottom. It is shown on purpose, so "
        "a quiet night is never mistaken for full coverage. Regenerate now rebuilds it; "
        "Markdown and India Daybook open printable versions.",
    ),
    Topic(
        "Live Market tab",
        ("live", "real-time", "realtime", "quote", "ltp", "broker", "delayed", "price now"),
        "Live Market shows price, change, volume, volume against its 20-day average, "
        "volatility, alerts and related news for your watched stocks. Real-time prices need a "
        "broker API token set up by the owner (see the README's broker section). "
        f"{PAUSED}",
    ),
    Topic(
        "Corporate Actions tab",
        ("corporate", "actions", "dividend", "split", "bonus", "buyback", "rights", "ex-date",
         "record", "qip", "preferential", "merger", "demerger"),
        "Corporate Actions groups the exchange's published schedules - M&A, splits, bonus "
        "issues, dividends, buybacks, rights, preferential issues, QIPs and fund raising - "
        "each with ex-date, record date, amount per share or ratio, and purpose. Below them is "
        "news classified as corporate actions. Use the Dividend, Bonus, Split and other chips "
        "to narrow it down.",
    ),
    Topic(
        "Big Orders / Business Events tab",
        ("business", "orders", "order", "contract", "project", "expansion", "capex",
         "partnership", "government", "big order"),
        "Big Orders / Business Events shows orders, contracts, government orders, projects, "
        "expansion, capex and partnerships, grouped by sector, with counts for each kind at the "
        "top. The chips filter by kind.",
    ),
    Topic(
        "Official Announcements tab",
        ("official", "announcements", "filings", "nse", "bse", "sebi", "rbi", "exchange",
         "clarification", "lag"),
        "Official Announcements is the primary record: NSE, BSE, company, SEBI and RBI filings "
        "with the exchange's own times, a link to each filing, clarifications (how a report "
        "gets confirmed or denied) and gaps between when the exchange received and published "
        "a filing.",
    ),
    Topic(
        "Unofficial / Rumours tab",
        ("rumour", "rumours", "rumor", "unofficial", "unconfirmed", "reported", "leak", "talks"),
        "Unofficial / Rumours lists only items that are not confirmed - rumoured, unconfirmed "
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
        "and whether it was investigated. 'Why?' starts an investigation; 'Run a scan now' "
        f"checks immediately. {PAUSED}",
    ),
    Topic(
        "Why Is This Stock Moving? tab",
        ("why", "moving", "investigation", "investigate", "reason", "cause", "explain move"),
        "Why Is This Stock Moving? shows investigations of big moves: when the move started "
        "compared with when news appeared, the evidence found, and a conclusion worded only as "
        f"strongly as the evidence allows. It never claims news caused a move. {PAUSED}",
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
        "Hot Stocks is your own watchlist, private to your account - nobody else, not even "
        "the owner, can see which stocks are on it. Add a stock by typing its symbol, BSE "
        "code, ISIN or name and clicking Add, or with '+ Hot' on any stock row in any tab, or "
        "from the stock view. Your watched stocks are pinned at the top of your copy of the "
        "Pre-Market report. The table shows the last close, day change and a 30-session "
        "chart. If a name matches more than one company you are asked to choose.",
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
        "/stop pauses alerts, /link gives the current dashboard link and /status shows what "
        "is connected. The Hot Stocks tab shows whether alerts are on.",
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
        "Prices are NSE end-of-day closes unless a broker feed is set up, and history grows by "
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
