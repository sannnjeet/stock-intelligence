"""Tick-by-tick option prices: the feed's queue, the recorder, its file, and the Breeze check.

What must hold:

* the feed queues every update of the recorded instruments as it arrives; a
  full queue drops the oldest and counts them;
* a burst waits in the queue: every update taken, none lost;
* the contracts followed are the configured expiries (weekly: the nearest
  ones; monthly: those Upstox does not mark weekly; crude oil's all monthly)
  and calls and puts ATM ± N around the underlying's live price, more added as
  it moves, the underlying recorded too;
* a tick is kept when the trade changed (price, quantity, trade time, volume,
  OI) - a bid / offer-only change too with with_quotes - only while that
  market is open (crude oil into the evening); ticks pack and unpack exactly;
* gaps are written down: the feed disconnected while a market was open, the
  queue overflowed; the first version's per-second rows still read; a day
  exports as CSV with milliseconds; recording pauses when the drive is full;
* Breeze is asked only its two allowed calls, with the token from the day's
  session key (nothing else read from that answer); its refusals are named;
  the check asks today's contract and expired ones further and further back.
"""

from __future__ import annotations

import asyncio
import base64
import json
import zlib
from datetime import date, datetime, time as clock, timedelta
from types import SimpleNamespace

import httpx
import pytest

from backend.market_data import breeze_client
from backend.market_data.tick_recorder import Recorder, TickStore, around, chosen_expiries, export_csv, pack, unpack
from backend.market_data.upstox_stream import UpstoxStream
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
CALL = "NSE_FO|NIFTY2026101325000CE"


def ms(hh, mm, ss=0, milli=0):
    return int(datetime.combine(DAY, clock(hh, mm, ss), tzinfo=IST).timestamp() * 1000) + milli


def at(hh, mm, ss=0):
    return datetime.combine(DAY, clock(hh, mm, ss), tzinfo=IST)


def test_ticks_pack_and_unpack_exactly():
    # With the option's Greeks (IV, delta, theta, gamma, vega - each to its kept decimals) ...
    rows = [(ms(10, 0), 101.5, 75, ms(10, 0) - 120, 101.4, 101.6, 12000, 50000, 0.1523, 0.5123, -8.214, 0.000812, 10.512),
            (ms(10, 0, 0, 340), 101.0, None, None, None, 101.1, 12075, 50100, None, None, None, None, None)]
    assert unpack(rows[0][0], pack(rows)) == rows
    # ... and without: an index's rows, or those kept before the Greeks were - read with None for them.
    plain = [(ms(10, 0), 25010.5, None, None, None, None, None, None)]
    assert unpack(plain[0][0], pack(plain)) == [plain[0] + (None,) * 5]
    assert "iv" not in json.loads(zlib.decompress(pack(plain)))                    # nothing stored for them


def test_the_expiries_and_strikes_followed():
    assert chosen_expiries(CONTRACTS["NIFTY"], "weekly", 2, "2026-10-13", "NIFTY") == ["2026-10-13", "2026-10-20"]
    assert chosen_expiries(CONTRACTS["NIFTY"], "monthly", 2, "2026-10-09", "NIFTY") == ["2026-10-27"]
    assert chosen_expiries(CONTRACTS["BANKNIFTY"], "monthly", 2, "2026-10-09", "BANKNIFTY") == ["2026-10-27", "2026-11-24"]
    assert chosen_expiries(CONTRACTS["CRUDEOIL"], "monthly", 1, "2026-10-09", "CRUDEOIL") == ["2026-10-15"]
    near = around(CONTRACTS["NIFTY"], "2026-10-13", 25012.0, 2)
    assert sorted({c["strike"] for c in near}) == [24900, 24950, 25000, 25050, 25100] and len(near) == 10


# --- the feed's queue ---------------------------------------------------------

def varint(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(number, value):
    import struct

    if isinstance(value, float):
        return varint(number << 3 | 1) + struct.pack("<d", value)
    if isinstance(value, int):
        return varint(number << 3 | 0) + varint(value)
    data = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(data)) + data


def message(key, price, qty, volume=5000):
    ltpc = field(1, price) + field(2, 1791000000000) + field(3, qty) + field(4, 100.0)
    feed = field(2, field(1, field(1, ltpc) + field(6, volume)))        # fullFeed.marketFF: ltpc, volume
    return field(1, 1) + field(2, field(1, key) + field(2, feed))


class FakeSocket:
    def __init__(self, frames):
        self.frames = frames

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for frame in self.frames:
            yield frame


def test_the_feed_queues_every_update_and_counts_what_overflows(monkeypatch):
    from backend.market_data import upstox_client

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ")
    feed = UpstoxStream()
    feed.record(["NSE_FO|A"], capacity=3)
    frames = [message("NSE_FO|A", 100.0 + i, 75) for i in range(5)] + [message("NSE_FO|OTHER", 9.0, 1)]
    asyncio.run(feed._read(FakeSocket(frames)))
    queued = feed.drain()
    assert [q[2] for q in queued] == [102.0, 103.0, 104.0] and feed.dropped == 2   # the oldest two went
    assert queued[0][1] == "NSE_FO|A" and queued[0][4] == 75 and queued[0][7] == 5000
    assert feed.drain() == [] and feed.status()["dropped"] == 2


def test_two_connections_keep_each_update_once(monkeypatch):
    # The backup connection brings the same updates as the main one: each is kept once, from
    # whichever brings it first - in any interleaving - and a drop of one loses nothing.
    from backend.market_data import upstox_client

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ")
    feed = UpstoxStream()
    feed.use_backup(True)
    feed.record(["NSE_FO|A"], capacity=100)
    u1, u2, u3, u4 = (message("NSE_FO|A", p, 75, v) for p, v in ((100.0, 5000), (101.0, 5075), (102.0, 5150), (103.0, 5225)))
    asyncio.run(feed._read(FakeSocket([u1, u2]), "main"))
    asyncio.run(feed._read(FakeSocket([u1, u2, u3]), "backup"))     # the backup is behind, then ahead
    asyncio.run(feed._read(FakeSocket([u3]), "main"))
    feed._up["main"] = False                                        # the main one drops: the backup carries on
    asyncio.run(feed._read(FakeSocket([u4]), "backup"))
    assert [q[2] for q in feed.drain()] == [100.0, 101.0, 102.0, 103.0]
    assert feed.connected and feed.status()["backup"]["connected"] and feed.status()["backup"]["messages"] == 4
    # One connection's own repeat (a price back where it was) is a new update, not a copy.
    asyncio.run(feed._read(FakeSocket([u4]), "backup"))
    assert [q[2] for q in feed.drain()] == [103.0]
    feed._up["backup"] = False
    assert not feed.connected                                       # a gap only while both are down


def test_without_the_backup_every_update_is_kept_as_before(monkeypatch):
    from backend.market_data import upstox_client

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ")
    feed = UpstoxStream()
    feed.record(["NSE_FO|A"], capacity=100)
    same = message("NSE_FO|A", 100.0, 75)
    asyncio.run(feed._read(FakeSocket([same, same])))
    assert len(feed.drain()) == 2 and feed.status()["backup"] == {"on": False, "connected": False, "since": None,
                                                                   "messages": 0, "last_error": None}


# --- the recorder -------------------------------------------------------------

class FakeStream:
    def __init__(self):
        self.prices: dict[str, dict] = {}
        self.wanted: list[str] = []
        self.recorded: set[str] = set()
        self.queue: list[tuple] = []
        self.connected = True
        self.dropped = 0

    def snapshot(self, keys):
        return {k.upper(): dict(self.prices[k.upper()]) for k in keys if k.upper() in self.prices}

    def want(self, keys):
        self.wanted = sorted(set(keys))

    def record(self, keys, capacity=None):
        self.recorded = {k.upper() for k in keys}

    def drain(self, most=100_000):
        taken, self.queue = self.queue[:most], self.queue[most:]
        return taken

    def queued(self):
        return len(self.queue)

    def use_backup(self, on):
        self.backup = on

    def push(self, when, key, price, qty=75, *, traded=None, bid=None, ask=None, volume=1000, oi=500):
        self.queue.append((when, key, price, traded or when - 50, qty, bid, ask, volume, oi))


def recorder(tmp_path, stream, **changes):
    config = SimpleNamespace(enabled=True, path=str(tmp_path / "ticks.db"), strikes_each_side=2, min_free_gb=0.0,
                             queue_minutes=2, with_quotes=False,
                             expiries={"NIFTY": ("weekly", 2), "BANKNIFTY": ("monthly", 1), "CRUDEOIL": ("monthly", 1)})
    for key, value in changes.items():
        setattr(config, key, value)

    async def contracts():
        return CONTRACTS

    return Recorder(config, store=TickStore(tmp_path / "ticks.db"), stream=stream, contracts=contracts)


def ready(tmp_path, **changes):
    stream = FakeStream()
    rec = recorder(tmp_path, stream, **changes)
    asyncio.run(rec.plan_day(DAY))
    stream.prices.update({"NSE_INDEX|NIFTY 50": {"ltp": 25012.0}, "NSE_INDEX|NIFTY BANK": {"ltp": 55420.0},
                          "MCX_FO|451666": {"ltp": 5533.0}})
    rec.widen()
    return stream, rec


def test_the_recorder_follows_the_atm_and_records_what_it_follows(tmp_path):
    stream = FakeStream()
    rec = recorder(tmp_path, stream)
    asyncio.run(rec.plan_day(DAY))
    assert sorted(rec.underlyings) == ["MCX_FO|451666", "NSE_INDEX|NIFTY 50", "NSE_INDEX|NIFTY BANK"]
    assert rec.widen() == 0 and stream.wanted == sorted(rec.underlyings) and stream.recorded == set(rec.underlyings)
    stream.prices.update({"NSE_INDEX|NIFTY 50": {"ltp": 25012.0}, "NSE_INDEX|NIFTY BANK": {"ltp": 55420.0},
                          "MCX_FO|451666": {"ltp": 5533.0}})
    # NIFTY: 2 weekly expiries x 5 strikes x CE/PE; BANKNIFTY: 1 monthly x 5 x 2; crude: 1 x 5 x 2.
    assert rec.widen() == 40 and len(stream.recorded) == 43 and stream.recorded == set(stream.wanted)
    assert stream.backup is True                                                   # a second connection for them
    stream.prices["NSE_INDEX|NIFTY 50"]["ltp"] = 25160.0                          # the market moves up
    assert rec.widen() == 2 * 2 * 2                                                # two more strikes, both expiries


def test_a_burst_is_kept_whole(tmp_path):
    stream, rec = ready(tmp_path)
    # A frantic spell: 50,000 updates queued between two takes, each a new trade.
    for i in range(50_000):
        stream.push(ms(10, 0) + i, CALL, 120.0 + (i % 200) * 0.05, qty=75 + i % 3, traded=ms(10, 0) + i)
    assert rec.take() == 50_000 and rec.flush() == 50_000
    rows = rec.store.read(CALL, "2026-10-09")
    assert len(rows) == 50_000 and rows[0][0] == ms(10, 0) and rows[-1][0] == ms(10, 0) + 49_999


def test_a_tick_is_kept_when_the_trade_changed(tmp_path):
    stream, rec = ready(tmp_path)
    crude = next(k for k in rec.followed if k.startswith("MCX_FO|") and k.endswith("CE"))
    stream.push(ms(10, 0, 0, 100), CALL, 120.5, traded=ms(10, 0, 0, 90), bid=120.4, ask=120.6)
    stream.push(ms(10, 0, 0, 400), CALL, 120.5, traded=ms(10, 0, 0, 90), bid=120.45, ask=120.6)   # quote only
    stream.push(ms(10, 0, 0, 700), CALL, 121.0, traded=ms(10, 0, 0, 650), bid=120.9, ask=121.1, volume=1075)
    stream.push(ms(10, 0, 1), "NSE_FO|NOT FOLLOWED", 5.0)
    stream.push(ms(19, 0, 0), CALL, 99.0)                                         # NSE shut: not kept
    stream.push(ms(19, 0, 0), crude, 88.0)                                        # crude trades into the evening
    assert rec.take() == 3 and rec.flush() == 3
    rows = rec.store.read(CALL, "2026-10-09")
    assert [(r[1], r[4], r[5]) for r in rows] == [(120.5, 120.4, 120.6), (121.0, 120.9, 121.1)]
    assert rows[1][3] == ms(10, 0, 0, 650) and rows[1][6] == 1075
    assert [r[1] for r in rec.store.read(crude, "2026-10-09")] == [88.0]

    # with_quotes: a change of only the bid or offer is a tick too.
    stream, rec = ready(tmp_path / "quotes", with_quotes=True)
    stream.push(ms(10, 0, 0, 100), CALL, 120.5, traded=ms(10, 0, 0, 90), bid=120.4, ask=120.6)
    stream.push(ms(10, 0, 0, 400), CALL, 120.5, traded=ms(10, 0, 0, 90), bid=120.45, ask=120.6)
    assert rec.take() == 2


def test_gaps_are_written_down(tmp_path):
    stream, rec = ready(tmp_path)
    stream.connected = False
    rec.watch(at(11, 0, 0))
    rec.watch(at(11, 0, 30))
    stream.connected = True
    rec.watch(at(11, 0, 42))
    stream.dropped = 1200
    rec.watch(at(11, 5, 0))
    gaps = rec.store.gaps("2026-10-09")
    assert [(g["start"], g["end"], g["reason"]) for g in gaps] == [
        (ms(11, 0, 0), ms(11, 0, 42), "the live feed was disconnected"),
        (ms(11, 5, 0), ms(11, 5, 0), "the queue was full: 1200 updates lost")]
    stream.connected = False
    rec.watch(at(16, 0, 0))                                         # NSE shut, but crude trades: still a gap
    assert rec.gap_since == ms(16, 0, 0)
    assert rec.store.summary() == [] or rec.store.summary()[0]["gaps"] == 2


def test_the_first_versions_seconds_still_read_and_a_day_exports(tmp_path):
    stream, rec = ready(tmp_path)
    second = int(at(9, 30).timestamp())
    old = zlib.compress(json.dumps({"t": [0, 2], "price": [118.0, 118.5], "bid": [117.9, None], "ask": [118.1, 118.6],
                                    "volume": [500, 575], "oi": [400, 400]}).encode())
    with rec.store._con:
        rec.store._con.execute("INSERT INTO seconds (key, day, start, rows, data) VALUES (?, ?, ?, ?, ?)",
                               [CALL, "2026-10-09", second, 2, old])
    stream.push(ms(10, 0, 0, 250), CALL, 120.5, traded=ms(10, 0, 0, 200), bid=120.4, ask=120.6)
    rec.take()
    rec.flush()
    rows = rec.store.read(CALL, "2026-10-09")
    assert [(r[0], r[1]) for r in rows] == [(second * 1000, 118.0), ((second + 2) * 1000, 118.5), (ms(10, 0, 0, 250), 120.5)]
    out = tmp_path / "nifty.csv"
    assert export_csv(rec.store, "NIFTY", "2026-10-09", out) == 3
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "time_ist,contract,key,price,qty,trade_time,bid,ask,volume,oi,iv,delta,theta,gamma,vega"
    assert lines[3].startswith("10:00:00.250,NIFTY 2026-10-13 25000 CE,NSE_FO|NIFTY2026101325000CE,120.5,75,10:00:00.200")
    assert rec.store.summary()[0]["contracts"] == 1 and rec.store.summary()[0]["rows"] == 3


def test_the_loop_takes_the_queue_and_saves_when_stopped(tmp_path, monkeypatch):
    from backend.market_data import tick_recorder, upstox_client

    stream = FakeStream()
    stream.prices.update({"NSE_INDEX|NIFTY 50": {"ltp": 25012.0}, "NSE_INDEX|NIFTY BANK": {"ltp": 55420.0},
                          "MCX_FO|451666": {"ltp": 5533.0}})
    rec = recorder(tmp_path, stream)
    clock_now = [at(10, 0, 0)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock_now[0]

    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock_now[0] += timedelta(seconds=seconds)
        stream.push(int(clock_now[0].timestamp() * 1000), "NSE_INDEX|NIFTY 50", 25012.0 + len(sleeps), qty=None)
        if len(sleeps) >= 8:
            raise asyncio.CancelledError

    monkeypatch.setattr(tick_recorder, "datetime", Clock)
    monkeypatch.setattr(tick_recorder.asyncio, "sleep", sleep)
    monkeypatch.setattr(upstox_client, "configured", lambda: True)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rec.run_forever())
    assert rec.day == "2026-10-09" and len(rec.followed) == 40 and set(sleeps) == {0.25}
    # Saved when stopped: every update of the index the queue brought.
    assert len(rec.store.read("NSE_INDEX|NIFTY 50", "2026-10-09")) == 8 and not rec.buffers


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


def test_the_greeks_are_kept_with_each_tick(tmp_path, monkeypatch):
    # From Upstox's message to the stored row: IV, delta, theta, gamma, vega with the trade.
    from backend.market_data import upstox_client

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ")
    feed = UpstoxStream()
    feed.record(["NSE_FO|A"], capacity=100)
    greeks = field(1, 0.5123) + field(2, -8.214) + field(3, 0.000812) + field(4, 10.512)
    ltpc = field(1, 101.5) + field(2, 1791000000000) + field(3, 75) + field(4, 100.0)
    msg = field(1, 1) + field(2, field(1, "NSE_FO|A") + field(2, field(2, field(1, field(1, ltpc) + field(3, greeks)
                                                                                 + field(6, 5000) + field(8, 0.1523)))))
    asyncio.run(feed._read(FakeSocket([msg])))
    queued = feed.drain()
    assert queued[0][9:] == (0.1523, 0.5123, -8.214, 0.000812, 10.512)
    # The recorder keeps them with the row; an update without them (an index) keeps None.
    stream, rec = ready(tmp_path)
    stream.queue.append((ms(10, 0, 0, 250), CALL, 120.5, ms(10, 0, 0, 200), 75, 120.4, 120.6, 1000, 500,
                         0.1523, 0.5123, -8.214, 0.000812, 10.512))
    stream.push(ms(10, 0, 1), CALL, 121.0, volume=1075)                         # no Greeks with this one
    rec.take()
    rec.flush()
    rows = rec.store.read(CALL, "2026-10-09")
    assert rows[0][8:] == (0.1523, 0.5123, -8.214, 0.000812, 10.512) and rows[1][8:] == (None,) * 5
