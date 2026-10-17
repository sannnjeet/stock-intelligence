"""Market -> Global Index: other countries' big indices, the rupee and crude oil, from Upstox.

What must hold:

* the indices are Upstox's GLOBAL_INDEX / GLOBAL_INDICATOR instruments, asked for in one request
  with the analytics token, kept 30 seconds;
* each reads as last, change (from the previous close), %, day range and when (IST);
* one Upstox has no price for is shown without one, and named;
* without the token, or when Upstox refuses, the page says why - nothing is invented;
* the route and run.py --upstox-check show them.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from backend.market_data import global_indices, live, upstox_client
from backend.market_data.upstox_client import UpstoxClient


def quote(key, last, change, ltt=1792148400000):
    return {"instrument_token": key, "last_price": last, "net_change": change, "last_trade_time": str(ltt),
            "ohlc": {"open": last - 50, "high": last + 80, "low": last - 120, "close": last - 10}}


@pytest.fixture
def upstox(monkeypatch):
    asked = []
    state = {"status": 200, "quotes": {
        "GLOBAL_INDEX|^DJI": quote("GLOBAL_INDEX|^DJI", 42100.5, 210.25),
        "GLOBAL_INDEX|^N225": quote("GLOBAL_INDEX|^N225", 39000.0, -390.0),
        "GLOBAL_INDICATOR|USDINR": quote("GLOBAL_INDICATOR|USDINR", 84.12, 0.05),
    }}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        if state["status"] != 200:
            return httpx.Response(state["status"], json={"status": "error", "errors": [{"errorCode": "X", "message": "no"}]})
        keys = request.url.params["instrument_key"].split(",")
        return httpx.Response(200, json={"status": "success", "data": {
            f"{k.split('|')[0]}:{k.split('|')[1]}": state["quotes"][k] for k in keys if k in state["quotes"]}})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX-SECRET")
    monkeypatch.setattr(upstox_client, "MIN_GAP_SECONDS", 0)
    upstox_client._GATES.clear()
    monkeypatch.setattr(global_indices, "UpstoxClient", lambda: UpstoxClient(transport=transport))
    live.cache.clear()
    return asked, state


def test_the_world_indices_come_from_upstox(upstox):
    asked, _ = upstox
    got = asyncio.run(global_indices.snapshot())
    assert len(asked) == 1 and asked[0]["instrument_key"].split(",") == global_indices.KEYS        # one request for all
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
