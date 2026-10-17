"""Past option days at 1 second from ICICI Breeze - backend/market_data/breeze_backfill.py.

What must hold:

* each trading day, newest first: the nearest weekly expiry's calls and puts at every strike
  from the index's low to its high and N more each side, at-the-money at the open first;
* an option's day (09:15:00-15:29:59) is asked in 1,000-second pieces and kept whole - one that
  did not trade, empty - so nothing is asked twice and a later run carries on where one stopped;
* 4,500 requests a day, counted with the backtest's "Fetch 1-second prices": a run stops before
  an option-day it cannot finish; a Breeze error stops it, keeping nothing half-done;
* when the day's at-the-money call has nothing on 3 days in a row, Breeze has nothing that far
  back: the run stops, says so, and later runs do not ask those days again;
* a timeout or Breeze's "Something went wrong" is asked again after a wait; a day it keeps failing
  on is left (asked again last, after the other days, in later runs) and the run carries on with
  the older days - failing on 2 days in a row with nothing answered between stops it;
* a backtest settles a minute from the kept seconds; run.py shows and exports them.
"""

from __future__ import annotations

import asyncio
import csv
from datetime import date, datetime, time
from types import SimpleNamespace

import httpx
import pytest

from backend.backtest import seconds
from backend.market_data import breeze_backfill, breeze_client
from backend.market_data.history_store import IST, HistoryStore

DAYS = [date(2023, 10, 16), date(2023, 10, 17), date(2023, 10, 18)]


def daily_store(tmp_path, days=DAYS, level=19000.0):
    store = HistoryStore(tmp_path / "history.db")
    stamps = [int(datetime.combine(d, time(9, 15), tzinfo=IST).timestamp()) for d in days]
    store.put_candles("NIFTY", "1d", {"timestamp": stamps, "open": [level] * len(days), "high": [level] * len(days),
                                      "low": [level] * len(days), "close": [level] * len(days)})
    return store


class FakeBreeze:
    """Breeze's answers: one candle at each piece's first second, or "No Data Found" for the days in ``empty``;
    ``slow``: the request numbers (1, 2 ...) that time out."""

    def __init__(self, monkeypatch, empty=(), fail_after=None, slow=(), failing=()):
        self.asked: list[tuple] = []
        self.empty, self.fail_after, self.slow, self.failing = set(empty), fail_after, set(slow), set(failing)
        monkeypatch.setattr(breeze_client, "wait_turn", self.turn)
        monkeypatch.setattr(breeze_client, "keys", lambda: ("KEY", "SESSION"))
        monkeypatch.setattr(breeze_client, "session_token", self.token)
        monkeypatch.setattr(breeze_client, "option_seconds", self.seconds)

    async def token(self, client, api_key, session):
        return "TOKEN"

    async def turn(self, sleep):
        pass                                  # no pacing in tests

    async def seconds(self, client, api_key, token, *, stock_code, exchange, expiry, right, strike, start, end):
        self.asked.append((start.date(), expiry, strike, right, start.time(), end.time()))
        if len(self.asked) in self.slow:
            raise breeze_client.BreezeError("Breeze could not be reached (ReadTimeout)", passing=True)
        if start.date() in self.failing:
            raise breeze_client.BreezeError("Something went wrong", passing=True)
        if self.fail_after is not None and len(self.asked) > self.fail_after:
            raise breeze_client.BreezeError("Limit exceeded")
        if start.date() in self.empty:
            raise breeze_client.BreezeError("No Data Found")
        return [{"datetime": start.strftime("%Y-%m-%d %H:%M:%S"), "open": "10", "high": "12", "low": "9",
                 "close": "11", "volume": "650", "open_interest": "1300"}]


async def no_wait(_seconds):
    pass


def run(store, **changes):
    options = dict(start=date(2023, 10, 1), end=date(2023, 10, 31), strikes=0, sleep=no_wait)
    options.update(changes)
    return asyncio.run(breeze_backfill.run(store, **options))


def test_the_strikes_and_the_pieces():
    assert breeze_backfill.strikes_of(17010, 17080, 16960, 50, 1) == [17000, 16950, 17050, 16900, 17100, 17150]
    parts = breeze_backfill.pieces(date(2023, 10, 19))
    assert len(parts) == 23
    assert (parts[0][0].time(), parts[0][1].time()) == (time(9, 15), time(9, 31, 39))
    assert (parts[-1][0].time(), parts[-1][1].time()) == (time(15, 21, 40), time(15, 29, 59))


def test_each_days_options_are_kept_whole_newest_first(tmp_path, monkeypatch):
    store = daily_store(tmp_path)
    fake = FakeBreeze(monkeypatch)
    report = run(store)
    # 3 days x the 19000 call and put x 23 pieces, the newest day first, the call first.
    assert report["requests"] == 3 * 2 * 23 and report["options"] == 6 and report["days"] == 3
    assert [a[0] for a in fake.asked[::46]] == [date(2023, 10, 18), date(2023, 10, 17), date(2023, 10, 16)]
    assert fake.asked[0][1:4] == (date(2023, 10, 19), 19000.0, "call")             # the weekly expiry: Thursday
    assert report["stopped"] == "every day from 2023-10-01 to 2023-10-31 is kept"
    source, rows = store.second_day(underlying="NIFTY", expiry="2023-10-19", strike=19000, option_type="PE",
                                    day="2023-10-17")
    assert source == "Breeze" and len(rows) == 23
    assert rows[0] == [9 * 3600 + 15 * 60, 10.0, 12.0, 9.0, 11.0, 650, 1300]          # 09:15:00, its OHLC, volume, OI
    assert breeze_client.used_today(store) == 3 * 2 * 23 + 1                          # and the session
    # Nothing is asked twice: the next run has nothing to do (not even a session).
    again = run(store)
    assert again["requests"] == 0 and "is kept" in again["stopped"] and len(fake.asked) == 138
    assert breeze_backfill.status(store)["options"] == 6


def test_the_days_requests_stop_it_before_an_option_day_it_cannot_finish(tmp_path, monkeypatch):
    store = daily_store(tmp_path)
    FakeBreeze(monkeypatch)
    store.add_calls("breeze", breeze_client.today_ist(), breeze_client.PER_DAY - 30)
    report = run(store)
    assert report["options"] == 1 and "requests are used" in report["stopped"]
    assert breeze_client.used_today(store) == breeze_client.PER_DAY - 30 + 1 + 23
    # A new day: it carries on with the rest.
    monkeypatch.setattr(breeze_client, "today_ist", lambda: "2099-01-01")
    report = run(store)
    assert report["options"] == 5 and report["requests"] == 5 * 23


def test_a_breeze_error_stops_it_keeping_nothing_half_done(tmp_path, monkeypatch):
    store = daily_store(tmp_path)
    FakeBreeze(monkeypatch, fail_after=30)
    report = run(store)
    assert report["stopped"] == "Breeze: Limit exceeded" and report["options"] == 1     # the call, not the half put
    assert len(store.second_days_kept("NIFTY", "2023-10-18")) == 1


def test_a_timeout_is_asked_again_and_only_a_lasting_one_stops_it(tmp_path, monkeypatch):
    store = daily_store(tmp_path, [date(2023, 10, 18)])
    waits = []

    async def wait(seconds_):
        waits.append(seconds_)

    fake = FakeBreeze(monkeypatch, slow={5, 6})
    report = run(store, sleep=wait)
    # Piece 5 timed out twice, then answered: both options kept, two more requests.
    assert report["options"] == 2 and report["requests"] == 2 * 23 + 2 and report["retries"] == 2
    assert waits == [10, 30] and fake.asked[4] == fake.asked[5] == fake.asked[6]
    # Timing out every time: a day's piece asked 4 times, then the day is left; the next day the same,
    # nothing answered between - Breeze is not answering: the run stops, keeping nothing half-done.
    store = daily_store(tmp_path / "again", [date(2023, 10, 17), date(2023, 10, 18)])
    FakeBreeze(monkeypatch, slow=set(range(3, 100)))
    report = run(store, sleep=wait)
    assert report["stopped"] == ("Breeze: Breeze could not be reached (ReadTimeout) (asked 4 times) - on 2 days in a "
                                 "row (2023-10-18, 2023-10-17): Breeze is not answering now; the next run tries again")
    assert report["options"] == 0 and report["requests"] == 2 + 4 + 4


def test_a_day_breeze_keeps_failing_on_is_left_and_asked_again_last(tmp_path, monkeypatch):
    store = daily_store(tmp_path)
    waits = []

    async def wait(seconds_):
        waits.append(seconds_)

    said = []
    fake = FakeBreeze(monkeypatch, failing={date(2023, 10, 18)})
    report = run(store, sleep=wait, say=said.append)
    # The 18th: "Something went wrong" 4 times, then left; the 17th and the 16th kept all the same.
    assert report["failed"] == ["2023-10-18"] and report["days"] == 2 and report["options"] == 4
    assert waits == [10, 30, 90] and report["requests"] == 4 + 4 * 23
    assert report["stopped"] == ("done from 2023-10-31 back to 2023-10-01, but Breeze kept failing on 2023-10-18 "
                                 "(asked again next run)")
    assert any("2023-10-18: Breeze: Something went wrong (asked 4 times) - left for now" in line for line in said)
    assert breeze_backfill.failed_days(store, "NIFTY") == {"2023-10-18"}
    # The next run: the 18th after the other days still to do (the 13th, added now) - and kept once Breeze answers.
    stamp = int(datetime.combine(date(2023, 10, 13), time(9, 15), tzinfo=IST).timestamp())
    store.put_candles("NIFTY", "1d", {"timestamp": [stamp], "open": [19000.0], "high": [19000.0], "low": [19000.0],
                                      "close": [19000.0]})
    fake.failing.clear()
    fake.asked.clear()
    report = run(store, sleep=wait)
    assert [fake.asked[0][0], fake.asked[-1][0]] == [date(2023, 10, 13), date(2023, 10, 18)]
    assert report["days"] == 2 and report["failed"] == [] and "is kept" in report["stopped"]
    assert breeze_backfill.failed_days(store, "NIFTY") == set()


def test_breezes_something_went_wrong_is_asked_again():
    def answer(error, status):
        transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"Error": error, "Status": status}))

        async def ask():
            async with httpx.AsyncClient(transport=transport) as client:
                await breeze_client._get(client, breeze_client.HISTORY_URL)

        with pytest.raises(breeze_client.BreezeError) as caught:
            asyncio.run(ask())
        return caught.value

    assert answer("Something went wrong", 500).passing and answer("Something went wrong", 200).passing
    assert not answer("Limit exceeded", 200).passing and not answer("Invalid session", 401).passing


def test_a_full_drive_stops_it(tmp_path, monkeypatch):
    store = daily_store(tmp_path)
    fake = FakeBreeze(monkeypatch)
    monkeypatch.setattr(breeze_backfill.shutil, "disk_usage", lambda path: SimpleNamespace(free=1e9))
    report = run(store)
    assert "GB free" in report["stopped"] and report["options"] == 0 and fake.asked == []


def test_where_breeze_has_nothing_it_stops_and_remembers(tmp_path, monkeypatch):
    days = [date(2023, 10, d) for d in (10, 11, 12, 13, 16)]
    store = daily_store(tmp_path, days)
    fake = FakeBreeze(monkeypatch, empty={date(2023, 10, 10), date(2023, 10, 11), date(2023, 10, 12), date(2023, 10, 13)})
    report = run(store)
    # The 16th kept; the 13th, 12th and 11th: one request each (the at-the-money call's first piece) - then it stops.
    assert report["options"] == 2 and report["requests"] == 2 * 23 + 3
    assert report["nothing_before"] == "2023-10-14" and "nothing that far back" in report["stopped"]
    asked = len(fake.asked)
    again = run(store)
    assert len(fake.asked) == asked and "Breeze has nothing before 2023-10-14" in again["stopped"]
    assert breeze_backfill.status(store)["nothing_before"] == "2023-10-14"


def test_a_backtest_settles_a_minute_from_the_kept_seconds(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    ten = int(datetime(2023, 10, 18, 10, 0, tzinfo=IST).timestamp())
    at = 10 * 3600
    # A sold call (stop-loss 120 above, target 80 below): down to 79 at 10:00:12, up to 121 at 10:00:40.
    store.put_second_day(underlying="NIFTY", expiry="2023-10-19", strike=19000, option_type="CE", day="2023-10-18",
                         source="Breeze", rows=[[at - 1, 100, 125, 100, 120, 1, 1], [at + 12, 100, 100, 79, 80, 1, 1],
                                                [at + 40, 100, 121, 100, 121, 1, 1]])
    resolve = seconds.Resolver(store, "NIFTY")
    leg = SimpleNamespace(strike=19000.0, spec=SimpleNamespace(option_type="CE"))
    assert resolve(leg, ten, 120, 80, False, date(2023, 10, 19)) == ("tp", "1-second prices (Breeze)")
    assert resolve(leg, ten + 60, 120, 80, False, date(2023, 10, 19)) == (None, None)     # nothing kept in 10:01


def test_the_backtests_fetch_counts_in_the_days_requests(tmp_path, monkeypatch):
    store = HistoryStore(tmp_path / "history.db")
    FakeBreeze(monkeypatch)
    minute = int(datetime(2023, 10, 18, 10, 0, tzinfo=IST).timestamp())
    want = [{"underlying": "NIFTY", "expiry": "2023-10-19", "strike": 19000, "type": t, "minute": minute} for t in ("CE", "PE")]
    report = asyncio.run(seconds.fetch(store, want, sleep=no_wait))
    assert report["asked"] == 2 and breeze_client.used_today(store) == 2
    store.add_calls("breeze", breeze_client.today_ist(), breeze_client.PER_DAY)
    want[0]["minute"] += 60
    assert asyncio.run(seconds.fetch(store, want, sleep=no_wait))["asked"] == 0


def test_without_keys_or_with_yesterdays_session(tmp_path, monkeypatch):
    store = daily_store(tmp_path)
    assert "ICICI_BREEZE_API_KEY" in run(store)["stopped"]
    fake = FakeBreeze(monkeypatch)

    async def refused(client, api_key, session):
        raise breeze_client.BreezeError("Breeze did not accept the session key - log in again for today's (ICICI_BREEZE_SESSION)")

    monkeypatch.setattr(breeze_client, "session_token", refused)
    assert "log in again" in run(store)["stopped"]
    assert "not today's" in run(store)["stopped"] and fake.asked == []      # the same key is not tried again


def test_run_py_shows_and_exports_the_seconds(tmp_path, monkeypatch, capsys):
    import run as run_py
    from backend.config import paths
    from backend.market_data import history_store as module

    store = daily_store(tmp_path)
    store.put_second_day(underlying="NIFTY", expiry="2023-10-19", strike=19000, option_type="CE", day="2023-10-18",
                         source="Breeze", rows=[[36000, 100.0, 101.0, 99.5, 100.5, 650, 1300]])
    monkeypatch.setattr(module, "history_store", lambda: store)
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    assert run_py.main(["--breeze-status"]) == 0
    assert "1 days (2023-10-18 - 2023-10-18), 1 option-days, 1 seconds" in capsys.readouterr().out
    assert run_py.main(["--breeze-export", "2023-10-18"]) == 0
    with (tmp_path / "exports" / "breeze-NIFTY-2023-10-18.csv").open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows == [["time", "expiry", "strike", "type", "open", "high", "low", "close", "volume", "oi"],
                    ["10:00:00", "2023-10-19", "19000", "CE", "100.0", "101.0", "99.5", "100.5", "650", "1300"]]
    assert run_py.main(["--breeze-export", "2023-10-17"]) == 1


@pytest.mark.parametrize("enabled", [True, False])
def test_the_job_without_keys_does_nothing(enabled, settings, db, calendar, monkeypatch):
    from backend.scheduler.jobs import JobContext, breeze_backfill as job

    monkeypatch.setattr(settings.backtest.breeze_seconds, "enabled", enabled)
    result = asyncio.run(job(JobContext(db=db, settings=settings, calendar=calendar, job_name="breeze_backfill")))
    assert ("ICICI_BREEZE_API_KEY" in result.message) if enabled else ("off" in result.message)
