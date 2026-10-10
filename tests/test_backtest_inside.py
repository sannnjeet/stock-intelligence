"""A minute that reached both a stop-loss and a target - which came first.

What must hold:

* by default the stop-loss (as always, and as StockMock) - every such minute
  listed with the run, and the run's P&L both ways (worst and best case);
* "target first" the reverse; "the candle's shape" the level nearer the
  minute's open, and a level the minute opened past came first for certain;
* "1-second prices" settle it from Breeze's 1-second candles kept for that
  minute, or the tick recorder's own ticks, else the shape - and the minutes
  still unsettled are listed for fetching;
* fetching asks Breeze only for those minutes, each once, keeps "no data"
  as such, and stops (keeping the rest for later) at any other refusal;
* the setting is checked, passed to every strategy, and the fetch route needs
  Breeze's keys.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time
from types import SimpleNamespace

import pytest

from backend.backtest import engine, seconds
from backend.backtest.baskets import BasketError, check_settings, default_settings, default_strategy, strategy_spec
from backend.market_data.history_store import IST, HistoryStore
from tests.history_fixtures import add_option_day, spot_path

DAY = date(2025, 9, 15)       # Monday, flat: the 25000 strikes stay ATM all day
EXPIRY = date(2025, 9, 16)    # the weekly expiry
TEN = int(datetime.combine(DAY, time(10, 0), tzinfo=IST).timestamp())
MINUTE = (10 - 9) * 60 - 15   # 10:00 in the stored day


def store_with(tmp_path, *, opened: float, high: float, low: float) -> tuple[HistoryStore, float]:
    """The day, the ATM call's 10:00 minute widened: opened / high / low as multiples of its 09:20 price."""
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", DAY, EXPIRY, spot_path(25000, 25000, wiggle=0), offsets=range(-2, 3))
    series = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=DAY.isoformat())[(0, "CE")]
    entry = series["open"][5]                                   # the 09:20 minute
    series["open"][MINUTE], series["high"][MINUTE], series["low"][MINUTE] = entry * opened, entry * high, entry * low
    store.put_option_series(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=0, option_type="CE",
                            interval="1m", series=series)
    return store, entry


def short_call(**changes):
    base = {"underlying": "NIFTY", "series": "WEEK", "start": "2025-09-15", "end": "2025-09-15", "entry": "09:20",
            "exit": "15:15", "lot_size": 75, "slippage_pct": 0, "trigger_slippage": False,
            "legs": [{"side": "SELL", "option_type": "CE", "offset": 0, "sl": 30, "target": 30}]}
    return engine.Spec.from_dict({**base, **changes})


def test_by_default_the_stop_loss_and_both_ways_shown(tmp_path):
    store, entry = store_with(tmp_path, opened=1.0, high=1.6, low=0.5)
    result = engine.run(store, short_call())
    (trade,) = result["trades"]
    assert trade["exit_reason"] == "Stop-loss" and trade["exit_time"] == "10:00"
    inside = result["inside_minute"]
    assert inside["policy"] == "sl_first" and inside["minutes"] == 1 and inside["trades"] == 1
    assert inside["pnl"] == pytest.approx(trade["pnl"]) == pytest.approx(inside["worst_case_pnl"])
    # Had the target come first: entry - 70% of it, a lot of 75.
    assert inside["best_case_pnl"] == pytest.approx(entry * 0.3 * 75, abs=0.5)
    (event,) = inside["events"]
    assert (event["first"], event["by"], event["settled"]) == ("sl", "the stop-loss first (worst case)", False)
    assert event["strike"] == 25000 and event["type"] == "CE" and event["clock"] == "10:00"
    assert inside["unsettled"] == []                             # only listed with "1-second prices"
    assert "a minute touching both: the stop-loss first (the worst case)" in result["note"]


def test_target_first_is_the_best_case(tmp_path):
    store, entry = store_with(tmp_path, opened=1.0, high=1.6, low=0.5)
    result = engine.run(store, short_call(inside_minute="tg_first"))
    assert result["trades"][0]["exit_reason"] == "Target"
    inside = result["inside_minute"]
    assert inside["best_case_pnl"] == pytest.approx(inside["pnl"]) and inside["worst_case_pnl"] < inside["pnl"]


@pytest.mark.parametrize("opened, first, by", [
    (1.22, "Stop-loss", "the candle's shape"),            # opened nearer the stop-loss (1.3x)
    (0.78, "Target", "the candle's shape"),               # opened nearer the target (0.7x)
    (1.35, "Stop-loss", "the minute opened past the stop-loss"),
    (0.62, "Target", "the minute opened past the target"),
])
def test_the_candles_shape(tmp_path, opened, first, by):
    store, _ = store_with(tmp_path, opened=opened, high=1.6, low=0.5)
    result = engine.run(store, short_call(inside_minute="shape"))
    assert result["trades"][0]["exit_reason"] == first
    (event,) = result["inside_minute"]["events"]
    assert event["by"] == by and event["settled"] is by.startswith("the minute opened")


def test_one_second_prices_settle_it(tmp_path):
    store, entry = store_with(tmp_path, opened=1.0, high=1.6, low=0.5)
    # Nothing kept: the shape (opened halfway: the stop-loss, ties to it), and the minute listed for fetching.
    first = engine.run(store, short_call(inside_minute="seconds"))
    assert first["trades"][0]["exit_reason"] == "Stop-loss"
    assert first["inside_minute"]["unsettled"] == [{"underlying": "NIFTY", "expiry": "2025-09-16", "strike": 25000.0,
                                                    "type": "CE", "minute": TEN}]
    assert first["inside_minute"]["events"][0]["by"] == "the candle's shape (no 1-second prices kept)"
    # Breeze's 1-second candles for that minute: down to the target at second 12, up to the stop-loss at 40.
    rows = [[s, entry, entry, entry, entry] for s in range(60)]
    rows[12] = [12, entry, entry, entry * 0.68, entry * 0.69]
    rows[40] = [40, entry, entry * 1.35, entry, entry]
    store.put_second_minute(underlying="NIFTY", expiry="2025-09-16", strike=25000, option_type="CE", minute=TEN,
                            source="Breeze", rows=rows)
    settled = engine.run(store, short_call(inside_minute="seconds"))
    assert settled["trades"][0]["exit_reason"] == "Target"
    event = settled["inside_minute"]["events"][0]
    assert event["by"] == "1-second prices (Breeze)" and event["settled"] and settled["inside_minute"]["unsettled"] == []


def test_the_recorders_own_ticks_settle_it(tmp_path):
    from backend.market_data.tick_recorder import TickStore

    store, entry = store_with(tmp_path, opened=1.0, high=1.6, low=0.5)
    ticks = TickStore(tmp_path / "ticks.db")                       # next to market_history.db
    ticks.name("NSE_FO|NIFTYCE", underlying="NIFTY", kind="CE", expiry="2025-09-16", strike=25000.0, day="2025-09-15")
    base = TEN * 1000
    ticks.put([("NSE_FO|NIFTYCE", "2025-09-15", [(base + 900, entry * 1.05, 75, base + 900, None, None, 1, 1),
                                                  (base + 7_000, entry * 1.31, 75, base + 7_000, None, None, 2, 1),
                                                  (base + 20_000, entry * 0.6, 75, base + 20_000, None, None, 3, 1)])])
    ticks.close()
    result = engine.run(store, short_call(inside_minute="seconds"))
    assert result["trades"][0]["exit_reason"] == "Stop-loss"
    assert result["inside_minute"]["events"][0]["by"] == "1-second prices (recorded ticks)"


def test_walking_the_seconds():
    path = [(100, 101, 99), (100, 112, 100), (100, 100, 85)]
    assert seconds.walk(path, sl=110, target=90, buying=False) == "sl"
    assert seconds.walk([(100, 100, 89)], sl=110, target=90, buying=False) == "tp"
    assert seconds.walk([(108, 111, 89)], sl=110, target=90, buying=False) == "sl"     # one second both: its open
    assert seconds.walk([(92, 111, 89)], sl=110, target=90, buying=False) == "tp"
    assert seconds.walk([(100, 105, 95)], sl=110, target=90, buying=False) is None
    assert seconds.walk([(100, 112, 100)], sl=90, target=110, buying=True) == "tp"      # a bought leg


def test_fetching_only_those_minutes(tmp_path, monkeypatch):
    from backend.market_data import breeze_client

    store = HistoryStore(tmp_path / "history.db")
    store.put_second_minute(underlying="NIFTY", expiry="2025-09-16", strike=25000, option_type="CE", minute=TEN,
                            source="Breeze", rows=[])
    minutes = [{"underlying": "NIFTY", "expiry": "2025-09-16", "strike": 25000, "type": "CE", "minute": TEN},       # kept
               {"underlying": "NIFTY", "expiry": "2025-09-16", "strike": 25000, "type": "PE", "minute": TEN + 60},
               {"underlying": "NIFTY", "expiry": "2025-09-16", "strike": 25000, "type": "PE", "minute": TEN + 60},  # twice
               {"underlying": "NIFTY", "expiry": "2025-09-16", "strike": 25100, "type": "CE", "minute": TEN + 120},
               {"underlying": "CRUDEOIL", "expiry": "2025-09-16", "strike": 5500, "type": "CE", "minute": TEN},     # no Breeze
               {"underlying": "SENSEX", "expiry": "2025-09-18", "strike": 81500, "type": "CE", "minute": TEN + 180}]
    assert len(seconds.missing(store, minutes)) == 3
    asked = []

    async def token(client, api_key, session):
        return "T"

    async def option_seconds(client, api_key, tok, *, stock_code, exchange, expiry, right, strike, start, end):
        asked.append((stock_code, exchange, right, strike, start.strftime("%H:%M:%S"), end.strftime("%H:%M:%S")))
        if strike == 25100:
            raise breeze_client.BreezeError("No Data Found")
        if stock_code == "BSESEN":
            raise breeze_client.BreezeError("Limit exceeded")
        return [{"datetime": "2025-09-15 10:01:05", "open": 10, "high": 11, "low": 9, "close": 10.5}]

    async def no_wait(seconds_):
        pass

    monkeypatch.setattr(breeze_client, "keys", lambda: ("K", "S"))
    monkeypatch.setattr(breeze_client, "session_token", token)
    monkeypatch.setattr(breeze_client, "option_seconds", option_seconds)
    report = asyncio.run(seconds.fetch(store, minutes, sleep=no_wait))
    assert asked[0] == ("NIFTY", "NFO", "put", 25000.0, "10:01:00", "10:01:59") and asked[-1][1] == "BFO"
    assert (report["asked"], report["with_prices"], report["without"], report["left"]) == (2, 1, 1, 1)
    assert report["errors"] == ["Limit exceeded"]
    kept = store.second_minute(underlying="NIFTY", expiry="2025-09-16", strike=25000, option_type="PE", minute=TEN + 60)
    assert kept == ("Breeze", [[5, 10.0, 11.0, 9.0, 10.5]])
    assert store.second_minute(underlying="NIFTY", expiry="2025-09-16", strike=25100, option_type="CE",
                               minute=TEN + 120) == ("Breeze", [])      # "no data": kept as such, not asked again
    assert store.second_minute(underlying="SENSEX", expiry="2025-09-18", strike=81500, option_type="CE",
                               minute=TEN + 180) is None                 # refused: left for later


def test_the_setting_is_checked_and_passed_on():
    settings = default_settings({"NIFTY": 75, "SENSEX": 20, "CRUDEOIL": 100})
    assert settings["inside_minute"] == "sl_first"
    assert check_settings({**settings, "inside_minute": "shape"})["inside_minute"] == "shape"
    with pytest.raises(BasketError, match="1-second prices"):
        check_settings({**settings, "inside_minute": "coin toss"})
    for kind in ("options", "crude", "etf"):
        built = strategy_spec(default_strategy(kind=kind), {**settings, "inside_minute": "seconds"},
                              start="2025-09-01", end="2025-09-30", kind=kind)
        assert built["inside_minute"] == "seconds"
    with pytest.raises(engine.SpecError):
        short_call(inside_minute="coin toss")


def test_the_fetch_route_needs_breezes_keys(monkeypatch, make_client, store):  # noqa: F811
    from backend.api.routes import backtest as route
    from backend.market_data import breeze_client
    from tests.test_accounts import _signup

    client = make_client()
    assert _signup(client, "ravi1").status_code == 303
    one = {"underlying": "NIFTY", "expiry": "2025-09-16", "strike": 25000, "type": "CE", "minute": TEN}
    assert client.post("/api/backtest/settle-seconds", json={"minutes": []}).status_code == 400
    assert client.post("/api/backtest/settle-seconds", json={"minutes": [{**one, "type": "XX"}]}).status_code == 400
    monkeypatch.setattr(breeze_client, "keys", lambda: (None, None))
    refused = client.post("/api/backtest/settle-seconds", json={"minutes": [one]})
    assert refused.status_code == 409 and "ICICI_BREEZE_API_KEY" in refused.json()["detail"]

    monkeypatch.setattr(breeze_client, "keys", lambda: ("K", "S"))
    monkeypatch.setattr(route, "history_store", lambda: store)

    async def fetch(store_, minutes, progress=None):
        progress(1, 1)
        return {"asked": 1, "with_prices": 1, "without": 0, "left": 0, "errors": []}

    monkeypatch.setattr(seconds, "fetch", fetch)
    job = client.post("/api/backtest/settle-seconds", json={"minutes": [one]}).json()["job"]
    for _ in range(100):
        state = client.get(f"/api/backtest/job/{job}").json()
        if state["status"] != "running":
            break
        asyncio.run(asyncio.sleep(0.05))
    assert state["status"] == "done" and state["result"]["kind"] == "seconds" and state["result"]["with_prices"] == 1


from tests.test_accounts import auth_file, make_client, stocks  # noqa: E402,F401 - fixtures


@pytest.fixture
def store(tmp_path):
    return HistoryStore(tmp_path / "route-history.db")
