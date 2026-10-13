"""The ETFs tab: NAVs from AMFI, the screener, one ETF's analysis, its AI report and
premium / discount alerts.

What must hold:

* AMFI's file is read by its header's names (the 2026 layout with Plan and Option, and
  the one before), only the ETFs' rows are kept (by ISIN), a row without a NAV is
  skipped, and NAVs older than the days to keep are dropped;
* an ETF's kind and what it follows come from its names - a sector or factor ETF is
  never taken for NIFTY 50;
* the premium at a close is that day's close against that day's NAV; today's is the
  price against the last NAV moved by today's move of what the ETF follows - only when
  that NAV is the previous trading day's and the market has opened - else the NAV as it
  is, saying so;
* tracking compares a year of the ETF's NAVs (or prices) with its index's closes;
* the screener lists every ETF with its figures; the analysis adds the premium's history,
  tracking, liquidity and the most traded of its kind; the report is the AI's, checked;
* a premium / discount alert is for ETFs only and fires on the estimated premium, its
  message saying how the NAV was estimated.
"""

from __future__ import annotations

import asyncio
import json
import time as clock
from datetime import date, datetime, timedelta

import httpx
import pytest

from backend.ai import llm, workers
from backend.alerts import prices
from backend.alerts.prices import AlertError, Instrument, PriceAlerts
from backend.alerts.telegram_bot import TelegramApi
from backend.analysis import etf, etf_service
from backend.api.state import get_state
from backend.database.repositories.price_alerts import PriceAlertRepository
from backend.database.repositories.telegram import TelegramRepository
from backend.database.repositories.users import UserRepository
from backend.market_data import amfi_nav
from backend.market_data.dhan_instruments import Instruments
from backend.market_data.history_store import HistoryStore
from backend.utils.timeutils import IST
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures
from tests.test_telegram_alerts import TOKEN, FakeTelegram

NAV_FILE = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date

Open Ended Schemes(Other Scheme - Other  ETFs)

Nippon India Mutual Fund

140088;INF204KB14I2;-;Nippon India ETF Nifty 50 BeES;;;285.1234;12-Oct-2026
140089;INF204KB17I5;-;Nippon India ETF Gold BeES;;;101.50;12-Oct-2026
140090;INF204KB18I3;-;Nippon India ETF Something Broken;;;N.A.;12-Oct-2026

Open Ended Schemes(Equity Scheme - Large Cap Fund)

Some Mutual Fund

999999;INF000000000;INF000000001;Some Large Cap Fund;Regular;Growth;55.0;12-Oct-2026
"""
OLD_FILE = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date
Open Ended Schemes(Other Scheme - Gold ETF)
SBI Mutual Fund
111;-;INF200K01MA2;SBI Gold ETF;55.25;10-Oct-2026
"""
ISINS = {"INF204KB14I2", "INF204KB17I5", "INF204KB18I3", "INF200K01MA2"}
LISTED = Instruments(by_symbol={"NIFTYBEES": 10576, "GOLDBEES": 14428, "ITBEES": 19084},
                     by_isin={"INF204KB14I2": 10576, "INF204KB17I5": 14428, "INF204KB15I9": 19084},
                     names={"NIFTYBEES": "Nippon Nifty 50 ETF (NIFTYBEES)", "GOLDBEES": "Nippon Gold BeES",
                            "ITBEES": "Nippon Nifty IT ETF"},
                     etfs=["GOLDBEES", "ITBEES", "NIFTYBEES"])
WHEN = {"today": "2026-10-13", "previous": "2026-10-12", "started": True, "open": True,
        "at": datetime(2026, 10, 13, 11, 0, tzinfo=IST)}


def run(coroutine):
    return asyncio.run(coroutine)


# --------------------------------------------------------------------------- #
# AMFI's file
# --------------------------------------------------------------------------- #

def test_amfis_file_is_read_by_its_header_and_only_etfs_are_kept():
    rows = amfi_nav.parse(NAV_FILE, ISINS)
    assert [(r["isin"], r["nav"], r["nav_date"]) for r in rows] == [
        ("INF204KB14I2", 285.1234, "2026-10-12"), ("INF204KB17I5", 101.5, "2026-10-12")]    # N.A. skipped
    assert rows[0]["scheme_name"] == "Nippon India ETF Nifty 50 BeES" and rows[0]["scheme_code"] == "140088"
    assert rows[0]["amc"] == "Nippon India Mutual Fund" and "Other  ETFs" in rows[0]["section"]
    old = amfi_nav.parse(OLD_FILE, ISINS)                     # the layout before Plan and Option
    assert [(r["isin"], r["nav"], r["nav_date"]) for r in old] == [("INF200K01MA2", 55.25, "2026-10-10")]
    assert amfi_nav.parse(NAV_FILE, set()) == []


def test_navs_are_kept_for_a_while_then_dropped(db):
    today = date(2026, 10, 13)
    amfi_nav.keep(db, [{"isin": "X", "nav_date": "2025-01-01", "nav": 9.0, "scheme_code": "1", "scheme_name": "x",
                        "section": "", "amc": ""}], keep_days=400, today=today)
    assert amfi_nav.history(db, "X") == []                                   # older than 400 days
    amfi_nav.keep(db, amfi_nav.parse(NAV_FILE, ISINS), keep_days=400, today=today)
    amfi_nav.keep(db, [{**amfi_nav.parse(NAV_FILE, ISINS)[0], "nav_date": "2026-10-09", "nav": 280.0}], keep_days=400,
                  today=today)
    assert amfi_nav.history(db, "INF204KB14I2") == [("2026-10-09", 280.0), ("2026-10-12", 285.1234)]
    assert amfi_nav.latest(db)["INF204KB14I2"]["nav"] == 285.1234 and amfi_nav.newest_day(db) == "2026-10-12"


def test_amfi_is_not_asked_again_and_again(db, monkeypatch):
    calls = []

    async def down(**kwargs):
        calls.append(1)
        raise amfi_nav.NavError("AMFI answered HTTP 503")

    monkeypatch.setattr(amfi_nav, "fetch", down)
    monkeypatch.setattr(amfi_nav, "_LAST_READ", {"at": 0.0, "result": None})
    with pytest.raises(amfi_nav.NavError, match="503"):
        run(amfi_nav.update(db, ISINS, keep_days=400, today=date(2026, 10, 13)))
    with pytest.raises(amfi_nav.NavError, match="tried 0 minutes ago"):
        run(amfi_nav.update(db, ISINS, keep_days=400, today=date(2026, 10, 13)))
    assert calls == [1]                                                     # a failure waits an hour too

    async def up(**kwargs):
        calls.append(2)
        return NAV_FILE

    monkeypatch.setattr(amfi_nav, "fetch", up)
    assert run(amfi_nav.update(db, ISINS, keep_days=400, today=date(2026, 10, 13), force=True))["stored"] == 2
    assert run(amfi_nav.update(db, ISINS, keep_days=400, today=date(2026, 10, 13)))["cached"] and calls == [1, 2]


# --------------------------------------------------------------------------- #
# what an ETF is
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("symbol, name, kind, follows", [
    ("NIFTYBEES", "Nippon Nifty 50 ETF (NIFTYBEES)", "Nifty 50 / Sensex", "NIFTY"),
    ("MOM50", "Motilal Oswal Nifty 50 ETF", "Nifty 50 / Sensex", "NIFTY"),
    ("SENSEXETF", "SBI BSE Sensex ETF", "Nifty 50 / Sensex", "SENSEX"),
    ("BANKBEES", "Nippon Nifty Bank ETF", "Bank & financial", "BANKNIFTY"),
    ("BANKIETF", "ICICI Prudential Bank ETF", "Bank & financial", "BANKNIFTY"),
    ("PSUBNKBEES", "Nippon Nifty PSU Bank ETF", "Bank & financial", None),
    ("BFSI", "Mirae Asset Nifty Financial Service ETF", "Bank & financial", "FINNIFTY"),
    ("GOLDBEES", "Nippon Gold BeES", "Gold", "GOLD"),
    ("SILVERBEES", "Nippon Silver ETF", "Silver", "SILVER"),
    ("LIQUIDBEES", "Nippon Nifty 1D Rate Liquid ETF", "Liquid", None),
    ("MON100", "Motilal Oswal NASDAQ 100 ETF", "International", None),
    ("MOPSE", "Motilal Oswal Nifty PSE ETF", "Sector & theme", None),
    ("DIVOPPBEES", "Nippon Nifty 50 DO ETF (DIVOPPBEES)", "Factor / strategy", None),
    ("TOP20", "Mirae Asset Nifty Top 20 Eq Weight ETF", "Factor / strategy", None),
    ("JUNIORBEES", "Nippon Nifty Next 50 Junior BeES", "Broad market", None),
    ("MID150BEES", "Nippon Nifty Midcap 150 ETF", "Mid & small cap", None),
    ("ITBEES", "Nippon Nifty IT ETF", "IT & tech", None),
    ("GILT5YBEES", "Nippon Nifty 5 yr Benchmark G-Sec ETF", "Debt", None),
])
def test_an_etfs_kind_and_what_it_follows_from_its_names(symbol, name, kind, follows):
    assert etf.kind(symbol, name) == kind
    assert (etf.follows(symbol, name) or (None,))[0] == follows


# --------------------------------------------------------------------------- #
# figures
# --------------------------------------------------------------------------- #

def bars(closes, start=date(2025, 1, 1), volume=1000.0):
    out, day = [], start
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append({"date": day.isoformat(), "open": close, "high": close * 1.01, "low": close * 0.99, "close": close,
                    "volume": volume})
        day += timedelta(days=1)
    return out


def test_returns_range_and_trading():
    rows = bars([100 + i * 0.5 for i in range(300)])
    figures = etf.stats(rows)
    price = 100 + 299 * 0.5
    assert figures["close"] == price and figures["returns_pct"]["1M"] == pytest.approx((price / (100 + 278 * 0.5) - 1) * 100, abs=0.01)
    assert figures["returns_pct"]["3Y"] is None and figures["high_52w"] == pytest.approx(price * 1.01, abs=0.01)
    assert figures["value_20d_cr"] == pytest.approx(sum(1000 * (100 + i * 0.5) for i in range(280, 300)) / 20 / 1e7, abs=1e-3)
    assert figures["momentum_pct"] == pytest.approx(sum(figures["returns_pct"][k] for k in ("3M", "6M", "1Y")) / 3, abs=0.01)
    assert etf.stats([]) == {"available": False}
    assert len(etf.chart(rows)["1Y"]) == 252 and etf.chart(rows)["1Y"][-1]["sma200"] is not None


def test_premium_at_each_close_and_estimated_now():
    rows = bars([100.0, 101.0, 102.0], start=date(2026, 10, 8))
    history = etf.premium_history(rows, [("2026-10-08", 99.5), ("2026-10-09", 101.0), ("2026-10-11", 100.0)])
    assert [(h["date"], h["premium_pct"]) for h in history] == [("2026-10-08", 0.503), ("2026-10-09", 0.0)]
    summary = etf.premium_summary(history)
    assert summary["days"] == 2 and summary["last"] == 0.0 and summary["highest"] == 0.503

    nav = {"nav": 100.0, "nav_date": "2026-10-12"}
    follows = ("NIFTY", "NIFTY 50")
    moved = etf.estimate(nav, follows, {"NIFTY": 1.5}, today="2026-10-13", previous_day="2026-10-12", started=True)
    assert moved["nav"] == 101.5 and moved["estimated"] and "moved by NIFTY 50's +1.50% today" in moved["basis"]
    assert etf.premium_pct(101.0, moved["nav"]) == pytest.approx(-0.493, abs=0.001)          # a discount
    before_open = etf.estimate(nav, follows, {"NIFTY": 1.5}, today="2026-10-13", previous_day="2026-10-12", started=False)
    assert before_open["nav"] == 100.0 and not before_open["estimated"]
    other = etf.estimate(nav, None, {"NIFTY": 1.5}, today="2026-10-13", previous_day="2026-10-12", started=True)
    assert other["nav"] == 100.0 and "today's market move is not in it" in other["basis"]
    stale = etf.estimate({"nav": 100.0, "nav_date": "2026-10-08"}, follows, {"NIFTY": 1.5}, today="2026-10-13",
                         previous_day="2026-10-12", started=True)
    assert not stale["estimated"] and "older NAV" in stale["basis"]
    tonight = etf.estimate({"nav": 100.0, "nav_date": "2026-10-13"}, follows, {"NIFTY": 1.5}, today="2026-10-13",
                           previous_day="2026-10-12", started=True)
    assert tonight["nav"] == 100.0 and tonight["basis"] == "NAV of 2026-10-13"
    assert etf.estimate(None, follows, {}, today="2026-10-13", previous_day=None, started=True) is None


def test_tracking_against_the_index():
    index_rows = bars([1000 * (1.001 ** i) * (1.002 if i % 2 else 0.998) for i in range(260)])
    index = {b["date"]: b["close"] for b in index_rows}
    mine = {day: close / 10 * 1.0001 ** i for i, (day, close) in enumerate(index.items())}     # a little above it
    got = etf.tracking(mine, index, basis="NAV")
    assert got["days"] == 253 and got["difference_pct"] > 0 and got["tracking_error_pct"] < 0.5
    assert got["etf_return_pct"] > got["index_return_pct"]
    assert etf.tracking(dict(list(mine.items())[:30]), index, basis="NAV") is None          # too few days


def test_the_spread_from_the_order_book():
    quote = {"depth": {"buy": [{"price": 99.9, "quantity": 500}], "sell": [{"price": 100.1, "quantity": 300}]}}
    assert etf.spread(quote) == {"bid": 99.9, "ask": 100.1, "bid_qty": 500, "ask_qty": 300, "spread_pct": 0.2}
    assert etf.spread({"depth": {"buy": [], "sell": []}}) is None and etf.spread(None) is None


def test_the_ais_report_is_checked():
    report = etf.normalise({"premium": {"view": "Cheap", "summary": "s", "points": ["a"] * 9},
                            "trend": {"view": "rocket", "support": [-1, 99.456, "x"], "resistance": [120]},
                            "alternatives": [{"symbol": "setfnif50", "why": "more liquid"}, {"symbol": "FAKE", "why": "x"}],
                            "verdict": {"call": "strong buy", "conviction": 14, "one_line": "x"}}, {"SETFNIF50"})
    assert report["premium"]["view"] == "cheap" and len(report["premium"]["points"]) == 6
    assert report["tracking"]["view"] == "unclear" and report["trend"]["view"] == "unclear"
    assert report["trend"]["support"] == [99.46] and report["alternatives"] == [{"symbol": "SETFNIF50", "why": "more liquid"}]
    assert report["verdict"] == {"call": "Hold", "conviction": 10, "one_line": "x"}


# --------------------------------------------------------------------------- #
# the screener and one ETF
# --------------------------------------------------------------------------- #

def stamp(day: str) -> int:
    return int(datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=IST).timestamp())


def put(store: HistoryStore, key: str, rows):
    store.put_candles(key, "1d", {"timestamp": [stamp(b["date"]) for b in rows], "open": [b["open"] for b in rows],
                                  "high": [b["high"] for b in rows], "low": [b["low"] for b in rows],
                                  "close": [b["close"] for b in rows], "volume": [b["volume"] for b in rows]})


@pytest.fixture
def etf_world(monkeypatch, tmp_path):
    """Three ETFs: NIFTYBEES and GOLDBEES with prices and NAVs, ITBEES with neither; AMFI's
    file served from here, never fetched."""
    store = HistoryStore(tmp_path / "etf-history.db")
    start = date(2025, 8, 19)                                        # 300 weekdays: to Mon 12 Oct 2026
    nifty = bars([280 + i * 0.02 for i in range(300)], start=start, volume=200000.0)
    assert nifty[-1]["date"] == "2026-10-12"
    nifty[-1]["close"] = 286.0                                       # the NAV day's close: a premium of ~0.31%
    put(store, "NSE:NIFTYBEES", nifty)
    put(store, "NIFTY", [{**b, "close": b["close"] * 90} for b in nifty])
    put(store, "NSE:GOLDBEES", bars([100 + (i % 7) * 0.1 for i in range(300)], start=start, volume=5000.0))
    read = []

    async def fetch(**kwargs):
        read.append(1)
        return NAV_FILE

    async def listed():
        return LISTED

    monkeypatch.setattr(amfi_nav, "fetch", fetch)
    monkeypatch.setattr(amfi_nav, "_LAST_READ", {"at": 0.0, "result": None})
    monkeypatch.setattr(etf_service, "instruments", listed)
    monkeypatch.setattr(etf_service, "history_store", lambda: store)
    monkeypatch.setattr(etf_service, "days", lambda moment=None: dict(WHEN))
    monkeypatch.setattr(etf_service, "_STATIC", {"key": None, "at": 0.0, "rows": None})
    return {"store": store, "read": read, "nifty": nifty}


def test_the_screener_lists_every_etf(db, settings, etf_world):
    got = run(etf_service.screener(db, settings))
    assert etf_world["read"] == [1] and got["nav_date"] == "2026-10-12" and got["count"] == 3
    by = {r["symbol"]: r for r in got["rows"]}
    assert by["NIFTYBEES"]["nav"] == 285.1234 and by["NIFTYBEES"]["kind"] == "Nifty 50 / Sensex"
    assert by["NIFTYBEES"]["premium_close_pct"] == pytest.approx((286.0 / 285.1234 - 1) * 100, abs=0.001)
    assert by["NIFTYBEES"]["premium_live_pct"] is None and not by["NIFTYBEES"]["live"]       # no live source in tests
    assert by["NIFTYBEES"]["value_20d_cr"] > 0 and by["NIFTYBEES"]["r_1M"] is not None
    assert not by["ITBEES"]["has_prices"] and by["ITBEES"]["nav"] is None
    assert got["with_prices"] == 2 and got["with_nav"] == 2
    run(etf_service.screener(db, settings))
    assert etf_world["read"] == [1]                                  # NAVs up to date: AMFI is not read again


def test_one_etf_and_its_premium_now(db, settings, etf_world, monkeypatch):
    from backend.market_data import live

    async def quotes(segment, ids, *, full=False):
        assert ids == [10576] and full
        return {10576: {"last_price": 289.0, "ohlc": {"close": 286.0}, "volume": 150000,
                        "depth": {"buy": [{"price": 288.95, "quantity": 10}], "sell": [{"price": 289.05, "quantity": 7}]}}}

    async def moves():
        return {"NIFTY": 1.0}

    monkeypatch.setattr(live, "configured", lambda: True)
    monkeypatch.setattr(live, "quotes", quotes)
    monkeypatch.setattr(etf_service, "moves", moves)
    monkeypatch.setattr(etf_service, "quotes", lambda described: asyncio.sleep(0, result={}))
    got = run(etf_service.analysis(db, settings, "niftybees"))
    assert got["etf"]["symbol"] == "NIFTYBEES" and got["etf"]["follows"] == {"key": "NIFTY", "name": "NIFTY 50"}
    assert got["nav"] == {"nav": 285.1234, "date": "2026-10-12", "days_kept": 1}
    live_premium = got["premium"]["live"]
    assert live_premium["estimated"] and live_premium["nav"] == pytest.approx(285.1234 * 1.01, abs=1e-3)
    assert live_premium["premium_pct"] == pytest.approx((289.0 / (285.1234 * 1.01) - 1) * 100, abs=0.001)
    assert got["premium"]["close"]["date"] == "2026-10-12"
    assert got["liquidity"]["spread"]["spread_pct"] == pytest.approx(0.035, abs=0.001)
    assert got["tracking"]["basis"].startswith("price") and got["tracking"]["days"] > 200      # too few NAVs: prices
    assert got["tracking"]["difference_pct"] == pytest.approx(0.0, abs=0.01)
    assert [p["symbol"] for p in got["peers"]] == []                                       # no other of its kind
    with pytest.raises(LookupError, match="not an NSE-listed ETF"):
        run(etf_service.analysis(db, settings, "RELIANCE"))


# --------------------------------------------------------------------------- #
# alerts
# --------------------------------------------------------------------------- #

GOLDBEES = Instrument("stock", "GOLDBEES", "Nippon Gold BeES", "₹")


def test_premium_and_discount_conditions():
    price = {"last": 100.0, "premium_pct": -0.8, "nav": 100.8, "basis": "NAV of 2026-10-12 moved by MCX gold"}
    assert prices.met("discount_below", 0.5, price) and not prices.met("discount_below", 1, price)
    assert not prices.met("premium_above", 0.5, price) and not prices.met("premium_above", 0.5, {"last": 100.0})
    assert prices.check_new("discount_below", "0.5", "daily") == 0.5
    with pytest.raises(AlertError, match="at most 20%"):
        prices.check_new("premium_above", 25, "once")
    assert prices.describe("discount_below", 0.5, GOLDBEES) == "a discount of 0.5% or more to its NAV"
    assert "already at a discount of 0.80% to its NAV" in prices.already_met(GOLDBEES, "discount_below", 0.5, price, is_open=True)
    assert prices.already_met(GOLDBEES, "discount_below", 0.5, price, is_open=False) is None


def test_a_discount_alert_is_sent_with_how_the_nav_was_estimated(db, settings, calendar):
    from tests.test_price_alerts import TRADING, Feed

    telegram = FakeTelegram()
    ravi = UserRepository(db).create(username="ravi1", password_hash=None)
    TelegramRepository(db).link(ravi, chat_id="111", chat_name="Ravi")
    PriceAlertRepository(db).create(ravi, kind="stock", symbol="GOLDBEES", name="Nippon Gold BeES",
                                    condition="discount_below", value=0.5, repeat="once", note=None, price_at_set=100.0)
    feed = Feed({("stock", "GOLDBEES"): {"last": 100.0, "prev_close": 99.5, "change_pct": 0.5}})
    asked = []

    async def premiums(db_, symbols, by_symbol):
        asked.append((symbols, sorted(by_symbol)))
        return {"GOLDBEES": {"premium_pct": -0.8, "nav": 100.8, "estimated": True,
                             "basis": "NAV of 2025-09-08 moved by MCX gold futures's +0.50% today"}}

    api = TelegramApi(TOKEN, transport=httpx.MockTransport(telegram.handler))
    alerts = PriceAlerts(db, settings, api=api, calendar=calendar, fetch=feed, premiums=premiums)
    assert run(alerts.check(now=TRADING))["sent"] == 1
    assert asked == [(["GOLDBEES"], ["GOLDBEES"])]
    text = telegram.texts(111)[0]
    assert "your alert: a discount of 0.5% or more to its NAV" in text
    assert "<b>Discount 0.80%</b> to its NAV of ₹100.80 (NAV of 2025-09-08 moved by MCX gold futures&#x27;s +0.50% today)" in text


def test_the_page_sets_a_discount_alert_only_on_an_etf(make_client, monkeypatch):  # noqa: F811
    from backend.api.routes import price_alerts as route

    async def listed():
        return LISTED

    monkeypatch.setattr(route, "instruments", listed)
    client = make_client()
    assert _signup(client, "asha1").status_code == 303
    made = client.post("/api/price-alerts", json={"symbol": "GOLDBEES", "condition": "discount_below", "value": 0.5})
    assert made.status_code == 200, made.text
    assert made.json()["alert"]["condition"] == "discount_below"
    from backend.database.repositories.securities import SecurityRepository

    SecurityRepository(get_state().db).upsert_from_exchange(isin="INE002A01018", nse_symbol="RELIANCE",
                                                            company_name="Reliance Industries Limited")
    refused = client.post("/api/price-alerts", json={"symbol": "RELIANCE", "condition": "premium_above", "value": 1})
    assert refused.status_code == 400 and "for ETFs" in refused.json()["detail"]


# --------------------------------------------------------------------------- #
# the tab's routes
# --------------------------------------------------------------------------- #

def test_the_tabs_routes_and_the_ai_report(make_client, monkeypatch, etf_world):  # noqa: F811
    client = make_client()
    assert _signup(client, "asha1").status_code == 303
    screened = client.get("/api/etf/screener").json()
    assert screened["count"] == 3 and screened["can_fetch"] is False and screened["prices_job"] is None
    assert client.post("/api/etf/fetch-prices").status_code == 409                       # no Dhan / Upstox
    shown = client.get("/api/etf/NIFTYBEES").json()
    assert shown["etf"]["kind"] == "Nifty 50 / Sensex" and shown["report"] is None and shown["writer"] is None
    assert client.get("/api/etf/RELIANCE").status_code == 404
    assert client.post("/api/etf/NIFTYBEES/report").status_code == 409                   # no AI key

    gemini = workers.Worker("gemini", "Gemini", ["gemini-flash-latest"], 200000, 8000, reads_pdf=True)
    monkeypatch.setattr(workers, "available", lambda config: [gemini])
    asked = {}

    async def ask(worker, *, system, text, schema, documents, config, gemini_post, post=None):
        asked.update(system=system, text=text, schema=schema)
        return llm.Answer(data={"premium": {"view": "rich", "summary": "0.3% over NAV", "points": []},
                                "verdict": {"call": "Hold", "conviction": 6, "one_line": "Fine, not cheap."}},
                          by="gemini", model="gemini-flash-latest")

    monkeypatch.setattr(workers, "ask", ask)
    job = client.post("/api/etf/NIFTYBEES/report").json()["job"]
    for _ in range(200):
        state = client.get(f"/api/etf/jobs/{job}").json()
        if state["status"] != "running":
            break
        clock.sleep(0.05)
    assert state["status"] == "done", state["error"]
    report = state["result"]
    assert report["by"] == "Gemini" and report["report"]["verdict"]["call"] == "Hold"
    assert report["report"]["premium"]["view"] == "rich"
    brief = json.loads(asked["text"])
    assert brief["etf"]["symbol"] == "NIFTYBEES" and brief["nav"]["nav"] == 285.1234
    assert asked["schema"] is etf.REPORT_SCHEMA and "ETF analyst" in asked["system"] and "asha1" not in asked["text"]
    assert client.get("/api/etf/NIFTYBEES").json()["report"]["id"] == report["id"]
