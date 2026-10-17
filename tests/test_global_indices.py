"""Market -> Global Index: other countries' big indices, the rupee and crude oil, from Upstox.

What must hold:

* the indices are Upstox's GLOBAL_INDEX / GLOBAL_INDICATOR instruments, asked for in one request
  with the analytics token (v3 full quotes), kept 30 seconds;
* a key Upstox does not take (HTTP 400 UDAPI1087 fails the whole request) does not cost the rest:
  each is asked on its own, one v3 refuses by v2;
* one neither quote API takes (the rupee, Brent, WTI on the server) is priced from Upstox's
  candles: the last 1-minute candle today (else the last day's), the previous close from the
  daily candles; one with no candles either is named and not asked again for hours;
* each reads as last, change (from the previous close), %, day range and when (IST);
* one Upstox has no price for is shown without one, and named;
* without the token, or when Upstox refuses, the page says why - nothing is invented;
* the route and run.py --upstox-check show them.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from urllib.parse import unquote

import httpx
import pytest

from backend.market_data import global_indices, live, upstox_client
from backend.market_data.upstox_client import UpstoxClient
from backend.utils.timeutils import IST


def quote(key, last, change, ltt=1792148400000):
    return {"instrument_token": key, "last_price": last, "net_change": change, "last_trade_time": str(ltt),
            "ohlc": {"open": last - 50, "high": last + 80, "low": last - 120, "close": last - 10}}


@pytest.fixture
def upstox(monkeypatch):
    asked = []
    state = {"status": 200, "refuses": {"v3": set(), "v2": set()}, "candles": {}, "quotes": {
        "GLOBAL_INDEX|^DJI": quote("GLOBAL_INDEX|^DJI", 42100.5, 210.25),
        "GLOBAL_INDEX|^N225": quote("GLOBAL_INDEX|^N225", 39000.0, -390.0),
        "GLOBAL_INDICATOR|USDINR": quote("GLOBAL_INDICATOR|USDINR", 84.12, 0.05),
    }}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append({**request.url.params, "path": request.url.path})
        if state["status"] != 200:
            return httpx.Response(state["status"], json={"status": "error", "errors": [{"errorCode": "X", "message": "no"}]})
        if "historical-candle" in request.url.path:
            # .../historical-candle/intraday/<key>/minutes/1 or .../historical-candle/<key>/days/1/<to>/<from>
            parts = unquote(request.url.raw_path.decode()).split("/")
            key = parts[4] if parts[3] == "intraday" else parts[3]
            if key not in state["candles"]:
                return httpx.Response(400, json={"status": "error", "errors": [
                    {"errorCode": "UDAPI1087", "message": "One of either symbol or instrument_key is invalid."}]})
            which = "minutes" if parts[3] == "intraday" else "days"
            return httpx.Response(200, json={"status": "success", "data": {"candles": state["candles"][key][which]}})
        keys = request.url.params["instrument_key"].split(",")
        if set(keys) & state["refuses"][request.url.path.split("/")[1]]:
            return httpx.Response(400, json={"status": "error", "errors": [
                {"errorCode": "UDAPI1087", "message": "One of either symbol or instrument_key is invalid."}]})
        return httpx.Response(200, json={"status": "success", "data": {
            f"{k.split('|')[0]}:{k.split('|')[1]}": state["quotes"][k] for k in keys if k in state["quotes"]}})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX-SECRET")
    monkeypatch.setattr(upstox_client, "MIN_GAP_SECONDS", 0)
    upstox_client._GATES.clear()
    monkeypatch.setattr(global_indices, "UpstoxClient", lambda: UpstoxClient(transport=transport))
    monkeypatch.setattr(global_indices, "_path_of", {})
    monkeypatch.setattr(global_indices, "_refused", {})
    monkeypatch.setattr(global_indices, "_no_candles", {})
    live.cache.clear()
    return asked, state


def test_the_world_indices_come_from_upstox(upstox):
    asked, _ = upstox
    got = asyncio.run(global_indices.snapshot())
    assert len(asked) == 1 and asked[0]["instrument_key"].split(",") == global_indices.KEYS        # one request for all
    assert asked[0]["path"] == "/v3/market-quote/quotes"
    dow = next(i for i in got["items"] if i["name"] == "Dow Jones")
    assert (dow["last"], dow["change"], dow["prev_close"], dow["change_pct"]) == (42100.5, 210.25, 41890.25, 0.5)
    assert (dow["low"], dow["high"], dow["region"], dow["country"]) == (41980.5, 42180.5, "Americas", "United States")
    assert dow["as_of"].endswith("+05:30")                                          # IST
    nikkei = next(i for i in got["items"] if i["name"] == "Nikkei 225")
    assert nikkei["change_pct"] == pytest.approx(-0.99, abs=0.01) and nikkei["region"] == "Asia"
    assert "FTSE 100" in got["missing"] and got["error"] is None and got["source"] == "Upstox"
    assert [i["region"] for i in got["items"]][:1] == ["Americas"] and "China" in got["note"]
    asyncio.run(global_indices.snapshot())
    assert len(asked) == 1                                                          # kept 30 seconds


def test_a_key_upstox_does_not_take_does_not_cost_the_rest(upstox):
    asked, state = upstox
    state["quotes"]["GLOBAL_INDEX|^FTSE"] = quote("GLOBAL_INDEX|^FTSE", 8300.0, 41.5)
    state["refuses"]["v3"] = {"GLOBAL_INDEX|^FTSE", "GLOBAL_INDEX|DOW FUTURES"}
    state["refuses"]["v2"] = {"GLOBAL_INDEX|DOW FUTURES"}
    got = asyncio.run(global_indices.snapshot())
    v3 = [a for a in asked if a["path"] == "/v3/market-quote/quotes"]
    v2 = [a for a in asked if a["path"] == "/v2/market-quote/quotes"]
    assert len(v3) == 1 + len(global_indices.KEYS)                     # all together, then each on its own
    assert len(v2) == 3 and v2[0]["instrument_key"] == "GLOBAL_INDEX|DOW FUTURES,GLOBAL_INDEX|^FTSE"    # both, then each
    by = {i["name"]: i for i in got["items"]}
    assert by["Dow Jones"]["last"] == 42100.5 and by["FTSE 100"]["last"] == 8300.0     # v3, and v2 for the one v3 refused
    assert got["refused"] == ["Dow futures (US 30)"] and "Dow futures (US 30)" in got["error"]   # no candles either
    assert by["Dow futures (US 30)"]["last"] is None and by["Dow futures (US 30)"]["via"] is None
    # Next time: v3 for the rest in one request, v2 for FTSE, nothing for the refused one.
    asked.clear()
    live.cache.clear()
    got = asyncio.run(global_indices.snapshot())
    assert [a["path"] for a in asked] == ["/v3/market-quote/quotes", "/v2/market-quote/quotes"]
    assert "GLOBAL_INDEX|DOW FUTURES" not in ",".join(a["instrument_key"] for a in asked)
    assert asked[1]["instrument_key"] == "GLOBAL_INDEX|^FTSE" and got["refused"] == ["Dow futures (US 30)"]


def candle(day, at, open_, high, low, close):
    return [datetime.combine(day, at, tzinfo=IST).isoformat(), open_, high, low, close, 0, 0]


def test_what_the_quotes_refuse_comes_from_the_candles(upstox):
    asked, state = upstox
    today = datetime.now(IST).date()
    rupee, brent = "GLOBAL_INDICATOR|USDINR", "GLOBAL_INDICATOR|BZUSD"
    state["refuses"]["v3"] = state["refuses"]["v2"] = {rupee, brent, "GLOBAL_INDICATOR|CLUSD"}
    state["candles"] = {
        # Today's minutes (newest first, as Upstox sends them); the days before.
        rupee: {"minutes": [candle(today, time(15, 29), 84.14, 84.2, 84.12, 84.15),
                            candle(today, time(9, 15), 84.0, 84.3, 83.9, 84.05)],
                "days": [candle(today - timedelta(days=1), time(0), 83.8, 84.0, 83.7, 83.95),
                         candle(today - timedelta(days=2), time(0), 83.6, 83.9, 83.5, 83.8)]},
        # Nothing today (a closed market): the last day's candle, against the one before.
        brent: {"minutes": [],
                "days": [candle(today - timedelta(days=1), time(0), 70.0, 71.5, 69.5, 71.0),
                         candle(today - timedelta(days=2), time(0), 69.0, 70.5, 68.8, 70.0)]},
    }
    got = asyncio.run(global_indices.snapshot())
    by = {i["name"]: i for i in got["items"]}
    usd = by["USD / INR"]
    assert (usd["last"], usd["prev_close"], usd["change"], usd["via"]) == (84.15, 83.95, 0.2, "candles")
    assert (usd["open"], usd["high"], usd["low"]) == (84.0, 84.3, 83.9)
    assert usd["as_of"] == datetime.combine(today, time(15, 29), tzinfo=IST).isoformat(timespec="seconds")
    oil = by["Brent crude"]
    assert (oil["last"], oil["prev_close"], oil["change_pct"]) == (71.0, 70.0, 1.43)
    assert oil["as_of"] == (today - timedelta(days=1)).isoformat()                  # the day only
    assert by["Dow Jones"]["last"] == 42100.5 and by["Dow Jones"]["via"] is None     # the quotes, as before
    # WTI has no candles either: named, and not asked again.
    assert got["refused"] == ["WTI crude"] and "WTI crude" in got["error"] and by["WTI crude"]["last"] is None
    assert "USD / INR, Brent crude from its 1-minute candles" in got["source"]
    asked.clear()
    live.cache.clear()
    asyncio.run(global_indices.snapshot())
    candles_asked = [unquote(a["path"]) for a in asked if "historical-candle" in a["path"]]
    assert all("CLUSD" not in a for a in candles_asked) and len(candles_asked) == 4      # 2 each, WTI not again
    assert all("GLOBAL_INDICATOR" not in a.get("instrument_key", "") for a in asked)    # nor the quotes for hours


def test_without_the_token_or_when_upstox_refuses_it_says_why(upstox, monkeypatch):
    asked, state = upstox
    state["status"] = 401
    got = asyncio.run(global_indices.snapshot())
    assert got["error"].startswith("Upstox did not answer") and all(i["last"] is None for i in got["items"])
    monkeypatch.setattr(upstox_client, "token", lambda: None)
    live.cache.clear()
    got = asyncio.run(global_indices.snapshot())
    assert "UPSTOX_ANALYTICS_TOKEN" in got["error"] and len(got["items"]) == len(global_indices.GLOBAL)


def test_the_route(upstox, db, settings, calendar, registry):
    from fastapi.testclient import TestClient

    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry, run_startup_jobs=False)
    set_state(state)
    try:
        with TestClient(build_app(state), client=("127.0.0.1", 50000)) as client:
            body = client.get("/api/market/global").json()
        assert [i["name"] for i in body["items"]][:3] == ["Dow Jones", "S&P 500", "US Tech 100 (Nasdaq 100)"]
        assert next(i for i in body["items"] if i["key"] == "GLOBAL_INDICATOR|USDINR")["last"] == 84.12
    finally:
        set_state(None)
