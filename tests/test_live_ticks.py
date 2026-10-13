"""Live ticks to the browser - backend/market_data/live_hub.py, backend/api/routes/live_ws.py.

What must hold:

* a page names what it shows (``ix:NIFTY``, ``eq:RELIANCE``, ``mcx:GOLD``, ``key:...``) and is
  sent each tick of those instruments as the feed receives it - price, change from the
  previous close, the day's range, volume - and nothing of other instruments;
* what it asks for is kept on the feed;
* only a signed-in account (or the owner at the server) is answered, and only from the
  dashboard's own pages: another site's page is refused by its Origin.
"""

from __future__ import annotations

import threading

import pytest
from starlette.websockets import WebSocketDisconnect

from backend.market_data import dhan_instruments, live_hub, upstox_client
from backend.market_data.dhan_instruments import Instruments
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures

LISTED = Instruments(by_symbol={"RELIANCE": 2885}, by_isin={"INE002A01018": 2885},
                     commodities={"GOLD": [{"id": 445003, "expiry": "2099-12-05", "name": "GOLD 05 DEC"}]})


def test_a_tick_is_shown_as_a_page_shows_it():
    view = live_hub.tick_view({"ltp": 25100.0, "cp": 25000.0, "high": 25150.0, "low": 24950.0, "volume": 12,
                               "ltt": 1760000000000, "received": 1760000000123, "depth": {"buy": []}})
    assert view == {"last": 25100.0, "prev_close": 25000.0, "change": 100.0, "change_pct": 0.4, "high": 25150.0,
                    "low": 24950.0, "volume": 12, "ts": 1760000000000, "received": 1760000000123}


@pytest.fixture
def feed(monkeypatch):
    """No real feed: what is kept on it is recorded; ticks are pushed by hand, from another thread."""
    kept = []

    async def listed():
        return LISTED

    monkeypatch.setattr(dhan_instruments, "instruments", listed)
    monkeypatch.setattr(live_hub, "keep_wanted", lambda keys: kept.append(list(keys)))
    monkeypatch.setattr(upstox_client, "configured", lambda: True)

    def push(updates):
        thread = threading.Thread(target=live_hub.hub()._from_feed, args=(updates,))
        thread.start()
        thread.join()

    return {"kept": kept, "push": push}


def test_a_page_gets_the_ticks_of_what_it_shows(make_client, feed):  # noqa: F811
    client = make_client()
    assert _signup(client, "asha1").status_code == 303
    with client.websocket_connect("/api/live/ws") as ws:
        ws.send_json({"want": ["ix:NIFTY", "eq:RELIANCE", "mcx:GOLD", "eq:NOSUCH", "key:NSE_FO|43210"]})
        first = ws.receive_json()
        assert first["followed"] == 4 and first["unknown"] == ["eq:NOSUCH"] and first["ticks"] == {}
        assert first["feed"]["configured"] is True
        assert sorted(feed["kept"][-1]) == ["MCX_FO|445003", "NSE_EQ|INE002A01018", "NSE_FO|43210", "NSE_INDEX|Nifty 50"]
        # The feed spells keys its own way (upper case here): matched all the same.
        feed["push"]({"NSE_INDEX|NIFTY 50": {"ltp": 25100.0, "cp": 25000.0},
                      "NSE_EQ|INE999X01011": {"ltp": 1.0, "cp": 1.0}})                 # not followed: not sent
        ticks = ws.receive_json()["ticks"]
        assert ticks == {"ix:NIFTY": {"last": 25100.0, "prev_close": 25000.0, "change": 100.0, "change_pct": 0.4}}
        feed["push"]({"NSE_EQ|INE002A01018": {"ltp": 1500.5, "cp": 1480.0, "volume": 900}})
        ticks = ws.receive_json()["ticks"]
        assert ticks["eq:RELIANCE"]["last"] == 1500.5 and ticks["eq:RELIANCE"]["volume"] == 900
        # Following less: the dropped one's ticks stop.
        ws.send_json({"want": ["eq:RELIANCE"]})
        assert ws.receive_json()["followed"] == 1
        feed["push"]({"NSE_INDEX|NIFTY 50": {"ltp": 25200.0, "cp": 25000.0},
                      "NSE_EQ|INE002A01018": {"ltp": 1501.0, "cp": 1480.0}})
        assert list(ws.receive_json()["ticks"]) == ["eq:RELIANCE"]


def test_only_a_signed_in_page_of_the_dashboard_is_answered(make_client, feed):  # noqa: F811
    client = make_client()
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/api/live/ws") as ws:
            ws.receive_json()
    assert refused.value.code == 4401
    assert _signup(client, "asha1").status_code == 303
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/live/ws", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()
    with client.websocket_connect("/api/live/ws", headers={"origin": "http://testserver"}) as ws:
        ws.send_json({"want": ["ix:NIFTY"]})
        assert ws.receive_json()["followed"] == 1
