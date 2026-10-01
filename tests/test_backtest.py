"""The options backtester.

What must hold:

* a plain strategy's P&L is exactly the stored prices at entry and exit;
* stop-loss, target, Wait & Trade and the overall stop / target trigger on
  the right minute, at the right price, and say why the leg exited;
* a Range Breakout enters at the first break of the index's range, and a leg
  meant for the other side does not trade;
* day filters (weekday, expiry days) and the run's summary - win rate,
  drawdown, profit factor - are right;
* a request that cannot be run is refused with the reason.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from backend.api.state import set_state
from backend.backtest import engine
from backend.backtest.engine import Spec, SpecError
from backend.market_data.history_store import IST, HistoryStore
from tests.history_fixtures import add_option_day, option_price, spot_path, weekdays
from tests.test_api_market import StubProvider, make_client

CALM = date(2025, 9, 9)     # Tuesday, a NIFTY weekly expiry
RALLY = date(2025, 9, 16)   # Tuesday, +300 points into expiry
MONDAY = date(2025, 9, 15)  # the day before an expiry, flat


def minute_of(at: time) -> int:
    return (at.hour - 9) * 60 + at.minute - 15


@pytest.fixture
def store(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    add_option_day(store, "NIFTY", CALM, CALM, spot_path(25000, 25010), offsets=range(-10, 11))
    add_option_day(store, "NIFTY", MONDAY, RALLY, spot_path(25000, 25000, wiggle=5), offsets=range(-10, 11))
    add_option_day(store, "NIFTY", RALLY, RALLY, spot_path(25000, 25300), offsets=range(-10, 11))
    return store


def spec(**changes):
    base = {
        "underlying": "NIFTY", "series": "WEEK", "start": "2025-09-01", "end": "2025-09-30",
        "entry": "09:20", "exit": "15:15", "lot_size": 65,
        "legs": [{"side": "SELL", "option_type": "CE", "offset": 0}, {"side": "SELL", "option_type": "PE", "offset": 0}],
    }
    base.update(changes)
    return Spec.from_dict(base)


def stored_price(day, spots, option_type, strike, at, expiry):
    return option_price(option_type, spots[minute_of(at)], strike, day, at, expiry)


def test_a_short_straddle_is_priced_from_the_stored_minutes(store):
    result = engine.run(store, spec())
    assert result["days_in_range"] == 3 and result["days_traded"] == 3
    calm = next(t for t in result["trades"] if t["date"] == CALM.isoformat())
    spots = spot_path(25000, 25010)
    strike = round(spots[minute_of(time(9, 20))] / 50) * 50
    entry = sum(stored_price(CALM, spots, k, strike, time(9, 20), CALM) for k in ("CE", "PE"))
    exit_ = sum(stored_price(CALM, spots, k, strike, time(15, 15), CALM) for k in ("CE", "PE"))
    assert calm["points"] == pytest.approx(entry - exit_, abs=0.02)
    assert calm["pnl"] == pytest.approx((entry - exit_) * 65, abs=1.5)
    assert calm["exit_reason"] == "Exit time" and calm["pnl"] > 0
    rally = next(t for t in result["trades"] if t["date"] == RALLY.isoformat())
    assert rally["pnl"] < 0
    assert result["wins"] + result["losses"] == 3


def test_a_stop_loss_exits_at_its_level(store):
    result = engine.run(store, spec(start="2025-09-16", end="2025-09-16",
                                    legs=[{"side": "SELL", "option_type": "CE", "offset": 0, "sl": 30}]))
    leg = result["trades"][0]["legs"][0]
    assert leg["reason"] == "Stop-loss"
    assert leg["exit"] >= leg["entry"] * 1.3 - 0.01
    assert leg["exit_time"] < "15:15"
    assert result["trades"][0]["pnl"] < 0


def test_a_target_and_the_overall_target(store):
    target = engine.run(store, spec(start="2025-09-09", end="2025-09-09",
                                    legs=[{"side": "SELL", "option_type": "PE", "offset": 0, "target": 20}]))
    leg = target["trades"][0]["legs"][0]
    assert leg["reason"] == "Target" and leg["exit"] <= leg["entry"] * 0.8 + 0.01

    overall = engine.run(store, spec(start="2025-09-09", end="2025-09-09", overall_target=500))
    trade = overall["trades"][0]
    assert trade["exit_reason"] == "Overall target" and trade["pnl"] >= 500
    assert trade["exit_time"] < "15:15"


def test_wait_and_trade(store):
    # A bought call waits for its premium to rise 10%: on the rally day it does.
    rally = engine.run(store, spec(start="2025-09-16", end="2025-09-16",
                                   legs=[{"side": "BUY", "option_type": "CE", "offset": 0, "wait": 10, "wait_dir": "up"}]))
    leg = rally["trades"][0]["legs"][0]
    assert leg["entry_time"] > "09:20" and leg["entry"] >= 0  # entered later, at its level or past it
    # On the calm expiry day a call's premium only decays: no trade.
    calm = engine.run(store, spec(start="2025-09-09", end="2025-09-09",
                                  legs=[{"side": "BUY", "option_type": "CE", "offset": 0, "wait": 50, "wait_dir": "up"}]))
    assert calm["days_traded"] == 0 and "Wait & Trade level not reached" in calm["not_traded"]


def add_index_minutes(store, day, levels):
    start = datetime.combine(day, time(9, 15), tzinfo=IST)
    store.put_candles("NIFTY", "1m", {
        "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(len(levels))],
        "open": levels, "high": [v + 2 for v in levels], "low": [v - 2 for v in levels], "close": levels,
    })


def test_range_breakout(store):
    spots = spot_path(25000, 25300)
    add_index_minutes(store, RALLY, spots)
    result = engine.run(store, spec(
        start="2025-09-16", end="2025-09-16",
        breakout={"start": "09:15", "end": "09:30", "side": "either"},
        legs=[{"side": "BUY", "option_type": "CE", "offset": 0, "on": "high"},
              {"side": "BUY", "option_type": "PE", "offset": 0, "on": "low"}],
    ))
    trade = result["trades"][0]
    assert trade["breakout"] == "high"
    range_high = max(v + 2 for v in spots[:15])
    first_break = next(m for m in range(15, 375) if spots[m] + 2 > range_high)
    assert trade["entry_time"] == (datetime.combine(RALLY, time(9, 15)) + timedelta(minutes=first_break)).strftime("%H:%M")
    ce, pe = trade["legs"]
    assert ce["entry"] is not None and pe["entry"] is None and "low breakout" in pe["reason"]

    only_low = engine.run(store, spec(start="2025-09-16", end="2025-09-16",
                                      breakout={"start": "09:15", "end": "09:30", "side": "low"}))
    assert only_low["days_traded"] == 0 and "no breakout before the exit time" in only_low["not_traded"]


def test_day_filters(store):
    expiry_only = engine.run(store, spec(days="expiry"))
    assert sorted(t["date"] for t in expiry_only["trades"]) == [CALM.isoformat(), RALLY.isoformat()]
    mondays = engine.run(store, spec(weekdays=[0]))
    assert [t["date"] for t in mondays["trades"]] == [MONDAY.isoformat()]


def test_a_run_can_be_stopped(store):
    seen = []

    def progress(done, total):
        seen.append((done, total))
        return done == 1  # stop after the first day

    with pytest.raises(engine.Cancelled):
        engine.run(store, spec(), progress=progress)
    assert seen == [(1, 3)]


def test_the_summary():
    trades = [{"date": f"2025-01-0{i + 1}", "pnl": p, "weekday": "Mon"} for i, p in enumerate([100, -50, -70, 200, 30])]
    summary = engine._summary(trades)
    assert summary["win_rate"] == 60.0 and summary["total_pnl"] == 210
    assert summary["profit_factor"] == pytest.approx(330 / 120, abs=0.01)
    assert summary["max_drawdown"] == 120 and summary["longest_loss_streak"] == 2
    assert summary["equity_curve"][-1]["equity"] == 210


@pytest.mark.parametrize("change, message", [
    ({"legs": []}, "add 1 to"),
    ({"entry": "15:20", "exit": "10:00"}, "entry must be before exit"),
    ({"start": "2019-01-01", "end": "2026-01-01"}, "at most"),
    ({"underlying": "BANKNIFTY"}, "covers"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "offset": 12}]}, r"ATM-10 to ATM\+10"),
    ({"breakout": {"start": "09:30", "end": "09:15"}}, "range must"),
    ({"lot_size": 0}, "lot size"),
])
def test_bad_requests_are_refused(change, message):
    with pytest.raises(SpecError, match=message):
        spec(**change)


def test_the_endpoint(db, settings, calendar, registry, store, monkeypatch):
    from backend.api.routes import backtest as route

    monkeypatch.setattr(route, "history_store", lambda: store)
    route.JOBS.clear()
    with make_client(db, settings, calendar, registry, provider=StubProvider("eod")) as client:
        body = {"underlying": "NIFTY", "series": "WEEK", "start": "2025-09-01", "end": "2025-09-30",
                "entry": "09:20", "exit": "15:15", "lot_size": 65,
                "legs": [{"side": "SELL", "option_type": "CE", "offset": 0}]}
        job = client.post("/api/backtest/start", json=body).json()["job"]
        for _ in range(200):
            state = client.get(f"/api/backtest/job/{job}").json()
            if state["status"] != "running":
                break
            import time as clock
            clock.sleep(0.05)
        assert state["status"] == "done" and state["done"] == state["total"] == 3
        assert state["result"]["days_traded"] == 3 and len(state["result"]["equity_curve"]) == 3
        bad = client.post("/api/backtest/start", json={**body, "legs": []})
        assert bad.status_code == 400 and "legs" in bad.json()["detail"]
        assert client.get("/api/backtest/job/nope").status_code == 404
        days = client.get("/api/backtest/range", params={"underlying": "NIFTY", "series": "WEEK"}).json()
        assert days["first"] == CALM.isoformat() and days["lot_size"] > 0
    set_state(None)
