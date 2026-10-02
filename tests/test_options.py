"""The option chain's analysis and the historical simulator."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from backend.market_data.history_store import IST, HistoryStore
from backend.options.chain import analyse_chain, buildup, max_pain, parse_chain
from backend.options.simulator import chain_at, expiry_for, replay
from backend.options.strategy import Leg


# --------------------------------------------------------------------------- #
# the live chain's analysis
# --------------------------------------------------------------------------- #

def side(ltp, oi, prev_oi=None, prev_price=None, iv=14.0, volume=100):
    return {"last_price": ltp, "oi": oi, "previous_oi": prev_oi if prev_oi is not None else oi,
            "previous_close_price": prev_price if prev_price is not None else ltp,
            "implied_volatility": iv, "volume": volume, "greeks": {"delta": 0.5}}


def test_a_dhan_chain_is_parsed_and_read():
    answer = {"data": {"last_price": 22010.0, "oc": {
        "21900.000000": {"ce": side(150, 1000), "pe": side(40, 9000)},
        "22000.000000": {"ce": side(90, 5000, 4000, 80), "pe": side(80, 6000, 7000, 90)},
        "22100.000000": {"ce": side(45, 12000), "pe": side(130, 1500)},
    }}}
    spot, rows = parse_chain(answer)
    assert spot == 22010 and [r["strike"] for r in rows] == [21900, 22000, 22100]
    result = analyse_chain(spot, rows)
    assert result["atm_strike"] == 22000
    assert result["pcr_oi"] == round((9000 + 6000 + 1500) / (1000 + 5000 + 12000), 2)
    assert result["resistance"] == 22100 and result["support"] == 21900
    middle = rows[1]
    # Call: price up, OI up. Put: price down, OI down.
    assert middle["ce_buildup"] == "Long build-up" and middle["pe_buildup"] == "Long unwinding"


def test_max_pain_is_where_buyers_collect_least():
    rows = [
        {"strike": 100.0, "ce": {"oi": 0}, "pe": {"oi": 10}},
        {"strike": 110.0, "ce": {"oi": 10}, "pe": {"oi": 10}},
        {"strike": 120.0, "ce": {"oi": 10}, "pe": {"oi": 0}},
    ]
    assert max_pain(rows) == 110.0


def test_buildup_needs_both_changes():
    assert buildup({"change": 5, "oi_change": 0}) is None
    assert buildup({"change": -5, "oi_change": 100}) == "Short build-up"
    assert buildup({"change": 5, "oi_change": -100}) == "Short covering"


# --------------------------------------------------------------------------- #
# expiry estimates
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("underlying", "series", "day", "expected"),
    [
        ("NIFTY", "WEEK", date(2025, 8, 25), date(2025, 8, 28)),    # Thursday, before the change
        ("NIFTY", "WEEK", date(2025, 9, 3), date(2025, 9, 9)),      # Tuesday, after it
        ("NIFTY", "WEEK", date(2025, 9, 9), date(2025, 9, 9)),      # expiry day itself
        ("NIFTY", "MONTH", date(2025, 9, 10), date(2025, 9, 30)),   # last Tuesday of September 2025
        ("SENSEX", "WEEK", date(2025, 9, 1), date(2025, 9, 4)),     # Thursday since September 2025
    ],
)
def test_expiry_estimates(underlying, series, day, expected):
    assert expiry_for(underlying, series, day) == expected


# --------------------------------------------------------------------------- #
# the simulator, on a small stored day
# --------------------------------------------------------------------------- #

DAY = date(2025, 9, 8)  # a Monday; weekly expiry Tuesday 9 Sep


def _stamps(minutes):
    start = datetime.combine(DAY, time(9, 15), tzinfo=IST)
    return [int((start + timedelta(minutes=m)).timestamp()) for m in range(minutes)]


@pytest.fixture
def store(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    stamps = _stamps(4)
    spots = [22000, 22050, 22100, 22150]
    for offset in range(-2, 3):
        for option_type in ("CE", "PE"):
            # The ATM strike follows the spot: at minute 2 the market moves up a strike.
            strikes = [22000 + 50 * offset, 22000 + 50 * offset, 22050 + 50 * offset, 22050 + 50 * offset]
            if option_type == "CE":
                closes = [max(spots[i] - strikes[i], 0) + 60 for i in range(4)]
            else:
                closes = [max(strikes[i] - spots[i], 0) + 60 for i in range(4)]
            store.put_option_series(
                underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=offset,
                option_type=option_type, interval="1m",
                series={"timestamp": stamps, "close": closes, "open": closes, "high": closes, "low": closes,
                        "iv": [14.0] * 4, "oi": [1000] * 4, "volume": [10] * 4, "strike": strikes, "spot": spots},
            )
    return store


def test_the_chain_of_a_past_minute(store):
    chain = chain_at(store, underlying="NIFTY", series="WEEK", day=DAY, at=time(9, 16))
    assert chain["time"] == "09:16" and chain["spot"] == 22050
    assert chain["expiry"] == "2025-09-09" and chain["expiry_estimated"]
    assert [r["strike"] for r in chain["rows"]] == [21900, 21950, 22000, 22050, 22100]
    atm = next(r for r in chain["rows"] if r["strike"] == 22000)
    assert atm["ce"]["ltp"] == 50 + 60 and atm["pe"]["ltp"] == 60
    assert 1 < chain["days_to_expiry"] < 2


def test_a_strategy_replayed_through_the_day(store):
    leg = Leg("BUY", "CE", 22000, premium=60, lots=1)
    result = replay(store, underlying="NIFTY", series="WEEK", day=DAY, at=time(9, 15), legs=[leg], lot_size=65)
    assert [p["time"] for p in result["path"]] == ["09:15", "09:16", "09:17", "09:18"]
    # 22000 CE is found again after the ATM moves: 22150 spot -> 150 + 60.
    assert result["path"][-1]["pnl"] == (150 + 60 - 60) * 65
    assert result["best"] == result["close_pnl"] and result["worst"] == 0
    assert not result["carried"]


def test_a_day_with_no_stored_prices_says_so(store):
    with pytest.raises(LookupError):
        chain_at(store, underlying="NIFTY", series="WEEK", day=date(2025, 9, 1), at=time(10, 0))


def test_crude_oil_in_the_simulator(tmp_path, monkeypatch):
    """MCX crude: an evening minute's chain, its expiry by MCX's rule, and the API with 100 barrels a lot."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.routes import options as route
    from tests.history_fixtures import add_option_day, spot_path

    crude = HistoryStore(tmp_path / "crude.db")
    day = date(2026, 9, 14)
    add_option_day(crude, "CRUDEOIL", day, date(2026, 9, 17), spot_path(6000, 6040, minutes=870, wiggle=3),
                   offsets=range(-3, 4), iv=35.0, flag="MONTH", opens_at=time(9, 0))
    chain = chain_at(crude, underlying="CRUDEOIL", series="MONTH", day=day, at=time(20, 0))
    # September 2026: futures expired on Monday the 21st (NYMEX's calendar), options on Thursday the 17th.
    assert chain["time"] == "20:00" and chain["expiry"] == "2026-09-17" and len(chain["rows"]) == 7
    assert 3 < chain["days_to_expiry"] < 3.2   # to 23:30 on the 17th
    assert expiry_for("CRUDEOIL", "MONTH", date(2026, 10, 1)) == date(2026, 10, 15)

    monkeypatch.setattr(route, "history_store", lambda: crude)
    monkeypatch.setattr(route, "get_state", lambda: type("S", (), {"calendar": None})())
    app = FastAPI()
    app.include_router(route.router, prefix="/api")
    client = TestClient(app)
    assert client.get("/api/simulator/days", params={"underlying": "CRUDEOIL", "series": "MONTH"}).json()["days"] == [day.isoformat()]
    assert client.get("/api/simulator/days", params={"underlying": "CRUDEOIL", "series": "WEEK"}).status_code == 400
    shown = client.get("/api/simulator/chain", params={"underlying": "CRUDEOIL", "series": "MONTH", "day": day.isoformat(),
                                                       "time": "20:00"}).json()
    assert shown["lot_size"] == 100
    atm = shown["atm_strike"]
    leg = {"side": "SELL", "option_type": "CE", "strike": atm, "premium": next(r for r in shown["rows"] if r["strike"] == atm)["ce"]["ltp"], "lots": 1}
    replayed = client.post("/api/simulator/replay", json={"underlying": "CRUDEOIL", "series": "MONTH", "day": day.isoformat(),
                                                          "time": "20:00", "legs": [leg]}).json()
    assert replayed["path"][-1]["time"] == "23:29" and replayed["path"][0]["pnl"] == 0
    analysed = client.post("/api/options/analyse", json={"underlying": "CRUDEOIL", "spot": shown["spot"], "days_to_expiry": 2,
                                                         "iv": 35, "legs": [leg]})
    assert analysed.status_code == 200
