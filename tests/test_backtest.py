"""The options backtester.

What must hold:

* a plain strategy's P&L is exactly the stored prices at entry and exit;
* a time is its first second, as StockMock reads it: the entry at 09:20 is
  the 09:20 minute's open, the ATM is the strike nearest the index then, Wait
  & Trade measures from that price and can fire within that minute, and the
  stop-loss / target are watched from the entry minute on;
* stop-loss, target, Wait & Trade and the overall stop / target trigger on
  the right minute, at the right price, and say why the leg exited;
* a Range Breakout watches each leg's own premium (or the index): it enters
  at the first break of that range, high or low as the leg says, and Wait &
  Trade can measure from the range edge;
* an expiry a holiday moved is the expiry day (days to expiry 0);
* a leg's strike can be picked by ATM %, closest premium (or at / above /
  below it), straddle width or a % of the straddle premium;
* after a stop-loss or target a leg re-enters, re-costs or re-executes (up
  to its count), or starts its journey's next leg at the close of that
  minute;
* slippage moves every fill against the trade, and is counted;
* the margin estimate is premium paid for bought options and a bounded,
  sensible share of notional for sold ones - less when hedged;
* day filters (weekday, expiry days) and the run's summary - win rate,
  drawdown and its days, recovery, expectancy, return to drawdown, streaks,
  monthly average - are right;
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


def premiums(day, expiry, spots, option_type, strike):
    start = datetime.combine(day, time(9, 15))
    return [option_price(option_type, spots[m], strike, day, (start + timedelta(minutes=m)).time(), expiry)
            for m in range(len(spots))]


def test_range_breakout_on_the_premium(store):
    spots = spot_path(25000, 25300)
    strike = round(spots[0] / 50) * 50          # the ATM strike when the range starts
    calls = premiums(RALLY, RALLY, spots, "CE", strike)
    puts = premiums(RALLY, RALLY, spots, "PE", strike)
    result = engine.run(store, spec(
        start="2025-09-16", end="2025-09-16", breakout={"start": "09:15", "end": "09:30"},
        legs=[{"side": "BUY", "option_type": "CE", "offset": 0, "on": "high"},
              {"side": "SELL", "option_type": "PE", "offset": 0, "on": "low"}],
    ))
    trade = result["trades"][0]
    ce, pe = trade["legs"]
    # The range runs from 09:15:00 to 09:30:00 - the 09:30 minute's open is its last tick.
    assert ce["strike"] == strike and ce["range"] == [round(min(calls[:16]), 2), round(max(calls[:16]), 2)]
    first_up = next(m for m in range(15, 375) if calls[m] > max(calls[:16]))
    assert ce["entry_time"] == (datetime.combine(RALLY, time(9, 15)) + timedelta(minutes=first_up)).strftime("%H:%M")
    assert ce["entry"] == pytest.approx(max(calls[:16]), abs=0.01)  # at the level, as StockMock fills
    first_down = next(m for m in range(15, 375) if puts[m] < min(puts[:16]))
    assert pe["entry_time"] == (datetime.combine(RALLY, time(9, 15)) + timedelta(minutes=first_down)).strftime("%H:%M")


def test_no_break_no_trade(store):
    # A bought put waiting for its premium to break *above* its range on a rally: never.
    result = engine.run(store, spec(start="2025-09-16", end="2025-09-16", breakout={"start": "09:15", "end": "09:30"},
                                    legs=[{"side": "BUY", "option_type": "PE", "offset": 0, "on": "high"}]))
    assert result["days_traded"] == 0 and "no range break before the exit time" in result["not_traded"]


def test_slippage_moves_every_fill_against_the_trade(store):
    short = [{"side": "SELL", "option_type": "CE", "offset": 0}]
    plain = engine.run(store, spec(start="2025-09-09", end="2025-09-09", legs=short))
    once = engine.run(store, spec(start="2025-09-09", end="2025-09-09", slippage_pct=1, legs=short, trigger_slippage=False))
    entry = plain["trades"][0]["legs"][0]["entry"]
    exit_ = plain["trades"][0]["legs"][0]["exit"]
    leg = once["trades"][0]["legs"][0]
    assert leg["entry"] == pytest.approx(entry * 0.99, abs=0.01)   # sold for less
    assert leg["exit"] == pytest.approx(exit_ * 1.01, abs=0.01)    # bought back for more
    cost = (entry + exit_) * 0.01 * 65
    assert once["slippage_cost"] == pytest.approx(cost, abs=0.5)
    assert plain["total_pnl"] - once["total_pnl"] == pytest.approx(cost, abs=1)
    # As StockMock (the default): filled at the price less the slippage, shown less it again.
    twice = engine.run(store, spec(start="2025-09-09", end="2025-09-09", slippage_pct=1, legs=short))
    assert twice["trades"][0]["legs"][0]["entry"] == pytest.approx(entry * 0.99 * 0.99, abs=0.01)
    assert twice["trades"][0]["legs"][0]["exit"] == pytest.approx(exit_ * 1.01, abs=0.01)


def test_a_stop_loss_is_measured_from_the_fill_after_slippage(store):
    """StockMock: SL 30% above a short's fill (the price less the slippage), so it is reached a
    little sooner than 30% above the price; the fill then pays the slippage too."""
    leg = {"side": "SELL", "option_type": "CE", "offset": 0, "sl": 30}
    result = engine.run(store, spec(start="2025-09-16", end="2025-09-16", slippage_pct=0.5, legs=[leg]))
    shown = result["trades"][0]["legs"][0]
    market = shown["entry"] / 0.995 / 0.995                         # shown: the price less the slippage twice
    assert shown["reason"] == "Stop-loss"
    assert shown["exit"] == pytest.approx(market * 0.995 * 1.3 * 1.005, abs=0.02)


def test_the_margin_estimate():
    def leg(side, option_type, strike, entry, iv=13.0):
        state = engine.LegState(spec=engine.LegSpec(side=side, option_type=option_type), strike=strike)
        state.entry_market, state.entry_iv = entry, iv
        return state

    years = 2 / 365
    bought = engine.estimate_margin([leg("BUY", "CE", 25000, 120.0)], 25000, years, 65)
    assert bought == pytest.approx(120 * 65)
    naked = engine.estimate_margin([leg("SELL", "CE", 25000, 120.0)], 25000, years, 65)
    notional = 25000 * 65
    assert 0.04 * notional < naked < 0.15 * notional
    hedged = engine.estimate_margin([leg("SELL", "CE", 25000, 120.0), leg("BUY", "CE", 25500, 15.0)], 25000, years, 65)
    assert hedged < naked
    assert hedged >= 15 * 65 + 0.02 * notional  # at least the hedge's premium and the exposure margin


def test_the_run_reports_margin_and_returns(store):
    result = engine.run(store, spec())
    assert result["margin"] and result["margin_max"] >= result["margin"]
    assert result["return_on_margin_pct"] == pytest.approx(result["total_pnl"] / result["margin"] * 100, abs=0.1)
    # MDD %: the deepest fall of the account (margin + P&L so far) from its peak.
    peak, deepest = result["margin"], 0.0
    for point in result["equity_curve"]:
        account = result["margin"] + point["equity"]
        peak = max(peak, account)
        deepest = max(deepest, (peak - account) / peak * 100)
    assert result["max_drawdown_pct"] == pytest.approx(deepest, abs=0.1)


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


def test_multiplier_and_lot_schedule(store):
    base = engine.run(store, spec())
    tripled = engine.run(store, spec(multiplier=3))
    assert tripled["total_pnl"] == pytest.approx(base["total_pnl"] * 3, abs=1)
    scheduled = engine.run(store, spec(lot_schedule=[{"until": "2025-09-10", "lot": 25}, {"until": None, "lot": 75}]))
    lots = {t["date"]: t["lot"] for t in scheduled["trades"]}
    assert lots == {CALM.isoformat(): 25, MONDAY.isoformat(): 75, RALLY.isoformat(): 75}
    by_day = {t["date"]: t for t in scheduled["trades"]}
    assert by_day[CALM.isoformat()]["pnl"] == pytest.approx(by_day[CALM.isoformat()]["points"] * 25, abs=1)


def test_days_to_expiry(store):
    assert engine.days_to_expiry(MONDAY, RALLY) == 1 and engine.days_to_expiry(RALLY, RALLY) == 0
    expiry_days = engine.run(store, spec(day_mode="dte", dte=[0]))
    assert sorted(t["date"] for t in expiry_days["trades"]) == [CALM.isoformat(), RALLY.isoformat()]
    day_before = engine.run(store, spec(day_mode="dte", dte=[1]))
    assert [t["date"] for t in day_before["trades"]] == [MONDAY.isoformat()]
    with pytest.raises(SpecError, match="at least one day to expiry"):
        spec(day_mode="dte", dte=[])


def test_the_vix_filter(store):
    from tests.history_fixtures import add_daily

    add_daily(store, "INDIAVIX", [CALM, MONDAY, RALLY], [12.5, 18.0, 26.0], opens=[12.0, 17.5, 25.0])
    result = engine.run(store, spec(vix_min=15, vix_max=20))
    assert [t["date"] for t in result["trades"]] == [MONDAY.isoformat()]
    assert result["filtered_out"] == {"India VIX outside the range": 2}


def one_minute_store(tmp_path):
    """09:15-09:24 of one expiry day, a call with a spike to 140 at 09:21."""
    store = HistoryStore(tmp_path / "spike.db")
    start = datetime.combine(CALM, time(9, 15), tzinfo=IST)
    stamps = [int((start + timedelta(minutes=m)).timestamp()) for m in range(10)]
    calls = [100, 100, 100, 100, 100, 100, 105, 104, 103, 102]
    highs = [c + 1 for c in calls]
    highs[6] = 140
    for kind, closes, top in (("CE", calls, highs), ("PE", [100] * 10, [101] * 10)):
        store.put_option_series(
            underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=0, option_type=kind, interval="1m",
            series={"timestamp": stamps, "open": closes, "high": top, "low": [c - 1 for c in closes], "close": closes,
                    "iv": [13.0] * 10, "oi": [1] * 10, "volume": [1] * 10, "strike": [25000] * 10, "spot": [25000] * 10})
    return store


def test_mtm_on_candle_close_or_on_high_low(tmp_path):
    store = one_minute_store(tmp_path)
    leg = [{"side": "SELL", "option_type": "CE", "offset": 0}]
    common = dict(start="2025-09-09", end="2025-09-09", entry="09:20", exit="15:15", lot_size=1, legs=leg, overall_sl=30)
    on_close = engine.run(store, spec(**common))
    assert on_close["trades"][0]["exit_reason"] == "Exit time" and on_close["total_pnl"] == -2
    on_high_low = engine.run(store, spec(**common, mtm_on_close=False))
    trade = on_high_low["trades"][0]
    assert trade["exit_reason"] == "Overall stop-loss" and trade["exit_time"] == "09:21"
    assert trade["pnl"] == pytest.approx(-30, abs=0.01)  # filled where the MTM met the stop, not at the 140 spike


def minute_store(tmp_path, series, index=None, day=CALM):
    """Hand-made minutes from 09:15: ``series`` maps (offset, type) to
    (strikes, opens, highs, lows, closes); ``index`` is the index's own
    (opens, highs, lows, closes)."""
    store = HistoryStore(tmp_path / "minutes.db")
    start = datetime.combine(day, time(9, 15), tzinfo=IST)
    size = len(next(iter(series.values()))[1])
    stamps = [int((start + timedelta(minutes=m)).timestamp()) for m in range(size)]
    spots = index[3] if index else [25000.0] * size
    for (offset, kind), (strikes, opens, highs, lows, closes) in series.items():
        store.put_option_series(
            underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=offset, option_type=kind, interval="1m",
            series={"timestamp": stamps, "open": opens, "high": highs, "low": lows, "close": closes,
                    "iv": [13.0] * size, "oi": [1] * size, "volume": [1] * size,
                    "strike": strikes if isinstance(strikes, list) else [strikes] * size, "spot": spots})
    if index:
        opens, highs, lows, closes = index
        store.put_candles("NIFTY", "1m", {"timestamp": stamps, "open": opens, "high": highs, "low": lows,
                                          "close": closes, "volume": [0] * size})
    return store


def flat(size, price):
    return [price] * size, [price] * size, [price] * size, [price] * size


def test_the_entry_is_the_first_tick_of_its_minute(tmp_path):
    # 09:15-09:29. The call opens 09:20 at 100 and closes it at 108; 09:25 opens at 90.
    opens, highs, lows, closes = flat(15, 100.0)
    opens[5], highs[5], lows[5], closes[5] = 100.0, 109.0, 99.0, 108.0
    for m in range(6, 15):
        opens[m] = highs[m] = lows[m] = closes[m] = 108.0
    opens[10] = lows[10] = 90.0
    store = minute_store(tmp_path, {(0, "CE"): (25000, opens, highs, lows, closes),
                                    (0, "PE"): (25000, *flat(15, 100.0))})
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", entry="09:20", exit="09:25", lot_size=1,
                                    legs=[{"side": "SELL", "option_type": "CE", "offset": 0}]))
    leg = result["trades"][0]["legs"][0]
    assert (leg["entry"], leg["entry_time"]) == (100.0, "09:20")   # the 09:20 open, not its 108 close
    assert (leg["exit"], leg["exit_time"]) == (90.0, "09:25")      # the 09:25 open
    assert result["trades"][0]["pnl"] == 10.0


def test_the_atm_is_the_strike_nearest_the_index_then(tmp_path):
    # Dhan's "ATM" label says 25000 all along, but at 09:20:00 the index is at 25040: the ATM is 25050.
    index = flat(15, 25010.0)
    index[0][5] = 25040.0
    series = {(offset, kind): (25000 + 50 * offset, *flat(15, 100.0 - 10 * offset * (1 if kind == "CE" else -1)))
              for offset in (-1, 0, 1) for kind in ("CE", "PE")}
    store = minute_store(tmp_path, series, index=index)
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", entry="09:20", exit="09:25", lot_size=1,
                                    legs=[{"side": "SELL", "option_type": "CE", "offset": 0},
                                          {"side": "SELL", "option_type": "PE", "offset": -1}]))
    ce, pe = result["trades"][0]["legs"]
    assert ce["strike"] == 25050 and ce["entry"] == 90.0
    assert pe["strike"] == 25000 and pe["entry"] == 100.0


def test_wait_and_trade_measures_from_the_entry_time_and_can_fire_within_that_minute(tmp_path):
    # The call opens 09:20 at 100, reaches 112 and falls to 84 within the minute, closing at 108.
    opens, highs, lows, closes = flat(15, 100.0)
    opens[5], highs[5], lows[5], closes[5] = 100.0, 112.0, 84.0, 108.0
    store = minute_store(tmp_path, {(0, "CE"): (25000, opens, highs, lows, closes),
                                    (0, "PE"): (25000, *flat(15, 100.0))})
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "wait": 10, "wait_dir": "up", "sl": 15}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", entry="09:20", exit="09:29", lot_size=1,
                                    legs=[leg]))
    trade = result["trades"][0]
    filled = trade["legs"][0]
    # 100 + 10% = 110, entered at 09:20; its stop-loss (110 - 15% = 93.5) is in the same minute.
    assert (filled["entry"], filled["entry_time"]) == (110.0, "09:20")
    assert (filled["exit"], filled["exit_time"], filled["reason"]) == (93.5, "09:20", "Stop-loss")
    assert trade["pnl"] == pytest.approx(-16.5)


def test_fills_are_at_the_level_or_with_gap_fills_at_the_open_past_it(tmp_path):
    opens, highs, lows, closes = flat(15, 100.0)
    for m in range(8, 15):
        opens[m] = highs[m] = lows[m] = closes[m] = 115.0   # 09:23 opens past 110
    opens[12] = lows[12] = closes[12] = highs[12] = 80.0    # 09:27 opens below either stop-loss
    store = minute_store(tmp_path, {(0, "CE"): (25000, opens, highs, lows, closes),
                                    (0, "PE"): (25000, *flat(15, 100.0))})
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "wait": 10, "wait_dir": "up", "sl": 10}
    request = dict(start="2025-09-09", end="2025-09-09", entry="09:20", exit="09:29", lot_size=1, legs=[leg])
    level = engine.run(store, spec(**request))["trades"][0]["legs"][0]
    assert (level["entry"], level["entry_time"]) == (110.0, "09:23")    # StockMock: at the level
    assert (level["exit"], level["exit_time"]) == (99.0, "09:27")
    gapped = engine.run(store, spec(**request, gap_fills=True))["trades"][0]["legs"][0]
    assert (gapped["entry"], gapped["exit"]) == (115.0, 80.0)           # at the opens past the levels


def test_a_triggered_entry_fills_at_the_level_plus_slippage_as_stockmock(tmp_path):
    # Wait & Trade +10% from 100 = 110, slippage 0.5%: the fill is 110.55, its target (+30%) 143.715.
    opens, highs, lows, closes = flat(15, 100.0)
    highs[6], closes[6] = 112.0, 111.0
    for m in range(7, 15):
        opens[m] = closes[m] = 111.0
        highs[m] = 150.0 if m == 9 else 112.0
    store = minute_store(tmp_path, {(0, "CE"): (25000, opens, highs, lows, closes),
                                    (0, "PE"): (25000, *flat(15, 100.0))})
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "wait": 10, "wait_dir": "up", "target": 30}
    request = dict(start="2025-09-09", end="2025-09-09", entry="09:20", exit="09:29", lot_size=1, legs=[leg], slippage_pct=0.5)
    stockmock = engine.run(store, spec(**request))["trades"][0]["legs"][0]
    assert stockmock["entry"] == pytest.approx(110.55 * 1.005, abs=0.01)      # the slippage is counted on the P&L too
    assert stockmock["exit"] == pytest.approx(110.55 * 1.3 * 0.995, abs=0.01)
    plain = engine.run(store, spec(**request, trigger_slippage=False))["trades"][0]["legs"][0]
    assert plain["entry"] == pytest.approx(110 * 1.005, abs=0.01) and plain["exit"] == pytest.approx(143 * 0.995, abs=0.01)


def test_wait_and_trade_from_the_range_edge(tmp_path):
    # Range 09:15-09:20 of the call: high 105. Range high + 10% = 115.5, reached at 09:24.
    opens, highs, lows, closes = flat(15, 100.0)
    highs[2] = 105.0
    highs[7] = 112.0           # beyond the range high, but not 115.5
    highs[9] = closes[9] = 116.0
    store = minute_store(tmp_path, {(0, "CE"): (25000, opens, highs, lows, closes),
                                    (0, "PE"): (25000, *flat(15, 100.0))})
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "on": "high", "wait": 10, "wait_dir": "up"}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1,
                                    breakout={"start": "09:15", "end": "09:20"}, legs=[leg]))
    filled = result["trades"][0]["legs"][0]
    assert filled["range"] == [100.0, 105.0]
    assert (filled["entry"], filled["entry_time"]) == (115.5, "09:24")


def test_a_breakout_of_the_index(tmp_path):
    # The index ranges 25000-25020 from 09:15 to 09:20 and breaks above at 09:23, closing that minute at 25040.
    index = flat(15, 25010.0)
    index[1][1] = 25020.0
    index[2][1] = 25000.0
    index[1][8] = 25045.0
    index[3][8] = 25040.0
    series = {(offset, kind): (25000 + 50 * offset, *flat(15, 100.0 - 10 * offset * (1 if kind == "CE" else -1)))
              for offset in (-1, 0, 1) for kind in ("CE", "PE")}
    store = minute_store(tmp_path, series, index=index)
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "on": "high", "sl": 20}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1,
                                    breakout={"start": "09:15", "end": "09:20", "on": "underlying"}, legs=[leg]))
    filled = result["trades"][0]["legs"][0]
    assert filled["range"] == [25000.0, 25020.0]
    # Entered at the end of the 09:23 minute, at the strike nearest 25040 then, at its close.
    assert (filled["strike"], filled["entry"], filled["entry_time"]) == (25050, 90.0, "09:23")


def test_wait_and_trade_after_an_index_breakout_is_on_the_premium(tmp_path):
    # The index breaks its 09:15-09:20 range at 09:23 (closing at 25040): the 25050 call is 90 then.
    # Wait & Trade up 10% waits for that premium to reach 99 - which it does at 09:26.
    index = flat(15, 25010.0)
    index[1][1] = 25020.0
    index[2][1] = 25000.0
    index[1][8] = 25045.0
    index[3][8] = 25040.0
    series = {(offset, kind): (25000 + 50 * offset, *flat(15, 100.0 - 10 * offset * (1 if kind == "CE" else -1)))
              for offset in (-1, 0, 1) for kind in ("CE", "PE")}
    calls = series[(1, "CE")]
    for m in range(11, 15):
        calls[2][m] = 101.0     # highs from 09:26
    store = minute_store(tmp_path, series, index=index)
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "on": "high", "wait": 10, "wait_dir": "up"}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1,
                                    breakout={"start": "09:15", "end": "09:20", "on": "underlying"}, legs=[leg]))
    filled = result["trades"][0]["legs"][0]
    assert (filled["strike"], filled["entry"], filled["entry_time"]) == (25050, 99.0, "09:26")


def test_an_expiry_moved_by_a_holiday_is_the_expiry_day(tmp_path):
    from tests.history_fixtures import add_daily

    # Thursday 11 March 2021 was a holiday: that week's NIFTY options expired on Wednesday the 10th.
    store = HistoryStore(tmp_path / "holiday.db")
    tuesday, wednesday = date(2021, 3, 9), date(2021, 3, 10)
    add_option_day(store, "NIFTY", tuesday, wednesday, spot_path(15000, 15020), offsets=range(-2, 3))
    add_option_day(store, "NIFTY", wednesday, wednesday, spot_path(15020, 15050), offsets=range(-2, 3))
    request = dict(start="2021-03-01", end="2021-03-31", day_mode="dte", dte=[0], lot_size=75)
    # With no stored trading days the Thursday is taken as a trading day:
    assert engine.run(store, spec(**request))["days_traded"] == 0
    add_daily(store, "NIFTY", [date(2021, 3, d) for d in (8, 9, 10, 12)], [15000.0] * 4)
    result = engine.run(store, spec(**request))
    assert [t["date"] for t in result["trades"]] == ["2021-03-10"]
    assert [t["date"] for t in engine.run(store, spec(**{**request, "dte": [1]}))["trades"]] == ["2021-03-09"]


STRIKES = range(24900, 25101, 50)


def priced_store(tmp_path, spots):
    """Strikes 24900-25100 priced from the index each minute: a call is
    100 + half the index's distance above its strike, a put 100 - that."""
    series = {}
    for offset, strike in zip(range(-2, 3), STRIKES):
        for kind, sign in (("CE", 1), ("PE", -1)):
            prices = [round(100 + sign * 0.5 * (s - strike), 2) for s in spots]
            series[(offset, kind)] = (strike, prices, list(prices), list(prices), list(prices))
    return minute_store(tmp_path, series, index=(list(spots), list(spots), list(spots), list(spots)))


@pytest.mark.parametrize("rule, option_type, strike", [
    ({"strike_mode": "premium", "strike_value": 80}, "CE", 25050),                         # 75 is closest to 80
    ({"strike_mode": "premium", "strike_value": 80, "strike_match": "gte"}, "CE", 25000),  # 100: the closest at or above
    ({"strike_mode": "premium", "strike_value": 80, "strike_match": "lte"}, "CE", 25050),
    ({"strike_mode": "straddle_premium", "strike_value": 25}, "PE", 24900),                # 25% of the 200 straddle: 50
    ({"strike_mode": "atm_pct", "strike_value": 0.4}, "CE", 25100),
    ({"strike_mode": "straddle_width", "strike_value": -0.5}, "PE", 24900),                # ATM - 0.5 x 200
])
def test_strike_choices(tmp_path, rule, option_type, strike):
    store = priced_store(tmp_path, [25000.0] * 15)
    leg = {"side": "SELL", "option_type": option_type, "offset": 0, **rule}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:25", lot_size=1, legs=[leg]))
    assert result["trades"][0]["legs"][0]["strike"] == strike


#  09:15-09:21 at 25000, 09:22-09:24 at 25060, 09:25 back, 09:26 up again, 09:27-09:29 back.
SWINGS = [25000.0] * 7 + [25060.0] * 3 + [25000.0] + [25060.0] + [25000.0] * 3


def test_re_execute_picks_a_new_strike_at_the_close_of_the_exit_minute(tmp_path):
    store = priced_store(tmp_path, SWINGS)
    leg = {"side": "SELL", "option_type": "CE", "offset": 0, "sl": 20, "on_sl": {"action": "re_execute", "count": 1}}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:24", lot_size=1, legs=[leg]))
    first, again = result["trades"][0]["legs"]
    assert (first["label"], first["strike"], first["exit"], first["exit_time"]) == ("L1", 25000, 120.0, "09:22")
    # The index closed 09:22 at 25060: the new ATM is 25050, sold at its close (105).
    assert (again["label"], again["strike"], again["entry"], again["entry_time"]) == ("L1 re-execute 1", 25050, 105.0, "09:22")
    assert result["trades"][0]["follow_ups"] == 1


@pytest.mark.parametrize("count, entries, pnl", [(1, 2, -40.0), (2, 3, -40.0)])
def test_re_entry_returns_to_the_entry_price_up_to_its_count(tmp_path, count, entries, pnl):
    store = priced_store(tmp_path, SWINGS)
    leg = {"side": "SELL", "option_type": "CE", "offset": 0, "sl": 20, "on_sl": {"action": "re_entry", "count": count}}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1, legs=[leg]))
    trade = result["trades"][0]
    legs = trade["legs"]
    assert len(legs) == entries and trade["pnl"] == pnl
    assert (legs[1]["label"], legs[1]["strike"], legs[1]["entry"], legs[1]["entry_time"]) == ("L1 re-entry 1", 25000, 100.0, "09:25")
    assert legs[1]["reason"] == "Stop-loss"


def test_re_cost_with_wait_and_trade_measures_from_the_previous_entry(tmp_path):
    # Bought on Wait & Trade (+10% from 100 = 110), stopped out at 99, re-cost waits for 110 + 10% = 121.
    spots = [25000.0] * 6 + [25020.0] + [24978.0] + [25000.0] * 2 + [25084.0] + [25000.0] * 4
    store = priced_store(tmp_path, spots)
    leg = {"side": "BUY", "option_type": "CE", "offset": 0, "sl": 10, "wait": 10, "wait_dir": "up",
           "on_sl": {"action": "re_cost", "count": 1}}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1, legs=[leg]))
    first, again = result["trades"][0]["legs"]
    assert (first["entry"], first["entry_time"], first["exit"], first["exit_time"]) == (110.0, "09:21", 99.0, "09:22")
    assert (again["label"], again["entry"], again["entry_time"]) == ("L1 re-cost 1", 121.0, "09:25")


def test_a_journey_starts_its_next_leg_at_the_close_of_the_exit_minute(tmp_path):
    store = priced_store(tmp_path, SWINGS)
    child = {"side": "BUY", "option_type": "CE", "offset": 0, "target": 50}
    leg = {"side": "SELL", "option_type": "CE", "offset": 0, "sl": 20, "on_sl": {"action": "next_leg", "leg": child}}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1, legs=[leg]))
    first, nxt = result["trades"][0]["legs"]
    assert first["reason"] == "Stop-loss"
    assert (nxt["label"], nxt["side"], nxt["strike"], nxt["entry"], nxt["entry_time"]) == ("L1>SL", "BUY", 25050, 105.0, "09:22")
    assert (nxt["exit"], nxt["reason"]) == (75.0, "Exit time")
    assert result["trades"][0]["pnl"] == pytest.approx(-20 - 30)


def test_the_overall_exit_ends_re_entries_too(tmp_path):
    store = priced_store(tmp_path, SWINGS)
    leg = {"side": "SELL", "option_type": "CE", "offset": 0, "sl": 20, "on_sl": {"action": "re_entry", "count": 5}}
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", exit="09:29", lot_size=1, legs=[leg],
                                    overall_sl=15))
    trade = result["trades"][0]
    assert trade["exit_reason"] == "Overall stop-loss" and len(trade["legs"]) == 1


def test_crude_options_expire_two_trading_days_before_the_futures():
    # As Dhan's list has them: futures 19 Oct / 19 Nov / 18 Dec 2026, options 15 Oct / 17 Nov / 16 Dec.
    assert engine.crude_expiry(date(2026, 10, 1)) == date(2026, 10, 15)
    assert engine.crude_expiry(date(2026, 10, 16)) == date(2026, 11, 17)
    assert engine.crude_expiry(date(2026, 12, 1)) == date(2026, 12, 16)


def test_crude_runs_in_mcx_hours(tmp_path):
    day = date(2026, 9, 14)
    store = HistoryStore(tmp_path / "crude.db")
    # 09:00 to 23:29: crude at 6000, easing to 5990 by the night.
    add_option_day(store, "CRUDEOIL", day, date(2026, 9, 17), spot_path(6000, 5990, minutes=870, wiggle=4),
                   offsets=range(-3, 4), iv=35.0, flag="MONTH", opens_at=time(9, 0))
    request = dict(underlying="CRUDEOIL", series="MONTH", start="2026-09-01", end="2026-09-30", entry="18:00",
                   exit="23:00", lot_size=100, legs=[{"side": "SELL", "option_type": "CE", "offset": 0},
                                                     {"side": "SELL", "option_type": "PE", "offset": 0}])
    result = engine.run(store, spec(**request))
    trade = result["trades"][0]
    assert (trade["entry_time"], trade["exit_time"]) == ("18:00", "23:00") and trade["lot"] == 100
    assert {leg["strike"] for leg in trade["legs"]} == {6000}
    assert "ATM-3..+3" in result["note"]
    expiry_day = engine.run(store, spec(**request, day_mode="dte", dte=[3]))
    # 14 Sep is 3 trading days before the 17 Sep expiry (futures 21 Sep: NYMEX's calendar, not the 19th).
    assert expiry_day["days_traded"] == 1


@pytest.mark.parametrize("change, message", [
    ({"series": "WEEK"}, "monthly only"),
    ({"entry": "08:30"}, "between 09:00 and 23:55"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "offset": 5}]}, "ATM-3 to ATM\\+3"),
])
def test_crude_requests_that_cannot_run(change, message):
    with pytest.raises(SpecError, match=message):
        spec(**{"underlying": "CRUDEOIL", "series": "MONTH", "entry": "10:00", "exit": "23:00", **change})


def test_nifty_keeps_nse_hours():
    with pytest.raises(SpecError, match="between 09:15 and 15:30"):
        spec(exit="20:00")


def etf_store(tmp_path, closes, highs=None, lows=None, day=CALM):
    """One day of an ETF's minutes from 09:15 (opens = the previous close)."""
    store = HistoryStore(tmp_path / "etf.db")
    start = datetime.combine(day, time(9, 15), tzinfo=IST)
    opens = [closes[0]] + closes[:-1]
    store.put_candles("NSE:NIFTYBEES", "1m", {
        "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(len(closes))],
        "open": opens, "high": highs or [max(o, c) for o, c in zip(opens, closes)],
        "low": lows or [min(o, c) for o, c in zip(opens, closes)], "close": closes, "volume": [1] * len(closes)})
    return store


def equity_spec(**changes):
    return Spec.from_dict({"instrument": "equity", "underlying": "niftybees", "start": "2025-09-01", "end": "2025-09-30",
                           "entry": "09:20", "exit": "09:40", "lot_size": 100,
                           "legs": [{"side": "BUY", "option_type": "CE"}], **changes})


def test_an_etf_trades_its_own_price(tmp_path):
    # 280.00 until 09:22, then up 1% (282.80) by 09:25, flat after.
    closes = [280.0] * 8 + [281.0, 282.0, 282.8] + [282.8] * 20
    store = etf_store(tmp_path, closes)
    plain = engine.run(store, equity_spec())
    trade = plain["trades"][0]
    assert plain["instrument"] == "equity" and trade["lot"] == 100
    assert (trade["legs"][0]["entry"], trade["legs"][0]["exit"]) == (280.0, 282.8)
    assert trade["pnl"] == pytest.approx(280.0) and trade["margin"] == 28000    # capital: price x quantity
    target = engine.run(store, equity_spec(legs=[{"side": "BUY", "option_type": "CE", "target": 0.5, "wait": 0.2,
                                                  "wait_dir": "up"}]))
    leg = target["trades"][0]["legs"][0]
    # Wait & Trade +0.2% from 280 = 280.56 (09:23), target +0.5% from there = 281.96 (09:24).
    assert (leg["entry"], leg["entry_time"], leg["reason"]) == (280.56, "09:23", "Target")
    assert leg["exit"] == pytest.approx(281.96, abs=0.01) and "NIFTYBEES (NSE)" in target["note"]


def test_crude_futures_trade_their_own_price(tmp_path):
    store = HistoryStore(tmp_path / "fut.db")
    start = datetime.combine(CALM, time(9, 0), tzinfo=IST)
    closes = [6000.0 + (10 if m >= 600 else 0) for m in range(870)]   # +10 from 19:00
    store.put_candles("MCX:CRUDEOIL", "1m", {
        "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(870)],
        "open": closes, "high": closes, "low": closes, "close": closes, "volume": [1] * 870})
    result = engine.run(store, Spec.from_dict({
        "instrument": "future", "underlying": "CRUDEOIL", "start": "2025-09-01", "end": "2025-09-30",
        "entry": "18:00", "exit": "23:00", "lot_size": 100, "legs": [{"side": "BUY", "option_type": "CE", "lots": 2}]}))
    trade = result["trades"][0]
    assert (trade["entry_time"], trade["exit_time"]) == ("18:00", "23:00")
    assert trade["pnl"] == pytest.approx(10 * 100 * 2) and trade["margin"] == pytest.approx(6000 * 100 * 2 * 0.12)
    assert "crude oil futures" in result["note"].lower() and result["futures_from_options_days"] == 0
    with pytest.raises(SpecError, match="futures are backtested for CRUDEOIL"):
        Spec.from_dict({"instrument": "future", "underlying": "GOLD", "start": "2025-09-01", "end": "2025-09-30",
                        "lot_size": 100, "legs": [{"side": "BUY", "option_type": "CE"}]})


def test_crude_futures_without_their_minutes_use_the_options_underlying(tmp_path):
    # No futures candles stored - only a crude options day, whose underlying runs 6000 -> 6040 over the session.
    day = date(2026, 9, 14)
    store = HistoryStore(tmp_path / "crude.db")
    spots = [6000.0 + 40 * m / 869 for m in range(870)]
    add_option_day(store, "CRUDEOIL", day, date(2026, 9, 16), spots, offsets=range(-3, 4), iv=35.0, flag="MONTH",
                   opens_at=time(9, 0))
    result = engine.run(store, Spec.from_dict({
        "instrument": "future", "underlying": "CRUDEOIL", "start": "2026-09-01", "end": "2026-09-30",
        "entry": "10:00", "exit": "23:00", "lot_size": 100, "legs": [{"side": "BUY", "option_type": "CE"}]}))
    trade = result["trades"][0]
    leg = trade["legs"][0]
    assert leg["entry"] == pytest.approx(spots[60], abs=0.01) and leg["exit"] == pytest.approx(spots[840], abs=0.01)
    assert trade["pnl"] == pytest.approx((spots[840] - spots[60]) * 100, abs=1)
    assert result["futures_from_options_days"] == 1 and "options' underlying" in result["note"]


@pytest.mark.parametrize("change, message", [
    ({"underlying": "NIFTY BEES"}, "NSE symbol"),
    ({"day_mode": "dte", "dte": [0]}, "days to expiry are for options"),
    ({"legs": [{"side": "BUY", "option_type": "CE", "strike_mode": "premium", "strike_value": 50}]}, "no strikes"),
])
def test_equity_requests_that_cannot_run(change, message):
    with pytest.raises(SpecError, match=message):
        equity_spec(**change)


def test_a_basket_adds_its_strategies_day_by_day(store):
    calls = spec(legs=[{"side": "SELL", "option_type": "CE", "offset": 0}])
    puts = spec(legs=[{"side": "SELL", "option_type": "PE", "offset": 0}])
    seen = []
    basket = engine.run_basket(store, [("s1", "Calls", calls), ("s2", "Puts", puts)],
                               progress=lambda done, total: seen.append((done, total)))
    assert [s["name"] for s in basket["strategies"]] == ["Calls", "Puts"]
    assert seen[-1] == (6, 6)
    combined = basket["combined"]
    each = {s["id"]: {t["date"]: t["pnl"] for t in s["result"]["trades"]} for s in basket["strategies"]}
    for day in combined["days"]:
        assert day["pnl"] == pytest.approx(each["s1"][day["date"]] + each["s2"][day["date"]], abs=0.02)
    assert combined["total_pnl"] == pytest.approx(sum(s["result"]["total_pnl"] for s in basket["strategies"]), abs=0.05)
    assert combined["margin"] == pytest.approx(sum(s["result"]["margin"] for s in basket["strategies"]), abs=1)


def test_maximum_drawdown_as_investopedia_has_it():
    # Investopedia's example: $500,000 rises to $750,000, falls to $400,000, rebounds to $600,000,
    # falls to $350,000, ends at $800,000 - MDD = (350,000 - 750,000) / 750,000 = -53.33%.
    days = ["2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09", "2025-01-10"]
    trades = [{"date": d, "pnl": p, "weekday": "Mon"} for d, p in zip(days, [250000, -350000, 200000, -250000, 450000])]
    summary = engine._summary(trades, margin=500000, years=1)
    assert summary["max_drawdown_pct"] == 53.3
    assert summary["max_drawdown"] == 400000      # the largest fall in rupees: 750,000 -> 350,000
    assert engine._summary(trades, margin=None, years=1)["max_drawdown_pct"] is None


def test_the_summary():
    days = ["2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04", "2025-02-05"]
    trades = [{"date": d, "pnl": p, "weekday": "Mon"} for d, p in zip(days, [100, -50, -70, 200, 30])]
    summary = engine._summary(trades, margin=1000, years=1)
    assert summary["win_rate"] == 60.0 and summary["total_pnl"] == 210 and summary["days_traded"] == 5
    assert summary["profit_factor"] == pytest.approx(330 / 120, abs=0.01)
    # Equity 100 -> 50 -> -20 -> 180: the worst fall is 120, over 2 days, regained the next day;
    # as a % of the account at its peak (1,000 margin + 100): 120 / 1,100.
    assert summary["max_drawdown"] == 120 and summary["max_drawdown_pct"] == 10.9
    assert summary["drawdown_days"] == 2 and summary["recovery_days"] == 1 and summary["recovered"]
    assert (summary["drawdown_from"], summary["drawdown_to"]) == ("2025-01-30", "2025-02-03")
    assert summary["expectancy"] == pytest.approx(42) and summary["expectancy_ratio"] == pytest.approx(0.7)
    assert summary["return_to_mdd"] == pytest.approx(210 / 120, abs=0.01)
    assert summary["longest_win_streak"] == 2 and summary["longest_loss_streak"] == 2
    assert summary["average_month"] == 105 and summary["best_month"] == 160 and summary["worst_month"] == 50
    assert summary["equity_curve"][-1]["equity"] == 210


def test_a_drawdown_not_yet_recovered():
    trades = [{"date": f"2025-03-0{i + 1}", "pnl": p, "weekday": "Mon"} for i, p in enumerate([-10, -20, 5])]
    summary = engine._summary(trades)
    assert summary["max_drawdown"] == 30 and summary["drawdown_from"] == "start"
    assert summary["drawdown_days"] == 2 and summary["recovery_days"] is None and not summary["recovered"]


@pytest.mark.parametrize("change, message", [
    ({"legs": []}, "add 1 to"),
    ({"entry": "15:20", "exit": "10:00"}, "entry must be before exit"),
    ({"start": "2019-01-01", "end": "2026-01-01"}, "at most"),
    ({"underlying": "BANKNIFTY"}, "covers"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "offset": 12}]}, r"ATM-10 to ATM\+10"),
    ({"breakout": {"start": "09:30", "end": "09:15"}}, "range must"),
    ({"breakout": {"start": "09:15", "end": "09:30", "on": "sideways"}}, "premium or the underlying"),
    ({"slippage_pct": 7}, "slippage must be"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "on_sl": {"action": "re_entry"}}]}, "needs a stop-loss"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "sl": 20, "on_sl": {"action": "re_entry", "count": 25}}]},
     "1 to 20 re-entries"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "strike_mode": "premium", "strike_value": 0}]}, "strike's number"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "strike_mode": "delta"}]}, "closest premium"),
    ({"legs": [{"side": "SELL", "option_type": "CE", "sl": 20, "on_sl": {"action": "next_leg"}}]}, "next leg"),
    ({"lot_size": 0}, "lot size"),
])
def test_bad_requests_are_refused(change, message):
    with pytest.raises(SpecError, match=message):
        spec(**change)


def test_a_journey_is_at_most_five_legs_deep():
    def chain(depth):
        leg = {"side": "SELL", "option_type": "CE", "sl": 20}
        if depth:
            leg["on_sl"] = {"action": "next_leg", "leg": chain(depth - 1)}
        return leg

    assert spec(legs=[chain(4)]).legs[0].on_sl.leg.on_sl.leg.name == "L1>SL>SL"
    with pytest.raises(SpecError, match="at most 5 legs deep"):
        spec(legs=[chain(5)])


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


def test_an_overall_target_in_percent_of_the_premiums(store):
    """MTM % = the legs' entry premiums x % x the lot: CE 200 + PE 200 at 2% with a lot of 65 is ₹520."""
    result = engine.run(store, spec(start="2025-09-09", end="2025-09-09", overall_target=2, overall_target_kind="pct"))
    trade = result["trades"][0]
    premiums = sum(leg["entry"] for leg in trade["legs"])
    level = premiums * 0.02 * 65
    assert trade["exit_reason"] == "Overall target"
    assert level <= trade["pnl"] < level + 300               # out on the minute it got there
    with pytest.raises(SpecError, match="rupees \(points\) or a %"):
        spec(overall_target=2, overall_target_kind="lots")
