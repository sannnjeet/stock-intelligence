"""Tick-by-tick backtests and the second-by-second simulator, from the tick recorder's prices.

What must hold:

* a recorded day becomes a bar a second per contract (first, highest, lowest, last price of the
  updates that arrived in it) and the index's own, in the backtest's shape;
* a tick-by-tick run trades the recorded days only, watches every second and gives times to the
  second - a stop-loss reached at 10:00:07 exits then, at its level;
* a leg in the next weekly takes the next recorded expiry; tick-by-tick is intraday only, for
  the recorded underlyings;
* the simulator shows the chain at any second (each contract's last price then) and replays a
  strategy second by second: its P&L each second, the best and worst with their times.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from backend.backtest import engine, tick_bars
from backend.backtest.engine import Spec, SpecError
from backend.market_data.history_store import IST, HistoryStore
from backend.market_data.tick_recorder import TickStore

DAY = date(2026, 10, 13)
EXPIRY, NEXT = "2026-10-20", "2026-10-27"


def ms(at: str) -> int:
    return int(datetime.combine(DAY, time.fromisoformat(at), tzinfo=IST).timestamp() * 1000)


def seconds(start: str, end: str, step: int = 30):
    moment = datetime.combine(DAY, time.fromisoformat(start))
    stop = datetime.combine(DAY, time.fromisoformat(end))
    while moment <= stop:
        yield moment.strftime("%H:%M:%S")
        moment += timedelta(seconds=step)


def record(tmp_path, call_jump="10:00:07"):
    """NIFTY at 25000 all day; the 25000 call 100 until ``call_jump`` (121 then); puts and other strikes flat.
    The next weekly's 25000 call at 150 (180 from 11:00:00)."""
    ticks = TickStore(tmp_path / "ticks.db")
    names = {"NSE_INDEX|NIFTY 50": ("INDEX", None, None)}
    for strike in (24950.0, 25000.0, 25050.0):
        for kind in ("CE", "PE"):
            names[f"NSE_FO|{kind}{int(strike)}"] = (kind, EXPIRY, strike)
    names["NSE_FO|CE25000N"] = ("CE", NEXT, 25000.0)
    for key, (kind, expiry, strike) in names.items():
        ticks.name(key, underlying="NIFTY", kind=kind, expiry=expiry, strike=strike, day=DAY.isoformat())
    rows: dict[str, list[tuple]] = {key: [] for key in names}
    for at in seconds("09:15:00", "15:29:30"):
        rows["NSE_INDEX|NIFTY 50"].append((ms(at), 25000.0, None, None, None, None, None, None))
        for key, (kind, expiry, strike) in names.items():
            if kind in ("CE", "PE") and key not in ("NSE_FO|CE25000", "NSE_FO|CE25000N"):
                rows[key].append((ms(at), 100.0 - (strike - 25000) / 10 * (1 if kind == "CE" else -1), 75, ms(at), None, None, 1000, 50))
            if key == "NSE_FO|CE25000N":
                rows[key].append((ms(at), 180.0 if at >= "11:00:00" else 150.0, 75, ms(at), None, None, 1000, 50))
    # The 25000 call: every 30 s, plus the second the jump arrives (two updates in that second).
    for at in seconds("09:15:00", "15:29:30"):
        if at < call_jump:
            rows["NSE_FO|CE25000"].append((ms(at), 100.0, 75, ms(at), None, None, 1000, 50))
    rows["NSE_FO|CE25000"] += [(ms(call_jump), 110.0, 75, ms(call_jump), None, None, 1075, 50),
                               (ms(call_jump) + 400, 121.0, 75, ms(call_jump) + 400, None, None, 1150, 50)]
    rows["NSE_FO|CE25000"] += [(ms(at), 121.0, 75, ms(at), None, None, 1200, 50) for at in seconds("10:00:30", "15:29:30")]
    ticks.put((key, DAY.isoformat(), sorted(r)) for key, r in rows.items())
    tick_bars._stores.pop(str(tmp_path / "ticks.db"), None)
    return HistoryStore(tmp_path / "history.db"), ticks


def spec(**changes):
    base = {"underlying": "NIFTY", "series": "WEEK", "start": "2026-10-01", "end": "2026-10-31", "entry": "09:20",
            "exit": "15:15", "lot_size": 1, "slippage_pct": 0, "prices": "ticks",
            "legs": [{"side": "SELL", "option_type": "CE", "offset": 0, "sl": 20, "sl_kind": "pct"}]}
    base.update(changes)
    return Spec.from_dict(base)


def test_a_recorded_day_is_a_bar_a_second(tmp_path):
    store, ticks = record(tmp_path)
    bars = tick_bars.option_bars(ticks, "NIFTY", DAY, EXPIRY)
    jump = ms("10:00:07") // 1000
    assert bars.bars["CE"][jump][25000.0] == (110.0, 121.0, 110.0, 121.0)       # first, high, low, last of that second
    assert bars.spot[ms("10:00:00") // 1000] == 25000.0 and jump not in bars.spot and bars.step == 50.0   # updates only
    assert bars.timeline[0] == ms("09:15:00") // 1000
    assert tick_bars.recorded_days(ticks, "NIFTY") == [DAY.isoformat()]
    assert tick_bars.expiries_on(ticks, "NIFTY", DAY.isoformat()) == [EXPIRY, NEXT]
    assert bars.iv["CE"].get(jump).get(25000.0) is not None                     # worked out from the price


def test_a_tick_by_tick_run_exits_at_the_second(tmp_path):
    store, _ = record(tmp_path)
    result = engine.run(store, spec())
    assert result["days_in_range"] == 1 and result["prices"] == "ticks"
    trade = result["trades"][0]
    leg = trade["legs"][0]
    assert (leg["entry_time"], leg["entry"], leg["strike"]) == ("09:20:00", 100.0, 25000.0)
    assert (leg["exit_time"], leg["exit"], leg["reason"]) == ("10:00:07", 120.0, "Stop-loss")
    assert trade["pnl"] == pytest.approx(-20.0) and "Tick by tick" in result["note"]
    # The same strategy on the minute history: nothing stored for that day.
    assert engine.run(store, spec(prices="minutes"))["days_in_range"] == 0


def test_a_next_weekly_leg_takes_the_next_recorded_expiry(tmp_path):
    store, _ = record(tmp_path)
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "expiry": "NEXT_WEEK", "target": 10, "target_kind": "pct"}
    trade = engine.run(store, spec(legs=[leg]))["trades"][0]["legs"][0]
    assert (trade["entry"], trade["exit"], trade["exit_time"], trade["reason"]) == (150.0, 165.0, "11:00:00", "Target")


def test_tick_by_tick_is_intraday_and_for_the_recorded_underlyings():
    with pytest.raises(SpecError, match="intraday"):
        spec(trade_type="overnight")
    with pytest.raises(SpecError, match="recorded contracts"):
        Spec.from_dict({"instrument": "equity", "underlying": "RELIANCE", "start": "2026-10-01", "end": "2026-10-31",
                        "entry": "09:20", "exit": "15:15", "lot_size": 1, "prices": "ticks",
                        "legs": [{"side": "BUY", "option_type": "CE"}]})
    with pytest.raises(SpecError, match="minutes or the recorded ticks"):
        spec(prices="sometimes")


# --- the simulator, second by second --------------------------------------------

def test_the_chain_at_a_second(tmp_path):
    from backend.options import tick_simulator

    _, ticks = record(tmp_path)
    before = tick_simulator.chain_at(ticks, underlying="NIFTY", day=DAY, at=time(10, 0, 6))
    at_jump = tick_simulator.chain_at(ticks, underlying="NIFTY", day=DAY, at=time(10, 0, 7))
    row = lambda chain, strike: next(r for r in chain["rows"] if r["strike"] == strike)  # noqa: E731
    assert row(before, 25000.0)["ce"]["ltp"] == 100.0 and row(at_jump, 25000.0)["ce"]["ltp"] == 121.0
    assert at_jump["time"] == "10:00:07" and at_jump["spot"] == 25000.0 and at_jump["atm_strike"] == 25000.0
    assert at_jump["expiries"] == [EXPIRY, NEXT] and at_jump["expiry"] == EXPIRY and row(at_jump, 24950.0)["offset"] == -1
    assert row(at_jump, 25000.0)["ce"]["iv"] and row(at_jump, 25000.0)["ce"]["at"] == "10:00:07"
    nxt = tick_simulator.chain_at(ticks, underlying="NIFTY", day=DAY, at=time(11, 0), expiry=NEXT)
    assert [(r["strike"], r["ce"]["ltp"]) for r in nxt["rows"]] == [(25000.0, 180.0)]
    with pytest.raises(LookupError):
        tick_simulator.chain_at(ticks, underlying="SENSEX", day=DAY, at=time(10, 0))


def test_a_strategy_replayed_second_by_second(tmp_path):
    from backend.options import tick_simulator
    from backend.options.strategy import Leg

    _, ticks = record(tmp_path)
    legs = [Leg(side="SELL", option_type="CE", strike=25000.0, premium=100.0)]
    got = tick_simulator.replay(ticks, underlying="NIFTY", day=DAY, at=time(9, 30), legs=legs, lot_size=65)
    assert got["seconds"] == (15 * 3600 + 29 * 60 + 30) - (9 * 3600 + 30 * 60) + 1      # 09:30:00 .. the last update
    assert (got["worst"], got["worst_time"]) == (-21 * 65, "10:00:07") and (got["best"], got["best_time"]) == (0, "09:30:00")
    assert got["close_pnl"] == -21 * 65 and got["end_time"] == "15:29:30"
    assert len(got["path"]) <= tick_simulator.POINTS + 3 and any(p["time"] == "10:00:07" for p in got["path"])
    jump = next(p for p in got["path"] if p["time"] == "10:00:07")
    assert jump["legs"] == [121.0] and jump["spot"] == 25000.0
    with pytest.raises(LookupError, match="not recorded"):
        tick_simulator.replay(ticks, underlying="NIFTY", day=DAY, at=time(9, 30), lot_size=65,
                              legs=[Leg(side="SELL", option_type="CE", strike=25500.0, premium=10.0)])


def test_the_simulator_routes_take_the_ticks(tmp_path, monkeypatch, db, settings, calendar, registry):
    from fastapi.testclient import TestClient

    from backend.api.app import build_app
    from backend.api.routes import options as route
    from backend.api.state import AppState, set_state
    from backend.market_data.history_store import history_store

    folder = history_store().path.parent
    record(folder)

    async def lot(key):
        return 65

    monkeypatch.setattr(route, "_lot", lot)
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry, run_startup_jobs=False)
    set_state(state)
    try:
        with TestClient(build_app(state), client=("127.0.0.1", 50000)) as client:
            days = client.get("/api/simulator/days", params={"underlying": "NIFTY", "source": "ticks"}).json()
            assert days["days"] == [DAY.isoformat()] and days["source"] == "ticks"
            chain = client.get("/api/simulator/chain", params={"underlying": "NIFTY", "source": "ticks", "day": DAY.isoformat(),
                                                               "time": "10:00:07"}).json()
            assert chain["time"] == "10:00:07" and chain["lot_size"] == 65
            replay = client.post("/api/simulator/replay", json={
                "underlying": "NIFTY", "source": "ticks", "day": DAY.isoformat(), "time": "09:30:00", "expiry": EXPIRY,
                "legs": [{"side": "SELL", "option_type": "CE", "strike": 25000, "premium": 100}]}).json()
            assert replay["worst_time"] == "10:00:07"
            coverage = client.get("/api/backtest/coverage").json()["ticks"]
            assert coverage["NIFTY"] == {"days": 1, "first": DAY.isoformat(), "last": DAY.isoformat()}
    finally:
        set_state(None)


def test_the_chain_shows_the_recorded_greeks(tmp_path):
    from backend.options import tick_simulator

    _, ticks = record(tmp_path)
    # A later update of the 25000 call with Upstox's Greeks (IV as a fraction, as the feed sends it).
    ticks.put([("NSE_FO|CE25000", DAY.isoformat(), [(ms("11:00:00"), 121.0, 75, ms("11:00:00"), 120.9, 121.1, 1300, 50,
                                                     0.1523, 0.5123, -8.214, 0.000812, 10.512)])])
    call = next(r for r in tick_simulator.chain_at(ticks, underlying="NIFTY", day=DAY, at=time(11, 0))["rows"]
                if r["strike"] == 25000.0)["ce"]
    assert (call["iv"], call["delta"], call["theta"], call["gamma"], call["vega"]) == (15.23, 0.5123, -8.214, 0.000812, 10.512)
    assert call["greeks_kept"] is True
    put = next(r for r in tick_simulator.chain_at(ticks, underlying="NIFTY", day=DAY, at=time(11, 0))["rows"]
               if r["strike"] == 25000.0)["pe"]
    assert put["delta"] is None and put["iv"] is not None and put["greeks_kept"] is False   # older rows: IV from the price
    assert tick_simulator.iv_percent(15.23) == 15.23 and tick_simulator.iv_percent(0.1523) == 15.23
