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


def test_an_estimate_a_day_off_shows_both_ways(tmp_path):
    store = HistoryStore(tmp_path / "c.db")
    # September 2026: crude options really expired on Thursday the 17th (futures on Monday the 21st);
    # the 19th-based estimate says Wednesday the 16th.
    real, october = date(2026, 9, 17), date(2026, 10, 15)
    for day in (date(2026, 9, 15), date(2026, 9, 16), real):
        add_option_day(store, "CRUDEOIL", day, real, spot_path(6000, 6000, wiggle=0), flag="MONTH")
    add_option_day(store, "CRUDEOIL", date(2026, 9, 18), october, spot_path(6000, 6000, wiggle=0), flag="MONTH")
    found = check(store, "CRUDEOIL", "MONTH")
    assert [(d["day"], d["estimated"], d["rolled"]) for d in found["differ"]] == [
        ("2026-09-16", True, False), ("2026-09-17", False, True)]
    assert found["differ"][1]["ratio"] > 2
