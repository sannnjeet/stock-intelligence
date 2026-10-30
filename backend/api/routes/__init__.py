"""HTTP route modules, one per dashboard section.

Phase 1 shipped the system/diagnostic routes; Phase 2 added articles, events,
coverage and the review queue; Phase 3 adds the official record
(``/api/announcements``, ``/api/corporate-actions``, ``/api/rumours``);
Phase 4 adds the entity layer (``/api/securities``, ``/api/sectors``,
``/api/watchlist``); Phase 5 adds the pre-market engine
(``/api/premarket``, ``/api/daybook``); Phase 6 adds the market engine
(``/api/live``, ``/api/movers``, ``/api/alerts``, ``/api/market/status``);
Phase 7 adds the investigation engine (``/api/investigations``); Phase 9
adds historical analytics (``/api/history``); Phase 10 adds the optional
local model (``/api/ai``). ``analysis`` serves the dashboard's charts
(``/api/market/overview``, ``/api/securities/{id}/prices``) and
``global_news`` the Global News tab (``/api/global``); ``market_analysis`` the
Market tab's Analysis view (``/api/analysis/...``); ``commodities`` the
Commodities tab (``/api/commodities/...``); ``brokers`` the Hot Stocks tab's
Upgrades & Downgrades (``/api/brokers/calls``); ``backtest`` the Backtest
tab (``/api/backtest/...``); ``stock_analysis`` the Stock Analysis tab
(``/api/stock-analysis/...``) and ``day_trader`` its Day Trader view
(``/api/day-trader/...``); ``etf`` the ETFs tab (``/api/etf/...``);
``price_alerts`` each person's price
alerts (``/api/price-alerts``); ``accounts`` the
signed-in account and the master account's list (``/api/me``, ``/api/admin``).
"""

from fastapi import APIRouter

from backend.api.routes import (
    accounts,
    ai,
    analysis,
    assistant,
    backtest,
    brokers,
    commodities,
    day_trader,
    etf,
    global_news,
    history,
    investigations,
    live_ws,
    market,
    market_analysis,
    markets_live,
    news,
    official,
    options,
    premarket,
    price_alerts,
    sections,
    securities,
    stock_analysis,
    system,
    watchlist,
)

api_router = APIRouter(prefix="/api")
api_router.include_router(system.router, tags=["system"])
api_router.include_router(sections.router, tags=["dashboard"])
api_router.include_router(accounts.router, tags=["accounts"])
api_router.include_router(news.router, tags=["news"])
api_router.include_router(global_news.router, tags=["global news"])
api_router.include_router(commodities.router, tags=["commodities"])
api_router.include_router(brokers.router, tags=["broker calls"])
api_router.include_router(official.router, tags=["official"])
api_router.include_router(securities.router, tags=["securities"])
api_router.include_router(stock_analysis.router, tags=["stock analysis"])
api_router.include_router(day_trader.router, tags=["day trader"])
api_router.include_router(etf.router, tags=["etfs"])
api_router.include_router(watchlist.router, tags=["watchlist"])
api_router.include_router(price_alerts.router, tags=["price alerts"])
api_router.include_router(premarket.router, tags=["premarket"])
api_router.include_router(market.router, tags=["market"])
api_router.include_router(analysis.router, tags=["analysis"])
api_router.include_router(markets_live.router, tags=["market live"])
api_router.include_router(live_ws.router, tags=["live ticks"])
api_router.include_router(market_analysis.router, tags=["market analysis"])
api_router.include_router(options.router, tags=["options"])
api_router.include_router(backtest.router, tags=["backtest"])
api_router.include_router(assistant.router, tags=["assistant"])
api_router.include_router(investigations.router, tags=["investigations"])
api_router.include_router(history.router, tags=["history"])
api_router.include_router(ai.router, tags=["local ai"])

__all__ = ["api_router"]
