"""What is stored automatically while a Dhan token is set.

* without a token nothing is fetched or written, and the job says why;
* a chain snapshot stores every strike of each index's nearest expiry,
  stamped to the minute, and reads back exactly;
* a rejected token stops the round instead of failing three times.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from backend.market_data import dhan_client, dhan_daily
from backend.market_data.dhan_client import DhanError
from backend.market_data.history_store import IST, HistoryStore
from backend.options import chain

NOW = datetime(2026, 10, 1, 11, 42, 37, tzinfo=IST)


def rows(spot):
    return [
        {"strike": float(k), "ce": {"ltp": max(spot - k, 0) + 20, "oi": 1000.0, "iv": 12.5},
         "pe": {"ltp": max(k - spot, 0) + 20, "oi": 900.0, "iv": 13.0}}
        for k in range(int(spot) - 500, int(spot) + 550, 50)
    ]


@pytest.fixture
def store(tmp_path):
    return HistoryStore(tmp_path / "history.db")


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "token"))


def test_without_a_token_nothing_is_stored(store):
    assert asyncio.run(dhan_daily.snapshot(store, now=NOW)) == {"skipped": dhan_daily.NEITHER_SET_UP}
    assert asyncio.run(dhan_daily.topup(store)) == {"skipped": dhan_daily.NEITHER_SET_UP}
    assert store.query("SELECT COUNT(*) AS n FROM chain_snapshots")[0]["n"] == 0


def test_a_snapshot_stores_each_full_chain(store, token, monkeypatch):
    async def expiries(underlying):
        return ["2026-09-30", "2026-10-06", "2026-10-27"]  # yesterday's expiry is not picked

    async def live_chain(underlying, expiry):
        return {"spot": 25012.5, "rows": rows(25000)}

    monkeypatch.setattr(chain, "expiries", expiries)
    monkeypatch.setattr(chain, "live_chain", live_chain)
    result = asyncio.run(dhan_daily.snapshot(store, now=NOW))
    assert result["time"] == "11:42" and not result["errors"]
    assert [s["underlying"] for s in result["stored"]] == list(dhan_daily.SNAPSHOT_UNDERLYINGS)
    taken = store.chain_snapshot_times("NIFTY", "2026-10-01")
    assert taken == [{"expiry": "2026-10-06", "ts": int(NOW.replace(second=0).timestamp()), "spot": 25012.5,
                      "strikes": 21, "time": "11:42"}]
    back = store.chain_snapshot("NIFTY", "2026-10-06", taken[0]["ts"])
    assert back["spot"] == 25012.5 and back["rows"] == rows(25000)
    assert store.summary()["chain_snapshots"][0]["count"] == 1


def test_a_rejected_token_stops_the_round(store, token, monkeypatch):
    calls = []

    async def expiries(underlying):
        calls.append(underlying)
        raise DhanError("Dhan rejected the access token", status=401, code="DH-901")

    monkeypatch.setattr(chain, "expiries", expiries)
    result = asyncio.run(dhan_daily.snapshot(store, now=NOW))
    assert calls == ["NIFTY"] and "rejected" in result["stopped"]


def test_one_bad_underlying_does_not_stop_the_others(store, token, monkeypatch):
    async def expiries(underlying):
        if underlying == "BANKNIFTY":
            raise DhanError("Dhan answered HTTP 500", status=500)
        return ["2026-10-06"]

    async def live_chain(underlying, expiry):
        return {"spot": 100.0, "rows": rows(100)}

    monkeypatch.setattr(chain, "expiries", expiries)
    monkeypatch.setattr(chain, "live_chain", live_chain)
    result = asyncio.run(dhan_daily.snapshot(store, now=NOW))
    assert [s["underlying"] for s in result["stored"]] == ["NIFTY", "SENSEX"]
    assert result["errors"] and result["errors"][0].startswith("BANKNIFTY")


def test_crude_chains_are_stored_in_mcx_hours_only(store, token, monkeypatch):
    asked = []

    async def expiries(underlying):
        asked.append(underlying)
        return ["2026-10-15", "2026-11-17"]

    async def live_chain(underlying, expiry):
        return {"spot": 6012.0, "rows": rows(6000)}

    monkeypatch.setattr(chain, "expiries", expiries)
    monkeypatch.setattr(chain, "live_chain", live_chain)
    evening = datetime(2026, 10, 1, 21, 5, tzinfo=IST)
    result = asyncio.run(dhan_daily.crude_snapshot(store, now=evening))
    assert [s["underlying"] for s in result["stored"]] == ["CRUDEOIL"] and asked == ["CRUDEOIL"]
    assert store.chain_snapshot_times("CRUDEOIL", "2026-10-01")[0]["time"] == "21:05"
    for closed in (datetime(2026, 10, 1, 23, 45, tzinfo=IST), datetime(2026, 10, 3, 12, 0, tzinfo=IST)):
        assert asyncio.run(dhan_daily.crude_snapshot(store, now=closed)) == {"skipped": "MCX is closed"}


def test_the_crude_chain_is_asked_of_mcx():
    assert chain._meta("CRUDEOIL") == {"id": 294, "segment": "MCX_COMM"} and chain._meta("NIFTY")["segment"] == "IDX_I"
