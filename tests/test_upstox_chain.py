"""The live option chain from Upstox, when Dhan is not there.

What must hold:

* Upstox's chain reads like Dhan's: each strike's call and put price and change
  (from the previous close), OI and its change (from the previous OI), volume, IV,
  Greeks and bid/ask, with the index level - and the analysis on top;
* Dhan is asked first; without it, or after it fails, Upstox answers and the
  chain says so; with neither, the route says what is needed;
* expiries come from Upstox's contract list, from today on;
* crude oil (which Upstox's chain does not cover) is built from each option's
  quote, the futures they are on as the spot and the IV worked out from the price;
* the five-minute snapshots work from Upstox too.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import httpx
import pytest

from backend.market_data import dhan_client, dhan_daily, live, upstox_client, upstox_history
from backend.market_data.dhan_client import DhanError
from backend.market_data.history_store import IST, HistoryStore
from backend.market_data.upstox_client import UpstoxClient
from backend.options import chain
from backend.options.strategy import black_scholes

TODAY = date.today()
EXPIRY = (TODAY + timedelta(days=7)).isoformat()


def run(coroutine):
    return asyncio.run(coroutine)


def upstox_strike(strike, spot):
    def side(kind, key):
        ltp = max(spot - strike, 0) + 20 if kind == "CE" else max(strike - spot, 0) + 20
        return {"instrument_key": key,
                "market_data": {"ltp": ltp, "volume": 1000, "oi": 5000, "close_price": ltp - 5, "bid_price": ltp - 0.5,
                                "bid_qty": 65, "ask_price": ltp + 0.5, "ask_qty": 65, "prev_oi": 4000},
                "option_greeks": {"vega": 10.5, "theta": -8.2, "gamma": 0.001, "delta": 0.5 if kind == "CE" else -0.5,
                                  "iv": 14.2, "pop": 50}}

    return {"expiry": EXPIRY, "pcr": 1.0, "strike_price": strike, "underlying_key": "NSE_INDEX|Nifty 50",
            "underlying_spot_price": spot, "call_options": side("CE", f"NSE_FO|{strike}C"),
            "put_options": side("PE", f"NSE_FO|{strike}P")}


class FakeUpstox:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.status = 200
        self.quotes: dict[str, dict] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.calls.append((request.url.path, params))
        if self.status != 200:
            return httpx.Response(self.status, json={"status": "error", "errors": [{"errorCode": "X", "message": "no"}]})
        if request.url.path == "/v2/option/chain":
            return httpx.Response(200, json={"status": "success",
                                             "data": [upstox_strike(k, 25010.0) for k in (24950, 25000, 25050)]})
        if request.url.path == "/v2/market-quote/quotes":
            keys = params["instrument_key"].split(",")
            return httpx.Response(200, json={"status": "success", "data": {
                f"X:{key}": self.quotes[key] for key in keys if key in self.quotes}})
        return httpx.Response(404, json={})


@pytest.fixture
def fake(monkeypatch):
    fake = FakeUpstox()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX-SECRET")
    monkeypatch.setattr(upstox_client, "MIN_GAP_SECONDS", 0)
    upstox_client._GATES.clear()
    monkeypatch.setattr(chain, "UpstoxClient", lambda: UpstoxClient(transport=transport))
    return fake


@pytest.fixture
def listed(monkeypatch):
    contracts = {
        "NIFTY": [{"key": f"NSE_FO|{e}{k}{t}", "expiry": e, "strike": float(k), "type": t, "weekly": True,
                   "underlying": "NSE_INDEX|Nifty 50"}
                  for e in ((TODAY - timedelta(days=1)).isoformat(), EXPIRY, (TODAY + timedelta(days=14)).isoformat())
                  for k in (24950, 25000, 25050) for t in ("CE", "PE")],
        "CRUDEOIL": [{"key": f"MCX_FO|{k}{t}", "expiry": EXPIRY, "strike": float(k), "type": t, "weekly": None,
                      "underlying": "MCX_FO|569900"} for k in (8600, 8650, 8700) for t in ("CE", "PE")],
    }

    async def found():
        return contracts

    monkeypatch.setattr(upstox_history, "contracts", found)
    return contracts


def test_upstoxs_chain_reads_like_dhans():
    spot, rows = chain.parse_upstox_chain({"data": [upstox_strike(25000, 25010.0), upstox_strike(24950, 25010.0)]})
    assert spot == 25010.0 and [row["strike"] for row in rows] == [24950.0, 25000.0]
    call = rows[1]["ce"]
    assert call == {"ltp": 30.0, "change": 5.0, "oi": 5000.0, "oi_change": 1000.0, "volume": 1000.0, "iv": 14.2,
                    "delta": 0.5, "theta": -8.2, "gamma": 0.001, "vega": 10.5, "bid": 29.5, "ask": 30.5,
                    "key": "NSE_FO|25000C"}                     # its live ticks on the page, by this key
    assert rows[1]["pe"]["delta"] == -0.5


def test_a_dhan_chain_gets_each_options_key_for_its_ticks(listed, monkeypatch):
    # Dhan's chain has no Upstox keys: they come from Upstox's list of contracts, for the page's live ticks.
    monkeypatch.setattr(upstox_client, "configured", lambda: True)
    rows = [{"strike": 25000.0, "ce": {"ltp": 10.0}, "pe": {"ltp": 12.0}}, {"strike": 26000.0, "ce": {"ltp": 1.0}, "pe": None}]
    run(chain._with_keys(rows, "NIFTY", EXPIRY))
    assert (rows[0]["ce"]["key"], rows[0]["pe"]["key"]) == (f"NSE_FO|{EXPIRY}25000CE", f"NSE_FO|{EXPIRY}25000PE")
    assert "key" not in rows[1]["ce"] and rows[1]["pe"] is None                   # not listed: no key, nothing invented


def test_without_dhan_the_chain_is_upstoxs(fake):
    got = run(chain.live_chain("NIFTY", EXPIRY))
    assert got["source"] == "Upstox, live" and got["spot"] == 25010.0 and len(got["rows"]) == 3
    assert got["analysis"]["atm_strike"] == 25000.0 and got["analysis"]["pcr_oi"] == 1.0
    assert got["rows"][1]["ce_buildup"] == "Long build-up"              # price up, OI up
    assert fake.calls == [("/v2/option/chain", {"instrument_key": "NSE_INDEX|Nifty 50", "expiry_date": EXPIRY})]


def test_dhan_first_and_upstox_after_a_dhan_failure(fake, monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "dhan-token"))

    async def dhan_ok(underlying, expiry):
        return {"spot": 25000.0, "rows": []}

    monkeypatch.setattr(chain, "_dhan_chain", dhan_ok)
    assert run(chain.live_chain("NIFTY", EXPIRY))["source"] == "Dhan, live" and fake.calls == []

    asked = []

    async def dhan_refused(underlying, expiry):
        asked.append(expiry)
        raise DhanError("Dhan rejected the access token", status=401)

    monkeypatch.setattr(chain, "_dhan_chain", dhan_refused)
    assert run(chain.live_chain("NIFTY", EXPIRY))["source"] == "Upstox, live"
    live.cache.clear()
    run(chain.live_chain("NIFTY", EXPIRY))
    assert len(asked) == 1                                                 # Dhan rested after failing


def test_expiries_from_upstoxs_list_from_today_on(fake, listed):
    assert run(chain.expiries("NIFTY")) == [EXPIRY, (TODAY + timedelta(days=14)).isoformat()]


def test_crude_is_built_from_quotes(fake, listed):
    spot = 8640.0
    years = 7 / 365
    for contract in listed["CRUDEOIL"]:
        price = round(black_scholes(contract["type"], spot, contract["strike"], years, 30.0), 2)
        fake.quotes[contract["key"]] = {"instrument_token": contract["key"], "last_price": price, "net_change": 2.0,
                                        "oi": 300, "volume": 50,
                                        "depth": {"buy": [{"price": price - 1}], "sell": [{"price": price + 1}]}}
    fake.quotes["MCX_FO|569900"] = {"instrument_token": "MCX_FO|569900", "last_price": spot, "net_change": -10.0}
    got = run(chain.live_chain("CRUDEOIL", EXPIRY))
    assert got["source"] == "Upstox, live" and got["spot"] == spot and [r["strike"] for r in got["rows"]] == [8600, 8650, 8700]
    call = got["rows"][1]["ce"]
    assert call["change"] == 2.0 and call["oi"] == 300 and call["oi_change"] is None and call["delta"] is None
    assert call["iv"] == pytest.approx(30.0, abs=2.5)                    # worked out from the price
    assert call["bid"] == call["ltp"] - 1


def test_the_routes(fake, listed, client, monkeypatch):
    assert client.get("/api/options/underlyings").json()["live"] is True
    assert client.get("/api/options/expiries", params={"underlying": "NIFTY"}).json()["expiries"][0] == EXPIRY
    body = client.get("/api/options/chain", params={"underlying": "NIFTY", "expiry": EXPIRY}).json()
    assert body["source"] == "Upstox, live"
    fake.status = 401
    live.cache.clear()
    refused = client.get("/api/options/chain", params={"underlying": "NIFTY", "expiry": EXPIRY})
    assert refused.status_code == 503 and "UPSTOX_ANALYTICS_TOKEN" in refused.json()["detail"]
    monkeypatch.setattr(upstox_client, "token", lambda: None)
    nothing = client.get("/api/options/expiries", params={"underlying": "NIFTY"})
    assert nothing.status_code == 409 and "Upstox" in nothing.json()["detail"]


def test_snapshots_work_from_upstox(fake, listed, tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    now = datetime.combine(TODAY, datetime.min.time(), tzinfo=IST).replace(hour=11, minute=42)
    result = run(dhan_daily.snapshot(store, now=now, underlyings=("NIFTY",)))
    assert [s["underlying"] for s in result["stored"]] == ["NIFTY"] and result["stored"][0]["expiry"] == EXPIRY
    assert store.chain_snapshot_times("NIFTY", TODAY.isoformat())[0]["strikes"] == 3


def test_the_option_chain_endpoint_is_allowed():
    assert upstox_client.allowed("/v2/option/chain")
    assert not upstox_client.allowed("/v2/option/contract") and not upstox_client.allowed("/v2/order/place")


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
