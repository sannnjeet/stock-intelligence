"""Price alerts on Telegram.

What must hold:

* an alert is about a stock or ETF, an index or an MCX commodity, and is
  reached only on the side it was set for: rises to, falls to, up / down N%
  today;
* it is checked only while its market is open (a closing price is never taken
  for a live one), sent once to its owner's own chat, then switched off - or,
  daily, sent at most once a day;
* nobody without a connected, unpaused chat is sent anything, and a chat that
  blocked the bot is paused without losing the alert;
* each person sees and changes only their own alerts, and a level that is
  already reached is refused with the price that reaches it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest

from backend.alerts import prices
from backend.alerts.personal import PersonalAlerts
from backend.alerts.prices import AlertError, Instrument, PriceAlerts
from backend.alerts.telegram_bot import TelegramApi
from backend.api.routes import price_alerts as route
from backend.database.repositories.price_alerts import PriceAlertRepository
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.telegram import TelegramRepository
from backend.database.repositories.users import UserRepository
from backend.market_data.dhan_instruments import Instruments
from backend.utils.timeutils import IST
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures
from tests.test_telegram_alerts import TOKEN, FakeTelegram

#: Tue 9 Sep 2025, a trading day in the test calendar.
TRADING = datetime(2025, 9, 9, 10, 30, tzinfo=IST)
LISTED = Instruments(by_symbol={"RELIANCE": 2885, "GOLDBEES": 14428}, names={"GOLDBEES": "Nippon Gold BeES"},
                     etfs=["GOLDBEES"])
RELIANCE = Instrument("stock", "RELIANCE", "Reliance Industries Limited", "₹")
NIFTY = Instrument("index", "NIFTY", "NIFTY 50", "")


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture(autouse=True)
def _fresh_search():
    """The stock search keeps its list by database; each test has its own."""
    from backend.analysis import stock

    stock._UNIVERSE = None
    yield
    stock._UNIVERSE = None


# --------------------------------------------------------------------------- #
# the rules
# --------------------------------------------------------------------------- #

def test_levels_are_reached_only_on_their_side():
    price = {"last": 1500.0, "change_pct": -2.5}
    assert prices.met("above", 1500, price) and not prices.met("above", 1500.05, price)
    assert prices.met("below", 1500, price) and not prices.met("below", 1499.95, price)
    assert prices.met("down_pct", 2.5, price) and not prices.met("down_pct", 3, price)
    assert not prices.met("up_pct", 1, price)
    assert not prices.met("above", 10, {"last": None})


def test_market_hours_per_market(calendar):
    nse = lambda d: prices.market_open("stock", d, calendar)  # noqa: E731
    mcx = lambda d: prices.market_open("commodity", d, calendar)  # noqa: E731
    assert nse(TRADING) and not nse(TRADING.replace(hour=9, minute=10)) and not nse(TRADING.replace(hour=15, minute=31))
    assert not nse(datetime(2025, 9, 6, 11, 0, tzinfo=IST))           # Saturday
    assert not nse(datetime(2025, 10, 2, 11, 0, tzinfo=IST))          # Gandhi Jayanti
    assert prices.market_open("index", TRADING, calendar)
    # MCX: into the night on weekdays; only the evening session on most
    # holidays (Holi), none on the national ones (Gandhi Jayanti).
    assert mcx(TRADING.replace(hour=9, minute=5)) and mcx(TRADING.replace(hour=23, minute=0))
    assert not mcx(TRADING.replace(hour=8, minute=55)) and not mcx(datetime(2025, 9, 6, 20, 0, tzinfo=IST))
    assert not mcx(datetime(2025, 3, 14, 11, 0, tzinfo=IST)) and mcx(datetime(2025, 3, 14, 19, 0, tzinfo=IST))
    assert not mcx(datetime(2025, 10, 2, 11, 0, tzinfo=IST)) and not mcx(datetime(2025, 10, 2, 19, 0, tzinfo=IST))


def test_what_can_be_alerted_on(db, stocks):  # noqa: F811
    assert prices.resolve(db, "reliance", LISTED) == RELIANCE
    assert prices.resolve(db, "GOLDBEES", LISTED) == Instrument("stock", "GOLDBEES", "Nippon Gold BeES", "₹")
    assert prices.resolve(db, "Nifty 50", LISTED) == NIFTY
    assert prices.resolve(db, "bank nifty", LISTED).symbol == "BANKNIFTY"
    crude = prices.resolve(db, "crudeoil", LISTED)
    assert (crude.kind, crude.symbol, crude.unit) == ("commodity", "CRUDEOIL", "₹ / barrel")
    with pytest.raises(AlertError, match="no NSE stock"):
        prices.resolve(db, "RELIANSE", LISTED)
    found = prices.suggestions(db, "relianse", LISTED)
    assert found[0]["symbol"] == "RELIANCE"
    assert [s["symbol"] for s in prices.suggestions(db, "crude", LISTED)] == ["CRUDEOIL", "CRUDEOILM"]


def test_new_levels_are_checked():
    assert prices.check_new("above", "1500.5", "once") == 1500.5
    for condition, value, repeat, words in (("sideways", 1, "once", "choose"), ("above", "abc", "once", "number"),
                                            ("above", -5, "once", "above 0"), ("up_pct", 60, "once", "at most"),
                                            ("above", 10, "hourly", "once")):
        with pytest.raises(AlertError, match=words):
            prices.check_new(condition, value, repeat)


def test_a_level_already_reached_is_refused():
    price = {"last": 1520.0, "change_pct": 3.1}
    reason = prices.already_met(RELIANCE, "above", 1500, price, is_open=False)
    assert reason == "RELIANCE is already at ₹1,520.00 - above ₹1,500.00. Choose a higher level, or the other direction."
    assert prices.already_met(RELIANCE, "below", 1500, price, is_open=False) is None
    # A day's move only counts while the market is open: after the close it is yesterday's.
    assert prices.already_met(RELIANCE, "up_pct", 2, price, is_open=False) is None
    assert "already up 3.10% today" in prices.already_met(RELIANCE, "up_pct", 2, price, is_open=True)
    assert prices.already_met(RELIANCE, "above", 1500, None, is_open=True) is None


def test_numbers_are_grouped_the_indian_way():
    assert prices.grouped(120345.5) == "1,20,345.50"
    assert prices.grouped(1502.4) == "1,502.40" and prices.grouped(99.0) == "99.00"
    assert prices.grouped(12345678) == "1,23,45,678.00" and prices.grouped(-1234.5) == "-1,234.50"
    assert prices.describe("above", 25000, NIFTY) == "at or above 25,000.00"
    assert prices.describe("down_pct", 3, RELIANCE) == "down 3% or more today"


# --------------------------------------------------------------------------- #
# checking and sending
# --------------------------------------------------------------------------- #

@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def people(db):
    SecurityRepository(db).upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE", company_name="Reliance Industries Limited")
    users = UserRepository(db)
    ravi = users.create(username="ravi1", password_hash=None)
    meena = users.create(username="meena2", password_hash=None)
    TelegramRepository(db).link(ravi, chat_id="111", chat_name="Ravi")
    return {"ravi": ravi, "meena": meena}


class Feed:
    """Live prices on demand, remembering what was asked."""

    def __init__(self, quotes):
        self.quotes = quotes
        self.asked: list[list[str]] = []

    async def __call__(self, wanted, today):
        self.asked.append(sorted(i.symbol for i in wanted))
        return {key: value for key, value in self.quotes.items() if key in {i.key for i in wanted}}


def _service(db, settings, calendar, telegram, feed):
    api = TelegramApi(TOKEN, transport=httpx.MockTransport(telegram.handler))
    return PriceAlerts(db, settings, api=api, calendar=calendar, fetch=feed)


def _alert(db, user_id, instrument=RELIANCE, condition="above", value=1500.0, repeat="once", note=None):
    return PriceAlertRepository(db).create(
        user_id, kind=instrument.kind, symbol=instrument.symbol, name=instrument.name, condition=condition,
        value=value, repeat=repeat, note=note, price_at_set=1450.0)


def test_a_reached_alert_is_sent_once_then_switched_off(db, settings, calendar, telegram, people):
    feed = Feed({("stock", "RELIANCE"): {"last": 1499.0, "prev_close": 1480.0, "change_pct": 1.28}})
    alerts = _service(db, settings, calendar, telegram, feed)
    alert_id = _alert(db, people["ravi"], note="<b>breakout</b> watch")

    assert run(alerts.check(now=TRADING)) == {"checked": 1, "sent": 0, "failed": 0}
    assert telegram.sent == []

    feed.quotes[("stock", "RELIANCE")] = {"last": 1502.4, "prev_close": 1480.0, "change_pct": 1.51}
    assert run(alerts.check(now=TRADING + timedelta(seconds=15)))["sent"] == 1
    text = telegram.texts(111)[0]
    assert "🔔 <b>Price alert - RELIANCE</b>" in text
    assert "Rose to <b>₹1,502.40</b> - your alert: at or above ₹1,500.00" in text
    assert "+1.51% today (previous close ₹1,480.00)" in text and "Set when it was ₹1,450.00" in text
    assert "&lt;b&gt;breakout&lt;/b&gt; watch" in text      # a note cannot inject formatting
    row = PriceAlertRepository(db).get_for(people["ravi"], alert_id)
    assert row["active"] == 0 and row["triggered_price"] == 1502.4 and row["trigger_count"] == 1

    # Switched off: not sent again, and no price is asked for.
    run(alerts.check(now=TRADING + timedelta(seconds=30)))
    assert len(telegram.sent) == 1 and len(feed.asked) == 2


def test_a_daily_alert_fires_at_most_once_a_day(db, settings, calendar, telegram, people):
    feed = Feed({("index", "NIFTY"): {"last": 24800.0, "prev_close": 25400.0, "change_pct": -2.36}})
    alerts = _service(db, settings, calendar, telegram, feed)
    _alert(db, people["ravi"], NIFTY, condition="down_pct", value=2, repeat="daily")
    run(alerts.check(now=TRADING))
    run(alerts.check(now=TRADING + timedelta(hours=1)))
    assert len(telegram.sent) == 1
    assert "Now <b>24,800.00</b> - your alert: down 2% or more today" in telegram.sent[0]["text"]
    assert "A daily alert" in telegram.sent[0]["text"]
    run(alerts.check(now=TRADING + timedelta(days=1)))
    assert len(telegram.sent) == 2


def test_nothing_is_checked_while_the_market_is_closed(db, settings, calendar, telegram, people):
    feed = Feed({("stock", "RELIANCE"): {"last": 1600.0, "prev_close": 1480.0, "change_pct": 8.1}})
    alerts = _service(db, settings, calendar, telegram, feed)
    _alert(db, people["ravi"])
    for moment in (TRADING.replace(hour=8, minute=0), TRADING.replace(hour=16, minute=0),
                   datetime(2025, 10, 2, 11, 0, tzinfo=IST)):
        assert run(alerts.check(now=moment))["checked"] == 0
    assert feed.asked == [] and telegram.sent == []


def test_only_connected_unpaused_owners_are_sent_anything(db, settings, calendar, telegram, people):
    feed = Feed({("stock", "RELIANCE"): {"last": 1600.0, "prev_close": 1480.0, "change_pct": 8.1}})
    alerts = _service(db, settings, calendar, telegram, feed)
    meenas = _alert(db, people["meena"])                     # no Telegram
    TelegramRepository(db).link(people["ravi"], chat_id="111", chat_name="Ravi")
    TelegramRepository(db).set_preferences(people["ravi"], paused=True)
    ravis = _alert(db, people["ravi"])
    assert run(alerts.check(now=TRADING))["checked"] == 0
    assert telegram.sent == []
    # Still waiting, not used up.
    repo = PriceAlertRepository(db)
    assert repo.get_for(people["meena"], meenas)["active"] == 1 and repo.get_for(people["ravi"], ravis)["active"] == 1


def test_a_chat_that_blocked_the_bot_is_paused_and_the_alert_kept(db, settings, calendar, telegram, people):
    feed = Feed({("stock", "RELIANCE"): {"last": 1600.0, "prev_close": 1480.0, "change_pct": 8.1}})
    alerts = _service(db, settings, calendar, telegram, feed)
    alert_id = _alert(db, people["ravi"])
    telegram.refuse_chats.add("111")
    assert run(alerts.check(now=TRADING)) == {"checked": 1, "sent": 0, "failed": 1}
    assert TelegramRepository(db).link_for(people["ravi"])["paused"] == 1
    assert PriceAlertRepository(db).get_for(people["ravi"], alert_id)["active"] == 1


def test_it_waits_for_a_bot_and_live_prices(db, settings, monkeypatch):
    monkeypatch.setattr(prices, "bot_token", lambda: TOKEN)
    assert PriceAlerts(db, settings).ready() is False                 # no Dhan token in tests
    monkeypatch.setattr(prices.live.dhan_client, "configured", lambda: True)
    assert PriceAlerts(db, settings).ready() is True
    monkeypatch.setattr(prices, "bot_token", lambda: None)
    assert PriceAlerts(db, settings).ready() is False


def test_live_prices_come_from_each_market(monkeypatch):
    from backend.market_data import live

    asked = {}

    async def quotes(segment, ids, *, full=False):
        asked[segment] = sorted(ids)
        return {i: {"last_price": 100.0 + i, "ohlc": {"close": 100.0}} for i in ids}

    listed = Instruments(by_symbol={"RELIANCE": 2885}, commodities={"CRUDEOIL": [
        {"id": 1, "expiry": "2025-09-10", "name": "CRUDEOIL SEP FUT"}, {"id": 2, "expiry": "2025-10-17", "name": "CRUDEOIL OCT FUT"}]})
    monkeypatch.setattr(live, "dhan_quotes", quotes)
    monkeypatch.setattr(prices.live.dhan_client, "configured", lambda: True)
    crude = Instrument("commodity", "CRUDEOIL", "Crude Oil (MCX futures)", "₹ / barrel")
    got = run(prices.live_prices([RELIANCE, NIFTY, crude, RELIANCE], TRADING.date(), listed))
    # A day to the September expiry: the October contract.
    assert asked == {"NSE_EQ": [2885], "IDX_I": [13], "MCX_COMM": [2]}
    assert got[("commodity", "CRUDEOIL")]["contract"] == "CRUDEOIL OCT FUT"
    assert got[("stock", "RELIANCE")]["last"] == 2985.0 and got[("index", "NIFTY")]["change_pct"] == 13.0


def test_alerts_command_lists_the_ones_on(db, settings, telegram, people):
    api = TelegramApi(TOKEN, transport=httpx.MockTransport(telegram.handler))
    bot = PersonalAlerts(db, settings, api=api)
    _alert(db, people["ravi"], value=1600)
    switched_off = _alert(db, people["ravi"], NIFTY, condition="below", value=24000, repeat="daily")
    telegram.message(111, "/alerts")
    telegram.message(999, "/alerts")
    run(bot.poll())
    assert "RELIANCE</b> at or above ₹1,600.00" in telegram.texts(111)[0]
    assert "NIFTY</b> at or below 24,000.00 · daily" in telegram.texts(111)[0]
    assert "No dashboard account" in telegram.texts(999)[0]
    PriceAlertRepository(db).set_active(people["ravi"], switched_off, False)
    telegram.message(111, "/alerts")
    run(bot.poll())
    assert "NIFTY" not in telegram.texts(111)[1] and "(1 on)" in telegram.texts(111)[1]


def test_a_nifty500_stock_is_tagged(db, settings, calendar, telegram, people):
    db.execute("UPDATE securities SET index_membership_json = ? WHERE nse_symbol = 'RELIANCE'", ['["NIFTY500"]'])
    feed = Feed({("stock", "RELIANCE"): {"last": 1502.0, "prev_close": 1480.0, "change_pct": 1.49},
                 ("index", "NIFTY"): {"last": 24800.0, "prev_close": 25400.0, "change_pct": -2.36}})
    alerts = _service(db, settings, calendar, telegram, feed)
    _alert(db, people["ravi"])
    _alert(db, people["ravi"], NIFTY, condition="down_pct", value=2)
    run(alerts.check(now=TRADING))
    stock, index = sorted(telegram.texts(111), key=lambda text: "NIFTY" in text.split("\n")[0])
    assert "\nReliance Industries Limited · 🟣 Nifty 500\n" in stock
    assert "Nifty 500" not in index                     # an index is never tagged

    # /alerts tags the stock too.
    _alert(db, people["ravi"], value=1600)
    api = TelegramApi(TOKEN, transport=httpx.MockTransport(telegram.handler))
    telegram.message(111, "/alerts")
    run(PersonalAlerts(db, settings, api=api).poll())
    assert "RELIANCE</b> at or above ₹1,600.00 · 🟣 Nifty 500" in telegram.texts(111)[-1]


# --------------------------------------------------------------------------- #
# the dashboard
# --------------------------------------------------------------------------- #

@pytest.fixture
def two_people(make_client, monkeypatch):  # noqa: F811
    async def listed():
        return LISTED

    monkeypatch.setattr(route, "instruments", listed)
    ravi, meena = make_client(), make_client()
    assert _signup(ravi, "ravi1").status_code == 303
    assert _signup(meena, "meena2").status_code == 303
    return ravi, meena


def test_setting_and_managing_alerts(two_people):
    ravi, meena = two_people
    made = ravi.post("/api/price-alerts", json={"symbol": "reliance", "condition": "above", "value": "1500",
                                                "repeat": "daily", "note": "  breakout   watch "}).json()
    alert = made["alert"]
    assert (alert["symbol"], alert["kind"], alert["value"], alert["repeat"], alert["note"]) == (
        "RELIANCE", "stock", 1500.0, "daily", "breakout watch")
    assert made["telegram"]["connected"] is False
    listing = ravi.get("/api/price-alerts").json()
    assert [a["level"] for a in listing["alerts"]] == ["at or above ₹1,500.00"]
    assert listing["dhan"] is False and listing["live"] is False

    # Meena sees none of it and can change none of it.
    assert meena.get("/api/price-alerts").json()["alerts"] == []
    assert meena.post(f"/api/price-alerts/{alert['id']}/active", json={"active": False}).status_code == 404
    assert meena.delete(f"/api/price-alerts/{alert['id']}").status_code == 404

    assert ravi.post(f"/api/price-alerts/{alert['id']}/active", json={"active": False}).json()["alert"]["active"] is False
    assert ravi.post(f"/api/price-alerts/{alert['id']}/active", json={"active": True}).json()["alert"]["active"] is True
    assert ravi.delete(f"/api/price-alerts/{alert['id']}").json() == {"deleted": True}
    assert ravi.get("/api/price-alerts").json()["alerts"] == []


def test_bad_alerts_are_refused_with_a_reason(two_people, monkeypatch):
    ravi, _ = two_people
    refused = ravi.post("/api/price-alerts", json={"symbol": "RELIANSE", "condition": "above", "value": 10})
    assert refused.status_code == 400 and "no NSE stock" in refused.json()["detail"]
    assert ravi.post("/api/price-alerts", json={"symbol": "NIFTY", "condition": "up_pct", "value": 80}).status_code == 400

    async def live(wanted):
        return {i.key: {"last": 1520.0, "change_pct": 1.0} for i in wanted}

    monkeypatch.setattr(route, "_prices", live)
    refused = ravi.post("/api/price-alerts", json={"symbol": "RELIANCE", "condition": "above", "value": 1500})
    assert refused.status_code == 400 and "already at ₹1,520.00" in refused.json()["detail"]
    made = ravi.post("/api/price-alerts", json={"symbol": "RELIANCE", "condition": "above", "value": 1550}).json()
    assert made["alert"]["price_at_set"] == 1520.0


def test_limits_on_alerts(two_people, monkeypatch):
    from backend.api.state import get_state

    ravi, _ = two_people
    state = get_state()
    config = state.settings.price_alerts.model_copy(update={"max_active_per_user": 2, "max_per_user": 3})
    monkeypatch.setattr(state, "settings", state.settings.model_copy(update={"price_alerts": config}))
    ids = [ravi.post("/api/price-alerts", json={"symbol": "NIFTY", "condition": "above", "value": v}).json()["alert"]["id"]
           for v in (26000, 27000)]
    assert "already on" in ravi.post("/api/price-alerts", json={"symbol": "NIFTY", "condition": "above", "value": 28000}).json()["detail"]
    ravi.post(f"/api/price-alerts/{ids[0]}/active", json={"active": False})
    assert ravi.post("/api/price-alerts", json={"symbol": "NIFTY", "condition": "above", "value": 28000}).status_code == 200
    assert "delete some" in ravi.post("/api/price-alerts", json={"symbol": "NIFTY", "condition": "below", "value": 20000}).json()["detail"]
    assert "already on" in ravi.post(f"/api/price-alerts/{ids[0]}/active", json={"active": True}).json()["detail"]


def test_looking_up_and_searching(two_people):
    ravi, _ = two_people
    found = ravi.get("/api/price-alerts/lookup", params={"q": "nifty 50"}).json()
    assert found["instrument"] == {"kind": "index", "symbol": "NIFTY", "name": "NIFTY 50", "unit": ""}
    assert found["price"] is None and found["dhan"] is False
    missing = ravi.get("/api/price-alerts/lookup", params={"q": "relianse"}).json()
    assert missing["instrument"] is None and missing["suggestions"][0]["symbol"] == "RELIANCE"
    results = ravi.get("/api/price-alerts/search", params={"q": "gold"}).json()["results"]
    assert {"GOLD", "GOLDM", "GOLDBEES"} <= {r["symbol"] for r in results}
