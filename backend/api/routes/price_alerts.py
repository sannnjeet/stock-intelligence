"""Price alerts: each person's own levels, sent to their Telegram.

Everything here is for the signed-in account alone - nobody sees or changes
another person's alerts. The checking and sending is done on the server by
:class:`backend.alerts.prices.PriceAlerts`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from backend.alerts import prices
from backend.alerts.prices import AlertError
from backend.alerts.telegram_bot import bot_token
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user
from backend.database.repositories.price_alerts import PriceAlertRepository
from backend.database.repositories.telegram import TelegramRepository
from backend.market_data import dhan_client, live as live_prices
from backend.market_data.dhan_instruments import instruments
from backend.utils.timeutils import now_utc, to_ist

router = APIRouter()

NOTE_LIMIT = 200


def _calendar() -> Any:
    calendar = getattr(get_state(), "calendar", None)
    if calendar is None:
        from backend.market_calendar.trading_calendar import get_calendar

        calendar = get_calendar()
    return calendar


async def _prices(wanted: list[prices.Instrument]) -> prices.Prices:
    if not wanted or not live_prices.configured():
        return {}
    return await prices.live_prices(wanted, to_ist(now_utc()).date(), await instruments())


def _telegram(user: CurrentUser) -> dict[str, Any]:
    state = get_state()
    link = TelegramRepository(state.db).link_for(user.id)
    return {
        "available": bool(state.settings.telegram_alerts.enabled and bot_token()),
        "connected": link is not None,
        "paused": bool(link and link["paused"]),
        "chat_name": link["chat_name"] if link else None,
        "last_error": link["last_error"] if link else None,
    }


@router.get("/price-alerts", summary="Your price alerts, with live prices when Dhan is set up")
async def list_alerts(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    state = get_state()
    repo = PriceAlertRepository(state.db)
    rows = await asyncio.to_thread(repo.for_user, user.id)
    live = await _prices([prices.instrument_of(row) for row in rows if row["active"]])
    live = await prices.with_premiums(state.db, [row for row in rows if row["active"]], live)
    config = state.settings.price_alerts
    moment, calendar = now_utc(), _calendar()
    return {
        "alerts": [
            {**repo.view(row), "unit": prices.instrument_of(row).unit,
             "level": prices.describe(row["condition"], float(row["value"]), prices.instrument_of(row)),
             "price": live.get((row["kind"], row["symbol"]))}
            for row in rows
        ],
        "markets": {
            "nse": prices.market_open("stock", moment, calendar),
            "mcx": prices.market_open("commodity", moment, calendar),
        },
        "live": bool(live),
        "dhan": dhan_client.configured(),
        # A live-price source is set up: Dhan, or Upstox.
        "live_source": live_prices.configured(),
        "enabled": bool(config.enabled),
        "telegram": await asyncio.to_thread(_telegram, user),
        "check_seconds": config.check_seconds,
        "limits": {"active": config.max_active_per_user, "total": config.max_per_user},
    }


@router.get("/price-alerts/search", summary="Stocks, ETFs, indices and MCX commodities to set an alert on")
async def search_instruments(q: str = Query("", max_length=60)) -> dict[str, Any]:
    listed = await instruments()
    found = await asyncio.to_thread(prices.suggestions, get_state().db, q, listed)
    return {"results": found}


@router.get("/price-alerts/lookup", summary="One instrument and its live price")
async def lookup(q: str = Query(..., max_length=60)) -> dict[str, Any]:
    db = get_state().db
    listed = await instruments()
    try:
        instrument = await asyncio.to_thread(prices.resolve, db, q, listed)
    except AlertError as exc:
        found = await asyncio.to_thread(prices.suggestions, db, q, listed)
        return {"instrument": None, "error": str(exc), "suggestions": found}
    live = await _prices([instrument])
    return {
        "instrument": instrument.as_dict(),
        "price": live.get(instrument.key),
        "market_open": prices.market_open(instrument.kind, now_utc(), _calendar()),
        "dhan": dhan_client.configured(),
        # A live-price source is set up: Dhan, or Upstox.
        "live_source": live_prices.configured(),
    }


def _limits(repo: PriceAlertRepository, user_id: int, *, new: bool) -> None:
    config = get_state().settings.price_alerts
    if new and repo.count_for(user_id) >= config.max_per_user:
        raise HTTPException(400, f"you have {config.max_per_user} alerts - delete some old ones first")
    if repo.count_for(user_id, active_only=True) >= config.max_active_per_user:
        raise HTTPException(
            400, f"{config.max_active_per_user} alerts are already on - switch one off or delete it first")


async def _refuse_if_met(instrument: prices.Instrument, condition: str, level: float) -> float | None:
    """The live price now, after refusing a level that is already reached."""
    found = await _prices([instrument])
    if condition in prices.NAV_CONDITIONS:
        found = await prices.with_premiums(get_state().db, [{"symbol": instrument.symbol, "condition": condition,
                                                             "kind": instrument.kind}], found)
    price = found.get(instrument.key)
    is_open = prices.market_open(instrument.kind, now_utc(), _calendar())
    reason = prices.already_met(instrument, condition, level, price, is_open=is_open)
    if reason:
        raise HTTPException(400, reason)
    return price.get("last") if price else None


@router.post("/price-alerts", summary="Set a price alert")
async def create_alert(payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    state = get_state()
    repo = PriceAlertRepository(state.db)
    condition = str(payload.get("condition") or "")
    repeat = str(payload.get("repeat") or "once")
    note = " ".join(str(payload.get("note") or "").split())[:NOTE_LIMIT] or None
    try:
        level = prices.check_new(condition, payload.get("value"), repeat)
        listed = await instruments()
        instrument = await asyncio.to_thread(prices.resolve, state.db, str(payload.get("symbol") or ""), listed)
    except AlertError as exc:
        raise HTTPException(400, str(exc)) from None
    if condition in prices.NAV_CONDITIONS and instrument.symbol not in listed.etfs:
        raise HTTPException(400, f"premium and discount alerts are for ETFs (they have a NAV) - {instrument.symbol} is not one")
    await asyncio.to_thread(_limits, repo, user.id, new=True)
    last = await _refuse_if_met(instrument, condition, level)
    alert_id = await asyncio.to_thread(
        repo.create, user.id, kind=instrument.kind, symbol=instrument.symbol, name=instrument.name,
        condition=condition, value=level, repeat=repeat, note=note, price_at_set=last,
    )
    row = await asyncio.to_thread(repo.get_for, user.id, alert_id)
    return {"alert": repo.view(row), "telegram": await asyncio.to_thread(_telegram, user)}


@router.post("/price-alerts/{alert_id}/active", summary="Switch an alert on or off")
async def switch_alert(alert_id: int, payload: dict[str, Any] = Body(...),
                       user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    repo = PriceAlertRepository(get_state().db)
    row = await asyncio.to_thread(repo.get_for, user.id, alert_id)
    if row is None:
        raise HTTPException(404, "no such alert")
    active = bool(payload.get("active", True))
    if active and not row["active"]:
        await asyncio.to_thread(_limits, repo, user.id, new=False)
        await _refuse_if_met(prices.instrument_of(row), row["condition"], float(row["value"]))
    await asyncio.to_thread(repo.set_active, user.id, alert_id, active)
    return {"alert": repo.view(await asyncio.to_thread(repo.get_for, user.id, alert_id))}


@router.delete("/price-alerts/{alert_id}", summary="Delete a price alert")
def delete_alert(alert_id: int, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    if not PriceAlertRepository(get_state().db).delete_for(user.id, alert_id):
        raise HTTPException(404, "no such alert")
    return {"deleted": True}


__all__ = ["router"]
