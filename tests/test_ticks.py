"""Second-by-second option prices: the recorder, its file, and the Breeze check.

What must hold:

* the seconds pack and unpack exactly;
* the contracts followed are the configured expiries (weekly: the nearest
  ones; monthly: those Upstox does not mark weekly; crude oil's all monthly)
  and calls and puts ATM ± N around the underlying's live price, more added as
  it moves, the underlying recorded too;
* a second is kept only when a number changed, and only while that market is
  open (crude oil into the evening); the file names every contract; a day
  exports as CSV; recording pauses when the drive is nearly full;
* Breeze is asked only its two allowed calls, with the token from the day's
  session key (nothing else read from that answer); its refusals are named;
  the check asks today's contract and expired ones further and further back.
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import date, datetime, time as clock, timedelta
from types import SimpleNamespace

import httpx
import pytest

from backend.market_data import breeze_client
from backend.market_data.tick_recorder import Recorder, TickStore, around, chosen_expiries, export_csv, pack, unpack
from backend.utils.timeutils import IST

DAY = date(2026, 10, 9)   # a Friday


def listed(underlying, expiries, strikes, *, weekly=True, under="NSE_INDEX|Nifty 50", segment="NSE_FO"):
    out = []
    for expiry in expiries:
        for strike in strikes:
            for kind in ("CE", "PE"):
                out.append({"key": f"{segment}|{underlying}{expiry.replace('-', '')}{strike:g}{kind}", "expiry": expiry,
                            "strike": float(strike), "type": kind, "underlying": under,
                            "weekly": weekly if not isinstance(weekly, dict) else weekly[expiry]})
    return out


CONTRACTS = {
    "NIFTY": listed("NIFTY", ["2026-10-13", "2026-10-20", "2026-10-27"], range(24800, 25250, 50),
                    weekly={"2026-10-13": True, "2026-10-20": True, "2026-10-27": False}),
    "BANKNIFTY": listed("BANKNIFTY", ["2026-10-27", "2026-11-24", "2026-12-29"], range(55000, 56100, 100),
                        weekly=False, under="NSE_INDEX|Nifty Bank"),
    "CRUDEOIL": listed("CRUDEOIL", ["2026-10-15", "2026-11-16"], range(5400, 5700, 50), weekly=None,
                       under="MCX_FO|451666", segment="MCX_FO"),
}


def test_seconds_pack_and_unpack_exactly():
    rows = [(1791000000, 101.5, 101.4, 101.6, 12000, 50000), (1791000003, 101.0, None, 101.1, 12500, 50100)]
    assert unpack(rows[0][0], pack(rows)) == rows


def test_the_expiries_and_strikes_followed():
    assert chosen_expiries(CONTRACTS["NIFTY"], "weekly", 2, "2026-10-13", "NIFTY") == ["2026-10-13", "2026-10-20"]
    assert chosen_expiries(CONTRACTS["NIFTY"], "monthly", 2, "2026-10-09", "NIFTY") == ["2026-10-27"]
    assert chosen_expiries(CONTRACTS["BANKNIFTY"], "monthly", 2, "2026-10-09", "BANKNIFTY") == ["2026-10-27", "2026-11-24"]
    assert chosen_expiries(CONTRACTS["CRUDEOIL"], "monthly", 1, "2026-10-09", "CRUDEOIL") == ["2026-10-15"]
    near = around(CONTRACTS["NIFTY"], "2026-10-13", 25012.0, 2)
    assert sorted({c["strike"] for c in near}) == [24900, 24950, 25000, 25050, 25100] and len(near) == 10


class FakeStream:
    def __init__(self):
        self.prices: dict[str, dict] = {}
        self.wanted: list[str] = []

    def snapshot(self, keys):
        return {k.upper(): dict(self.prices[k.upper()]) for k in keys if k.upper() in self.prices}

    def want(self, keys):
        self.wanted = sorted(set(keys))


def recorder(tmp_path, stream):
    config = SimpleNamespace(enabled=True, path=str(tmp_path / "ticks.db"), strikes_each_side=2, min_free_gb=0.0,
                             expiries={"NIFTY": ("weekly", 2), "BANKNIFTY": ("monthly", 1), "CRUDEOIL": ("monthly", 1)})

    async def contracts():
        return CONTRACTS

    return Recorder(config, store=TickStore(tmp_path / "ticks.db"), stream=stream, contracts=contracts)


def at(hh, mm, ss=0):
    return datetime.combine(DAY, clock(hh, mm, ss), tzinfo=IST)


def test_the_recorder_follows_the_atm_and_keeps_changes_only(tmp_path):
    stream = FakeStream()
    rec = recorder(tmp_path, stream)
    asyncio.run(rec.plan_day(DAY))
    assert sorted(rec.underlyings) == ["MCX_FO|451666", "NSE_INDEX|NIFTY 50", "NSE_INDEX|NIFTY BANK"]
    assert rec.widen() == 0 and stream.wanted == sorted(rec.underlyings)        # no prices yet: the underlyings first
    stream.prices.update({"NSE_INDEX|NIFTY 50": {"ltp": 25012.0}, "NSE_INDEX|NIFTY BANK": {"ltp": 55420.0},
                          "MCX_FO|451666": {"ltp": 5533.0}})
    added = rec.widen()
    # NIFTY: 2 weekly expiries x 5 strikes x CE/PE; BANKNIFTY: 1 monthly x 5 x 2; crude: 1 x 5 x 2.
    assert added == 20 + 10 + 10 and len(stream.wanted) == 43
    stream.prices["NSE_INDEX|NIFTY 50"]["ltp"] = 25160.0                          # the market moves up
    assert rec.widen() == 2 * 2 * 2                                                # two more strikes, both expiries

    call = "NSE_FO|NIFTY2026101325000CE"
    stream.prices[call] = {"ltp": 120.5, "volume": 1000, "oi": 500,
                           "depth": {"buy": [{"price": 120.4, "quantity": 75}], "sell": [{"price": 120.6, "quantity": 150}]}}
    crude = next(k for k in rec.followed if k.startswith("MCX_FO|") and k.endswith("CE"))
    stream.prices[crude] = {"ltp": 88.0, "volume": 10, "oi": 5}
    rec.sample(at(10, 0, 0))
    rec.sample(at(10, 0, 1))                                                       # nothing changed: no row
    stream.prices[call]["ltp"] = 121.0
    rec.sample(at(10, 0, 2))
    rec.sample(at(19, 0, 0))                                                       # NSE shut; crude still trades
    stream.prices[crude]["ltp"] = 90.0
    rec.sample(at(19, 0, 1))
    assert rec.flush() > 0
    rows = rec.store.read(call, "2026-10-09")
    assert [(r[1], r[2], r[3]) for r in rows] == [(120.5, 120.4, 120.6), (121.0, 120.4, 120.6)]
    assert rows[0][0] == int(at(10, 0, 0).timestamp()) and rows[1][0] == int(at(10, 0, 2).timestamp())
    assert [r[1] for r in rec.store.read(crude, "2026-10-09")] == [88.0, 90.0]
    names = {c["key"]: c for c in rec.store.contracts("NIFTY", "2026-10-09")}
    assert names[call]["strike"] == 25000 and names[call]["kind"] == "CE" and names["NSE_INDEX|NIFTY 50"]["kind"] == "INDEX"

    out = tmp_path / "nifty.csv"
    # The index itself is kept too (its second at 10:00), then the call's two.
    assert export_csv(rec.store, "NIFTY", "2026-10-09", out) == 3
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("time_ist,contract") and lines[1].startswith("10:00:00,NIFTY index,NSE_INDEX|NIFTY 50,25160.0")
    assert lines[2].startswith("10:00:00,NIFTY 2026-10-13 25000 CE") and lines[3].startswith("10:00:02,NIFTY 2026-10-13 25000 CE")
    # Kept that day: the call, the crude call, and the three underlyings.
    assert rec.status()["following"] == len(rec.followed) and rec.store.summary()[0]["contracts"] == 5


def test_the_loop_plans_follows_records_and_saves_when_stopped(tmp_path, monkeypatch):
    from backend.market_data import tick_recorder, upstox_client

    stream = FakeStream()
    stream.prices.update({"NSE_INDEX|NIFTY 50": {"ltp": 25012.0}, "NSE_INDEX|NIFTY BANK": {"ltp": 55420.0},
                          "MCX_FO|451666": {"ltp": 5533.0}})
    rec = recorder(tmp_path, stream)
    clock_now = [at(10, 0, 0)]

    class Clock:
        @staticmethod
        def now(tz=None):
            return clock_now[0]

    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock_now[0] += timedelta(seconds=1)
        stream.prices["NSE_INDEX|NIFTY 50"]["ltp"] += 1.0          # a new price each second
        if len(sleeps) >= 5:
            raise asyncio.CancelledError

    monkeypatch.setattr(tick_recorder, "datetime", Clock)
    monkeypatch.setattr(tick_recorder.asyncio, "sleep", sleep)
    monkeypatch.setattr(upstox_client, "configured", lambda: True)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rec.run_forever())
    assert rec.day == "2026-10-09" and len(rec.followed) == 40
    # Saved when stopped: the index's five seconds (each a new price).
    assert len(rec.store.read("NSE_INDEX|NIFTY 50", "2026-10-09")) == 5 and not rec.buffers


def test_recording_pauses_when_the_drive_is_nearly_full(tmp_path, monkeypatch):
    rec = recorder(tmp_path, FakeStream())
    rec.config.min_free_gb = 5
    from backend.market_data import tick_recorder

    monkeypatch.setattr(tick_recorder.shutil, "disk_usage", lambda path: SimpleNamespace(free=2e9))
    assert rec.room() is False and rec.paused == "only 2.0 GB free"
    monkeypatch.setattr(tick_recorder.shutil, "disk_usage", lambda path: SimpleNamespace(free=50e9))
    assert rec.room() is True and rec.paused is None


# --------------------------------------------------------------------------- #
# Breeze
# --------------------------------------------------------------------------- #

def breeze_transport(seen, *, history=None, error=None):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("customerdetails"):
            token = base64.b64encode(b"AB1234:sessionkey").decode()
            return httpx.Response(200, json={"Success": {"session_token": token, "idirect_user_name": "Someone"},
                                             "Status": 200, "Error": None})
        if error:
            return httpx.Response(200, json={"Success": None, "Status": 500, "Error": error})
        return httpx.Response(200, json={"Success": history or [], "Status": 200, "Error": None})
    return httpx.MockTransport(handler)


def test_breeze_is_asked_only_its_two_calls():
    seen = []
    rows = [{"datetime": "2026-10-08 09:20:00", "close": 120.5}, {"datetime": "2026-10-08 09:20:01", "close": 120.6}]

    async def go():
        async with httpx.AsyncClient(transport=breeze_transport(seen, history=rows)) as client:
            token = await breeze_client.session_token(client, "APPKEY", "SESSION")
            got = await breeze_client.option_seconds(client, "APPKEY", token, stock_code="NIFTY", exchange="NFO",
                                                     expiry=date(2026, 10, 13), right="call", strike=25000,
                                                     start=datetime(2026, 10, 8, 9, 20), end=datetime(2026, 10, 8, 9, 34, 59))
            return token, got

    token, got = asyncio.run(go())
    assert token == base64.b64encode(b"AB1234:sessionkey").decode() and got == rows
    first, second = seen
    assert json.loads(first.content) == {"SessionToken": "SESSION", "AppKey": "APPKEY"}
    assert second.url.host == "breezeapi.icicidirect.com" and second.headers["X-SessionToken"] == token
    assert second.headers["apikey"] == "APPKEY"
    params = dict(second.url.params)
    assert params["interval"] == "1second" and params["from_date"] == "2026-10-08T09:20:00.000Z"
    assert params["expiry_date"] == "2026-10-13T07:00:00.000Z" and params["strike_price"] == "25000"
    assert (params["exch_code"], params["product_type"], params["right"]) == ("NFO", "options", "call")


def test_breezes_refusals_are_named():
    async def go():
        async with httpx.AsyncClient(transport=breeze_transport([], error="No Data Found")) as client:
            with pytest.raises(breeze_client.BreezeError, match="No Data Found"):
                await breeze_client.option_seconds(client, "K", "T", stock_code="NIFTY", exchange="NFO",
                                                   expiry=date(2025, 1, 2), right="call", strike=23500,
                                                   start=datetime(2025, 1, 2, 9, 20), end=datetime(2025, 1, 2, 9, 35))
            with pytest.raises(breeze_client.BreezeError, match="only Breeze"):
                await breeze_client._get(client, "https://api.icicidirect.com/breezeapi/api/v1/funds")
    asyncio.run(go())


def test_the_breeze_check_asks_further_and_further_back(monkeypatch, tmp_path, capsys):
    import run
    from backend.market_data import history_store as module
    from backend.market_data.history_store import HistoryStore

    store = HistoryStore(tmp_path / "history.db")
    days = [date(2023, 1, 2) + timedelta(days=i) for i in range(0, 1400)]
    stamps = [int(datetime.combine(d, clock(0, 0), tzinfo=IST).timestamp()) for d in days]
    store.put_candles("NIFTY", "1d", {"timestamp": stamps, "close": [25012.0] * len(days)})
    store.put_candles("SENSEX", "1d", {"timestamp": stamps, "close": [81640.0] * len(days)})
    monkeypatch.setattr(module, "_shared", store)
    monkeypatch.setattr(breeze_client, "keys", lambda: ("APPKEY", "SESSION"))
    asked = []

    async def token(client, api_key, session):
        return "TOKEN"

    async def seconds(client, api_key, tok, *, stock_code, exchange, expiry, right, strike, start, end):
        asked.append((stock_code, exchange, expiry, start.date(), strike))
        if expiry < date(2026, 1, 1):
            raise breeze_client.BreezeError("No Data Found")
        return [{"datetime": f"{start:%Y-%m-%d} 09:20:00"}, {"datetime": f"{start:%Y-%m-%d} 09:34:59"}]

    monkeypatch.setattr(breeze_client, "session_token", token)
    monkeypatch.setattr(breeze_client, "option_seconds", seconds)
    assert run.cmd_breeze_check(SimpleNamespace()) == 0
    out = capsys.readouterr().out
    assert [a[0] for a in asked] == ["NIFTY"] * 5 + ["BSESEN"] and asked[-1][1] == "BFO"
    assert asked[0][4] == 25000 and asked[-1][4] == 81600
    backs = [a[3] for a in asked[:5]]
    assert backs == sorted(backs, reverse=True) and asked[1][2] == asked[1][3]    # expired ones: asked on their expiry day
    assert "No Data Found" in out and "Served: NIFTY today's contract" in out
