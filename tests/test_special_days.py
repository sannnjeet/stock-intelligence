"""Special sessions, halts and holes in the prices.

What must hold:

* weekend sessions (Budget days, disaster-recovery drills, 20 Jan 2024),
  Muhurat sessions and the 24 Feb 2021 NSE halt are left out of backtests by
  default - each listed with why - and traded when Settings includes them;
* the halt was NSE's: SENSEX (BSE) traded that day;
* left out, a weekend session is not a trading day to expiry either;
* an index options day with 45+ minutes of the session without prices is
  left out too (a halt not on the list, or a gap in the data).
"""

from __future__ import annotations

from datetime import date, timedelta

from backend.backtest import engine, special_days
from backend.backtest.engine import Spec
from backend.backtest.special_days import GAP, HALT, SPECIAL, why_special
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_daily, add_option_day, spot_path

FRI, SAT, THU = date(2024, 1, 19), date(2024, 1, 20), date(2024, 1, 25)   # THU: that week's expiry


def option_spec(**changes):
    base = {"underlying": "NIFTY", "series": "WEEK", "start": "2024-01-01", "end": "2024-12-31",
            "entry": "09:20", "exit": "15:15", "lot_size": 50,
            "legs": [{"side": "SELL", "option_type": "CE", "offset": 0}, {"side": "SELL", "option_type": "PE", "offset": 0}]}
    base.update(changes)
    return Spec.from_dict(base)


def test_the_list():
    assert why_special(date(2024, 3, 2), "NSE")[0] == SPECIAL
    assert why_special(date(2021, 2, 24), "NSE") == (HALT, special_days.SPECIAL_DAYS["2021-02-24"][1])
    assert why_special(date(2021, 2, 24), "BSE") is None                 # BSE traded through it
    assert why_special(date(2023, 11, 12), "NSE")[1].startswith("Diwali Muhurat")
    assert why_special(date(2026, 3, 7), "NSE") == (SPECIAL, "Saturday session")   # any weekend session
    assert why_special(date(2025, 9, 10), "NSE") is None


def week_store(tmp_path):
    store = HistoryStore(tmp_path / "w.db")
    # The index traded every weekday but Monday the 22nd (a holiday) - and Saturday the 20th.
    days = [d for d in (FRI + timedelta(days=i) for i in range(-4, 7)) if d.weekday() < 5 and d != date(2024, 1, 22)]
    days = sorted(days + [SAT])
    add_daily(store, "NIFTY", days, [21500.0] * len(days))
    for day in (FRI, SAT):
        add_option_day(store, "NIFTY", day, THU, spot_path(21500, 21500, wiggle=0), offsets=range(-10, 11))
    return store


def test_a_weekend_session_is_left_out_unless_included(tmp_path):
    store = week_store(tmp_path)
    regular = engine.run(store, option_spec(day_mode="dte", dte=[0, 1, 2, 3, 4, 5]))
    assert [t["date"] for t in regular["trades"]] == [FRI.isoformat()]
    assert regular["filtered_out"] == {SPECIAL: 1}
    assert regular["left_out_days"] == [{"date": SAT.isoformat(), "why": special_days.SPECIAL_DAYS["2024-01-20"][1]}]
    everything = engine.run(store, option_spec(day_mode="dte", dte=[0, 1, 2, 3, 4, 5], regular_days=False))
    assert sorted(t["date"] for t in everything["trades"]) == [FRI.isoformat(), SAT.isoformat()]
    assert everything["left_out_days"] == []


def test_left_out_a_weekend_session_is_not_a_day_to_expiry(tmp_path):
    store = week_store(tmp_path)
    # Friday to Thursday's expiry: Tuesday, Wednesday, Thursday - 3 (Monday was a holiday) ...
    assert [t["date"] for t in engine.run(store, option_spec(day_mode="dte", dte=[3]))["trades"]] == [FRI.isoformat()]
    # ... or 4 with Saturday's session counted.
    counted = engine.run(store, option_spec(day_mode="dte", dte=[4], regular_days=False))
    assert [t["date"] for t in counted["trades"]] == [FRI.isoformat()]


def test_the_2021_halt_is_left_out_for_nifty(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    halt = date(2021, 2, 24)
    add_option_day(store, "NIFTY", halt, date(2021, 2, 25), spot_path(14800, 14800, wiggle=0), offsets=range(-10, 11))
    result = engine.run(store, option_spec(start="2021-02-01", end="2021-02-28"))
    assert result["days_traded"] == 0 and result["filtered_out"] == {HALT: 1}
    assert "halted 11:40-15:45" in result["left_out_days"][0]["why"]


def without_minutes(store, day, first, last):
    """Take minutes ``first``..``last`` (from 09:15) out of a stored day: trading stopped, then started again."""
    from datetime import datetime, time

    from backend.market_data.history_store import IST

    start = int(datetime.combine(day, time(9, 15), tzinfo=IST).timestamp())
    hole = range(start + first * 60, start + (last + 1) * 60)
    for (offset, kind), series in store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1,
                                                   day=day.isoformat()).items():
        keep = [i for i, ts in enumerate(series["timestamp"]) if ts not in hole]
        store.put_option_series(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=offset, option_type=kind,
                                interval="1m", series={k: [v[i] for i in keep] for k, v in series.items()})


def test_a_long_hole_in_the_prices_is_left_out(tmp_path):
    store = HistoryStore(tmp_path / "g.db")
    day, short = date(2025, 9, 10), date(2025, 9, 11)
    add_option_day(store, "NIFTY", day, date(2025, 9, 16), spot_path(25000, 25000, wiggle=0), offsets=range(-10, 11))
    without_minutes(store, day, 145, 344)            # nothing from 11:40 to 14:59
    # Prices that only end early are not a hole: 09:15 to 11:39 and nothing after.
    add_option_day(store, "NIFTY", short, date(2025, 9, 16), spot_path(25000, 25000, minutes=145, wiggle=0),
                   offsets=range(-10, 11))
    spec = dict(start="2025-09-01", end="2025-09-30", lot_size=65)
    result = engine.run(store, option_spec(**spec))
    assert [t["date"] for t in result["trades"]] == [short.isoformat()] and result["filtered_out"] == {GAP: 1}
    assert result["left_out_days"] == [{"date": "2025-09-10", "why": "no prices 11:40-15:00 (200 minutes)"}]
    assert engine.run(store, option_spec(regular_days=False, **spec))["days_traded"] == 2
