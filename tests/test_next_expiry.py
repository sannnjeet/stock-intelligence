"""The next expiry's prices for the expiry days (STBT on an expiry day).

What must hold:

* Dhan's answer is checked before anything is stored: the contract it gives
  as expiry code 2 on an expiry day must price like the history's code 1 the
  next morning (the same contract), not like the expiry after it;
* only the expiry days are kept, as expiry code 2, and a second run asks for
  nothing it already has;
* a failed check stores nothing, is recorded with its numbers, is not asked
  again by the daily top-up, and is asked again on request.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timedelta

import httpx
import pytest

from backend.market_data import dhan_client, dhan_history, next_expiry
from backend.market_data.dhan_client import DhanClient
from backend.market_data.history_store import IST, HistoryStore
from tests.history_fixtures import add_option_day, spot_path

TUE, WED, NEXT_TUE = date(2025, 9, 16), date(2025, 9, 17), date(2025, 9, 23)
TODAY = date(2025, 10, 1)


@pytest.fixture(autouse=True)
def dhan(monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "TOKEN"))
    monkeypatch.setattr(dhan_client, "MIN_GAP_SECONDS", {"quote": 0, "data": 0, "optionchain": 0})
    monkeypatch.setattr(dhan_history, "free_bytes", lambda folder: 10**12)
    dhan_client._GATES.clear()


def history(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    add_option_day(store, "NIFTY", date(2025, 9, 15), TUE, spot_path(25000, 25000, wiggle=0))
    add_option_day(store, "NIFTY", TUE, TUE, spot_path(25000, 25000, wiggle=0))
    add_option_day(store, "NIFTY", WED, NEXT_TUE, spot_path(25000, 25000, wiggle=0))
    return store


def morning_straddle(store):
    stored = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=WED.isoformat())
    return stored[(0, "CE")]["open"][0] + stored[(0, "PE")]["open"][0]


class FakeDhan:
    """Answers expiry code 2 with a flat premium per leg, for every day from fromDate to toDate."""

    def __init__(self, leg_price: float) -> None:
        self.leg_price = leg_price
        self.calls: list[dict] = []
        #: (strike label, CALL / PUT) answered with an error, or with nothing.
        self.failing: set[tuple[str, str]] = set()
        self.nothing: set[tuple[str, str]] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.append(body)
        which = (body["strike"], body["drvOptionType"])
        if which in self.failing:
            return httpx.Response(400, json={"errorCode": "DH-906", "errorMessage": "Order error"})
        if which in self.nothing:
            return httpx.Response(200, json={"data": {"ce": {}, "pe": {}}})
        day = date.fromisoformat(body["fromDate"])
        stamps = []
        while day <= date.fromisoformat(body["toDate"]):   # one day past the range too: it must be dropped
            for at in (time(9, 15), time(15, 29)):
                stamps.append(int(datetime.combine(day, at, tzinfo=IST).timestamp()))
            day += timedelta(days=1)
        series = {"timestamp": stamps, "open": [self.leg_price] * len(stamps), "high": [self.leg_price] * len(stamps),
                  "low": [self.leg_price] * len(stamps), "close": [self.leg_price] * len(stamps),
                  "iv": [13.0] * len(stamps), "oi": [1] * len(stamps), "volume": [1] * len(stamps),
                  "strike": [25000.0] * len(stamps), "spot": [25000.0] * len(stamps)}
        key = "ce" if body["drvOptionType"] == "CALL" else "pe"
        return httpx.Response(200, json={"data": {key: series}})


def run_download(store, fake, **kwargs):
    client = DhanClient(transport=httpx.MockTransport(fake.handler))
    return asyncio.run(next_expiry.download(store, client=client, today=TODAY, **kwargs))


def test_the_expiry_days_are_found(tmp_path):
    assert next_expiry.expiry_days(history(tmp_path), "NIFTY", "WEEK") == [TUE]


def test_checked_then_only_the_expiry_days_are_stored(tmp_path):
    store = history(tmp_path)
    fake = FakeDhan(morning_straddle(store) / 2)              # the same contract: the same straddle
    done = run_download(store, fake)["NIFTY WEEK"]
    assert done["check"].startswith("checked: ATM straddle") and done["fetched"] == 42 and done["failed"] == 0
    assert all(call["expiryCode"] == 2 for call in fake.calls) and len(fake.calls) == 2 + 42
    assert {(c["fromDate"], c["toDate"]) for c in fake.calls} == {("2025-09-16", "2025-09-17")}
    assert store.option_days_available("NIFTY", "WEEK", expiry_code=2) == ["2025-09-16"]
    stored = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=2, day="2025-09-16")
    assert len(stored) == 42 and stored[(0, "CE")]["close"] == [fake.leg_price] * 2
    coverage = next_expiry.coverage(store, "NIFTY", "WEEK")
    assert (coverage["expiry_days"], coverage["stored"], coverage["check"]["status"]) == (1, 1, "done")
    # Again: nothing new to ask for.
    fake.calls.clear()
    again = run_download(store, fake)["NIFTY WEEK"]
    assert fake.calls == [] and again["already_had"] == 1          # the one expiry day


def test_a_strike_that_failed_is_fetched_again_and_one_dhan_lacks_is_not(tmp_path):
    store = history(tmp_path)
    fake = FakeDhan(morning_straddle(store) / 2)
    fake.failing = {("ATM+5", "CALL")}
    fake.nothing = {("ATM-10", "PUT")}
    first = run_download(store, fake)["NIFTY WEEK"]
    assert (first["fetched"], first["empty"], first["failed"]) == (40, 1, 1)
    stored = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=2, day="2025-09-16")
    assert len(stored) == 40 and (5, "CE") not in stored
    # Next time: only the strike that failed - not the one Dhan had nothing for, nor the rest.
    fake.calls.clear()
    fake.failing = set()
    again = run_download(store, fake)["NIFTY WEEK"]
    assert [(c["strike"], c["drvOptionType"]) for c in fake.calls] == [("ATM+5", "CALL")]
    assert again["fetched"] == 1 and (5, "CE") in store.option_day(
        underlying="NIFTY", expiry_flag="WEEK", expiry_code=2, day="2025-09-16")
    fake.calls.clear()
    assert run_download(store, fake)["NIFTY WEEK"]["already_had"] == 1 and fake.calls == []


def test_a_different_contract_is_refused_and_remembered(tmp_path):
    store = history(tmp_path)
    fake = FakeDhan(morning_straddle(store) / 2 * 1.45)       # a week more of time value: the expiry after
    done = run_download(store, fake)["NIFTY WEEK"]
    assert done["check"].startswith("expiryCode 2 is not the contract") and done["fetched"] == 0
    assert store.option_days_available("NIFTY", "WEEK", expiry_code=2) == []
    assert next_expiry.check_answer(store, "NIFTY", "WEEK")["status"] == "unavailable"
    # The daily top-up does not ask again; a run that asks for it does.
    fake.calls.clear()
    run_download(store, fake)
    assert fake.calls == []
    fake.leg_price = morning_straddle(store) / 2
    rechecked = run_download(store, fake, recheck=True)["NIFTY WEEK"]
    assert rechecked["check"].startswith("checked") and rechecked["fetched"] == 42


def test_every_days_next_weekly_for_a_leg_in_it(tmp_path):
    # A backtest leg in the next weekly needs it every day: after the same check, all three stored days.
    store = history(tmp_path)
    fake = FakeDhan(morning_straddle(store) / 2)
    done = run_download(store, fake, all_days=True, flags=("WEEK",))
    assert sorted(done) == ["NIFTY WEEK", "SENSEX WEEK"]                  # the weekly series only, not monthly
    week = done["NIFTY WEEK"]
    assert week["check"].startswith("checked") and week["days"] == 3 and week["fetched"] == 42
    assert store.option_days_available("NIFTY", "WEEK", expiry_code=2) == ["2025-09-15", "2025-09-16", "2025-09-17"]
    coverage = next_expiry.coverage(store, "NIFTY", "WEEK")
    assert (coverage["all_days"], coverage["all_days_stored"]) == (3, 3)
    fake.calls.clear()
    assert run_download(store, fake, all_days=True, flags=("WEEK",))["NIFTY WEEK"]["already_had"] == 3 and fake.calls == []


def test_no_answer_from_dhan_is_not_a_check_passed(tmp_path):
    store = history(tmp_path)

    def empty(request):
        return httpx.Response(200, json={"data": {"ce": {}, "pe": {}}})

    client = DhanClient(transport=httpx.MockTransport(empty))
    done = asyncio.run(next_expiry.download(store, client=client, today=TODAY))["NIFTY WEEK"]
    assert "no next-expiry" in done["check"] and done["fetched"] == 0
