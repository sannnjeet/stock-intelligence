"""The expiry check: estimated expiry days against the days the history rolled.

What must hold: a roll is seen where the next morning's ATM straddle jumps
(the history moved to the next expiry), and an estimate a day off - as MCX
crude oil's 19th-based one was in September 2026 - shows as both an
estimated day with no roll and a roll on a day not estimated.
"""

from __future__ import annotations

from datetime import date

from backend.market_data.expiry_check import check
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, spot_path


def test_a_correct_estimate_agrees(tmp_path):
    store = HistoryStore(tmp_path / "n.db")
    expiry, next_expiry = date(2025, 9, 16), date(2025, 9, 23)
    for day in (date(2025, 9, 12), date(2025, 9, 15), expiry):
        add_option_day(store, "NIFTY", day, expiry, spot_path(25000, 25000, wiggle=0))
    add_option_day(store, "NIFTY", date(2025, 9, 17), next_expiry, spot_path(25000, 25000, wiggle=0))
    found = check(store, "NIFTY", "WEEK")
    assert (found["estimated"], found["rolled"], found["agree"], found["differ"]) == (1, 1, 1, [])


def crude_september(tmp_path):
    store = HistoryStore(tmp_path / "c.db")
    # September 2026: crude options expired on Thursday the 17th (futures on Monday the 21st).
    real, october = date(2026, 9, 17), date(2026, 10, 15)
    for day in (date(2026, 9, 15), date(2026, 9, 16), real):
        add_option_day(store, "CRUDEOIL", day, real, spot_path(6000, 6000, wiggle=0), flag="MONTH")
    add_option_day(store, "CRUDEOIL", date(2026, 9, 18), october, spot_path(6000, 6000, wiggle=0), flag="MONTH")
    return store


def test_mcx_crudes_calendar_matches_its_roll(tmp_path):
    found = check(crude_september(tmp_path), "CRUDEOIL", "MONTH")
    assert (found["estimated"], found["rolled"], found["differ"]) == (1, 1, [])


def nifty_april_2025(tmp_path):
    """NIFTY's monthly history in April 2025 rolled on Wednesday the 30th (Thursday 1 May was a
    holiday), not on the month's last Thursday, the 24th."""
    store = HistoryStore(tmp_path / "m.db")
    held, may = date(2025, 4, 30), date(2025, 5, 29)
    for day in (date(2025, 4, 23), date(2025, 4, 24), date(2025, 4, 25), date(2025, 4, 28), date(2025, 4, 29), held):
        add_option_day(store, "NIFTY", day, held, spot_path(24000, 24000, wiggle=0), flag="MONTH")
    add_option_day(store, "NIFTY", date(2025, 5, 2), may, spot_path(24000, 24000, wiggle=0), flag="MONTH")
    return store, held


def test_a_roll_off_the_estimate_shows_both_ways(tmp_path):
    store, held = nifty_april_2025(tmp_path)
    found = check(store, "NIFTY", "MONTH")
    assert [(d["day"], d["estimated"], d["rolled"]) for d in found["differ"]] == [
        ("2025-04-24", True, False), ("2025-04-30", False, True)]
    assert found["differ"][1]["ratio"] > 5


def test_backtests_follow_the_roll_the_history_shows(tmp_path):
    from backend.backtest import engine

    store, held = nifty_april_2025(tmp_path)
    assert engine._expiry("NIFTY", "MONTH", date(2025, 4, 24)) == date(2025, 4, 24)    # the rule alone
    # With the history's own expiry days: the 24th is 4 trading days before the 30th.
    calendar = engine.StoredCalendar({date(2025, 4, d) for d in (23, 24, 25, 28, 29, 30)} | {date(2025, 5, 2)},
                                     store=store, underlying="NIFTY")
    assert engine._expiry("NIFTY", "MONTH", date(2025, 4, 24), calendar) == held
    assert engine.days_to_expiry(date(2025, 4, 24), held, calendar) == 4
    # After the last stored day, the rule.
    assert engine._expiry("NIFTY", "MONTH", date(2025, 5, 5), calendar) == date(2025, 5, 29)
