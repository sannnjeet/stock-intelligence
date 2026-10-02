"""ETF and stock investing views: a SIP replayed, and the months' and years' returns.

What must hold:

* a SIP buys whole units at the instalment day's close (the next trading day
  when the date is not one), keeps the rest as cash for the next one, and
  steps the amount up each year when asked;
* invested, value, profit, XIRR and the deepest fall below the money put in
  are right, and so is the same money put in at once;
* each month's and year's % change is close over the previous period's
  close, the first period from the first open, the running one marked;
* the dashboard's routes answer from the stored daily candles.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from backend.api.routes import backtest as route
from backend.backtest import investing
from backend.backtest.investing import Day, InvestingError, period_returns, sip, xirr
from backend.market_data.dhan_instruments import Instruments
from backend.market_data.history_store import HistoryStore
from tests.history_fixtures import add_daily, weekdays
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures


def days_of(prices: dict[date, float]) -> list[Day]:
    return [Day(d, p, p, p, p) for d, p in sorted(prices.items())]


def flat(start: date, sessions: int, level: float = 100.0) -> list[Day]:
    return days_of({d: level for d in weekdays(start, sessions)})


def test_xirr():
    assert xirr([(date(2024, 1, 1), -1000.0), (date(2024, 12, 31), 1100.0)]) == pytest.approx(0.1, abs=0.001)
    assert xirr([(date(2024, 1, 1), -1000.0), (date(2025, 1, 1), 900.0)]) == pytest.approx(-0.1, abs=0.001)
    assert xirr([(date(2024, 1, 1), 1000.0)]) is None


def test_a_flat_sip_makes_nothing():
    result = sip(flat(date(2024, 1, 1), 260), amount=1000, start=date(2024, 1, 1), end=date(2024, 12, 31))
    assert (result["instalments"], result["invested"], result["units"], result["value"]) == (12, 12000, 120, 12000)
    assert result["profit"] == 0 and result["xirr_pct"] == pytest.approx(0, abs=0.01) and result["worst"]["gap"] == 0
    assert [row["year"] for row in result["by_year"]] == [2024] and result["by_year"][0]["invested"] == 12000


def test_whole_units_and_the_cash_left_over():
    result = sip(flat(date(2024, 1, 1), 70, 300.0), amount=1000, start=date(2024, 1, 1), end=date(2024, 3, 31))
    bought = [p["units"] for p in result["purchases"]]
    assert bought == [3, 3, 4] and result["cash"] == 0 and result["units"] == 10   # 1000, 1100 (+100), 1200 (+200)


def test_a_date_that_is_not_a_trading_day_buys_on_the_next():
    result = sip(flat(date(2024, 6, 3), 30), amount=500, day_of_month=1, start=date(2024, 6, 1), end=date(2024, 7, 31))
    # 1 June 2024 is a Saturday: bought on Monday 3 June; 1 July is a Monday.
    assert [p["date"] for p in result["purchases"]] == ["2024-06-03", "2024-07-01"]


def test_a_yearly_step_up():
    result = sip(flat(date(2023, 1, 2), 520), amount=1000, step_up_pct=10, start=date(2023, 1, 1), end=date(2024, 12, 31))
    amounts = [p["amount"] for p in result["purchases"]]
    assert amounts == [1000.0] * 12 + [1100.0] * 12 and result["invested"] == 25200


def test_a_rising_price_against_the_same_money_at_once():
    prices = {d: 100.0 + i * 0.1 for i, d in enumerate(weekdays(date(2022, 1, 3), 780))}
    result = sip(days_of(prices), amount=10000, start=date(2022, 1, 1), end=date(2024, 12, 31))
    assert result["profit"] > 0 and result["xirr_pct"] > 0
    # All of it on the first day earns more on a steady rise.
    assert result["lump_sum"]["profit"] > result["profit"] and result["lump_sum"]["cagr_pct"] > 0


def test_the_deepest_fall_below_the_money_put_in():
    prices = {}
    for i, d in enumerate(weekdays(date(2024, 1, 1), 130)):
        prices[d] = 100.0 if i < 30 else 60.0 if i < 90 else 120.0
    result = sip(days_of(prices), amount=1000, start=date(2024, 1, 1), end=date(2024, 6, 30))
    worst = result["worst"]
    assert worst["gap"] < 0 and worst["pct"] < -20 and worst["date"].startswith("2024-02")
    assert result["profit"] > 0


def test_bad_sips_are_refused():
    days = flat(date(2024, 1, 1), 30)
    for kwargs, words in (({"amount": 50}, "₹100"), ({"amount": 1000, "frequency": "week"}, "monthly or yearly"),
                          ({"amount": 1000, "day_of_month": 31}, "1 to 28"),
                          ({"amount": 1000, "start": date(2030, 1, 1), "end": date(2030, 2, 1)}, "no prices")):
        with pytest.raises(InvestingError, match=words):
            sip(days, **{"start": date(2024, 1, 1), "end": date(2024, 2, 1), **kwargs})


def test_months_and_years_returns():
    prices = {}
    level = 100.0
    for d in weekdays(date(2023, 1, 2), 330):
        prices[d] = level
        level *= 1.001
    candles = [Day(d, p, p, p, p) for d, p in sorted(prices.items())]
    candles[0] = Day(candles[0].day, 95.0, 100.0, 95.0, 100.0)   # the first open
    result = period_returns(candles)
    first_year = result["years"][0]
    jan_close = max((d for d in prices if d.month == 1 and d.year == 2023))
    assert first_year["months"][0] == pytest.approx((prices[jan_close] / 95.0 - 1) * 100, abs=0.01)
    assert first_year["partial"][0] is True and first_year["partial"][1] is False
    feb_close = max((d for d in prices if d.month == 2 and d.year == 2023))
    assert first_year["months"][1] == pytest.approx((prices[feb_close] / prices[jan_close] - 1) * 100, abs=0.01)
    assert result["years"][-1]["year_partial"] is True and result["years"][-1]["partial"][candles[-1].day.month - 1]
    feb = result["by_month"][1]
    assert feb["count"] == 2 and feb["up"] == 2 and result["summary"]["months_up"] == result["summary"]["months"]


@pytest.fixture
def client(make_client, monkeypatch, tmp_path):  # noqa: F811
    store = HistoryStore(tmp_path / "history.db")
    days = weekdays(date(2023, 1, 2), 400)
    add_daily(store, "NSE:GOLDBEES", days, [50.0 + i * 0.05 for i in range(len(days))])

    async def listed():
        return Instruments(by_symbol={"GOLDBEES": 14428}, names={"GOLDBEES": "Nippon Gold BeES"}, etfs=["GOLDBEES"])

    monkeypatch.setattr(route, "history_store", lambda: store)
    monkeypatch.setattr(route, "instruments", listed)
    person = make_client()
    assert _signup(person, "ravi1").status_code == 303
    return person


def test_the_routes(client):
    returns = client.get("/api/backtest/returns", params={"symbol": "goldbees"}).json()
    assert returns["symbol"] == "GOLDBEES" and returns["name"] == "Nippon Gold BeES" and returns["source"] == "daily candles"
    assert [y["year"] for y in returns["years"]] == [2023, 2024]
    made = client.post("/api/backtest/sip", json={"symbol": "GOLDBEES", "amount": 5000, "frequency": "month", "day": 5,
                                                  "start": "2023-01-01", "end": "2024-06-30"}).json()
    assert made["instalments"] == 18 and made["profit"] > 0 and made["purchases"][0]["date"] == "2023-01-05"
    assert client.post("/api/backtest/sip", json={"symbol": "GOLDBEES", "amount": "x", "start": "2023-01-01",
                                                  "end": "2023-02-01"}).status_code == 400
    assert client.get("/api/backtest/returns", params={"symbol": "NOPE"}).status_code == 404
    assert client.get("/api/backtest/returns", params={"symbol": "bad symbol!"}).status_code == 400


def test_days_from_minutes_when_no_daily_candles(tmp_path):
    from datetime import datetime, time

    from backend.market_data.history_store import IST

    store = HistoryStore(tmp_path / "m.db")
    start = datetime.combine(date(2025, 9, 9), time(9, 15), tzinfo=IST)
    store.put_candles("NSE:XYZ", "1m", {"timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(3)],
                                        "open": [10.0, 11.0, 12.0], "high": [11.0, 13.0, 12.5], "low": [9.0, 10.5, 11.5],
                                        "close": [11.0, 12.0, 12.2], "volume": [1, 1, 1]})
    days, source = investing.daily_candles(store, "XYZ")
    assert source == "days built from the stored minutes"
    assert (days[0].open, days[0].high, days[0].low, days[0].close) == (10.0, 13.0, 9.0, 12.2)
