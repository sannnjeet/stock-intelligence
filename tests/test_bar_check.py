"""run.py --bars: the stored option minutes, for comparing with another backtester.

What must hold: minutes with no high or low beyond their open and close
count as having no wick, ones with a spike do, missing highs are counted on
their own; one strike's minutes are found whichever offset held them.
"""

from __future__ import annotations

from datetime import date, time

from backend.market_data.bar_check import minute_bars, parse_strike, wick_summary
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_option_day, spot_path

DAY, EXPIRY = date(2025, 9, 15), date(2025, 9, 16)


def test_wicks_per_year(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    add_option_day(store, "NIFTY", DAY, EXPIRY, spot_path(25000, 25000, minutes=10, wiggle=0))
    assert wick_summary(store, "NIFTY", "WEEK")[0]["wick_pct"] == 0.0        # open = high = low = close
    # Give every ATM call minute a spike 5% above its close.
    stored = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=DAY.isoformat())
    for kind in ("CE", "PE"):
        series = stored[(0, kind)]
        series["high"] = [c * 1.05 for c in series["close"]] if kind == "CE" else [None] * len(series["close"])
        store.put_option_series(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=0, option_type=kind,
                                interval="1m", series=series)
    year = wick_summary(store, "NIFTY", "WEEK")[0]
    assert (year["year"], year["minutes"], year["wick_pct"], year["no_high_low_pct"]) == ("2025", 20, 100.0, 50.0)


def test_the_atm_at_half_way_rounds_down_as_stockmock():
    from backend.backtest.engine import _atm

    assert (_atm(17375.0, 50), _atm(17375.01, 50), _atm(17374.99, 50), _atm(16725.0, 50)) == (17350, 17400, 17350, 16700)


def test_one_strikes_minutes(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    add_option_day(store, "NIFTY", DAY, EXPIRY, spot_path(25000, 25000, minutes=30, wiggle=0))
    rows = minute_bars(store, "NIFTY", "WEEK", DAY, 25000.0, "CE", time(9, 20), time(9, 24))
    assert [r["time"] for r in rows] == ["09:20", "09:21", "09:22", "09:23", "09:24"]
    assert rows[0]["offset"] == 0 and rows[0]["close"] > 0 and rows[0]["index"] is None
    assert parse_strike("25800ce") == (25800.0, "CE")
