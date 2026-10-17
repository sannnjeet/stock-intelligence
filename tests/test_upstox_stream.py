"""Upstox's live feed: decoding its messages, and quotes taken from it first.

What must hold:

* a FeedResponse (Protocol Buffers, Upstox's MarketDataFeedV3.proto) decodes
  to each instrument's price, previous close, today's open / high / low, volume,
  OI and bids / offers - a stock's full feed, an index's, and a price-only one;
* fields this decoder does not read are skipped, not misread;
* a subscription is a JSON request in a binary frame, "full" mode;
* ``live.quotes`` takes what the feed has first, then Dhan / Upstox REST for the
  rest, and puts every asked instrument on the feed; an ask too big for the feed
  (every stock) stays on REST;
* the feed keeps at most MOST_KEYS instruments, the most recently asked;
* without an Upstox token nothing starts.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time

import pytest

from backend.market_data import live, upstox_client, upstox_stream
from backend.market_data.upstox_stream import UpstoxStream, as_quote, decode, subscription


# --- a tiny protobuf encoder, for building the feed's messages ------------------

def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(number: int, value) -> bytes:
    if isinstance(value, float):
        return varint(number << 3 | 1) + struct.pack("<d", value)
    if isinstance(value, int):
        return varint(number << 3 | 0) + varint(value)
    data = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(data)) + data


def ltpc(ltp, cp, ltt=1_791_000_000_000):
    return field(1, ltp) + field(2, ltt) + field(3, 25) + field(4, cp)


def candle(interval, o, h, l, c):
    return field(1, interval) + field(2, o) + field(3, h) + field(4, l) + field(5, c) + field(6, 900) + field(7, 1)


def response(kind: int, feeds: dict[str, bytes]) -> bytes:
    out = field(1, kind) if kind else b""
    for key, feed in feeds.items():
        out += field(2, field(1, key) + field(2, feed))
    return out + field(3, 1_791_000_000_123)


STOCK = field(2, field(1,                                   # Feed.fullFeed -> FullFeed.marketFF
    field(1, ltpc(335.25, 339.35))
    + field(2, field(1, field(1, 120) + field(2, 335.2) + field(3, 80) + field(4, 335.3))
             + field(1, field(1, 400) + field(2, 335.15) + field(3, 300) + field(4, 335.35)))
    + field(4, field(1, candle("1d", 340.0, 343.5, 331.0, 335.25)) + field(1, candle("I1", 335.0, 335.4, 335.0, 335.25)))
    + field(5, 336.1) + field(6, 6_719_000) + field(7, 0.0) + field(16, 1)))    # 16: a field not read here
INDEX = field(2, field(2, field(1, ltpc(25120.5, 25010.0)) + field(2, field(1, candle("1d", 25000.0, 25150.0, 24990.0, 25120.5)))))
PRICE_ONLY = field(1, ltpc(101.5, 100.0))


def test_a_feed_message_decodes():
    kind, feeds = decode(response(1, {"NSE_EQ|INE0RATNA01": STOCK, "NSE_INDEX|Nifty 50": INDEX, "MCX_FO|451666": PRICE_ONLY}))
    assert kind == "live_feed"
    stock = feeds["NSE_EQ|INE0RATNA01"]
    assert (stock["ltp"], stock["cp"], stock["open"], stock["high"], stock["low"]) == (335.25, 339.35, 340.0, 343.5, 331.0)
    assert stock["volume"] == 6_719_000 and stock["atp"] == 336.1
    assert stock["depth"]["buy"][0] == {"price": 335.2, "quantity": 120}
    assert stock["depth"]["sell"][1] == {"price": 335.35, "quantity": 300}
    index = feeds["NSE_INDEX|Nifty 50"]
    assert (index["ltp"], index["cp"], index["high"]) == (25120.5, 25010.0, 25150.0)
    assert feeds["MCX_FO|451666"] == {"ltp": 101.5, "ltt": 1_791_000_000_000, "ltq": 25, "cp": 100.0}
    assert decode(response(0, {"NSE_EQ|X": PRICE_ONLY}))[0] == "initial_feed"


def test_a_feed_quote_is_in_dhans_shape():
    _, feeds = decode(response(1, {"K": STOCK}))
    quote = as_quote(feeds["K"])
    view = live.quote_view(quote)
    assert view["last"] == 335.25 and view["prev_close"] == 339.35 and view["change_pct"] == pytest.approx(-1.21)
    assert view["open"] == 340.0 and view["volume"] == 6_719_000 and view["source"] == "Upstox"


def test_a_subscription_is_json_in_a_binary_frame():
    frame = subscription("sub", ["NSE_EQ|INE0RATNA01"])
    assert isinstance(frame, bytes)
    body = json.loads(frame)
    assert body["method"] == "sub" and body["data"] == {"mode": "full", "instrumentKeys": ["NSE_EQ|INE0RATNA01"]}
    assert "mode" not in json.loads(subscription("unsub", ["K"]))["data"]


class FakeFeed:
    """The feed as live.quotes sees it: what it was asked for, and what it has."""

    def __init__(self, has):
        self.has, self.asked = has, []

    def want(self, keys):
        self.asked.append(sorted(keys))

    def quote(self, key):
        return as_quote(self.has[key]) if key in self.has else None


class Listed:
    by_isin = {"INE0AAA01": 11, "INE0BBB01": 12}
    fetched_at = 1

    def equity_id(self, symbol=None, isin=None):
        return self.by_isin.get(isin)


def test_quotes_take_the_feed_first_then_rest(monkeypatch):
    feed = FakeFeed({"NSE_EQ|INE0AAA01": {"ltp": 110.0, "cp": 100.0}})
    rest_asked = []

    async def instruments():
        return Listed()

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, path, params):
            rest_asked.append(params["instrument_key"])
            return {"data": {"x": {"instrument_token": "NSE_EQ|INE0BBB01", "last_price": 50.0, "net_change": 1.0}}}

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX")
    monkeypatch.setattr(upstox_stream, "stream", lambda: feed)
    monkeypatch.setattr(live, "instruments", instruments)
    monkeypatch.setattr(live, "UpstoxClient", Client)
    got = asyncio.run(live.quotes("NSE_EQ", [11, 12]))
    assert live.quote_view(got[11])["last"] == 110.0 and got[11]["_streamed"]
    assert live.quote_view(got[12])["last"] == 50.0 and "_streamed" not in got[12]
    assert rest_asked == ["NSE_EQ|INE0BBB01"]                     # only what the feed lacked
    assert ["NSE_EQ|INE0AAA01", "NSE_EQ|INE0BBB01"] in feed.asked   # both put on the feed

    # Every stock at once (the Overview) is too many for the feed: REST alone, nothing subscribed.
    monkeypatch.setattr(upstox_stream, "MOST_PER_ASK", 1)
    feed.asked.clear()
    asyncio.run(live.stream_quotes("NSE_EQ", [11, 12]))
    assert feed.asked == []


def test_the_feed_keeps_the_most_recently_asked(monkeypatch):
    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX")
    monkeypatch.setattr(upstox_stream, "MOST_KEYS", 3)
    feed = UpstoxStream()
    monkeypatch.setattr(feed, "_poke", lambda: None)
    monkeypatch.setattr(upstox_stream.threading, "Thread", lambda **kwargs: type("T", (), {"start": lambda self: None,
                                                                                             "is_alive": lambda self: True})())
    feed.want(["A", "B"])
    feed.want(["C", "D"])
    assert set(feed._wanted) == {"B", "C", "D"} or set(feed._wanted) == {"A", "C", "D"}
    assert feed.quote("C") is None                # not connected yet: nothing from the feed
    feed.connected = True
    feed._latest["C"] = {"ltp": 9.5, "cp": 9.0}
    assert live.quote_view(feed.quote("c"))["last"] == 9.5   # Upstox's spelling may differ in case


_real_sleep = asyncio.sleep


def _run_main(monkeypatch, feed, *, session, open_now, stop_after):
    """Run the feed's loop with a fake connection, recording each pause; it ends once nothing is
    wanted (cleared after ``stop_after`` pauses). Each pause lets the other tasks run (the backup)."""
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == stop_after:
            feed._wanted.clear()
        await _real_sleep(0)

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX")
    monkeypatch.setattr(upstox_stream, "_open_now", lambda now=None: open_now)
    monkeypatch.setattr(feed, "_session", session)
    monkeypatch.setattr(upstox_stream.asyncio, "sleep", sleep)
    feed._wanted["NSE_EQ|INE0AAA01"] = time.monotonic()
    asyncio.run(feed._main())
    return pauses


def test_a_refused_feed_backs_off(monkeypatch):
    feed = UpstoxStream()

    async def refuse():
        raise RuntimeError("HTTP 403")

    # However often prices are asked for meanwhile, the pause grows.
    pauses = _run_main(monkeypatch, feed, session=refuse, open_now=True, stop_after=5)
    assert pauses == [2.0, 4.0, 8.0, 16.0, 32.0]
    assert feed.last_error.startswith("RuntimeError") and not feed.connected and feed._thread is None


def test_a_connection_that_worked_and_dropped_is_made_again_at_once(monkeypatch, caplog):
    # A day's drops (Upstox closing a working connection now and then) must not grow the wait:
    # 15 Oct 2026 lost 11 s, 20 s, 40 s and 79 s in a row so.
    feed = UpstoxStream()
    feed.connected_at = time.time() - 3700

    async def works_then_drops():
        feed.connected = True                     # its first message came
        raise RuntimeError("ConnectionClosedError: no close frame received or sent")

    with caplog.at_level("WARNING"):
        pauses = _run_main(monkeypatch, feed, session=works_then_drops, open_now=True, stop_after=4)
    assert pauses == [1.0, 1.0, 1.0, 1.0]
    assert "dropped after 1h01m" in caplog.text
    # Failing to connect after a working spell: the pause grows from there.
    assert upstox_stream.next_pause(1.0, failed=True, worked=False) == 2.0
    assert upstox_stream.next_pause(64.0, failed=True, worked=False) == 120.0
    assert upstox_stream.next_pause(120.0, failed=True, worked=True) == 1.0
    assert upstox_stream.next_pause(8.0, failed=False, worked=False) == 1.0


def test_the_backup_connection_runs_beside_the_main_one(monkeypatch, caplog):
    feed = UpstoxStream()
    feed.use_backup(True)
    feed.record(["NSE_FO|A"])
    monkeypatch.setattr(upstox_client, "configured", lambda: True)
    asked = []

    async def session(name="main", keys=None, changed=None):
        asked.append((name, sorted(keys()) if keys else None))
        feed._up[name] = True
        feed._since[name] = time.time() - 125
        raise RuntimeError("ConnectionClosedError: no close frame received or sent")

    with caplog.at_level("WARNING"):
        _run_main(monkeypatch, feed, session=session, open_now=True, stop_after=6)
    assert ("backup", ["NSE_FO|A"]) in asked and ("main", None) in asked
    assert "Upstox backup feed dropped after 2m05s" in caplog.text
    # Turned off, it ends; the main connection carries on alone.
    feed.use_backup(False)
    assert feed._backup_keys() == set()


def test_connections_knocking_each_other_off_turn_the_backup_off_for_the_day(caplog):
    # Were Upstox to allow this account one connection, the two would keep dropping within seconds.
    feed = UpstoxStream()
    feed.use_backup(True)
    feed._dropped(3600.0)                       # a long-lived connection dropping is the feed's usual way
    for _ in range(upstox_stream.SHORT_DROPS - 1):
        feed._dropped(4.0)
    assert feed.backup_enabled
    with caplog.at_level("WARNING"):
        feed._dropped(4.0)
    assert not feed.backup_enabled and "backup connection is off for today" in caplog.text
    feed.use_backup(True)                       # the recorder asks again on its next round: not today
    assert not feed.backup_enabled and feed.status()["backup"]["last_error"].startswith("turned off for today")


def test_with_the_markets_shut_it_looks_again_in_a_minute(monkeypatch):
    feed = UpstoxStream()

    async def never():
        raise AssertionError("connected with the markets shut")

    assert _run_main(monkeypatch, feed, session=never, open_now=False, stop_after=1) == [60]


def test_nothing_starts_without_a_token():
    feed = UpstoxStream()
    feed.want(["NSE_EQ|INE0AAA01"])
    assert feed._thread is None and feed._wanted == {}


def test_an_options_greeks_decode():
    # MarketFullFeed: optionGreeks (3) - delta, theta, gamma, vega, rho - and iv (8); "option_greeks" mode's
    # FirstLevelWithGreeks (Feed 3): optionGreeks (3) and iv (6).
    greeks = field(1, 0.5123) + field(2, -8.214) + field(3, 0.000812) + field(4, 10.512) + field(5, 1.05)
    full_feed = field(2, field(1, field(1, ltpc(120.5, 118.0)) + field(3, greeks) + field(6, 15000) + field(8, 0.1523)))
    light = field(3, field(1, ltpc(120.5, 118.0)) + field(3, greeks) + field(4, 15000) + field(6, 0.1523))
    for feed in (full_feed, light):
        data = decode(response(1, {"NSE_FO|X": feed}))[1]["NSE_FO|X"]
        assert (data["delta"], data["theta"], data["gamma"], data["vega"], data["rho"]) == (0.5123, -8.214, 0.000812, 10.512, 1.05)
        assert data["iv"] == 0.1523 and data["ltp"] == 120.5 and data["volume"] == 15000
