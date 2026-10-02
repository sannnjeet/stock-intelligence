"""Backtests held over days: overnight (BTST / STBT) and positional.

What must hold:

* an overnight trade exits at the exit time of the next trading day, and a
  positional option trade at the exit time N trading days before its expiry
  - its P&L the stored prices of the same strikes then;
* options never cross an expiry: an expiry day carries nothing overnight, and
  an entry already past the exit day is left out;
* a position carried overnight is first checked at the open (or the set
  minutes after it), and a level crossed overnight fills at the price then -
  it never traded; Wait & Trade keeps waiting into the next day;
* a stock or ETF can be held N days, or months or years on its daily candles:
  in at the open of the period's Nth trading day, out at the close of its last,
  a period not over yet left out; the stop-loss is watched every day;
* crude futures are not held past the near contract's expiry;
* each trade has its % return on its capital, and the months and years add
  them up.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from backend.backtest import engine
from backend.backtest.baskets import strategy_spec
from backend.backtest.engine import Spec, SpecError
from backend.market_data.history_store import IST, HistoryStore
from tests.history_fixtures import add_daily, add_option_day, option_price, spot_path, weekdays

WED, THU, FRI, MON, TUE = (date(2025, 9, 10), date(2025, 9, 11), date(2025, 9, 12), date(2025, 9, 15),
                           date(2025, 9, 16))  # TUE: the NIFTY weekly expiry
FLAT = spot_path(25000, 25000, wiggle=0)


def minute_of(at: time) -> int:
    return (at.hour - 9) * 60 + at.minute - 15


def option_spec(**changes):
    base = {"underlying": "NIFTY", "series": "WEEK", "start": "2025-09-01", "end": "2025-09-30",
            "entry": "09:20", "exit": "15:15", "lot_size": 65,
            "legs": [{"side": "SELL", "option_type": "CE", "offset": 0}, {"side": "SELL", "option_type": "PE", "offset": 0}]}
    base.update(changes)
    return Spec.from_dict(base)


def week_store(tmp_path, tuesday=None):
    store = HistoryStore(tmp_path / "week.db")
    for day in (WED, THU, FRI, MON):
        add_option_day(store, "NIFTY", day, TUE, FLAT, offsets=range(-10, 11))
    add_option_day(store, "NIFTY", TUE, TUE, tuesday or spot_path(25000, 25300, wiggle=0), offsets=range(-10, 11))
    return store


def price(option_type, spots, strike, day, at):
    return option_price(option_type, spots[minute_of(at)], strike, day, at, TUE)


# --------------------------------------------------------------------------- #
# options
# --------------------------------------------------------------------------- #

def test_stbt_exits_the_next_day_and_not_on_an_expiry_day_when_switched_off(tmp_path):
    tuesday = spot_path(25000, 25300, wiggle=0)
    store = week_store(tmp_path, tuesday)
    result = engine.run(store, option_spec(trade_type="overnight", entry="15:15", exit="09:30", next_expiry=False))
    monday = next(t for t in result["trades"] if t["date"] == MON.isoformat())
    assert (monday["entry_time"], monday["exit_time"], monday["exit_date"], monday["sessions"]) == (
        "15:15", "09:30", TUE.isoformat(), 2)
    expected = sum(price(kind, FLAT, 25000, MON, time(15, 15)) - price(kind, tuesday, 25000, TUE, time(9, 30))
                   for kind in ("CE", "PE"))
    assert monday["pnl"] == pytest.approx(expected * 65, abs=0.05)
    assert monday["legs"][0]["exit_date"] == TUE.isoformat()
    # Tuesday is the expiry: its options expire before the next day.
    assert any("expiry day" in why for why in result["not_traded"])
    assert result["days_traded"] == 4 and result["trade_type"] == "overnight"
    assert "Overnight (BTST / STBT)" in result["note"]


def test_a_level_crossed_overnight_fills_at_the_next_check(tmp_path):
    tuesday = [25400.0] * 5 + [25500.0] * 370
    store = week_store(tmp_path, tuesday)
    legs = [{"side": "SELL", "option_type": "CE", "offset": 0, "sl": 30}]
    run = lambda **more: engine.run(store, option_spec(trade_type="overnight", entry="15:15", exit="15:15", legs=legs,  # noqa: E731
                                                       start="2025-09-15", end="2025-09-15", **more))
    leg = run()["trades"][0]["legs"][0]
    entry = price("CE", FLAT, 25000, MON, time(15, 15))
    # The stop-loss (entry + 30%) was passed overnight: out at Tuesday's first price, not at the level.
    assert (leg["reason"], leg["exit_time"], leg["exit_date"]) == ("Stop-loss", "09:15", TUE.isoformat())
    assert leg["exit"] == pytest.approx(price("CE", tuesday, 25000, TUE, time(9, 15)))
    assert leg["exit"] > entry * 1.3 + 50
    # First checked 5 minutes after the open (a delayed restart): out at 09:20's price.
    later = run(next_day_check=5)["trades"][0]["legs"][0]
    assert (later["exit_time"], later["exit"]) == ("09:20", pytest.approx(price("CE", tuesday, 25000, TUE, time(9, 20))))


def test_positional_options_exit_days_before_expiry(tmp_path):
    tuesday = spot_path(25000, 25300, wiggle=0)
    store = week_store(tmp_path, tuesday)
    to_expiry = engine.run(store, option_spec(trade_type="positional", exit_dte=0, day_mode="dte", dte=[4]))
    trade = to_expiry["trades"][0]
    assert (trade["date"], trade["exit_date"], trade["sessions"]) == (WED.isoformat(), TUE.isoformat(), 5)
    expected = sum(price(kind, FLAT, 25000, WED, time(9, 20)) - price(kind, tuesday, 25000, TUE, time(15, 15))
                   for kind in ("CE", "PE"))
    assert trade["pnl"] == pytest.approx(expected * 65, abs=0.05)
    assert "Positional: out at 15:15 on the expiry day" in to_expiry["note"]
    # Two days before expiry: out on Friday.
    two = engine.run(store, option_spec(trade_type="positional", exit_dte=2, day_mode="dte", dte=[4]))["trades"][0]
    assert two["exit_date"] == FRI.isoformat()
    # An entry one day before expiry is already past an exit two days before it.
    late = engine.run(store, option_spec(trade_type="positional", exit_dte=2, day_mode="dte", dte=[1]))
    assert late["days_traded"] == 0 and any("past the exit day" in why for why in late["not_traded"])
    # Entering on the exit day itself is a trade of that day.
    same = engine.run(store, option_spec(trade_type="positional", exit_dte=0, day_mode="dte", dte=[0, 4]))
    expiry_day = next(t for t in same["trades"] if t["date"] == TUE.isoformat())
    assert expiry_day["exit_date"] == TUE.isoformat() and expiry_day["sessions"] == 1


NEXT_TUE = date(2025, 9, 23)
NEXT_WED = date(2025, 9, 17)


def next_week_store(tmp_path, *, with_next=True):
    """Tuesday the 16th is an expiry: the history has its expiring options, the
    download its next expiry's (the 23rd); Wednesday's history is the 23rd's."""
    store = HistoryStore(tmp_path / "next.db")
    add_option_day(store, "NIFTY", TUE, TUE, FLAT, offsets=range(-10, 11))
    add_option_day(store, "NIFTY", NEXT_WED, NEXT_TUE, spot_path(25000, 25200, wiggle=0), offsets=range(-10, 11))
    if with_next:
        add_option_day(store, "NIFTY", TUE, NEXT_TUE, FLAT, offsets=range(-10, 11), code=2)
    return store


def test_stbt_on_an_expiry_day_is_in_the_next_expiry(tmp_path):
    store = next_week_store(tmp_path)
    wednesday = spot_path(25000, 25200, wiggle=0)
    result = engine.run(store, option_spec(trade_type="overnight", entry="15:15", exit="09:30",
                                           start="2025-09-16", end="2025-09-16"))
    trade = result["trades"][0]
    assert (trade["date"], trade["exit_date"], trade["expiry"]) == (TUE.isoformat(), NEXT_WED.isoformat(), NEXT_TUE.isoformat())
    entry = sum(option_price(kind, 25000.0, 25000, TUE, time(15, 15), NEXT_TUE) for kind in ("CE", "PE"))
    out = sum(option_price(kind, wednesday[minute_of(time(9, 30))], 25000, NEXT_WED, time(9, 30), NEXT_TUE)
              for kind in ("CE", "PE"))
    assert trade["pnl"] == pytest.approx((entry - out) * 65, abs=0.05)
    assert entry > 150      # the next week's straddle, not the expiring one (worth little by 15:15)
    assert "next expiry" in result["note"]
    # Positional from the expiry day: out 4 trading days before the next expiry - Wednesday.
    positional = engine.run(store, option_spec(trade_type="positional", exit_dte=4, day_mode="dte", dte=[0],
                                               start="2025-09-16", end="2025-09-16"))["trades"][0]
    assert (positional["exit_date"], positional["expiry"]) == (NEXT_WED.isoformat(), NEXT_TUE.isoformat())


def test_an_expiry_day_without_the_next_expirys_prices_says_so(tmp_path):
    store = next_week_store(tmp_path, with_next=False)
    result = engine.run(store, option_spec(trade_type="overnight", entry="15:15", exit="09:30",
                                           start="2025-09-16", end="2025-09-16"))
    assert result["days_traded"] == 0 and result["not_traded"] == {engine.NO_NEXT_EXPIRY: 1}
    off = engine.run(store, option_spec(trade_type="overnight", entry="15:15", exit="09:30", next_expiry=False,
                                        start="2025-09-16", end="2025-09-16"))
    assert any("off in Settings" in why for why in off["not_traded"])


# --------------------------------------------------------------------------- #
# stocks and ETFs
# --------------------------------------------------------------------------- #

def etf_minutes(store, day, closes, opens=None):
    start = datetime.combine(day, time(9, 15), tzinfo=IST)
    opens = opens or closes
    store.put_candles("NSE:NIFTYBEES", "1m", {
        "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(len(closes))],
        "open": opens, "high": [max(o, c) for o, c in zip(opens, closes)],
        "low": [min(o, c) for o, c in zip(opens, closes)], "close": closes, "volume": [1] * len(closes)})


def equity_spec(**changes):
    return Spec.from_dict({"instrument": "equity", "underlying": "NIFTYBEES", "start": "2025-09-01", "end": "2025-09-30",
                           "entry": "15:15", "exit": "09:30", "lot_size": 10, "trade_type": "overnight",
                           "legs": [{"side": "BUY", "option_type": "CE"}], **changes})


def test_btst_on_an_etf(tmp_path):
    store = HistoryStore(tmp_path / "etf.db")
    etf_minutes(store, MON, [100.0] * 375)
    etf_minutes(store, TUE, [102.0] * 10 + [102.5] * 365)
    result = engine.run(store, equity_spec())
    trade = result["trades"][0]
    assert (trade["date"], trade["exit_date"], trade["exit_time"]) == (MON.isoformat(), TUE.isoformat(), "09:30")
    assert trade["pnl"] == pytest.approx(25.0) and trade["return_pct"] == pytest.approx(2.5)
    # Tuesday has no next day stored yet.
    assert result["not_traded"] == {"the holding period is not over yet": 1}
    assert result["by_month"][0]["pct"] == pytest.approx(2.5) and result["returns_added_pct"] == pytest.approx(2.5)


def test_an_overnight_gap_through_the_stop_loss_fills_at_the_open(tmp_path):
    store = HistoryStore(tmp_path / "etf.db")
    etf_minutes(store, MON, [100.0] * 375)
    etf_minutes(store, TUE, [97.0] * 5 + [98.0] * 370)
    stop = [{"side": "BUY", "option_type": "CE", "sl": 1}]
    leg = engine.run(store, equity_spec(legs=stop, end="2025-09-15"))["trades"][0]["legs"][0]
    assert (leg["reason"], leg["exit"], leg["exit_time"]) == ("Stop-loss", 97.0, "09:15")     # not the level, 99
    delayed = engine.run(store, equity_spec(legs=stop, end="2025-09-15", next_day_check=5))["trades"][0]["legs"][0]
    assert (delayed["exit"], delayed["exit_time"]) == (98.0, "09:20")


def test_wait_and_trade_keeps_waiting_into_the_next_day(tmp_path):
    store = HistoryStore(tmp_path / "etf.db")
    etf_minutes(store, MON, [100.0] * 375)
    etf_minutes(store, TUE, [100.0] * 45 + [101.5] * 330)            # +1.5% from 10:00
    wait = [{"side": "BUY", "option_type": "CE", "wait": 1, "wait_dir": "up"}]
    trade = engine.run(store, equity_spec(legs=wait, end="2025-09-15", exit="15:15"))["trades"][0]
    leg = trade["legs"][0]
    assert (leg["entry"], leg["entry_time"], leg["entry_date"]) == (101.0, "10:00", TUE.isoformat())
    assert leg["exit"] == 101.5 and trade["pnl"] == pytest.approx(5.0)


def test_an_etf_held_for_days(tmp_path):
    store = HistoryStore(tmp_path / "etf.db")
    for day, level in ((MON, 100.0), (TUE, 101.0), (WED + timedelta(days=7), 103.0)):
        etf_minutes(store, day, [level] * 375)
    result = engine.run(store, equity_spec(trade_type="positional", hold=2, entry="09:20", exit="15:15"))
    trade = result["trades"][0]
    assert (trade["date"], trade["exit_date"], trade["pnl"]) == (MON.isoformat(), "2025-09-17", pytest.approx(30.0))
    assert result["not_traded"] == {"the holding period is not over yet": 2}
    assert "2 trading days later" in result["holding"]


def daily(tmp_path, days, closes, opens=None, lows=None):
    store = HistoryStore(tmp_path / "daily.db")
    add_daily(store, "NSE:NIFTYBEES", days, closes, opens, None, lows)
    return store


def test_an_etf_held_month_by_month_from_daily_candles(tmp_path):
    days = [d for d in weekdays(date(2024, 1, 1), 90) if d <= date(2024, 4, 30)]
    closes = [100.0 + i for i in range(len(days))]
    opens = [c - 0.5 for c in closes]
    store = daily(tmp_path, days, closes, opens)
    spec = equity_spec(trade_type="positional", hold_unit="month", hold=1, start="2024-01-01", end="2024-12-31",
                       entry="10:00", exit="14:00")
    assert (spec.entry, spec.exit) == (time(9, 15), time(15, 30))       # the open and the close
    result = engine.run(store, spec)
    assert [t["date"] for t in reversed(result["trades"])] == ["2024-01-01", "2024-02-01", "2024-03-01"]
    assert result["not_traded"] == {"the holding period is not over yet": 1}     # April
    assert result["days_in_range"] == 4
    january = result["trades"][-1]
    last_jan = max(i for i, d in enumerate(days) if d.month == 1)
    assert january["exit_date"] == days[last_jan].isoformat() and january["exit_time"] == "15:30"
    assert january["pnl"] == pytest.approx((closes[last_jan] - opens[0]) * 10)
    assert january["return_pct"] == pytest.approx((closes[last_jan] - opens[0]) / opens[0] * 100, abs=0.01)
    assert [m["key"] for m in result["by_month"]] == ["2024-01", "2024-02", "2024-03"]
    # The 3rd trading day, held two months.
    two = engine.run(store, equity_spec(trade_type="positional", hold_unit="month", hold=2, period_day=3,
                                        start="2024-01-01", end="2024-12-31"))
    assert [(t["date"], t["exit_date"][:7]) for t in reversed(two["trades"])] == [("2024-01-03", "2024-02"),
                                                                                  ("2024-02-05", "2024-03")]


def test_a_monthly_hold_watches_its_stop_loss_every_day(tmp_path):
    days = [d for d in weekdays(date(2024, 1, 1), 60) if d <= date(2024, 2, 29)]
    closes = [100.0] * len(days)
    opens = list(closes)
    lows = list(closes)
    lows[5] = 97.0                       # touches -3% on the 6th day
    opens[12], closes[12], lows[12] = 90.0, 90.0, 90.0   # February opens far below
    store = daily(tmp_path, days, closes, opens, lows)
    result = engine.run(store, equity_spec(trade_type="positional", hold_unit="month", start="2024-01-01", end="2024-12-31",
                                           legs=[{"side": "BUY", "option_type": "CE", "sl": 2}]))
    leg = result["trades"][0]["legs"][0]
    assert (leg["reason"], leg["exit"], leg["exit_date"]) == ("Stop-loss", 98.0, days[5].isoformat())


def test_an_etf_held_year_by_year(tmp_path):
    days = [d for d in weekdays(date(2021, 1, 1), 700) if d <= date(2023, 6, 30)]
    closes = [100.0 + i * 0.1 for i in range(len(days))]
    store = daily(tmp_path, days, closes)
    result = engine.run(store, equity_spec(trade_type="positional", hold_unit="year", start="2021-01-01",
                                           end="2023-12-31"))
    assert [t["date"][:4] for t in reversed(result["trades"])] == ["2021", "2022"]
    assert [y["key"] for y in result["by_year"]] == ["2021", "2022"] and result["by_year"][0]["pct"] > 0
    assert result["not_traded"] == {"the holding period is not over yet": 1}


# --------------------------------------------------------------------------- #
# futures, settings and checks
# --------------------------------------------------------------------------- #

def test_crude_futures_are_not_held_past_the_contract(tmp_path):
    store = HistoryStore(tmp_path / "fut.db")
    expiry = engine._expiry("CRUDEOIL", "MONTH", date(2025, 9, 1))
    for offset, level in ((-1, 6000.0), (0, 6010.0), (1, 6020.0)):
        day = expiry + timedelta(days=offset)
        start = datetime.combine(day, time(9, 0), tzinfo=IST)
        store.put_candles("MCX:CRUDEOIL", "1m", {
            "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(870)],
            "open": [level] * 870, "high": [level] * 870, "low": [level] * 870, "close": [level] * 870,
            "volume": [1] * 870})
    result = engine.run(store, Spec.from_dict({
        "instrument": "future", "underlying": "CRUDEOIL", "start": "2025-09-01", "end": "2025-09-30",
        "entry": "18:00", "exit": "10:00", "lot_size": 100, "trade_type": "overnight",
        "legs": [{"side": "BUY", "option_type": "CE"}]}))
    assert [t["date"] for t in result["trades"]] == [(expiry - timedelta(days=1)).isoformat()]
    assert result["trades"][0]["pnl"] == pytest.approx(1000.0)
    assert result["not_traded"] == {"the contract expires before the exit day": 1, "the holding period is not over yet": 1}


def test_the_strategy_and_settings_carry_the_holding():
    strategy = {"id": "s1", "underlying": "NIFTY", "series": "WEEK", "entry": "15:15", "exit": "09:30",
                "legs": [{"side": "SELL", "option_type": "CE"}], "trade_type": "positional", "exit_dte": 1}
    settings = {"lots": {"NIFTY": {"mode": "fixed", "fixed": 65}}, "slippage_pct": 0.5, "next_day_check": 2,
                "next_expiry": False}
    spec = Spec.from_dict(strategy_spec(strategy, settings, start="2025-01-01", end="2025-06-30"))
    assert (spec.trade_type, spec.exit_dte, spec.next_day_check, spec.next_expiry) == ("positional", 1, 2, False)
    etf = Spec.from_dict(strategy_spec({**strategy, "underlying": "GOLDBEES", "quantity": 5, "trade_type": "positional",
                                        "hold_unit": "year", "hold": 2, "period_day": 3}, settings, kind="etf",
                                       start="2015-01-01", end="2025-06-30"))
    assert (etf.hold_unit, etf.hold, etf.period_day, etf.by_day, etf.next_day_check) == ("year", 2, 3, True, 0)


@pytest.mark.parametrize(("changes", "words"), [
    ({"trade_type": "swing"}, "the trade type is"),
    ({"trade_type": "positional", "exit_dte": 31}, "0 to 30"),
    ({"trade_type": "overnight", "next_day_check": 200}, "0 to 120"),
])
def test_bad_holdings_are_refused(changes, words):
    with pytest.raises(SpecError, match=words):
        option_spec(**changes)


def test_bad_equity_holdings_are_refused():
    with pytest.raises(SpecError, match="1 to 24"):
        equity_spec(trade_type="positional", hold_unit="month", hold=30)
    with pytest.raises(SpecError, match="days, months or years"):
        equity_spec(trade_type="positional", hold_unit="week")
    with pytest.raises(SpecError, match="needs minutes"):
        equity_spec(trade_type="positional", hold_unit="year", breakout={"start": "09:15", "end": "09:30"})
    # An overnight breakout's range may end after the exit time (the exit is the next day).
    assert equity_spec(breakout={"start": "09:15", "end": "11:00"}).breakout is not None
