"""History from Upstox: what the Dhan downloads keep, rebuilt from Upstox's free candles.

What must hold:

* candles come back oldest first in the stored shape, past days from the historical
  endpoint and today from the intraday one, and only candle paths are ever asked for;
* a month already stored (by Dhan) is not fetched again, the month holding today is;
  index candles carry on from where the stored ones end;
* a day's options are stored as Dhan's rolling rows: each minute ATM+k is the strike
  that many steps from the strike nearest the index then (half-way rounds down), with
  its candle, the index level and the implied volatility; on an expiry day the next
  expiry's too (code 2); a day whose contract has expired is not stored with the
  wrong one, and a day Dhan stored is left alone;
* the daily job and the ETF / stock fetches use Upstox when Dhan is missing or refused - and
  when Dhan fails in any other way or gives nothing (an ETF's prices still missing or days old);
  Dhan's prices, when it gives them, are not asked of Upstox again.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time, timedelta
from urllib.parse import unquote

import httpx
import pytest

from backend.market_data import dhan_client, upstox_client, upstox_history
from backend.market_data.dhan_client import DhanError
from backend.market_data.dhan_instruments import Instruments
from backend.market_data.history_store import IST, HistoryStore
from backend.market_data.upstox_client import UpstoxClient
from backend.options.strategy import black_scholes

TODAY = date(2026, 10, 6)                      # a Tuesday: NIFTY's weekly expiry
NOW = datetime(2026, 10, 6, 16, 0, tzinfo=IST)


def run(coroutine):
    return asyncio.run(coroutine)


def stamp(day: date, hh: int, mm: int) -> str:
    return datetime.combine(day, time(hh, mm), tzinfo=IST).isoformat()


class FakeUpstox:
    """Serves candles by instrument key and day; remembers every path asked for."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.candles: dict[str, list[list]] = {}
        self.status = 200

    def add(self, key: str, rows: list[list]) -> None:
        self.candles.setdefault(key, []).extend(rows)

    def handler(self, request: httpx.Request) -> httpx.Response:
        raw = request.url.raw_path.decode().split("?")[0]
        self.paths.append(raw)
        assert upstox_client.allowed(raw), raw
        if self.status != 200:
            return httpx.Response(self.status, json={"status": "error", "errors": [{"errorCode": "X", "message": "no"}]})
        m = re.fullmatch(r"/v3/historical-candle/(intraday/)?([^/]+)/(\w+)/(\d+)(?:/(\S+)/(\S+))?", raw)
        key, intraday = unquote(m.group(2)), bool(m.group(1))
        if intraday:
            first = last = TODAY
        else:
            last, first = date.fromisoformat(m.group(5)), date.fromisoformat(m.group(6))
        rows = [c for c in self.candles.get(key, []) if first <= datetime.fromisoformat(c[0]).date() <= last]
        return httpx.Response(200, json={"status": "success", "data": {"candles": sorted(rows, reverse=True)}})


@pytest.fixture
def fake(monkeypatch):
    fake = FakeUpstox()
    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX-SECRET")
    monkeypatch.setattr(upstox_client, "MIN_GAP_SECONDS", 0)
    upstox_client._GATES.clear()
    fake.client = lambda: UpstoxClient(transport=httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
def store(tmp_path):
    return HistoryStore(tmp_path / "history.db")


# --------------------------------------------------------------------------- #
# candles
# --------------------------------------------------------------------------- #

def test_candles_are_stored_oldest_first():
    series = upstox_history.as_series({"data": {"candles": [
        [stamp(TODAY, 9, 16), 2, 3, 1, 2.5, 10, 7], [stamp(TODAY, 9, 15), 1, 2, 0.5, 1.5, 5, 6]]}})
    assert series["timestamp"] == [int(datetime.fromisoformat(stamp(TODAY, 9, 15)).timestamp()),
                                   int(datetime.fromisoformat(stamp(TODAY, 9, 16)).timestamp())]
    assert series["close"] == [1.5, 2.5] and series["open_interest"] == [6, 7]


def test_past_days_and_today_come_from_their_endpoints(fake):
    fake.add("NSE_EQ|INE002A01018", [[stamp(TODAY - timedelta(days=1), 9, 15), 1, 1, 1, 1, 1, 0],
                                     [stamp(TODAY, 9, 15), 2, 2, 2, 2, 1, 0]])

    async def go():
        async with fake.client() as upstox:
            return await upstox_history.candles(upstox, "NSE_EQ|INE002A01018", "minutes", 1,
                                                TODAY - timedelta(days=3), TODAY, TODAY)

    series = run(go())
    assert series["close"] == [1, 2]
    assert fake.paths == ["/v3/historical-candle/NSE_EQ%7CINE002A01018/minutes/1/2026-10-05/2026-10-03",
                          "/v3/historical-candle/intraday/NSE_EQ%7CINE002A01018/minutes/1"]


def test_a_month_dhan_stored_is_not_fetched_again(fake, store):
    september_end = int(datetime.combine(date(2026, 9, 29), time(15, 29), tzinfo=IST).timestamp())
    store.put_candles("NSE:NIFTYBEES", "1m", {"timestamp": [september_end], "close": [280.0]})
    fake.add("NSE_EQ|INF204KB14I2", [[stamp(TODAY, 9, 15), 281, 282, 280, 281.5, 100, 0]])

    async def go():
        async with fake.client() as upstox:
            return await upstox_history.equity_minutes(store, upstox, "NIFTYBEES", "NSE_EQ|INF204KB14I2",
                                                       date(2026, 9, 1), TODAY, today=TODAY)

    got = run(go())
    assert got.rows == 1 and all("2026-09" not in path for path in fake.paths)   # September: Dhan's
    assert store.task_done("upx|eq|NIFTYBEES|1m|2026-09-01")
    assert not store.task_done("upx|eq|NIFTYBEES|1m|2026-10-01")                   # still growing
    # Minutes start where Upstox's do: nothing before 2022 is asked for.
    run(_minutes_from(fake, store, date(2021, 6, 1)))
    assert all("/2021-" not in path for path in fake.paths)


async def _minutes_from(fake, store, start):
    async with fake.client() as upstox:
        await upstox_history.equity_minutes(store, upstox, "TCS", "NSE_EQ|INE467B01029", start, date(2022, 1, 31),
                                            today=TODAY)


def test_index_candles_carry_on_from_the_stored_ones(fake, store):
    last = int(datetime.combine(date(2026, 9, 30), time(15, 29), tzinfo=IST).timestamp())
    for symbol in ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX"):
        store.put_candles(symbol, "1m", {"timestamp": [last], "close": [1.0]})
        store.put_candles(symbol, "1d", {"timestamp": [last], "close": [1.0]})

    async def go():
        async with fake.client() as upstox:
            return await upstox_history.index_history(store, upstox, today=TODAY)

    run(go())
    asked = [p for p in fake.paths if "Nifty%2050/minutes" in p]
    # September (its last day stored? no - 29 Sep..30 Sep is the last week, so it is complete) and October.
    assert asked and all("/2025-" not in p and "/2022-" not in p for p in asked)


# --------------------------------------------------------------------------- #
# options rebuilt as Dhan's rolling rows
# --------------------------------------------------------------------------- #

STRIKES = [24900 + 50 * i for i in range(9)]      # 24900 .. 25300


def _contracts():
    listed = []
    for expiry, weekly in (("2026-10-06", True), ("2026-10-13", True), ("2026-10-27", False)):
        for strike in STRIKES:
            for kind in ("CE", "PE"):
                listed.append({"key": f"NSE_FO|{expiry}-{strike}-{kind}", "expiry": expiry, "strike": float(strike),
                               "type": kind, "weekly": weekly, "underlying": "NSE_INDEX|Nifty 50"})
    return {"NIFTY": listed, "SENSEX": [], "CRUDEOIL": []}


def _a_day_of_prices(fake, day=TODAY):
    spots = {(9, 15): 25010.0, (9, 16): 25030.0, (9, 17): 25070.0}
    fake.add("NSE_INDEX|Nifty 50", [[stamp(day, h, m), s, s, s, s, 0, 0] for (h, m), s in spots.items()])
    for contract in _contracts()["NIFTY"]:
        rows = []
        for (h, m), spot in spots.items():
            expiry_at = datetime.combine(date.fromisoformat(contract["expiry"]), time(15, 30), tzinfo=IST)
            at = datetime.combine(day, time(h, m), tzinfo=IST)
            years = max((expiry_at - at).total_seconds() / (365 * 86400), 1 / (365 * 24 * 60))
            price = round(black_scholes(contract["type"], spot, contract["strike"], years, 15.0), 2)
            rows.append([stamp(day, h, m), price, price, price, price, 100, 5000])
        fake.add(contract["key"], rows)


def _options(fake, store, *, days_back=0, today=TODAY, now=NOW):
    async def go():
        async with fake.client() as upstox:
            return await upstox_history.option_history(store, upstox, today=today, now=now, listed=_contracts(),
                                                       days_back=days_back)

    return run(go())


def test_a_day_of_options_is_stored_as_rolling_rows(fake, store):
    _a_day_of_prices(fake)
    got = _options(fake, store)
    assert got.rows and not got.errors
    rows = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=TODAY.isoformat())
    atm_call = rows[(0, "CE")]
    # 25010 -> 25000; 25030 -> 25050 (nearest); 25070 -> 25050.
    assert atm_call["strike"] == [25000.0, 25050.0, 25050.0] and atm_call["spot"] == [25010.0, 25030.0, 25070.0]
    above = rows[(2, "PE")]
    assert above["strike"] == [25100.0, 25150.0, 25150.0]
    # The price is that strike's own candle, and its IV is worked out back to the 15% it was priced at.
    assert atm_call["close"][0] == pytest.approx(black_scholes("CE", 25010.0, 25000.0, (6 * 3600 + 15 * 60) / (365 * 86400), 15.0), abs=0.01)
    assert all(iv is None or abs(iv - 15.0) < 0.6 for iv in atm_call["iv"])
    assert atm_call["oi"][0] == 5000
    # Strikes beyond the listed ones are left out, not invented.
    assert (10, "CE") not in rows
    # The monthly series uses the monthly contract; an expiry day also stores the next expiry (code 2).
    assert store.option_day(underlying="NIFTY", expiry_flag="MONTH", expiry_code=1, day=TODAY.isoformat())
    nxt = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=2, day=TODAY.isoformat())
    assert nxt[(0, "CE")]["close"][0] > atm_call["close"][0]           # a week more of time value
    assert not store.option_day(underlying="NIFTY", expiry_flag="MONTH", expiry_code=2, day=TODAY.isoformat())
    assert store.task_done(f"upx|opt|NIFTY|WEEK|{TODAY}")
    # Nothing listed for SENSEX or crude: said, not guessed.
    log = {r["task"]: r["error"] for r in store.query("SELECT task, error FROM fetch_log WHERE task LIKE 'upx|opt|%'")}
    assert log[f"upx|opt|SENSEX|WEEK|{TODAY}"] == "no contracts listed"


def test_a_day_whose_contract_has_expired_is_not_stored(fake, store):
    _options(fake, store, days_back=7)
    log = {r["task"]: (r["status"], r["error"]) for r in store.query("SELECT task, status, error FROM fetch_log")}
    # Tuesday 29 September's weekly contract expired that day: not stored with 6 October's.
    assert log["upx|opt|NIFTY|WEEK|2026-09-29"] == ("unavailable", upstox_history.EXPIRED)
    assert not store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day="2026-09-29")
    # Thursday 1 October's nearest is 6 October - listed, asked for (nothing that day in this fake).
    assert log["upx|opt|NIFTY|WEEK|2026-10-01"][0] == "empty"


def test_every_days_next_weekly_while_its_contract_is_listed(fake, store):
    # A backtest leg in the next weekly needs it every day: Friday 2 October's nearest is 6 October,
    # its next weekly 13 October - listed, stored as expiry code 2.
    day = date(2026, 10, 2)
    _a_day_of_prices(fake, day)

    async def go():
        async with fake.client() as upstox:
            return await upstox_history.option_history(store, upstox, today=TODAY, now=NOW, listed=_contracts(),
                                                       days_back=14, next_week=True)

    run(go())
    near = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, day=day.isoformat())
    nxt = store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=2, day=day.isoformat())
    assert nxt[(0, "CE")]["close"][0] > near[(0, "CE")]["close"][0]                  # a week more of time value
    assert not store.option_day(underlying="NIFTY", expiry_flag="MONTH", expiry_code=2, day=day.isoformat())
    log = {r["task"]: (r["status"], r["error"]) for r in store.query("SELECT task, status, error FROM fetch_log")}
    assert log[f"upx|next|NIFTY|WEEK|{day}"][0] == "done"
    # Tuesday 22 September's next weekly (29 September) has expired since: not stored with another week's.
    assert log["upx|next|NIFTY|WEEK|2026-09-22"] == ("unavailable", upstox_history.EXPIRED)
    assert not store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=2, day="2026-09-22")


def test_a_day_dhan_stored_is_left_alone(fake, store):
    store.put_option_series(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, offset=0, option_type="CE",
                            interval="1m", series={"timestamp": [int(NOW.timestamp())], "close": [99.0]})
    _a_day_of_prices(fake)
    _options(fake, store)
    assert store.option_day(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1,
                            day=TODAY.isoformat())[(0, "CE")]["close"] == [99.0]


def test_crude_and_a_day_still_trading_are_fetched_again_later(fake, store):
    _a_day_of_prices(fake)
    _options(fake, store, now=datetime(2026, 10, 6, 14, 0, tzinfo=IST))
    assert not store.task_done(f"upx|opt|NIFTY|WEEK|{TODAY}")           # before the close: partial


def test_a_rejected_token_stops_the_history(fake, store):
    fake.status = 401
    with pytest.raises(upstox_client.UpstoxError):
        _a_day_of_prices(fake)
        _options(fake, store)


# --------------------------------------------------------------------------- #
# Dhan first, Upstox when Dhan is missing or refused
# --------------------------------------------------------------------------- #

def test_the_daily_job_uses_upstox_without_dhan(fake, monkeypatch):
    from backend.market_data import dhan_daily

    async def upstox_topup(store=None, **kwargs):
        return {"source": "Upstox", "fetched": 3, "rows": 120, "failed": 0}

    monkeypatch.setattr(upstox_history, "topup", upstox_topup)
    assert run(dhan_daily.topup())["source"] == "Upstox"

    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "dhan-token"))

    async def refused(store, client=None):
        raise DhanError("Dhan rejected the access token", status=401)

    monkeypatch.setattr(dhan_daily, "download", refused)
    result = run(dhan_daily.topup(store=object()))
    assert result["source"] == "Upstox" and "rejected" in result["dhan_error"]


def test_neither_source_means_nothing_to_store():
    from backend.market_data import dhan_daily

    assert "Neither Dhan nor Upstox" in run(dhan_daily.topup())["skipped"]
    assert run(upstox_history.topup())["skipped"] == upstox_history.NOT_SET_UP


def test_etf_prices_come_from_upstox_when_dhan_is_not_there(fake, store, monkeypatch):
    from backend.market_data import equity_history, live

    listed = Instruments(by_symbol={"NIFTYBEES": 10576}, by_isin={"INF204KB14I2": 10576})

    async def found():
        return listed

    monkeypatch.setattr("backend.market_data.dhan_instruments.instruments", found)
    monkeypatch.setattr(upstox_history, "UpstoxClient", fake.client)
    monkeypatch.setattr(live, "_isins", ((0, 0.0, 0), {}))
    fake.add("NSE_EQ|INF204KB14I2", [[stamp(TODAY - timedelta(days=1), 0, 0), 280, 285, 279, 284, 1000, 0]])
    import backend.market_data.upstox_client as client_module

    monkeypatch.setattr(client_module, "UpstoxClient", lambda: fake.client())
    got = run(equity_history.fetch_daily(store, "NIFTYBEES", today=TODAY))
    assert got.source == "Upstox" and got.rows == 1
    assert store.candles("NSE:NIFTYBEES", "1d", 0, 2**31)[0]["close"] == 284
    # With neither set up: said, nothing fetched.
    monkeypatch.setattr(upstox_client, "token", lambda: None)
    nothing = run(equity_history.fetch_daily(store, "NIFTYBEES", today=TODAY))
    assert nothing.source == "" and nothing.errors == [equity_history.NO_SOURCE]


def test_etf_prices_come_from_upstox_when_dhan_fails_or_gives_nothing(fake, tmp_path, monkeypatch):
    from backend.market_data import equity_history, live

    listed = Instruments(by_symbol={"NIFTYBEES": 10576}, by_isin={"INF204KB14I2": 10576})

    async def found():
        return listed

    monkeypatch.setattr("backend.market_data.dhan_instruments.instruments", found)
    monkeypatch.setattr(live, "_isins", ((0, 0.0, 0), {}))
    import backend.market_data.upstox_client as client_module

    monkeypatch.setattr(client_module, "UpstoxClient", lambda: fake.client())
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "dhan-token"))
    fake.add("NSE_EQ|INF204KB14I2", [[stamp(TODAY - timedelta(days=1), 0, 0), 280, 285, 279, 284, 1000, 0]])
    asked = []

    def dhan(answer):
        async def ensure(store, symbol, security_id, **kwargs):
            asked.append(symbol)
            if isinstance(answer, Exception):
                raise answer
            if answer == "prices":
                store.put_candles("NSE:NIFTYBEES", "1d", {"timestamp": [int(datetime.combine(
                    TODAY - timedelta(days=1), time(9, 15), tzinfo=IST).timestamp())], "open": [281], "high": [286],
                    "low": [280], "close": [285], "volume": [900]})
                return equity_history.Fetched(pieces=1, rows=1)
            return answer
        return ensure

    cases = [
        # A Dhan error that is not about the token or the plan (it used to stop there).
        (equity_history.Fetched(errors=["2026: DH-904 Too many requests"]), "Dhan: 2026: DH-904 Too many requests"),
        # Dhan answering with no candles for it.
        (equity_history.Fetched(pieces=2), "Dhan: no candles"),
        # Dhan failing outright, not with a DhanError.
        (httpx.ReadTimeout("slow"), "Dhan: ReadTimeout: slow"),
    ]
    for n, (answer, said) in enumerate(cases):
        store = HistoryStore(tmp_path / f"history-{n}.db")
        monkeypatch.setattr(equity_history, "ensure_daily", dhan(answer))
        fake.paths.clear()
        got = run(equity_history.fetch_daily(store, "NIFTYBEES", today=TODAY))
        assert got.source == "Upstox" and got.rows == 1 and got.errors[0] == said, (n, got)
        assert store.candles("NSE:NIFTYBEES", "1d", 0, 2**31)[0]["close"] == 284 and fake.paths
    # Dhan giving the prices: Upstox is not asked.
    store = HistoryStore(tmp_path / "history-dhan.db")
    monkeypatch.setattr(equity_history, "ensure_daily", dhan("prices"))
    fake.paths.clear()
    got = run(equity_history.fetch_daily(store, "NIFTYBEES", today=TODAY))
    assert got.source == "Dhan" and got.rows == 1 and fake.paths == []
    # Without Upstox, Dhan's own answer (its errors) stands.
    monkeypatch.setattr(upstox_client, "token", lambda: None)
    monkeypatch.setattr(equity_history, "ensure_daily", dhan(cases[0][0]))
    got = run(equity_history.fetch_daily(HistoryStore(tmp_path / "history-x.db"), "NIFTYBEES", today=TODAY))
    assert got.source == "Dhan" and got.errors == ["2026: DH-904 Too many requests"]


def test_the_daily_job_asks_upstox_for_the_etfs_dhan_failed_on(fake, store, monkeypatch):
    from backend.market_data import dhan_daily, equity_history

    listed = Instruments(by_symbol={"NIFTYBEES": 10576, "GOLDBEES": 14428}, by_isin={})

    async def found():
        return listed

    monkeypatch.setattr("backend.market_data.dhan_instruments.instruments", found)
    monkeypatch.setattr(equity_history, "MAIN_ETFS", ("NIFTYBEES", "GOLDBEES"))
    recent = int(datetime.combine(date.today() - timedelta(days=1), time(9, 15), tzinfo=IST).timestamp())
    store.put_candles("NSE:GOLDBEES", "1d", {"timestamp": [recent], "open": [60], "high": [61], "low": [59],
                                             "close": [60.5], "volume": [100]})

    async def keep_up(store_, symbols, client=None, **kwargs):
        return {"NIFTYBEES": {"daily_rows": 0, "minute_rows": 0, "errors": ["2026: DH-905 bad request"]},
                "GOLDBEES": {"daily_rows": 1, "minute_rows": 0, "errors": []}}

    monkeypatch.setattr(equity_history, "keep_up", keep_up)
    asked = {}

    async def equities(store_, upstox, *, today, report=None, only=None):
        asked["only"] = only
        return {"symbols": len(only), "daily_rows": 5, "minute_rows": 0, "not_in_dhans_list": []}

    monkeypatch.setattr(upstox_history, "equities", equities)
    import backend.market_data.upstox_client as client_module

    monkeypatch.setattr(client_module, "UpstoxClient", lambda: fake.client())
    result = run(dhan_daily._equities(store))
    assert asked["only"] == ["NIFTYBEES"] and result["from_upstox"]["daily_rows"] == 5     # GOLDBEES is up to date


def test_only_candle_and_quote_paths_are_allowed():
    allowed = upstox_client.allowed
    assert allowed("/v3/historical-candle/NSE_FO%7C50978/minutes/1/2026-10-05/2026-10-01")
    assert allowed("/v3/historical-candle/intraday/NSE_INDEX%7CNifty%2050/minutes/1")
    assert allowed("/v2/market-quote/quotes")
    for path in ("/v2/portfolio/long-term-holdings", "/v2/order/place", "/v2/user/profile",
                 "/v3/historical-candle/NSE_FO%7C1/../../v2/portfolio", "/v3/historical-candle/x/minutes/1",
                 "/v2/expired-instruments/historical-candle/NSE_FO%7C1/1minute/2026-10-01/2026-09-01"):
        assert not allowed(path), path
