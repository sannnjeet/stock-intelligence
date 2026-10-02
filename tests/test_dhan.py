"""Dhan market data: the client, the instrument list and the history download.

What must hold:

* the client calls market-data endpoints only - an account endpoint
  (holdings, positions, orders, funds, profile) is refused before any request;
* the client id and token go only in request headers to Dhan, never into an
  error, and a rejected token says to generate a new one;
* history is stored per day, compressed, and a download resumes where it
  stopped - the chunk containing today is fetched again, finished ones are not.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from backend.market_data import dhan_client, dhan_history
from backend.market_data.dhan_client import DhanClient, DhanError, DhanRefused
from backend.market_data.dhan_history import download, strike_label, windows
from backend.market_data.dhan_instruments import parse_master
from backend.market_data.history_store import HistoryStore, ist_day

CLIENT_ID = "1100000001"
TOKEN = "eyJ-SECRET-TOKEN"


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: (CLIENT_ID, TOKEN))
    monkeypatch.setattr(dhan_client, "MIN_GAP_SECONDS", {"quote": 0, "data": 0, "optionchain": 0})
    dhan_client._GATES.clear()


@pytest.fixture(autouse=True)
def plenty_of_disk(monkeypatch):
    """The download stops below 2 GB free: the tests must not depend on how
    full the disk of the machine running them is (the server's C: was not)."""
    monkeypatch.setattr(dhan_history, "free_bytes", lambda folder: 10**12)


def run(coroutine):
    return asyncio.run(coroutine)


class FakeDhan:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict]] = []
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v2")
        body = json.loads(request.content or b"{}")
        self.calls.append((path, body, dict(request.headers)))
        if self.status == 401:
            return httpx.Response(401, json={"errorType": "Invalid_Authentication", "errorCode": "DH-901",
                                             "errorMessage": "Client ID or user generated access token is invalid or expired."})
        if path == "/marketfeed/ohlc":
            return httpx.Response(200, json={"status": "success", "data": {"IDX_I": {"13": {"last_price": 22650.5, "ohlc": {"close": 22600}}}}})
        if path == "/charts/historical":
            base = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
            return httpx.Response(200, json={"open": [1, 2], "high": [3, 4], "low": [0, 1], "close": [2, 3],
                                             "volume": [0, 0], "timestamp": [base, base + 86400]})
        if path == "/charts/rollingoption":
            start = datetime.fromisoformat(body["fromDate"]).replace(hour=4, tzinfo=timezone.utc)
            stamps = [int((start + timedelta(minutes=m)).timestamp()) for m in range(3)]
            series = {"timestamp": stamps, "open": [10, 11, 12], "high": [12, 12, 13], "low": [9, 10, 11],
                      "close": [11, 12, 12.5], "iv": [14, 14.1, 14.2], "oi": [100, 120, 130],
                      "volume": [5, 6, 7], "strike": [22600] * 3, "spot": [22610, 22620, 22615]}
            key = "ce" if body["drvOptionType"] == "CALL" else "pe"
            return httpx.Response(200, json={"data": {key: series, "pe" if key == "ce" else "ce": None}})
        if path == "/charts/intraday":
            return httpx.Response(200, json={"open": [], "high": [], "low": [], "close": [], "volume": [], "timestamp": []})
        return httpx.Response(404, json={})


@pytest.fixture
def fake():
    return FakeDhan()


def client_for(fake):
    return DhanClient(transport=httpx.MockTransport(fake.handler))


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("path", ["/holdings", "/positions", "/orders", "/fundlimit", "/profile", "/watchlist", "/v2/marketfeed/ltp"])
def test_account_endpoints_are_refused_before_any_request(fake, path):
    async def call():
        async with client_for(fake) as dhan:
            await dhan.post(path, {})

    with pytest.raises(DhanRefused):
        run(call())
    assert fake.calls == []


def test_market_data_goes_to_dhan_with_the_credentials_in_headers_only(fake):
    async def call():
        async with client_for(fake) as dhan:
            return await dhan.post("/marketfeed/ohlc", {"IDX_I": [13]})

    answer = run(call())
    assert answer["data"]["IDX_I"]["13"]["last_price"] == 22650.5
    path, body, headers = fake.calls[0]
    assert path == "/marketfeed/ohlc" and body == {"IDX_I": [13]}
    assert headers["access-token"] == TOKEN and headers["client-id"] == CLIENT_ID
    assert TOKEN not in json.dumps(body)


def test_a_rejected_token_says_to_make_a_new_one_and_leaks_nothing(fake):
    fake.status = 401

    async def call():
        async with client_for(fake) as dhan:
            await dhan.post("/marketfeed/ltp", {"IDX_I": [13]})

    with pytest.raises(DhanError) as caught:
        run(call())
    text = str(caught.value)
    assert "24 hours" in text and "web.dhan.co" in text
    assert TOKEN not in text and CLIENT_ID not in text
    assert caught.value.token_problem


def test_the_instrument_list_maps_stocks_and_lot_sizes():
    csv_text = (
        "EXCH_ID,SEGMENT,SECURITY_ID,ISIN,INSTRUMENT,UNDERLYING_SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,"
        "DISPLAY_NAME,INSTRUMENT_TYPE,SERIES,LOT_SIZE,SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE\n"
        "NSE,E,2885,INE002A01018,EQUITY,,RELIANCE,RELIANCE INDUSTRIES LTD,Reliance,ES,EQ,1,,,\n"
        "NSE,E,10576,INF204KB14I2,EQUITY,,NIFTYBEES,NIPPON INDIA ETF NIFTY 50 BEES,Nippon Nifty BeES,ETF,EQ,1,,,\n"
        "NSE,E,1,INE000000001,EQUITY,,SOMEBOND,A BOND,A Bond,DBT,SG,1,,,\n"
        "NSE,D,40000,,OPTIDX,26000,NIFTY,NIFTY-Nov2026-22000-CE,,OP,,65,2026-11-24,22000,CE\n"
        "NSE,D,40001,,OPTIDX,26000,NIFTY,NIFTY-Oct2026-22000-CE,,OP,,75,2026-10-06,22000,CE\n"
    )
    parsed = parse_master(csv_text)
    assert parsed.equity_id("RELIANCE") == 2885 and parsed.equity_id(isin="INE002A01018") == 2885
    # The nearest expiry's lot size.
    assert parsed.lot_size("NIFTY") == 75
    # Stocks and ETFs a backtest can pick, with their names; not bonds.
    assert parsed.etfs == ["NIFTYBEES"] and parsed.equity_id("NIFTYBEES") == 10576
    assert parsed.names == {"RELIANCE": "Reliance", "NIFTYBEES": "Nippon Nifty BeES"}


# --------------------------------------------------------------------------- #
# history
# --------------------------------------------------------------------------- #

def test_windows_are_fixed_so_a_resumed_run_asks_for_the_same_pieces():
    a = windows(date(2026, 6, 1), date(2026, 9, 30), 28)
    b = windows(date(2026, 6, 3), date(2026, 9, 30), 28)
    assert a == b
    assert a[0][0] <= date(2026, 9, 30) < a[0][1]  # newest first
    assert all((end - start).days == 28 for start, end in a)
    assert strike_label(0) == "ATM" and strike_label(3) == "ATM+3" and strike_label(-2) == "ATM-2"


def test_download_stores_days_and_resumes(tmp_path, fake):
    store = HistoryStore(tmp_path / "history.db")
    today = date(2026, 9, 30)

    progress = run(download(store, today=today, option_months=1, intraday_years=0,
                            daily_since=date(2026, 1, 1), client=client_for(fake)))
    assert progress.failed == 0 and progress.done > 0

    days = store.option_days_available("NIFTY", "WEEK")
    assert days, "option days stored"
    chain = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=days[-1])
    assert (0, "CE") in chain and (-10, "PE") in chain and (10, "CE") in chain
    assert chain[(0, "CE")]["close"] == [11, 12, 12.5] and chain[(0, "CE")]["spot"][0] == 22610
    assert store.candles("NIFTY", "1d", 0, 2**31)

    first_calls = len(fake.calls)
    run(download(store, today=today, option_months=1, intraday_years=0,
                 daily_since=date(2026, 1, 1), client=client_for(fake)))
    again = len(fake.calls) - first_calls
    # Only the pieces that contain today are asked for again.
    assert 0 < again < first_calls / 2


def test_older_than_dhan_keeps_ends_a_series_without_failing(tmp_path, fake):
    """Dhan keeps about 5 years: older chunks are refused and recorded as such."""
    cutoff = "2026-08-01"
    original = fake.handler

    def handler(request):
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/charts/rollingoption") and body["fromDate"] < cutoff:
            fake.calls.append((request.url.path, body, {}))
            return httpx.Response(400, json={"errorType": "Input_Exception", "errorCode": "DH-905",
                                             "errorMessage": "Missing required fields, bad values for parameters etc."})
        return original(request)

    store = HistoryStore(tmp_path / "history.db")
    client = DhanClient(transport=httpx.MockTransport(handler))
    progress = run(download(store, today=date(2026, 9, 30), option_since={"NIFTY": date(2026, 6, 1)},
                            intraday_years=0, daily_since=date(2026, 1, 1), client=client))
    assert progress.failed == 0
    assert progress.unavailable == 2  # one refusal each for NIFTY WEEK and NIFTY MONTH
    refused = [c for c in fake.calls if c[0].endswith("/rollingoption") and c[1]["fromDate"] < cutoff]
    assert len(refused) == 2, "the rest of each series is skipped after the first refusal"
    assert store.option_days_available("NIFTY", "WEEK")


def test_crude_options_come_from_mcx_with_three_strikes_each_side(tmp_path, fake):
    store = HistoryStore(tmp_path / "history.db")
    run(download(store, today=date(2026, 9, 30), option_since={"CRUDEOIL": date(2026, 9, 1)}, intraday_years=0,
                 daily_since=date(2026, 9, 1), client=client_for(fake)))
    crude = [c[1] for c in fake.calls if c[0] == "/charts/rollingoption"]
    assert crude and all(b["exchangeSegment"] == "MCX_COMM" and b["instrument"] == "OPTFUT" and b["securityId"] == 294
                         and b["expiryFlag"] == "MONTH" for b in crude)
    assert {b["strike"] for b in crude} == {"ATM", "ATM+1", "ATM+2", "ATM+3", "ATM-1", "ATM-2", "ATM-3"}
    assert store.option_days_available("CRUDEOIL", "MONTH")
    assert dhan_history.probe_answer(store, "CRUDEOIL") is None


def test_crude_is_left_out_with_dhans_answer_when_refused(tmp_path, fake):
    original = fake.handler

    def handler(request):
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/charts/rollingoption") and body["exchangeSegment"] == "MCX_COMM":
            fake.calls.append((request.url.path, body, {}))
            return httpx.Response(400, json={"errorType": "Input_Exception", "errorCode": "DH-905",
                                             "errorMessage": "Invalid exchange segment"})
        return original(request)

    store = HistoryStore(tmp_path / "history.db")
    progress = run(download(store, today=date(2026, 9, 30), option_months=1, intraday_years=0,
                            daily_since=date(2026, 9, 1), client=DhanClient(transport=httpx.MockTransport(handler))))
    mcx = [c for c in fake.calls if c[1].get("exchangeSegment") == "MCX_COMM"]
    assert len(mcx) == 1 and progress.failed == 0          # one probe, nothing counted as failed
    assert store.option_days_available("NIFTY", "WEEK")     # the index options still came
    assert "Invalid exchange segment" in dhan_history.probe_answer(store, "CRUDEOIL")


def test_a_stocks_minutes_are_fetched_once(tmp_path):
    from backend.market_data.equity_history import ensure_minutes, equity_key

    calls = []

    def handler(request):
        body = json.loads(request.content or b"{}")
        calls.append(body)
        start = datetime.fromisoformat(body["fromDate"]).replace(hour=4, tzinfo=timezone.utc)
        if body["fromDate"] < "2026-01-01":
            return httpx.Response(400, json={"errorType": "Input_Exception", "errorCode": "DH-905", "errorMessage": "too old"})
        stamps = [int((start + timedelta(minutes=m)).timestamp()) for m in range(2)]
        return httpx.Response(200, json={"open": [100, 101], "high": [102, 102], "low": [99, 100], "close": [101, 101.5],
                                         "volume": [5, 6], "timestamp": stamps})

    store = HistoryStore(tmp_path / "history.db")
    client = DhanClient(transport=httpx.MockTransport(handler))
    got = run(ensure_minutes(store, "NIFTYBEES", 10576, date(2025, 6, 1), date(2026, 9, 30), today=date(2026, 9, 30),
                             client=client))
    assert all(c["exchangeSegment"] == "NSE_EQ" and c["instrument"] == "EQUITY" and c["securityId"] == "10576" for c in calls)
    assert got.pieces >= 3 and got.older_than_dhan_keeps and not got.errors
    assert store.candle_range(equity_key("NIFTYBEES"))[0] is not None
    before = len(calls)
    run(ensure_minutes(store, "NIFTYBEES", 10576, date(2026, 1, 1), date(2026, 9, 30), today=date(2026, 9, 30),
                       client=DhanClient(transport=httpx.MockTransport(handler))))
    assert len(calls) - before == 1, "only the piece holding today is asked for again"


def crude_dhan(answers_with_code_only: bool):
    """A Dhan that gives crude minutes only when asked by the underlying id with an expiry code."""
    calls = []

    def handler(request):
        body = json.loads(request.content or b"{}")
        calls.append((request.url.path.removeprefix("/v2"), body))
        works = body.get("securityId") == "294" and "expiryCode" in body
        if request.url.path.endswith("/charts/intraday") and works and answers_with_code_only:
            start = datetime.fromisoformat(body["fromDate"]).replace(hour=4, tzinfo=timezone.utc)
            stamps = [int((start + timedelta(minutes=m)).timestamp()) for m in range(3)]
            return httpx.Response(200, json={"open": [6000, 6001, 6002], "high": [6003] * 3, "low": [5999] * 3,
                                             "close": [6001, 6002, 6001], "volume": [9] * 3, "timestamp": stamps})
        return httpx.Response(400, json={"errorType": "Input_Exception", "errorCode": "DH-905",
                                         "errorMessage": "Missing required fields, bad values for parameters etc."})

    return calls, DhanClient(transport=httpx.MockTransport(handler))


def test_crude_futures_are_probed_then_downloaded_the_way_that_works(tmp_path):
    from backend.market_data import crude_futures

    calls, client = crude_dhan(answers_with_code_only=True)

    async def go():
        async with client as dhan:
            answers = await crude_futures.probe(dhan, near_contract_id=569900)
            way = crude_futures.ways(569900)[[a.rows > 0 for a in answers].index(True)]
            done = await crude_futures.download(store, dhan, way, since=date(2026, 6, 1), today=date(2026, 9, 30))
            return answers, done

    store = HistoryStore(tmp_path / "history.db")
    answers, done = run(go())
    assert [a.rows for a in answers] == [0, 3, 0, 0]
    assert answers[1].first == "2022-01-03" and answers[1].close == 6001
    assert "bad values" in answers[0].said
    assert all(b["exchangeSegment"] == "MCX_COMM" and b["instrument"] == "FUTCOM" for _, b in calls)
    assert done.pieces == 2 and done.rows == 6 and not done.errors
    # Two 85-day pieces anchored like the rest of the history (from 1 Jan 2020).
    assert store.candle_range(crude_futures.KEY) == ("2026-04-14", "2026-07-08")


def test_crude_futures_report_dhans_refusals(tmp_path):
    from backend.market_data import crude_futures

    _, client = crude_dhan(answers_with_code_only=False)

    async def go():
        async with client as dhan:
            return await crude_futures.probe(dhan, near_contract_id=None)

    answers = run(go())
    assert len(answers) == 3 and not any(a.rows for a in answers)
    assert all("bad values" in a.to_dict()["dhan_said"] for a in answers)


def test_the_download_stops_before_the_drive_is_full(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(dhan_history, "free_bytes", lambda folder: 1.5e9)
    store = HistoryStore(tmp_path / "history.db")
    with pytest.raises(dhan_history.LowDiskSpace) as caught:
        run(download(store, today=date(2026, 9, 30), option_months=1, intraday_years=0,
                     daily_since=date(2026, 1, 1), client=client_for(fake)))
    assert "1.5 GB" in str(caught.value) and "continues where it stopped" in str(caught.value)
    assert fake.calls == []


def test_a_full_disk_while_saving_stops_cleanly(tmp_path, fake, monkeypatch):
    import sqlite3

    store = HistoryStore(tmp_path / "history.db")

    def full(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "put_candles", full)
    with pytest.raises(dhan_history.LowDiskSpace):
        run(download(store, today=date(2026, 9, 30), option_months=1, intraday_years=0,
                     daily_since=date(2026, 1, 1), client=client_for(fake)))
    # Nothing is marked done or failed, so the next run fetches it again.
    assert not store.query("SELECT * FROM fetch_log")


def test_a_rejected_token_stops_the_download(tmp_path, fake):
    fake.status = 401
    store = HistoryStore(tmp_path / "history.db")
    with pytest.raises(DhanError):
        run(download(store, today=date(2026, 9, 30), option_months=1, intraday_years=0,
                     daily_since=date(2026, 1, 1), client=client_for(fake)))
    assert len(fake.calls) == 1


def test_days_are_ist_days():
    # 20:00 UTC on 30 Sep is 01:30 IST on 1 Oct.
    assert ist_day(datetime(2026, 9, 30, 20, 0, tzinfo=timezone.utc).timestamp()) == "2026-10-01"


def test_an_etfs_daily_candles_stop_at_its_listing(tmp_path):
    from backend.market_data.equity_history import ensure_daily, equity_key

    asked = []

    def handler(request):
        body = json.loads(request.content or b"{}")
        asked.append(body["fromDate"][:4])
        if body["fromDate"] < "2024":
            return httpx.Response(200, json={"open": [], "high": [], "low": [], "close": [], "volume": [], "timestamp": []})
        base = int(datetime.fromisoformat(body["fromDate"]).replace(hour=4, tzinfo=timezone.utc).timestamp())
        return httpx.Response(200, json={"open": [10, 11], "high": [11, 12], "low": [9, 10], "close": [11, 11.5],
                                         "volume": [1, 1], "timestamp": [base, base + 86400]})

    store = HistoryStore(tmp_path / "history.db")
    got = run(ensure_daily(store, "GOLDBEES", 14428, today=date(2026, 9, 30),
                           client=DhanClient(transport=httpx.MockTransport(handler))))
    assert asked == ["2026", "2025", "2024", "2023"] and got.rows == 6
    assert store.task_done("eqd|GOLDBEES|2015")          # before the listing: never asked
    asked.clear()
    run(ensure_daily(store, "GOLDBEES", 14428, today=date(2026, 9, 30), client=DhanClient(transport=httpx.MockTransport(handler))))
    assert asked == ["2026"], "only this year's piece is asked for again"
    assert store.candle_range(equity_key("GOLDBEES"), "1d")[0] == "2024-01-01"
