"""Dashboard section metadata.

The dashboard has ten sections (spec section 15). Phase 1 delivers the shell,
so each section declares which phase fills it and whether it has real data
yet. The UI renders that state explicitly instead of showing an empty panel
that looks like "no news today".
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from backend.api.state import get_state

router = APIRouter()

#: (id, title, phase that delivers it, what it will show)
SECTIONS: list[tuple[str, str, int, str]] = [
    (
        "market",
        "Market",
        8,
        "Breadth, top gainers and losers, most active stocks, unusual volume and sector "
        "moves from NSE's end-of-day file - closing prices, not a live feed.",
    ),
    (
        "news",
        "News Feed",
        2,
        "Everything collected, deduplicated into events, with each item's source, "
        "exact timestamp, confirmation status and sentiment. Its sub-tabs: Nifty 500, "
        "Corporate Actions, Big Orders / Business Events, Official Announcements and "
        "Unofficial / Rumours - the last four with Nifty 500 stocks highlighted.",
    ),
    (
        "global",
        "Global News",
        8,
        "World news that can move Indian markets, in four lists: News (world indexes and "
        "big global stocks), Gov News (government and central-bank action), Trump (his "
        "statements, speeches and actions) and Rumours (unconfirmed, kept apart).",
    ),
    (
        "commodities",
        "Commodities",
        8,
        "Commodity Market: live MCX futures prices (gold, silver, crude, natural gas, base metals, "
        "agri) while a Dhan token is set. Commodity News: commodity stories from every feed, "
        "grouped as gold & silver, energy, base metals and agri.",
    ),
    (
        "backtest",
        "Backtest",
        8,
        "Strategies replayed over years of stored prices: Options (NIFTY, SENSEX) and Crude oil "
        "StockMock-style - baskets, Wait & Trade, Range Breakout, re-entries and journeys - and "
        "ETFs and Stocks by rules on daily prices (dips, averages, RSI, breakouts) or by the clock, "
        "each with its results.",
    ),
    (
        "stock_analysis",
        "Stock Analysis",
        8,
        "Search a stock and press Analyse: its price summary (returns from a week to five years, "
        "52-week range, trend, volatility), the last week's news, filings, corporate actions, "
        "brokers' calls and an AI outlook on them - an outlook, not advice.",
    ),
    (
        "etfs",
        "ETFs",
        8,
        "Every NSE ETF against its NAV (AMFI's daily file): a screener - premium / discount, momentum, "
        "distance from the 52-week high, liquidity, by kind - and one ETF's analysis: price vs NAV, how "
        "closely it tracks its index, liquidity, returns, chart and an AI report. Premium / discount alerts "
        "on Telegram are set from Price alerts.",
    ),
    (
        "premarket",
        "Pre-Market",
        5,
        "Exact overnight window, market context, sector -> stock -> news -> timestamp, "
        "confirmed / reported / unconfirmed splits, key risks and per-source coverage.",
    ),
    (
        "live",
        "Live Market",
        6,
        "NSE/BSE price, change %, volume, volume anomaly, volatility, alerts and related news.",
    ),
    (
        "nifty500",
        "Nifty 500",
        2,
        "News about the stocks in NSE's Nifty 500 index only - the same events as the "
        "News Feed, each with its source, timestamp, confirmation status and sentiment, "
        "kept to the stock it was linked to; nothing guessed from a headline.",
    ),
    (
        "corporate_actions",
        "Corporate Actions",
        4,
        "M&A, split, bonus, dividend, buyback, rights, preferential, QIP and fund raising, "
        "each in its own group.",
    ),
    (
        "business_events",
        "Big Orders / Business Events",
        4,
        "Orders, contracts, government orders, projects, expansion, capex and partnerships.",
    ),
    (
        "announcements",
        "Official Announcements",
        3,
        "NSE, BSE, company filings and regulatory announcements, with exchange receipt and "
        "dissemination times.",
    ),
    (
        "rumours",
        "Unofficial / Rumours",
        3,
        "Unconfirmed and rumour items, kept strictly separate from confirmed information.",
    ),
    (
        "movers",
        "Stock Movers",
        6,
        "Unusual movements with their trigger, reference point, volume ratio and investigation "
        "status.",
    ),
    (
        "investigation",
        "Why Is This Stock Moving?",
        7,
        "Per-stock investigation: movement timing vs news timing, evidence found, and "
        "evidence-based wording only.",
    ),
    (
        "history",
        "History",
        9,
        "Search previous events, news and price reactions; similar-event statistics computed "
        "from stored data only.",
    ),
    (
        "hot_stocks",
        "Hot Stocks",
        4,
        "Your own watchlist, private to your account: price, volume ratio, price band "
        "distance, latest filings, "
        "upcoming events, active alerts, note and tags.",
    ),
]

#: Sections shown as sub-tabs of another tab rather than in the top row:
#: Nifty 500, Corporate Actions, Big Orders, Official Announcements and Rumours
#: sit under News Feed, each still its own list with its own filters.
PARENTS = {
    "nifty500": "news",
    "corporate_actions": "news",
    "business_events": "news",
    "announcements": "news",
    "rumours": "news",
}

#: Tabs that need live prices: shown only while a Dhan or Upstox token is set.
LIVE_PRICE_SECTIONS = {"live", "movers", "investigation"}

#: Phases completed so far. Updated as each phase lands.
COMPLETED_PHASES = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10}


@router.get("/sections", summary="Dashboard sections and what is available yet")
def sections() -> dict[str, Any]:
    state = get_state()
    paused = set(state.settings.dashboard.paused_sections)
    from backend.market_data import live

    live_prices = live.configured()
    if live_prices:
        # The live-price tabs only wait for live prices; with Dhan or Upstox they return.
        paused -= LIVE_PRICE_SECTIONS
    return {
        "current_phase": max(COMPLETED_PHASES),
        "completed_phases": sorted(COMPLETED_PHASES),
        "default_tab": state.settings.dashboard.default_tab,
        "refresh_seconds": state.settings.dashboard.refresh_seconds,
        # Faster for the live-price tabs while Upstox's live feed is up: they then read memory.
        "live_refresh_seconds": state.settings.dashboard.live_refresh_seconds if _feed_connected() else 0,
        "separate_rumour_section": state.settings.dashboard.separate_rumour_section,
        # Published so the dashboard can act on them. Both were read from
        # config and then ignored, which told the user they had turned a
        # panel off while it stayed on screen.
        "show_source_status_panel": state.settings.dashboard.show_source_status_panel,
        "show_coverage_panel": state.settings.dashboard.show_coverage_panel,
        # Taken off the dashboard for now (dashboard.paused_sections) - the
        # live-price tabs while no broker API is set up. Listed so the reason
        # can be given; not shown as tabs.
        "paused_note": (
            "Live Market, Stock Movers and Why Is This Stock Moving? are paused: they need "
            "live prices - a Dhan token or an Upstox analytics token in .env brings them back."
            if paused & LIVE_PRICE_SECTIONS
            else None
        ),
        "sections": [
            {
                "id": section_id,
                "title": title,
                "phase": phase,
                "available": phase in COMPLETED_PHASES,
                "paused": section_id in paused,
                "parent": PARENTS.get(section_id),
                "description": description,
            }
            for section_id, title, phase, description in SECTIONS
        ],
    }



def _feed_connected() -> bool:
    from backend.market_data import upstox_stream

    return upstox_stream.stream().connected


__all__ = ["router", "SECTIONS", "COMPLETED_PHASES", "PARENTS"]
