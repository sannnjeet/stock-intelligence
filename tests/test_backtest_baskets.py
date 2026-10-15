"""Market -> Backtest: baskets, settings and running a basket.

What must hold:

* each account starts with one basket holding a short straddle, and sees
  only its own baskets and settings;
* a strategy runs with the account's settings - a fixed or dated lot size,
  the default slippage unless the strategy sets its own, the MTM check;
* a basket run reports every strategy and their combined day-by-day result,
  and a strategy that cannot run is named in the refusal.
"""

from __future__ import annotations

import time

import pytest

from backend.api.routes import backtest as route
from backend.backtest import baskets
from backend.backtest.baskets import BasketError, default_strategy, strategy_spec
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures
from tests.test_backtest import store  # noqa: F401 - fixture


@pytest.fixture
def two_people(make_client, monkeypatch, store):  # noqa: F811
    async def lots():
        return {"NIFTY": 65, "SENSEX": 20, "CRUDEOIL": 100}

    monkeypatch.setattr(route, "_today_lots", lots)
    monkeypatch.setattr(route, "history_store", lambda: store)
    route.JOBS.clear()
    ravi, meena = make_client(), make_client()
    assert _signup(ravi, "ravi1").status_code == 303
    assert _signup(meena, "meena2").status_code == 303
    return ravi, meena


def wait(client, job):
    for _ in range(300):
        state = client.get(f"/api/backtest/job/{job}").json()
        if state["status"] != "running":
            return state
        time.sleep(0.05)
    raise AssertionError("the backtest did not finish")


def test_each_account_has_its_own_baskets(two_people):
    ravi, meena = two_people
    first = ravi.get("/api/backtest/baskets").json()["baskets"]
    assert [b["name"] for b in first] == ["My strategies"]
    assert first[0]["strategies"][0]["name"] == "Short straddle 09:20"
    basket_id = first[0]["id"]
    strategies = first[0]["strategies"] + [{**default_strategy(2), "name": "Second"}]
    saved = ravi.put(f"/api/backtest/baskets/{basket_id}", json={"strategies": strategies, "notes": "mine",
                                                                   "name": "Weekly ideas"}).json()
    assert saved["name"] == "Weekly ideas" and saved["notes"] == "mine" and len(saved["strategies"]) == 2
    # Meena gets her own default basket and cannot touch Ravi's.
    assert [b["name"] for b in meena.get("/api/backtest/baskets").json()["baskets"]] == ["My strategies"]
    assert meena.put(f"/api/backtest/baskets/{basket_id}", json={"name": "taken"}).status_code == 404
    assert meena.delete(f"/api/backtest/baskets/{basket_id}").status_code == 404
    new = ravi.post("/api/backtest/baskets", json={"name": "Expiry day"}).json()
    assert [b["name"] for b in ravi.get("/api/backtest/baskets").json()["baskets"]] == ["Weekly ideas", "Expiry day"]
    assert ravi.delete(f"/api/backtest/baskets/{new['id']}").status_code == 200
    assert ravi.post("/api/backtest/baskets", json={"name": " "}).status_code == 400
    bad = ravi.put(f"/api/backtest/baskets/{basket_id}", json={"strategies": [{"id": "a"}, {"id": "a"}]})
    assert bad.status_code == 400 and "two strategies" in bad.json()["detail"]


def test_backtest_is_its_own_tab(two_people):
    ravi, _ = two_people
    tabs = {s["id"]: s for s in ravi.get("/api/sections").json()["sections"]}
    assert tabs["backtest"]["available"] and tabs["backtest"]["parent"] is None


def test_crude_baskets_are_kept_apart(two_people):
    ravi, _ = two_people
    crude = ravi.get("/api/backtest/baskets", params={"kind": "crude"}).json()["baskets"]
    assert [b["name"] for b in crude] == ["My crude strategies"] and crude[0]["kind"] == "crude"
    first = crude[0]["strategies"][0]
    assert (first["underlying"], first["series"], first["entry"], first["exit"]) == ("CRUDEOIL", "MONTH", "10:00", "23:00")
    made = ravi.post("/api/backtest/baskets", json={"name": "Evening", "kind": "crude"}).json()
    assert made["kind"] == "crude"
    assert [b["name"] for b in ravi.get("/api/backtest/baskets").json()["baskets"]] == ["My strategies"]
    assert ravi.get("/api/backtest/baskets", params={"kind": "gold"}).status_code == 400
    assert ravi.get("/api/backtest/settings").json()["lots"]["CRUDEOIL"]["fixed"] == 100
    coverage = ravi.get("/api/backtest/coverage").json()
    assert set(coverage["indices"]) == {"NIFTY", "SENSEX", "CRUDEOIL"} and coverage["today_lots"]["CRUDEOIL"] == 100
    assert coverage["futures"]["CRUDEOIL"]["from_options"] is True    # no futures minutes: the options' underlying


@pytest.mark.parametrize("kind, most", [("options", 1000), ("crude", 1000), ("etf", 50), ("stocks", 50)])
def test_how_many_strategies_a_basket_holds(two_people, kind, most):
    ravi, _ = two_people
    assert ravi.get("/api/backtest/baskets", params={"kind": kind}).json()["max_strategies"] == most
    many = [{**default_strategy(n, kind=kind), "id": f"s{n}"} for n in range(1, most + 2)]
    full = ravi.post("/api/backtest/baskets", json={"name": "Full", "kind": kind, "strategies": many[:most]})
    assert full.status_code == 200 and len(full.json()["strategies"]) == most
    over = ravi.post("/api/backtest/baskets", json={"name": "Over", "kind": kind, "strategies": many})
    assert over.status_code == 400 and over.json()["detail"] == f"at most {most} strategies in a basket"
    # Changing a basket keeps to its own sub-tab's limit.
    grown = ravi.put(f"/api/backtest/baskets/{full.json()['id']}", json={"strategies": many})
    assert grown.status_code == 400 and f"at most {most}" in grown.json()["detail"]


def test_etf_baskets_and_their_runs(two_people, monkeypatch, tmp_path):
    from datetime import datetime, time as clock, timedelta

    from backend.market_data import dhan_client
    from backend.market_data.dhan_instruments import Instruments
    from backend.market_data.history_store import IST

    ravi, _ = two_people

    async def listed():
        return Instruments(by_symbol={"NIFTYBEES": 10576, "RELIANCE": 2885},
                           names={"NIFTYBEES": "Nippon Nifty BeES", "RELIANCE": "Reliance"}, etfs=["NIFTYBEES"])

    monkeypatch.setattr(route, "instruments", listed)
    monkeypatch.setattr(dhan_client, "configured", lambda: False)
    first = ravi.get("/api/backtest/baskets", params={"kind": "etf"}).json()["baskets"][0]["strategies"][0]
    assert (first["underlying"], first["quantity"], first["legs"][0]["side"]) == ("NIFTYBEES", 100, "BUY")
    found = ravi.get("/api/backtest/symbols", params={"kind": "etf", "q": "nifty"}).json()["symbols"]
    assert [s["symbol"] for s in found] == ["NIFTYBEES"] and found[0]["stored_from"] is None
    stocks = ravi.get("/api/backtest/symbols", params={"kind": "stocks", "q": "rel"}).json()["symbols"]
    assert [s["symbol"] for s in stocks] == ["RELIANCE"]
    # Stored minutes for one day; no token, so nothing is fetched.
    store = route.history_store()
    start = datetime(2025, 9, 9, 9, 15, tzinfo=IST)
    store.put_candles("NSE:NIFTYBEES", "1m", {"timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(60)],
                                              "open": [280.0] * 60, "high": [281.0] * 60, "low": [279.0] * 60,
                                              "close": [280.5] * 60, "volume": [1] * 60})
    # A new ETF basket starts with a rule-based strategy; the timed one (09:20 entry) still runs on minutes.
    assert first["style"] == "rules" and first["rules"]["entry"][0]["kind"] == "price"
    timed = {**first, "id": "timed", "style": "timed"}
    job = ravi.post("/api/backtest/run-basket", json={"kind": "etf", "strategies": [first, timed],
                                                      "start": "2025-09-01", "end": "2025-09-30"}).json()["job"]
    state = wait(ravi, job)
    assert state["status"] == "done", state["error"]
    by_rules, by_time = (s["result"] for s in state["result"]["strategies"])
    assert by_rules["style"] == "rules" and by_rules["days_in_range"] == 1 and by_rules["days_traded"] == 0
    assert by_time["days_traded"] == 1
    assert state["result"]["notes"] == ["No Dhan or Upstox token: only prices already stored are used."]
    unknown = ravi.post("/api/backtest/run-basket", json={"kind": "etf", "strategies": [{**first, "underlying": "NOPE"}],
                                                          "start": "2025-09-01", "end": "2025-09-30"})
    assert unknown.status_code == 400 and "not an NSE stock or ETF" in unknown.json()["detail"]


def test_a_crude_futures_strategy_runs_on_the_futures_price():
    settings = baskets.default_settings({"NIFTY": 65, "SENSEX": 20, "CRUDEOIL": 100})
    strategy = {**default_strategy(kind="crude"), "series": "FUT", "legs": [{"side": "BUY", "option_type": "CE", "lots": 1}]}
    spec = strategy_spec(strategy, settings, start="2025-09-01", end="2025-09-30", kind="crude")
    assert (spec["instrument"], spec["underlying"], spec["lot_size"]) == ("future", "CRUDEOIL", 100)


def test_settings(two_people):
    ravi, meena = two_people
    settings = ravi.get("/api/backtest/settings").json()
    assert settings["lots"]["NIFTY"] == {"mode": "fixed", "fixed": 65, "schedule": baskets.DEFAULT_SCHEDULES["NIFTY"]}
    assert settings["slippage_pct"] == 0.5 and settings["mtm_on_close"] is True and settings["gap_fills"] is False
    settings["lots"]["NIFTY"]["mode"] = "variable"
    settings["slippage_pct"] = 1
    assert ravi.put("/api/backtest/settings", json=settings).status_code == 200
    assert ravi.get("/api/backtest/settings").json()["lots"]["NIFTY"]["mode"] == "variable"
    assert meena.get("/api/backtest/settings").json()["lots"]["NIFTY"]["mode"] == "fixed"
    settings["slippage_pct"] = 9
    assert ravi.put("/api/backtest/settings", json=settings).status_code == 400


def test_a_strategy_takes_the_accounts_settings():
    settings = baskets.default_settings({"NIFTY": 65, "SENSEX": 20})
    strategy = default_strategy()
    spec = strategy_spec(strategy, settings, start="2025-09-01", end="2025-09-30")
    assert spec["lot_size"] == 65 and spec["lot_schedule"] == [] and spec["slippage_pct"] == 0.5
    settings["lots"]["NIFTY"]["mode"] = "variable"
    spec = strategy_spec({**strategy, "slippage_pct": 0}, settings, start="2025-09-01", end="2025-09-30")
    assert spec["lot_schedule"] == baskets.DEFAULT_SCHEDULES["NIFTY"] and spec["slippage_pct"] == 0
    with pytest.raises(BasketError):
        baskets.check_settings({**settings, "lots": {"NIFTY": {"mode": "maybe"}}})


def test_running_a_basket(two_people):
    ravi, meena = two_people
    calls = {**default_strategy(1), "name": "Calls", "legs": [default_strategy()["legs"][0]]}
    puts = {**default_strategy(2), "name": "Puts", "legs": [default_strategy()["legs"][1]]}
    body = {"strategies": [calls, puts], "start": "2025-09-01", "end": "2025-09-30"}
    job = ravi.post("/api/backtest/run-basket", json=body).json()["job"]
    state = wait(ravi, job)
    assert state["status"] == "done", state["error"]
    result = state["result"]
    assert [s["name"] for s in result["strategies"]] == ["Calls", "Puts"]
    assert result["strategies"][0]["result"]["slippage_pct"] == 0.5  # the account's default
    assert result["combined"]["days_traded"] == 3
    assert meena.get(f"/api/backtest/job/{job}").status_code == 404  # someone else's run
    broken = {**puts, "legs": []}
    refused = ravi.post("/api/backtest/run-basket", json={**body, "strategies": [calls, broken]})
    assert refused.status_code == 400 and refused.json()["detail"].startswith("Puts:")


@pytest.mark.parametrize("workers", [1, 2])
def test_a_basket_shows_each_strategy_as_it_finishes(two_people, monkeypatch, workers):
    ravi, _ = two_people
    monkeypatch.setattr(route.get_settings().backtest, "workers", workers)
    legs = default_strategy()["legs"]
    strategies = [{**default_strategy(n), "name": f"S{n}", "legs": [legs[n % 2]]} for n in range(1, 5)]
    job = ravi.post("/api/backtest/run-basket", json={"strategies": strategies, "start": "2025-09-01",
                                                      "end": "2025-09-30"}).json()["job"]
    received, combined_n = [], None
    for _ in range(600):
        query = {"since": len(received)} | ({} if combined_n is None else {"combined": combined_n})
        state = ravi.get(f"/api/backtest/job/{job}", params=query).json()
        received += state["strategies"]
        assert state["strategies_total"] == 4 and state["workers"] == workers
        if "combined" in state:
            combined_n = state["combined_n"]
            assert state["combined"]["days_total"] == len(state["combined"]["days"])
        if state["status"] != "running":
            break
        time.sleep(0.05)
    assert state["status"] == "done", state["error"]
    # Each strategy once, and the final result does not send them again.
    assert sorted(item["name"] for item in received) == ["S1", "S2", "S3", "S4"]
    assert "strategies" not in state["result"] and state["result"]["combined"]["days_traded"] == 3
    # Without ``since`` (an older page) the whole result, as before.
    assert [s["name"] for s in ravi.get(f"/api/backtest/job/{job}").json()["result"]["strategies"]] == ["S1", "S2", "S3", "S4"]


def test_the_etf_chart_candles(two_people, monkeypatch):
    from datetime import datetime, timedelta

    from backend.market_data import dhan_client
    from backend.market_data.history_store import IST

    ravi, _ = two_people
    monkeypatch.setattr(dhan_client, "configured", lambda: False)
    store = route.history_store()
    start = datetime(2025, 9, 9, 9, 15, tzinfo=IST)
    closes = [100.0 + m for m in range(12)]          # 09:15-09:26, one rupee a minute
    store.put_candles("NSE:GOLDBEES", "1m", {"timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(12)],
                                             "open": closes, "high": [c + 0.5 for c in closes], "low": [c - 0.5 for c in closes],
                                             "close": closes, "volume": [10] * 12})
    store.put_candles("NSE:GOLDBEES", "1d", {"timestamp": [int(datetime(2025, 9, 8, tzinfo=IST).timestamp()),
                                                           int(datetime(2025, 9, 9, tzinfo=IST).timestamp())],
                                             "open": [98.0, 100.0], "high": [99.0, 112.0], "low": [97.0, 99.5],
                                             "close": [99.0, 111.0], "volume": [5, 120]})
    five = ravi.get("/api/backtest/candles", params={"symbol": "goldbees", "interval": "5m", "day": "2025-09-09"}).json()
    assert [b["time"] for b in five["bars"]] == ["09:15", "09:20", "09:25"]
    first = five["bars"][0]
    assert (first["open"], first["high"], first["low"], first["close"], first["volume"]) == (100.0, 104.5, 99.5, 104.0, 50)
    daily = ravi.get("/api/backtest/candles", params={"symbol": "GOLDBEES", "interval": "1d", "day": "2025-09-09", "days": 30}).json()
    assert [b["date"] for b in daily["bars"]] == ["2025-09-08", "2025-09-09"] and daily["bars"][-1]["close"] == 111.0
    assert ravi.get("/api/backtest/candles", params={"symbol": "GOLDBEES", "interval": "2m"}).status_code == 400
    assert ravi.get("/api/backtest/candles", params={"symbol": "NOSUCH", "interval": "5m"}).json()["bars"] == []


def test_a_daily_chart_from_minutes_when_no_daily_candles(two_people, monkeypatch):
    from datetime import datetime, timedelta

    from backend.market_data import dhan_client
    from backend.market_data.history_store import IST

    ravi, _ = two_people
    monkeypatch.setattr(dhan_client, "configured", lambda: False)
    start = datetime(2025, 9, 9, 9, 15, tzinfo=IST)
    route.history_store().put_candles("NSE:SBIN", "1m", {
        "timestamp": [int((start + timedelta(minutes=m)).timestamp()) for m in range(3)],
        "open": [800.0, 801.0, 802.0], "high": [801.0, 805.0, 803.0], "low": [799.0, 800.0, 790.0],
        "close": [801.0, 802.0, 795.0], "volume": [1, 2, 3]})
    daily = ravi.get("/api/backtest/candles", params={"symbol": "SBIN", "interval": "1d", "day": "2025-09-10", "days": 30}).json()
    bar = daily["bars"][0]
    assert (bar["date"], bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]) == ("2025-09-09", 800.0, 805.0, 790.0, 795.0, 6)
    assert "from the stored minutes" in daily["note"]


def test_the_excel_export_route(two_people):
    ravi, _ = two_people
    assert ravi.post("/api/backtest/excel", json={}).status_code == 400
    results = {"strategies": [{"id": "s1", "name": "S", "result": {"trades": []}}], "combined": {"days": []}}
    response = ravi.post("/api/backtest/excel", json={"basket": "B & C", "kind": "options", "start": "2025-09-01",
                                                      "end": "2025-09-30", "results": results, "strategies": [], "settings": {}})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml")
    assert 'filename="backtest-B_C-2025-09-01-2025-09-30.xlsx"' in response.headers["content-disposition"]


def test_the_strategies_template_routes(two_people):
    import io

    from backend.backtest.stockmock_check import read_xlsx

    ravi, _ = two_people
    blank = ravi.get("/api/backtest/template", params={"kind": "options"})
    assert blank.status_code == 200 and blank.content[:2] == b"PK"
    assert list(read_xlsx(io.BytesIO(blank.content))) == ["Strategies", "How to fill", "Journey"]
    assert ravi.get("/api/backtest/template", params={"kind": "etf"}).status_code == 400
    # The Template button's download: the .xlsx and the guide, one .zip - which imports as the .xlsx.
    import zipfile

    from backend.backtest.template import GUIDE_FILE

    packed = ravi.get("/api/backtest/template", params={"kind": "crude", "guide": "true"})
    assert packed.status_code == 200 and packed.headers["content-type"] == "application/zip"
    assert 'filename="backtest-template-crude.zip"' in packed.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(packed.content)) as archive:
        assert sorted(archive.namelist()) == ["BACKTEST_TEMPLATE.md", "backtest-template-crude.xlsx"]
        assert archive.read("BACKTEST_TEMPLATE.md") == GUIDE_FILE.read_bytes()
        assert "Strategies" in read_xlsx(io.BytesIO(archive.read("backtest-template-crude.xlsx")))
    from_zip = ravi.post("/api/backtest/template/import", params={"kind": "crude"}, content=packed.content).json()
    assert len(from_zip["strategies"]) == 3
    # The template's own examples come back as strategies, each checked as the backtest reads it.
    found = ravi.post("/api/backtest/template/import", params={"kind": "options"}, content=blank.content).json()
    assert len(found["strategies"]) == len(found["report"]) == 7 and all("error" not in r for r in found["report"])
    csv_file = b"Strategy Name,Index,L_1_Side,L_1_OptionType,L_1_Strike,L_1_StopLoss\nShort CE,NIFTY,SELL,CE,OTM 1,30 PERCENT\n"
    one = ravi.post("/api/backtest/template/import", params={"kind": "options"}, content=csv_file).json()
    assert one["strategies"][0]["legs"][0]["offset"] == 1 and one["strategies"][0]["legs"][0]["sl"] == 30
    assert ravi.post("/api/backtest/template/import", params={"kind": "options"}, content=b"").status_code == 400
    back = ravi.post("/api/backtest/template/export", json={"kind": "options", "basket": "Mine", "strategies": found["strategies"]})
    assert back.status_code == 200 and 'filename="strategies-Mine.xlsx"' in back.headers["content-disposition"]
    assert len(read_xlsx(io.BytesIO(back.content))["Strategies"]) == 8
