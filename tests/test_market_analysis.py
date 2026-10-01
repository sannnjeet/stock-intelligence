"""The Market tab's Analysis view.

What must hold:

* the indicators are the textbook ones (RSI, moving averages, realised
  volatility) and each figure is computed from the stored closes only;
* the VIX table groups every session by that day's VIX and reports what
  NIFTY did next - nothing forward-looking leaks in;
* an expiry day is used only when its stored prices are the expiring
  contract, the straddle is followed by strike (not "ATM") through the day,
  and the rest are counted as skipped rather than mixed in;
* sectors are medians of their stocks over 1, 5 and 20 stored sessions.
"""

from __future__ import annotations

import math
from datetime import date, time, timedelta

import pytest

from backend.analysis import expiry, indices, sectors
from backend.api.routes import market_analysis
from backend.api.state import set_state
from backend.database.repositories.market import DailyQuoteRepository
from backend.database.repositories.securities import SecurityRepository
from backend.market_data.history_store import HistoryStore
from backend.utils.timeutils import now_utc
from tests.history_fixtures import add_daily, add_option_day, build_daily, option_price, spot_path, weekdays
from tests.test_api_market import StubProvider, make_client


@pytest.fixture(autouse=True)
def _fresh_cache():
    market_analysis._CACHE.clear()
    yield
    market_analysis._CACHE.clear()


def daily(closes, start=date(2025, 1, 6), opens=None, highs=None, lows=None):
    days = weekdays(start, len(closes))
    return indices.Daily(
        dates=[d.isoformat() for d in days],
        open=opens or list(closes), high=highs or list(closes), low=lows or list(closes), close=list(closes),
    )


# --------------------------------------------------------------------------- #
# indicators
# --------------------------------------------------------------------------- #

def test_rsi_is_wilders():
    assert indices.rsi([float(i) for i in range(1, 40)]) == 100.0
    assert indices.rsi([float(i) for i in range(40, 1, -1)]) == pytest.approx(0.0)
    assert indices.rsi([100.0, 101.0] * 30) == pytest.approx(50.0, abs=2.0)
    assert indices.rsi([1.0, 2.0]) is None  # needs 15 closes


def test_moving_averages_and_volatility():
    values = [float(i) for i in range(1, 11)]
    assert indices.sma(values, 4) == 8.5
    assert indices.rolling_sma(values, 4)[:4] == [None, None, None, 2.5]
    assert indices.rolling_sma(values, 4)[-1] == indices.sma(values, 4)
    flat = [100.0 * (1.01 if i % 2 else 1.0) for i in range(30)]
    vol = indices.realised_vol(flat, 20)
    assert vol == pytest.approx(math.log(1.01) * math.sqrt(20 / 19) * math.sqrt(252) * 100, rel=1e-6)


def test_snapshot_of_a_rising_index():
    closes = [10000 * 1.001 ** i for i in range(300)]
    snap = indices.snapshot(daily(closes), "NIFTY")
    assert snap["available"] and snap["trend"] == "up"
    assert snap["change_pct"]["1D"] == pytest.approx(0.1, abs=0.001)
    assert snap["change_pct"]["1Y"] == pytest.approx((1.001 ** 252 - 1) * 100, abs=0.01)
    assert snap["from_high_pct"] == 0 and snap["vs_sma_pct"]["200"] > snap["vs_sma_pct"]["50"] > 0
    assert snap["rsi14"] == 100.0
    falling = indices.snapshot(daily(list(reversed(closes))), "NIFTY")
    assert falling["trend"] == "down"
    assert indices.snapshot(daily([1.0]), "NIFTY") == {"symbol": "NIFTY", "name": "NIFTY 50", "available": False}


def test_vix_snapshot_has_percentiles_not_trend():
    snap = indices.snapshot(daily([12.0] * 260 + [20.0]), "INDIAVIX")
    assert snap["percentile_1y"] == 100 and snap["band"] == "20 to 25"
    assert "trend" not in snap


# --------------------------------------------------------------------------- #
# VIX regime, seasonality, gaps
# --------------------------------------------------------------------------- #

def test_vix_regime_reports_what_followed():
    nifty = daily([10000 * 1.001 ** i for i in range(100)])
    vix = daily([13.0] * 100)
    regime = indices.vix_regime(nifty, vix)
    band = next(b for b in regime["bands"] if b["band"] == "12 to 15")
    assert band["days"] == 95  # the last 5 sessions have no 5-session future yet
    assert band["next_5_sessions"]["average"] == pytest.approx((1.001 ** 5 - 1) * 100, abs=0.01)
    assert band["next_5_sessions"]["up_pct"] == 100
    assert band["next_21_sessions"]["average"] == pytest.approx((1.001 ** 21 - 1) * 100, abs=0.01)
    # A 2.1% move against VIX 13's implied 3.75% one-sigma move: inside every time.
    assert band["within_implied_pct"] == 100
    assert regime["current"]["band"] == "12 to 15"
    assert regime["current"]["implied_1m_move_pct"] == pytest.approx(13 * math.sqrt(21 / 252), abs=0.01)
    assert all(b["days"] == 0 for b in regime["bands"] if b["band"] != "12 to 15")


def test_weekday_and_month_seasonality():
    days = weekdays(date(2024, 1, 1), 300)
    closes, level = [], 1000.0
    for day in days:
        level *= 1.01 if day.weekday() == 0 else 1.0  # only Mondays move
        closes.append(level)
    series = indices.Daily([d.isoformat() for d in days], closes, closes, closes, closes)
    result = indices.seasonality(series)
    monday = result["weekdays"][0]
    assert monday["label"] == "Monday" and monday["average_pct"] == pytest.approx(1.0, abs=0.001)
    assert monday["up_pct"] == 100 and result["weekdays"][2]["average_pct"] == 0
    # 300 weekdays from Jan 2024 end in Feb 2025: Feb is unfinished, so Jan 2025 is the last month.
    january = result["months"][0]
    assert january["count"] == 1


def test_gaps_and_whether_they_filled():
    closes = [100.0, 100.0, 100.0, 100.0]
    opens = [100.0, 101.0, 99.0, 100.2]
    highs = [100.0, 101.5, 100.5, 100.5]
    lows = [100.0, 99.8, 98.5, 100.0]
    result = indices.gaps(daily(closes, opens=opens, highs=highs, lows=lows))
    assert result["sessions"] == 3
    assert result["gap_up"] == {"days": 1, "share_pct": 33.3, "filled_pct": 100}
    assert result["gap_down"] == {"days": 1, "share_pct": 33.3, "filled_pct": 100}


def test_overview_without_history_says_how_to_get_it(tmp_path):
    result = indices.overview(HistoryStore(tmp_path / "empty.db"))
    assert not result["available"] and "--dhan-history" in result["note"]


def test_chart_has_averages_and_a_bounded_size(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    build_daily(store, sessions=1300)
    series = indices.load_daily(store, "NIFTY")
    year = indices.chart(series, "1Y")
    assert len(year["points"]) == 252 and year["points"][-1]["date"] == series.dates[-1]
    assert all(p["sma200"] is not None for p in year["points"])  # averaged over the earlier history too
    everything = indices.chart(series, "ALL")
    assert len(everything["points"]) <= 601 and everything["points"][-1]["date"] == series.dates[-1]
    assert everything["points"][0]["sma50"] is None


# --------------------------------------------------------------------------- #
# expiry days
# --------------------------------------------------------------------------- #

CALM = date(2025, 9, 9)      # Tuesday: NIFTY's weekly expiry since Sep 2025
RALLY = date(2025, 9, 23)    # Tuesday, a 300-point rally into expiry
NOT_EXPIRING = date(2025, 9, 16)  # Tuesday, but stored prices are next week's contract
MONDAY = date(2025, 9, 8)


@pytest.fixture
def expiry_store(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    days = weekdays(date(2025, 8, 1), 45)
    closes = [24800.0 + 10 * i for i in range(len(days))]
    opens = list(closes)
    index = {d: i for i, d in enumerate(days)}
    closes[index[RALLY]] = closes[index[RALLY] - 1] + 300
    add_daily(store, "NIFTY", days, closes, opens)
    for day, expires, (start, end) in (
        (MONDAY, CALM, (24900, 24920)),
        (CALM, CALM, (24910, 24930)),
        (NOT_EXPIRING, NOT_EXPIRING + timedelta(days=7), (24950, 24960)),
        (RALLY, RALLY, (24990, 25290)),
    ):
        add_option_day(store, "NIFTY", day, expires, spot_path(start, end), offsets=range(-10, 11))
    return store


def test_expiry_days_use_only_the_expiring_contract(expiry_store):
    result = expiry.analyse(expiry_store, "NIFTY")
    assert result["estimated_expiries"] == 3  # Monday 8 Sep is not one
    assert result["expiries"] == 2
    assert result["skipped"] == {"not the expiring contract": 1}
    assert [r["day"] for r in result["recent"]] == [RALLY.isoformat(), CALM.isoformat()]


def test_the_straddle_is_followed_by_strike(expiry_store):
    result = expiry.analyse(expiry_store, "NIFTY")
    rally = next(r for r in result["recent"] if r["day"] == RALLY.isoformat())
    spots = spot_path(24990, 25290)
    strike = round(spots[5] / 50) * 50  # 09:20 is minute 5
    assert rally["strike"] == strike
    expected_entry = option_price("CE", spots[5], strike, RALLY, time(9, 20), RALLY) + option_price("PE", spots[5], strike, RALLY, time(9, 20), RALLY)
    assert rally["entry"] == pytest.approx(expected_entry, abs=0.02)
    # 300 points later the index is far above the 09:20 strike: the seller lost.
    assert rally["exit"] == pytest.approx(spots[370] - strike, abs=15)
    assert rally["seller_points"] < 0 and rally["seller_points"] == pytest.approx(rally["entry"] - rally["exit"], abs=0.02)
    calm = next(r for r in result["recent"] if r["day"] == CALM.isoformat())
    assert calm["seller_points"] > 0
    assert result["straddle"]["seller_win_pct"] == 50
    assert result["straddle"]["worst"]["day"] == RALLY.isoformat()
    assert result["decay_curve"][0]["pct_of_entry"] == 100.0
    assert result["move"]["expiry_avg_abs_pct"] > result["move"]["other_avg_abs_pct"]


def test_an_expiry_moved_by_a_holiday_is_found(expiry_store):
    # Tue 30 Sep 2025 treated as a holiday the calendar does not know: no
    # prices that day, and the contract expired on Monday 29 Sep.
    monday = date(2025, 9, 29)
    add_option_day(expiry_store, "NIFTY", monday, monday, spot_path(25000, 25010), offsets=range(-10, 11))
    result = expiry.analyse(expiry_store, "NIFTY", today=date(2025, 10, 2))
    assert monday.isoformat() in [r["day"] for r in result["recent"]]
    assert result["expiries"] == 3


def test_the_current_week_is_not_counted_before_its_expiry(expiry_store):
    # Wednesday 1 Oct 2025, next expiry Tuesday 7 Oct: not an expiry day yet.
    wednesday = date(2025, 10, 1)
    add_option_day(expiry_store, "NIFTY", wednesday, date(2025, 10, 7), spot_path(25000, 25010))
    result = expiry.analyse(expiry_store, "NIFTY", today=wednesday)
    assert result["estimated_expiries"] == 3 and result["skipped"] == {"not the expiring contract": 1}


def test_no_option_history_says_so(tmp_path):
    result = expiry.analyse(HistoryStore(tmp_path / "none.db"), "SENSEX")
    assert not result["available"] and "--dhan-history" in result["note"]


# --------------------------------------------------------------------------- #
# sectors
# --------------------------------------------------------------------------- #

SESSIONS = weekdays(date(2026, 8, 3), 22)


@pytest.fixture
def sector_db(db, registry):
    registry.sync_to_database(db)
    securities = SecurityRepository(db)
    quotes = DailyQuoteRepository(db)
    made = now_utc().isoformat()
    banks = db.insert("sectors", {"sector": "Financial Services", "display_name": "Banks", "created_at": made})
    it = db.insert("sectors", {"sector": "Information Technology", "display_name": "IT", "created_at": made})
    stocks = []
    for n in range(4):
        stocks.append((securities.upsert_from_exchange(
            isin=f"INE10000{n}A01", nse_symbol=f"BANK{n}", company_name=f"Bank {n}", indices=["NIFTY500"],
            sector_id=banks)[0], 1.01))  # banks rise 1% a session
        stocks.append((securities.upsert_from_exchange(
            isin=f"INE20000{n}A01", nse_symbol=f"SOFT{n}", company_name=f"Soft {n}", indices=["NIFTY500"],
            sector_id=it)[0], 0.995))  # IT falls 0.5% a session
    for security_id, factor in stocks:
        price = 100.0
        for day in SESSIONS:
            previous, price = price, price * factor
            quotes.store(security_id=security_id, trading_date=day.isoformat(), prev_close=previous,
                         open=previous, high=max(previous, price), low=min(previous, price), close=price,
                         volume=1000, provider="nse_bhavcopy")
    return db


def test_sector_medians_over_1_5_and_20_sessions(sector_db):
    result = sectors.sector_performance(sector_db)
    assert result["available"] and result["as_of"] == SESSIONS[-1].isoformat()
    assert result["universe"] == "NIFTY 500 members"
    banks, it = result["sectors"][0], result["sectors"][1]
    assert banks["sector"] == "Banks" and banks["stocks"] == 4
    assert banks["1D"]["median_pct"] == pytest.approx(1.0, abs=0.01)
    assert banks["5D"]["median_pct"] == pytest.approx((1.01 ** 5 - 1) * 100, abs=0.01)
    assert banks["20D"]["median_pct"] == pytest.approx((1.01 ** 20 - 1) * 100, abs=0.01)
    assert it["1D"]["down"] == 4 and it["20D"]["median_pct"] < 0
    assert [p["available"] for p in result["periods"]] == [True, True, True]


def test_sectors_without_prices(db):
    assert not sectors.sector_performance(db)["available"]


# --------------------------------------------------------------------------- #
# the API
# --------------------------------------------------------------------------- #

@pytest.fixture
def client(sector_db, settings, calendar, registry, expiry_store, monkeypatch, tmp_path):
    build_daily(expiry_store, start=date(2023, 1, 2), sessions=600)
    monkeypatch.setattr(market_analysis, "history_store", lambda: expiry_store)
    with make_client(sector_db, settings, calendar, registry, provider=StubProvider("eod", delayed=True)) as made:
        yield made
    set_state(None)


def test_the_analysis_endpoints(client):
    overview = client.get("/api/analysis/indices").json()
    assert overview["available"] and [i["symbol"] for i in overview["indices"]] == list(indices.INDICES)
    assert overview["vix_regime"]["available"] and overview["seasonality"]["available"]

    chart = client.get("/api/analysis/chart", params={"symbol": "banknifty", "period": "6M"}).json()
    assert chart["symbol"] == "BANKNIFTY" and len(chart["points"]) == 126
    assert client.get("/api/analysis/chart", params={"symbol": "TCS"}).status_code == 400
    assert client.get("/api/analysis/chart", params={"period": "2W"}).status_code == 400

    study = client.get("/api/analysis/expiry", params={"underlying": "NIFTY"}).json()
    assert study["expiries"] == 2
    assert client.get("/api/analysis/expiry", params={"underlying": "FINNIFTY"}).status_code == 400

    sector_view = client.get("/api/analysis/sectors").json()
    assert sector_view["sectors"][0]["sector"] == "Banks"


def test_results_are_computed_once_per_change_of_the_data(client, expiry_store, monkeypatch):
    calls = []
    real = indices.overview
    monkeypatch.setattr(indices, "overview", lambda store: calls.append(1) or real(store))
    client.get("/api/analysis/indices")
    client.get("/api/analysis/indices")
    assert len(calls) == 1
    add_daily(expiry_store, "NIFTY", [date(2030, 1, 1)], [30000.0])
    client.get("/api/analysis/indices")
    assert len(calls) == 2
