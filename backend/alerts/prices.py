"""Price alerts on Telegram: each person's own levels, checked against live prices.

A person sets a level for a stock or ETF, an index, or an MCX commodity, then:

* **rises to** - the last price is at or above the level;
* **falls to** - the last price is at or below it;
* **up N% today** / **down N% today** - against the previous close;
* for an ETF, **a premium of N% or more** / **a discount of N% or more** to its
  NAV - its live price against today's NAV estimated from AMFI's last NAV
  (:func:`backend.analysis.etf.estimate`; the message says how).

An alert fires once and switches itself off, or (``repeat = daily``) at most
once a day. It is checked only while its market is open - NSE / BSE 09:15 to
15:30 on trading days, MCX 09:00 to 23:55 on weekdays (only the evening session
on most exchange holidays, none on the national ones) - so a closing price is
never mistaken for a live one.

Prices are Dhan's live quotes (the market-data endpoints only: nothing is read
from the Dhan account), for the alerts of people whose Telegram is connected
and not paused. The message goes to that person's own chat, through the same
bot as the news alerts (:mod:`backend.alerts.personal`).
"""

from __future__ import annotations

import asyncio
import html
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from typing import Any, Awaitable, Callable

from backend.alerts.personal import NIFTY500_TAG, dashboard_link
from backend.alerts.telegram_bot import TelegramApi, TelegramError, bot_token
from backend.commodities.market import CONTRACTS, SEGMENT as MCX_SEGMENT, pick_contract
from backend.database.base import Database
from backend.database.repositories.price_alerts import PriceAlertRepository
from backend.database.repositories.telegram import TelegramRepository
from backend.entities import nifty500
from backend.market_data import live
from backend.market_data.dhan_instruments import INDICES, Instruments, instruments
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, from_db, now_utc, to_ist

logger = get_logger(__name__)

KINDS = ("stock", "index", "commodity")
CONDITIONS = {
    "above": "rises to",
    "below": "falls to",
    "up_pct": "up % today",
    "down_pct": "down % today",
    "premium_above": "premium to NAV %",
    "discount_below": "discount to NAV %",
}
#: Conditions on an ETF's price against its NAV.
NAV_CONDITIONS = ("premium_above", "discount_below")
REPEATS = ("once", "daily")
PCT_LIMIT = 50.0
NAV_PCT_LIMIT = 20.0

NSE_HOURS = (time(9, 15), time(15, 30))
#: MCX trades 09:00 to 23:30 (23:55 in the US winter); on an exchange holiday
#: usually only the evening session, from 17:00 - but not at all on these.
MCX_HOURS = (time(9, 0), time(23, 55))
MCX_HOLIDAY_EVENING = time(17, 0)
MCX_CLOSED_ALL_DAY = ("republic", "good friday", "independence", "gandhi", "christmas")

#: Other ways people write the indices.
INDEX_ALIASES = {
    "NIFTY50": "NIFTY", "NIFTY 50": "NIFTY", "NIFTYBANK": "BANKNIFTY", "BANK NIFTY": "BANKNIFTY",
    "NIFTY BANK": "BANKNIFTY", "FINNIFTY": "FINNIFTY", "NIFTYFIN": "FINNIFTY", "MIDCAPNIFTY": "MIDCPNIFTY",
    "MIDCPNIFTY": "MIDCPNIFTY", "VIX": "INDIAVIX", "INDIA VIX": "INDIAVIX", "BSE SENSEX": "SENSEX",
}
COMMODITIES = {symbol: (name, unit) for symbol, name, _, unit in CONTRACTS}


class AlertError(ValueError):
    """An alert that cannot be set, with a sentence saying why."""


@dataclass(frozen=True, slots=True)
class Instrument:
    kind: str
    symbol: str
    name: str
    #: "₹", "₹ / barrel" ... or "" for an index (points)
    unit: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.symbol)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def instrument_of(row: Any) -> Instrument:
    """The instrument an alert row is about."""
    kind, symbol = row["kind"], row["symbol"]
    if kind == "index":
        return Instrument(kind, symbol, row["name"] or symbol, "")
    if kind == "commodity":
        return Instrument(kind, symbol, row["name"] or symbol, COMMODITIES.get(symbol, ("", "₹"))[1])
    return Instrument(kind, symbol, row["name"] or symbol, "₹")


def resolve(db: Database, text: str, listed: Instruments) -> Instrument:
    """A stock or ETF (NSE symbol), an index or an MCX commodity, by what was typed."""
    spaced = " ".join(str(text or "").upper().split())
    compact = spaced.replace(" ", "")
    if not compact:
        raise AlertError("type a stock, an index or a commodity")
    index = INDEX_ALIASES.get(spaced) or INDEX_ALIASES.get(compact) or (compact if compact in INDICES else None)
    if index:
        return Instrument("index", index, INDICES[index]["name"], "")
    if compact in COMMODITIES:
        name, unit = COMMODITIES[compact]
        return Instrument("commodity", compact, f"{name} (MCX futures)", unit)
    row = db.query_one(
        "SELECT nse_symbol, company_name FROM securities WHERE UPPER(nse_symbol) = ? AND active = 1 "
        "ORDER BY listed DESC LIMIT 1",
        [compact],
    )
    if row is not None:
        return Instrument("stock", row["nse_symbol"].upper(), row["company_name"] or compact, "₹")
    if compact in listed.names:  # an ETF, or a stock not in our list yet
        return Instrument("stock", compact, listed.names[compact], "₹")
    raise AlertError(f"no NSE stock, ETF, index or MCX commodity called {spaced!r}")


def suggestions(db: Database, text: str, listed: Instruments, limit: int = 8) -> list[dict[str, Any]]:
    """What a half-typed name could be: indices and commodities first, then stocks."""
    from backend.analysis.stock import search

    query = " ".join(str(text or "").upper().split())
    if len(query) < 2:
        return []
    compact = query.replace(" ", "")
    out: list[dict[str, Any]] = []
    for key, info in INDICES.items():
        if key.startswith(compact) or info["name"].startswith(query) or INDEX_ALIASES.get(query) == key:
            out.append({"symbol": key, "name": info["name"], "kind": "index"})
    for symbol, (name, _) in COMMODITIES.items():
        if symbol.startswith(compact) or name.upper().startswith(query):
            out.append({"symbol": symbol, "name": f"{name} (MCX futures)", "kind": "commodity"})
    seen = {item["symbol"] for item in out}
    for stock in search(db, text, limit=limit):
        if stock["symbol"] not in seen:
            out.append({"symbol": stock["symbol"], "name": stock["name"], "kind": "stock"})
            seen.add(stock["symbol"])
    for symbol in listed.etfs:
        if len(out) >= limit + 4:
            break
        if symbol.startswith(compact) and symbol not in seen:
            out.append({"symbol": symbol, "name": listed.names.get(symbol, symbol), "kind": "stock"})
            seen.add(symbol)
    return out[:limit]


# --------------------------------------------------------------------------- #
# prices and market hours
# --------------------------------------------------------------------------- #

Prices = dict[tuple[str, str], dict[str, Any]]
Fetch = Callable[[list[Instrument], date], Awaitable[Prices]]


async def live_prices(wanted: list[Instrument], today: date, listed: Instruments | None = None) -> Prices:
    """Live quotes for these instruments (Dhan, else Upstox), by (kind, symbol). {} with neither."""
    if not wanted or not live.configured():
        return {}
    listed = listed or await instruments()
    by_segment: dict[str, dict[int, tuple[str, str]]] = {}
    contracts: dict[tuple[str, str], str] = {}
    for item in {i.key: i for i in wanted}.values():
        if item.kind == "index":
            segment, security_id = INDICES[item.symbol]["segment"], INDICES[item.symbol]["id"]
        elif item.kind == "commodity":
            contract = pick_contract(listed.commodities.get(item.symbol) or [], today)
            if contract is None:
                continue
            segment, security_id = MCX_SEGMENT, int(contract["id"])
            contracts[item.key] = contract["name"]
        else:
            segment, security_id = "NSE_EQ", listed.equity_id(item.symbol)
            if not security_id:
                continue
        by_segment.setdefault(segment, {})[int(security_id)] = item.key
    out: Prices = {}
    for segment, ids in by_segment.items():
        quotes = await live.quotes(segment, list(ids))
        for security_id, quote in quotes.items():
            key = ids.get(int(security_id))
            view = live.quote_view(quote)
            if key and view.get("last"):
                out[key] = {**view, "contract": contracts.get(key)}
    return out


def market_open(kind: str, moment: datetime, calendar: Any) -> bool:
    """Is this instrument's market open now? Unknown counts as closed."""
    local = moment.astimezone(IST)
    if kind in ("stock", "index"):
        return bool(calendar is not None and calendar.is_market_open_at(local))
    if local.weekday() >= 5:
        return False
    start = MCX_HOURS[0]
    try:
        holiday = calendar.holiday(local.date()) if calendar is not None else None
    except Exception:  # noqa: BLE001 - a calendar that cannot answer leaves the normal hours
        holiday = None
    if holiday is not None:
        if any(word in (holiday.name or "").lower() for word in MCX_CLOSED_ALL_DAY):
            return False
        start = MCX_HOLIDAY_EVENING
    return start <= local.time() <= MCX_HOURS[1]


def met(condition: str, value: float, price: dict[str, Any]) -> bool:
    last, pct = price.get("last"), price.get("change_pct")
    if condition == "above":
        return last is not None and last >= value
    if condition == "below":
        return last is not None and last <= value
    if condition == "up_pct":
        return pct is not None and pct >= value
    if condition == "down_pct":
        return pct is not None and pct <= -value
    premium = price.get("premium_pct")
    if condition == "premium_above":
        return premium is not None and premium >= value
    if condition == "discount_below":
        return premium is not None and premium <= -value
    return False


def due(row: Any, today: date) -> bool:
    """Switched on and, for a daily alert, not yet sent today (IST)."""
    if not row["active"]:
        return False
    if row["repeat"] == "daily" and row["triggered_at"]:
        return to_ist(from_db(row["triggered_at"])).date() != today
    return True


def check_new(condition: str, value: Any, repeat: str) -> float:
    """The level of a new alert, or why it cannot be set."""
    if condition not in CONDITIONS:
        raise AlertError("choose rises to, falls to, up % today, down % today, or (an ETF) premium or discount to NAV")
    if repeat not in REPEATS:
        raise AlertError("choose once or once a day")
    try:
        level = float(value)
    except (TypeError, ValueError):
        raise AlertError("type a number for the level") from None
    if not level > 0 or level != level or level == float("inf"):
        raise AlertError("the level must be a number above 0")
    if condition in ("up_pct", "down_pct") and level > PCT_LIMIT:
        raise AlertError(f"a move of at most {PCT_LIMIT:g}% in a day")
    if condition in NAV_CONDITIONS and level > NAV_PCT_LIMIT:
        raise AlertError(f"a premium or discount of at most {NAV_PCT_LIMIT:g}%")
    return level


def already_met(instrument: Instrument, condition: str, level: float, price: dict[str, Any] | None,
                *, is_open: bool) -> str | None:
    """Why an alert would fire straight away, or None.

    A day's move is judged only while the market is open: after the close it
    is the last session's, and the next session starts again from zero.
    """
    if not price:
        return None
    if condition in NAV_CONDITIONS:
        premium = price.get("premium_pct")
        if is_open and premium is not None and met(condition, level, price):
            word = "premium" if premium >= 0 else "discount"
            return (f"{instrument.symbol} is already at a {word} of {abs(premium):.2f}% to its NAV, past {level:g}% "
                    f"({price.get('basis') or 'estimated'}).")
        return None
    if condition in ("above", "below"):
        last = price.get("last")
        if last is None or not met(condition, level, price):
            return None
        side = "above" if condition == "above" else "below"
        other = "higher" if condition == "above" else "lower"
        return (f"{instrument.symbol} is already at {money(last, instrument)} - {side} "
                f"{money(level, instrument)}. Choose a {other} level, or the other direction.")
    if is_open and met(condition, level, price):
        return (f"{instrument.symbol} is already {'up' if condition == 'up_pct' else 'down'} "
                f"{abs(price['change_pct']):.2f}% today, past {level:g}%.")
    return None


# --------------------------------------------------------------------------- #
# the message
# --------------------------------------------------------------------------- #

def grouped(value: float, digits: int = 2) -> str:
    """Indian digit grouping: 1,20,345.50."""
    sign = "-" if value < 0 else ""
    whole, _, fraction = f"{abs(value):.{digits}f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        pairs = []
        while len(head) > 2:
            pairs.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join([head, *pairs, tail]) if head else ",".join([*pairs, tail])
    return f"{sign}{whole}{'.' + fraction if fraction else ''}"


def money(value: float, instrument: Instrument) -> str:
    if instrument.kind == "index":
        return grouped(value)
    return f"₹{grouped(value)}"


def describe(condition: str, value: float, instrument: Instrument) -> str:
    """The level in words: "at or above ₹1,500.00", "down 3% or more today"."""
    if condition == "above":
        return f"at or above {money(value, instrument)}"
    if condition == "below":
        return f"at or below {money(value, instrument)}"
    if condition == "premium_above":
        return f"a premium of {value:g}% or more to its NAV"
    if condition == "discount_below":
        return f"a discount of {value:g}% or more to its NAV"
    return f"{'up' if condition == 'up_pct' else 'down'} {value:g}% or more today"


def render(row: Any, price: dict[str, Any], moment: datetime, link: str | None, *,
           nifty500: bool = False) -> str:
    """One Telegram message (HTML) for an alert that has just been reached.

    ``nifty500``: the stock is in NSE's Nifty 500 list, tagged after its name.
    """
    esc = html.escape
    instrument = instrument_of(row)
    condition, value = row["condition"], float(row["value"])
    last = float(price["last"])
    lines = [f"🔔 <b>Price alert - {esc(instrument.symbol)}</b>"]
    name = instrument.name
    if price.get("contract"):
        name = f"{name} · {price['contract']}"
    lines.append(esc(name) + (f" · {NIFTY500_TAG}" if nifty500 else ""))
    verb = {"above": "Rose to", "below": "Fell to"}.get(condition, "Now")
    lines.append(f"{verb} <b>{esc(money(last, instrument))}</b> - your alert: {esc(describe(condition, value, instrument))}")
    if condition in NAV_CONDITIONS and price.get("premium_pct") is not None:
        premium = float(price["premium_pct"])
        lines.append(f"<b>{'Premium' if premium >= 0 else 'Discount'} {abs(premium):.2f}%</b> to its NAV of "
                     f"{esc(money(float(price['nav']), instrument))} ({esc(price.get('basis') or 'estimated')})")
    if price.get("change_pct") is not None and price.get("prev_close"):
        lines.append(f"{price['change_pct']:+.2f}% today (previous close {esc(money(float(price['prev_close']), instrument))})")
    stamp = to_ist(moment).strftime("%H:%M:%S")
    set_at = ""
    if row["price_at_set"]:
        set_at = f"Set when it was {money(float(row['price_at_set']), instrument)} · "
    lines.append(f"<i>{esc(set_at)}{stamp} IST · live price from {esc(price.get('source') or 'Dhan')}</i>")
    if row["note"]:
        lines.append(f"📝 {esc(row['note'])}")
    if row["repeat"] == "daily":
        lines.append("<i>A daily alert: it can fire again on the next trading day.</i>")
    else:
        lines.append("<i>This alert is now off - turn it back on from the dashboard (Hot Stocks → Price alerts).</i>")
    if link:
        lines.extend(["", f'<a href="{esc(link, quote=True)}">Open the dashboard</a>'])
    return "\n".join(lines)


def is_nifty500(row: Any, members: Any) -> bool:
    """An alert on a stock in NSE's Nifty 500 (``members`` from entities.nifty500)."""
    return bool(members is not None and row["kind"] == "stock" and members.has(symbol=row["symbol"]))


def listing(rows: list[Any], members: Any = None) -> str:
    """The answer to /alerts in Telegram: the switched-on price alerts."""
    on = [row for row in rows if row["active"]]
    if not on:
        return ("No price alerts are switched on. Set one on the dashboard: Hot Stocks → Price alerts, "
                "or the bell on a stock in Stock Analysis.")
    lines = [f"<b>🔔 Your price alerts ({len(on)} on)</b>"]
    for row in on[:30]:
        instrument = instrument_of(row)
        repeat = " · daily" if row["repeat"] == "daily" else ""
        tag = f" · {NIFTY500_TAG}" if is_nifty500(row, members) else ""
        lines.append(f"• <b>{html.escape(instrument.symbol)}</b> {html.escape(describe(row['condition'], float(row['value']), instrument))}{repeat}{tag}")
    if len(on) > 30:
        lines.append(f"…and {len(on) - 30} more on the dashboard.")
    return "\n".join(lines)


#: (db, ETF symbols, symbol -> live price) -> symbol -> {premium_pct, nav, basis, estimated}.
Premiums = Callable[[Database, list[str], dict[str, dict[str, Any]]], Awaitable[dict[str, dict[str, Any]]]]


async def with_premiums(db: Database, rows: list[Any], prices: Prices, premiums: Premiums | None = None) -> Prices:
    """The prices, with each ETF's premium to its estimated NAV added where an alert needs it."""
    symbols = sorted({row["symbol"] for row in rows if row["condition"] in NAV_CONDITIONS and row["kind"] == "stock"})
    if not symbols:
        return prices
    if premiums is None:
        from backend.analysis.etf_service import live_premiums as premiums
    by_symbol = {symbol: prices[("stock", symbol)] for symbol in symbols if ("stock", symbol) in prices}
    if not by_symbol:
        return prices
    try:
        found = await premiums(db, symbols, by_symbol)
    except Exception as exc:  # noqa: BLE001 - the other alerts are still checked
        logger.warning("ETF premiums for alerts: %s", exc)
        return prices
    out = dict(prices)
    for symbol, premium in found.items():
        if ("stock", symbol) in out:
            out[("stock", symbol)] = {**out[("stock", symbol)], **premium}
    return out


# --------------------------------------------------------------------------- #
# the service
# --------------------------------------------------------------------------- #

class PriceAlerts:
    """Checks everyone's switched-on alerts and sends those that are reached."""

    def __init__(self, db: Database, settings: Any, *, api: TelegramApi | None = None,
                 calendar: Any = None, fetch: Fetch | None = None, premiums: Premiums | None = None) -> None:
        self.db = db
        self.settings = settings
        self._api = api
        self._fetch = fetch
        self._premiums = premiums
        self.calendar = calendar
        self.repo = PriceAlertRepository(db)

    def api(self) -> TelegramApi | None:
        if self._api is not None:
            return self._api
        token = bot_token()
        return TelegramApi(token) if token else None

    def ready(self) -> bool:
        """Switched on, a bot token, and live prices (a Dhan or Upstox token)."""
        return bool(
            self.settings.price_alerts.enabled
            and self.settings.telegram_alerts.enabled
            and (self._api is not None or bot_token())
            and (self._fetch is not None or live.configured())
        )

    def _calendar(self) -> Any:
        if self.calendar is None:
            from backend.market_calendar.trading_calendar import get_calendar

            self.calendar = get_calendar()
        return self.calendar

    async def check(self, *, now: datetime | None = None) -> dict[str, int]:
        """Send every alert that is reached now. Returns counts."""
        api = self.api()
        result = {"checked": 0, "sent": 0, "failed": 0}
        if api is None:
            return result
        moment = now or now_utc()
        today = to_ist(moment).date()
        calendar = self._calendar()
        rows = await asyncio.to_thread(self.repo.armed)
        rows = [row for row in rows if due(row, today) and market_open(row["kind"], moment, calendar)]
        if not rows:
            return result
        fetch = self._fetch or live_prices
        prices = await fetch([instrument_of(row) for row in rows], today)
        prices = await with_premiums(self.db, rows, prices, self._premiums)
        result["checked"] = len(rows)
        link = dashboard_link()
        telegram = TelegramRepository(self.db)
        members = None
        for row in rows:
            price = prices.get((row["kind"], row["symbol"]))
            if not price or not met(row["condition"], float(row["value"]), price):
                continue
            if members is None:
                # Read once, and only when an alert is actually being sent.
                members = await asyncio.to_thread(nifty500.members, self.db)
            text = render(row, price, moment, link, nifty500=is_nifty500(row, members))
            try:
                await api.send_message(row["chat_id"], text)
            except TelegramError as exc:
                result["failed"] += 1
                if exc.chat_gone:
                    await asyncio.to_thread(
                        telegram.pause_chat, row["chat_id"],
                        reason="Telegram says this chat is gone or the bot was blocked - connect again",
                    )
                elif exc.status == 429:
                    break  # Telegram asked to slow down: the rest go next check
                else:
                    await asyncio.to_thread(self.repo.record_error, int(row["id"]), exc.description)
                continue
            await asyncio.to_thread(
                self.repo.mark_triggered, int(row["id"]), price=float(price["last"]), at=moment,
                keep_active=row["repeat"] == "daily",
            )
            await asyncio.to_thread(telegram.record_delivery, int(row["user_id"]), error=None)
            result["sent"] += 1
        return result

    async def run_forever(self) -> None:
        """Check every few seconds until cancelled. Never raises."""
        logger.info("price alerts: started")
        while True:
            try:
                if not self.ready():
                    await asyncio.sleep(60)
                    continue
                result = await self.check()
                if result["sent"] or result["failed"]:
                    logger.info("price alerts: %d sent, %d failed", result["sent"], result["failed"])
                await asyncio.sleep(self.settings.price_alerts.check_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must survive anything
                logger.exception("price alerts failed: %s", type(exc).__name__)
                await asyncio.sleep(60)


__all__ = [
    "AlertError", "CONDITIONS", "Instrument", "KINDS", "NAV_CONDITIONS", "PriceAlerts", "REPEATS", "already_met",
    "check_new", "with_premiums",
    "describe", "due", "grouped", "instrument_of", "is_nifty500", "listing", "live_prices", "market_open", "met",
    "render",
    "resolve", "suggestions",
]
