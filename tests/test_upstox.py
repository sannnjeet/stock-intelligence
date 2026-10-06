"""Upstox: the second source of live prices.

What must hold:

* the client calls Upstox's quote endpoints only - holdings, positions, orders,
  funds and the profile are refused before any request;
* the analytics token goes only in the Authorization header, never into an
  error or the dashboard, and a rejected token says to generate a new one;
* a Dhan id becomes the right Upstox key - an MCX future ``MCX_FO|<id>``, a stock
  ``NSE_EQ|<ISIN>``, an index its own key - and the answer comes back by Dhan id,
  in Dhan's shape, with the previous close from Upstox's change and its source;
* Dhan is asked first and Upstox only for what Dhan did not give; after a Dhan
  error Upstox answers alone for a while; with neither set up there are no prices;
* the commodities note, the live tabs, the scanner and price alerts follow.
"""

from __future__ import annotations

import asyncio
from datetime import date

import httpx
import pytest

from backend.market_data import dhan_client, live, upstox_client
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_instruments import Instruments
from backend.market_data.upstox_client import TOKEN_ACTION, UpstoxClient, UpstoxError, UpstoxRefused

TOKEN = "eyJ-UPSTOX-SECRET"
LISTED = Instruments(by_symbol={"RELIANCE": 2885, "TCS": 11536}, by_isin={"INE002A01018": 2885, "INE467B01029": 11536},
                     commodities={"GOLD": [{"id": 483079, "expiry": "2026-10-05", "name": "GOLD OCT FUT"}],
                                  "CRUDEOIL": [{"id": 569900, "expiry": "2026-10-19", "name": "CRUDEOIL OCT FUT"}]})


def run(coroutine):
    return asyncio.run(coroutine)


class FakeUpstox:
    """Answers the market-quote endpoint like Upstox, and remembers what was asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict]] = []
        self.status = 200
        self.prices = {
            "MCX_FO|569900": ("MCX_FO:CRUDEOIL26OCTFUT", 5612.0, -38.0),
            "MCX_FO|483079": ("MCX_FO:GOLD26OCTFUT", 75500.0, 500.0),
            "NSE_EQ|INE002A01018": ("NSE_EQ:RELIANCE", 2985.0, 15.0),
            "NSE_INDEX|Nifty 50": ("NSE_INDEX:Nifty 50", 25100.0, -50.0),
            "BSE_INDEX|SENSEX": ("BSE_INDEX:SENSEX", 82000.0, 120.0),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.calls.append((request.url.path, params, dict(request.headers)))
        if self.status == 401:
            return httpx.Response(401, json={"status": "error", "errors": [
                {"errorCode": "UDAPI100050", "message": "Invalid token used to access API"}]})
        data = {}
        for key in params.get("instrument_key", "").split(","):
            if key in self.prices:
                name, last, change = self.prices[key]
                data[name] = {"instrument_token": key, "last_price": last, "net_change": change, "volume": 100,
                              "oi": 7, "ohlc": {"open": last - 10, "high": last + 20, "low": last - 30, "close": last},
                              "depth": {"buy": [{"price": last - 0.5, "quantity": 1, "orders": 1}],
                                        "sell": [{"price": last + 0.5, "quantity": 1, "orders": 1}]}}
        return httpx.Response(200, json={"status": "success", "data": data})

    def asked(self) -> list[str]:
        return sorted(key for _, params, _ in self.calls for key in params.get("instrument_key", "").split(",") if key)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeUpstox()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(upstox_client, "token", lambda: TOKEN)
    monkeypatch.setattr(upstox_client, "MIN_GAP_SECONDS", 0)
    upstox_client._GATES.clear()
    monkeypatch.setattr(live, "UpstoxClient", lambda: UpstoxClient(transport=transport))

    async def listed():
        return LISTED

    monkeypatch.setattr(live, "instruments", listed)
    UpstoxClient.last_error = None
    return fake


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("path", ["/v2/portfolio/long-term-holdings", "/v2/portfolio/short-term-positions",
                                  "/v2/order/place", "/v2/user/profile", "/v2/user/get-funds-and-margin"])
def test_account_endpoints_are_refused_before_any_request(fake, path):
    async def call():
        async with UpstoxClient(transport=httpx.MockTransport(fake.handler)) as upstox:
            await upstox.get(path, {})

    with pytest.raises(UpstoxRefused):
        run(call())
    assert fake.calls == []


def test_the_token_goes_in_the_header_only(fake):
    async def call():
        async with UpstoxClient(transport=httpx.MockTransport(fake.handler)) as upstox:
            return await upstox.get("/v2/market-quote/quotes", {"instrument_key": "MCX_FO|569900"})

    answer = run(call())
    assert answer["data"]["MCX_FO:CRUDEOIL26OCTFUT"]["last_price"] == 5612.0
    path, params, headers = fake.calls[0]
    assert path == "/v2/market-quote/quotes" and headers["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in str(params)


def test_a_rejected_token_says_to_make_a_new_one_and_leaks_nothing(fake):
    fake.status = 401

    async def call():
        async with UpstoxClient(transport=httpx.MockTransport(fake.handler)) as upstox:
            await upstox.get("/v2/market-quote/quotes", {"instrument_key": "MCX_FO|569900"})

    with pytest.raises(UpstoxError) as caught:
        run(call())
    text = str(caught.value)
    assert text == TOKEN_ACTION and "a year" in text and "UPSTOX_ANALYTICS_TOKEN" in text and TOKEN not in text
    assert len(fake.calls) == 1                                        # not retried
    assert upstox_client.status()["last_error"] == TOKEN_ACTION and TOKEN not in str(upstox_client.status())


def test_without_a_token_nothing_is_asked(monkeypatch):
    assert upstox_client.configured() is False                         # tests never see a real token

    async def call():
        async with UpstoxClient() as upstox:
            await upstox.get("/v2/market-quote/quotes", {})

    with pytest.raises(upstox_client.UpstoxNotConfigured):
        run(call())
    assert run(live.upstox_quotes("MCX_COMM", [569900])) == {}


# --------------------------------------------------------------------------- #
# Dhan ids -> Upstox keys, and back
# --------------------------------------------------------------------------- #

def test_each_dhan_id_has_its_upstox_key():
    assert live.upstox_key("MCX_COMM", 569900) == "MCX_FO|569900"
    assert live.upstox_key("IDX_I", 13) == "NSE_INDEX|Nifty 50"
    assert live.upstox_key("IDX_I", 51) == "BSE_INDEX|SENSEX"
    assert live.upstox_key("IDX_I", 21) == "NSE_INDEX|India VIX"
    assert live.upstox_key("NSE_EQ", 2885, LISTED) == "NSE_EQ|INE002A01018"
    assert live.upstox_key("NSE_EQ", 99999, LISTED) is None and live.upstox_key("IDX_I", 99999) is None
    assert live.upstox_key("BSE_EQ", 500325, LISTED) is None


def test_an_upstox_quote_reads_like_a_dhan_one():
    quote = live.from_upstox({"last_price": 5612.0, "net_change": -38.0, "volume": 10, "oi": 3,
                              "ohlc": {"open": 5640, "high": 5660, "low": 5600, "close": 5612.0}})
    view = live.quote_view(quote)
    assert view["prev_close"] == 5650.0 and view["change"] == -38.0 and view["change_pct"] == pytest.approx(-0.67)
    assert view["source"] == "Upstox" and view["open"] == 5640 and view["oi"] == 3
    # No change given: no previous close, rather than a wrong one.
    assert live.quote_view(live.from_upstox({"last_price": 10.0}))["prev_close"] is None
    assert live.quote_view({"last_price": 1.0, "ohlc": {"close": 1.0}})["source"] == "Dhan"


def test_upstox_answers_by_dhan_id(fake):
    got = run(live.upstox_quotes("NSE_EQ", [2885, 11536]))
    assert list(got) == [2885] and live.quote_view(got[2885])["last"] == 2985.0   # TCS not served: left out
    assert fake.asked() == ["NSE_EQ|INE002A01018", "NSE_EQ|INE467B01029"]
    indices = run(live.upstox_quotes("IDX_I", [13, 51]))
    assert live.quote_view(indices[51])["prev_close"] == 81880.0


# --------------------------------------------------------------------------- #
# Dhan first, Upstox for the rest
# --------------------------------------------------------------------------- #

def test_only_upstox_set_up(fake):
    assert live.configured()
    got = run(live.quotes("MCX_COMM", [569900, 483079], full=True))
    assert {i: live.quote_view(q)["source"] for i, q in got.items()} == {569900: "Upstox", 483079: "Upstox"}


def test_dhan_first_and_upstox_only_for_the_rest(fake, monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "dhan-token"))

    async def dhan(segment, ids, *, full=False):
        return {483079: {"last_price": 75400.0, "ohlc": {"close": 75000.0}}}

    monkeypatch.setattr(live, "dhan_quotes", dhan)
    got = run(live.quotes("MCX_COMM", [569900, 483079], full=True))
    assert live.quote_view(got[483079])["source"] == "Dhan" and live.quote_view(got[569900])["source"] == "Upstox"
    assert fake.asked() == ["MCX_FO|569900"]                          # Upstox only for what Dhan did not give


def test_after_a_dhan_error_upstox_answers_alone_for_a_while(fake, monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "dhan-token"))
    asked = []

    class BrokenDhan:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, path, body):
            asked.append(path)
            raise DhanError("Dhan rejected the access token", status=401)

    monkeypatch.setattr(live, "DhanClient", BrokenDhan)
    first = run(live.quotes("MCX_COMM", [569900]))
    live.cache.clear()
    second = run(live.quotes("MCX_COMM", [569900]))
    assert 569900 in first and 569900 in second
    assert len(asked) == 1                                             # the second time Dhan was not asked
    monkeypatch.setattr(live, "_dhan_failed_at", float("-inf"))
    live.cache.clear()
    run(live.quotes("MCX_COMM", [569900]))
    assert len(asked) == 2


def test_neither_set_up_means_no_prices():
    assert live.configured() is False
    assert run(live.quotes("MCX_COMM", [569900])) == {}


# --------------------------------------------------------------------------- #
# what follows
# --------------------------------------------------------------------------- #

def test_commodity_prices_from_upstox_say_so(fake):
    from backend.commodities import market

    result = run(market.prices(LISTED, today=date(2026, 10, 1)))
    gold = next(item for item in result["items"] if item["symbol"] == "GOLD")
    assert gold["last"] == 75500.0 and gold["source"] == "Upstox" and gold["change"] == 500.0
    assert result["live"] and result["note"].startswith("Live from Upstox (MCX futures")


def test_with_no_prices_the_note_gives_each_sources_last_error(fake):
    from backend.commodities import market

    fake.status = 401
    result = run(market.prices(LISTED, today=date(2026, 10, 1)))
    assert not result["live"] and "Upstox: " + TOKEN_ACTION in result["note"]


def test_the_live_tabs_return_with_upstox(fake, client):
    sections = {s["id"]: s for s in client.get("/api/sections").json()["sections"]}
    assert sections["live"]["paused"] is False


def test_the_scanner_has_an_upstox_provider(fake, settings):
    from backend.market_data.manager import MarketDataManager
    from backend.market_data.providers.upstox import UpstoxProvider

    provider = UpstoxProvider()
    assert provider.is_configured()
    got = run(provider.get_quotes(["RELIANCE", "UNKNOWN"]))
    assert list(got) == ["RELIANCE"] and got["RELIANCE"].provider == "upstox" and got["RELIANCE"].prev_close == 2970.0
    assert got["RELIANCE"].bid == 2984.5
    assert "upstox" in settings.market_data.provider_priority
    assert MarketDataManager(settings).status()["active_provider"] == "upstox"


def test_a_price_alert_names_its_source():
    from datetime import datetime

    from backend.alerts import prices

    row = {"kind": "commodity", "symbol": "CRUDEOIL", "name": "Crude Oil", "condition": "above", "value": 5600,
           "price_at_set": None, "note": None, "repeat": "once"}
    text = prices.render(row, {"last": 5612.0, "source": "Upstox"}, datetime(2026, 10, 6, 10, 0), None)
    assert "live price from Upstox" in text


@pytest.fixture
def client(db, settings, calendar, registry):
    from fastapi.testclient import TestClient

    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry, run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)
