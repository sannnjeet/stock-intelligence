"""Stock Analysis -> Day Trader: the Day Trader skill's rules (MIT, Jake Schincariol) on NSE prices.

What must hold:

* 1-minute candles make NSE's 5-minute bars (09:15 is slot 0, 75 a session); a bar counts once
  it has finished;
* the entry is the first finished bar after the 15-minute range to CLOSE above its high - a wick,
  or a close at the high, is not; none before 09:30 or after 15:00; a volume filter moves it later;
* the exit plan: the stop at the range midpoint rounded down to the 0.05 tick, the target at 1R /
  2R, and the refusals (a stop not under the entry, too tight, an entry after the flat-by time);
* the size inside four limits, the one that decides it said (the skill's own example: 8 shares);
  a fresher, higher price shrinks it or refuses it; the risk check's PASS and BLOCK;
* the Time Machine: the same seed gives the same numbers, too few sessions are refused, the
  verdict lines are the skill's;
* the daily setups on NSE's closes, the opening-range scan; Dhan failing or sending nothing -
  Upstox gives the day's minutes;
* the routes; nothing places an order.
"""

from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, time, timedelta

import pytest

from backend.analysis import day_trader as dt
from backend.analysis import day_trader_service as service
from backend.api.state import get_state
from backend.market_data.history_store import IST
from backend.utils.timeutils import to_db
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures

DAY = date(2025, 10, 20)                      # a Monday, a trading day in the test calendar


def rows_of(day: date, bars: list[tuple], first_slot: int = 0) -> list[tuple]:
    """1-minute candles whose 5-minute bars are ``bars`` [(o, h, l, c, v)]: five equal minutes each."""
    out = []
    for n, (o, h, l, c, v) in enumerate(bars):
        start = datetime.combine(day, time(9, 15), tzinfo=IST) + timedelta(minutes=5 * (first_slot + n))
        for m in range(5):
            out.append((int((start + timedelta(minutes=m)).timestamp()), o, h, l, c, v / 5))
    return out


#: The day: the range 98-102 (high in the 09:20 bar); 09:30 a wick to 103 closing 101.5; 09:35 closing
#: exactly 102; 09:40 closing 102.6 on the range's volume; 09:45 closing 103 on three times it.
MORNING = [(100, 101, 98, 100.5, 1000), (100.5, 102, 99, 101, 1000), (101, 101.8, 100, 101.2, 1000),
           (101.2, 103, 101, 101.5, 800), (101.5, 102, 101.2, 102, 900), (102, 102.8, 101.9, 102.6, 1000),
           (102.6, 103.2, 102.4, 103, 3000)]


def bars_of(rows):
    return dt.five_minute(rows)[DAY.isoformat()]


def test_minutes_make_nse_five_minute_bars():
    bars = bars_of(rows_of(DAY, MORNING))
    assert [b["slot"] for b in bars] == list(range(7)) and dt.SESSION_BARS == 75
    first = bars[0]
    assert (first["start"], first["end"], first["o"], first["h"], first["l"], first["c"], first["v"]) == \
        (555, 560, 100, 101, 98, 100.5, 1000)
    # A minute before 09:15 or from 15:30 is not the session's.
    early = (int(datetime.combine(DAY, time(9, 14), tzinfo=IST).timestamp()), 1, 1, 1, 1, 1)
    late = (int(datetime.combine(DAY, time(15, 30), tzinfo=IST).timestamp()), 1, 1, 1, 1, 1)
    assert len(bars_of(rows_of(DAY, MORNING) + [early, late])) == 7
    # A bar counts once it has finished: its end passed and its last minute in (or a minute later).
    assert len(dt.closed_bars(bars, 9 * 60 + 49.5)) == 6 and len(dt.closed_bars(bars, 9 * 60 + 50)) == 7


def test_the_entry_is_the_first_close_above_the_range():
    bars = bars_of(rows_of(DAY, MORNING))
    got = dt.entry_check(bars, 9 * 60 + 45)
    # The wick to 103 and the close at exactly 102 are not entries; the 09:40 bar's close is.
    assert got["status"] == "triggered" and got["opening_range"]["high"] == 102 and got["opening_range"]["low"] == 98
    assert got["trigger"] == {"time": "09:45", "bar_start": "09:40", "slot": 5, "price": 102.6, "volume_x": 1.0,
                              "pct_over": 0.59}
    waiting = dt.entry_check(bars, 9 * 60 + 44)
    assert waiting["status"] == "waiting" and "₹0.00 under the range high ₹102.00" in waiting["reason"]
    assert waiting["forming"]["bar_start"] == "09:40"                          # not counted until it closes
    assert dt.entry_check(bars, 9 * 60 + 20)["status"] == "forming"
    assert dt.entry_check(bars, 9 * 60)["status"] == "not-open"
    # Twice the range's volume wanted: the 09:45 bar (three times) is the entry instead.
    heavy = dt.entry_check(bars, None, min_volume_x=2)
    assert heavy["trigger"]["time"] == "09:50" and heavy["trigger"]["volume_x"] == 3.0
    # No entries before 09:50: the same.
    assert dt.entry_check(bars, None, before="09:50")["trigger"]["time"] == "09:50"
    # A day that never closed above the range by 15:00: expired.
    flat = [(100, 102, 98, 100, 1000)] * 3 + [(100, 101, 99, 100, 1000)] * 72
    assert dt.entry_check(bars_of(rows_of(DAY, flat)), None)["status"] == "expired"


def test_the_exit_plan_and_its_refusals():
    plan = dt.exit_plan(entry=102.6, entry_min=585, or_high=102, or_low=98, target="2R")
    assert (plan["stop"], plan["risk_per_share"], plan["target"], plan["reward_risk"]) == (100.0, 2.6, 107.8, 2.0)
    assert plan["entry_time"] == "09:45" and plan["flat_by"] == "15:15"
    # The skill's TSLA numbers, on NSE's tick: (362.18 + 354.47) / 2 = 358.325 -> 358.30, down to the 0.05.
    tsla = dt.exit_plan(entry=364.18, entry_min=615, or_high=362.18, or_low=354.47, target="1R")
    assert (tsla["stop"], tsla["risk_per_share"], tsla["target"]) == (358.3, 5.88, 370.05)
    assert "down to the tick" in tsla["stop_why"]
    assert dt.exit_plan(entry=102.6, entry_min=585, or_high=102, or_low=98, stop_rule="or-low", target="1R")["stop"] == 98
    assert dt.exit_plan(entry=200, entry_min=600, stop_rule="pct", stop_value=1.5, target="1R")["stop"] == 197.0
    bars = bars_of(rows_of(DAY, MORNING))
    atr = dt.exit_plan(entry=102.6, entry_min=585, stop_rule="atr", stop_value=1, target="1R", bars_to_entry=bars[:6])
    assert "ATR of 5 five-minute bars" in atr["stop_why"] and atr["stop"] < 102.6
    for kwargs, said in (
        ({"stop_rule": "price", "stop_value": 103}, "not under the entry"),
        ({"stop_rule": "price", "stop_value": 102.58}, "too tight"),
        ({"stop_rule": "price", "stop_value": 100, "target_price": 101}, "not above the entry"),
        ({"stop_rule": "or-mid"}, "needs the opening range"),
    ):
        with pytest.raises(dt.PlanError, match=said):
            dt.exit_plan(entry=102.6, entry_min=585, **kwargs)
    with pytest.raises(dt.PlanError, match="at or after the flat-by time"):
        dt.exit_plan(entry=102.6, entry_min=15 * 60 + 15, or_high=102, or_low=98)


EXAMPLE = {"entry": 364.18, "stop": 358.32, "target": 370.04, "flat_by": "15:15"}
SMALL = dt.limits_of({"budget": 5000, "cash_buffer_pct": 10, "max_loss_per_trade": 50, "max_position_pct": 75,
                      "max_order": 4000, "min_order": 5, "max_daily_loss": 150})


def test_the_size_is_the_skills_and_the_limit_that_decides_it_is_said():
    sized = dt.size(EXAMPLE, SMALL)
    assert (sized["qty"], sized["value"], sized["max_loss"], sized["decided_by"]) == (8, 2913.44, 46.88, "max loss")
    assert [r["shares"] for r in sized["limits"]] == [8, 10, 10, 12]
    assert sized["order"]["side"] == "buy" and sized["order"]["product"] == "intraday"
    # 10:52's price 366.48: a bigger risk at the same stop, and reward:risk 0.44 - refused.
    with pytest.raises(dt.PlanError, match="reward:risk 0.44"):
        dt.size(EXAMPLE, SMALL, price_now=366.48)
    assert dt.size(EXAMPLE, SMALL, price_now=360.0)["price"] == 364.18          # a lower price never shrinks the risk
    with pytest.raises(dt.PlanError, match="zero shares"):
        dt.size({**EXAMPLE, "stop": 300.0, "target": 500.0}, SMALL)


def test_the_risk_check_passes_or_blocks_with_the_reasons():
    sized = dt.size(EXAMPLE, SMALL)
    ok = dt.risk_check(sized, EXAMPLE, SMALL, entry_min=615, market_open=True)
    assert ok["verdict"] == "PASS" and ok["max_loss"] == 46.88
    nine = {**sized, "qty": 9, "value": round(9 * 364.18, 2)}
    blocked = dt.risk_check(nine, EXAMPLE, SMALL, entry_min=615, market_open=True)
    assert blocked["verdict"] == "BLOCK" and blocked["blocked"] == ["loss"]
    assert "9 x ₹5.86 = ₹52.74 at the stop" in next(c["text"] for c in blocked["checks"] if c["check"] == "loss")
    early = dt.risk_check(sized, EXAMPLE, SMALL, entry_min=9 * 60 + 20, market_open=True)
    assert early["blocked"] == ["window"]
    busy = dt.risk_check(sized, EXAMPLE, SMALL, entry_min=615, market_open=True, trades_today=3, risk_today=120)
    assert busy["blocked"] == ["daily loss", "trades"]


def walk(n: int, seed: int = 3) -> list[tuple[str, list[dict]]]:
    rng = random.Random(seed)
    sessions = []
    for k in range(n):
        day = (DAY - timedelta(days=200 - 2 * k)).isoformat()
        price, minute_rows = 100.0, []
        bars = []
        for slot in range(dt.SESSION_BARS):
            o = price
            c = price * (1 + rng.gauss(0, 0.002))
            bars.append({"slot": slot, "start": dt.slot_start(slot), "end": dt.slot_start(slot) + 5, "o": o,
                         "h": max(o, c) * 1.001, "l": min(o, c) * 0.999, "c": c, "v": 1000, "last_minute": 0})
            price = c
        sessions.append((day, bars))
    return sessions


def test_the_time_machine_repeats_and_says_what_it_found():
    sessions = walk(25)
    plan = dt.exit_plan(entry=100.0, entry_min=585, stop_rule="price", stop_value=99.5, target="1R")
    first = dt.time_machine(sessions, plan, entry_slot=5, replays=2000)
    again = dt.time_machine(sessions, plan, entry_slot=5, replays=2000)
    mc = first["mc"]
    assert mc == again["mc"] and mc["seed"] == 19 and mc["until"] == "15:15" and mc["from"] == "09:45"
    assert abs(mc["p_target"] + mc["p_stop"] + mc["p_neither"] - 1) < 1e-3
    assert mc["bars_left"] == dt.last_slot("15:15") - 5 and len(mc["bands"]) == mc["bars_left"] + 1
    assert first["history"]["sessions"] == 25 and first["verdict"]
    assert dt.time_machine(sessions, plan, entry_slot=5, replays=2000, seed=7)["mc"] != mc
    with pytest.raises(dt.PlanError, match="needs at least 20"):
        dt.time_machine(sessions[:19], plan, entry_slot=5)
    # The verdict lines, as the skill words them (its TSLA run, and a 2R plan).
    coin = {"p_target": 0.294, "p_stop": 0.255, "p_neither": 0.451, "r_at_target": 1.0, "avg_R": 0.034, "until": "15:15"}
    assert dt.verdict(coin) == "Close to a coin flip: target first 29.4% vs stop first 25.5%."
    assert dt.verdict_notes(coin) == ["45.1% of the replays hit neither by 15:15; the price at 15:15 decides those."]
    two = {"p_target": 0.241, "p_stop": 0.505, "p_neither": 0.254, "r_at_target": 2.0, "avg_R": -0.2}
    assert dt.verdict(two).startswith("Close to break-even: at 2R the target has to come first in 33% of the replays "
                                      "that hit one side; it did in 32%")


def test_the_history_replays_the_same_rule_on_past_sessions():
    flat = [{"slot": s, "start": dt.slot_start(s), "end": dt.slot_start(s) + 5, "o": 100, "h": 100.5, "l": 99.5, "c": 100,
             "v": 1000, "last_minute": 0} for s in range(dt.SESSION_BARS)]
    won = [dict(b) for b in flat]
    won[3].update(c=101, h=101)                     # closes above the range (high 100.5) at 09:35
    for b in won[4:]:
        b.update(l=100.2)                           # stays over the stop (the midpoint, 100.00)
    won[6].update(h=102.5)                          # and reaches 1R (102.00)
    lost = [dict(b) for b in flat]
    lost[4].update(c=101, h=101)
    lost[7].update(l=99)                            # then the stop (the midpoint, 100.00)
    history = dt.history_replay([("2025-09-01", won), ("2025-09-02", lost), ("2025-09-03", flat)],
                                {"or_minutes": 15, "stop_rule": "or-mid", "stop_pct": None, "target_r": 1.0}, 71)
    assert (history["triggered"], history["target"], history["stop"], history["close"]) == (2, 1, 1, 0)
    assert history["trades"][0]["time"] == "09:35" and history["trades"][0]["stop"] == 100.0


def test_the_daily_setups_on_closes():
    rising = [100.0] * 15 + [100 + 1.2 * i for i in range(1, 11)] + [112.0, 112.5, 111.8, 112.2, 112.4]
    tags, numbers = dt.daily_setups(rising)
    assert "bull_flag" in tags and numbers["run_pct"] > 10
    assert "breakout_20d" in dt.daily_setups([100.0] * 29 + [105.0])[0]
    falling = [200 - 3 * i for i in range(30)]
    assert dt.daily_setups(falling)[0] == ["oversold"] and dt.rsi(falling) < 30
    bounce = falling[:-1] + [falling[-2] + 1]
    assert "oversold_bounce" in dt.daily_setups(bounce)[0]


class Calendar:
    def __init__(self, holidays=()):
        self.holidays = set(holidays)

    def is_trading_day(self, day):
        return day.weekday() < 5 and day not in self.holidays

    def previous_trading_day(self, day):
        day -= timedelta(days=1)
        while not self.is_trading_day(day):
            day -= timedelta(days=1)
        return day

    def is_market_open_at(self, moment):
        return self.is_trading_day(moment.date()) and time(9, 15) <= moment.time() < time(15, 30)


def test_the_day_looked_at(monkeypatch):
    monkeypatch.setattr(service, "_calendar", lambda: Calendar(holidays={date(2025, 10, 22)}))
    live = service.session_day(moment=datetime(2025, 10, 20, 10, 0, tzinfo=IST))
    assert live["day"] == DAY and live["now_min"] == 600 and not live["replay"] and live["market_open"]
    saturday = service.session_day(moment=datetime(2025, 10, 25, 11, 0, tzinfo=IST))
    assert saturday["day"] == date(2025, 10, 24) and saturday["now_min"] is None and saturday["replay"]
    before_open = service.session_day(moment=datetime(2025, 10, 21, 8, 0, tzinfo=IST))
    assert before_open["day"] == DAY                                          # the last session, replayed
    # A holiday or a weekend asked for: the session before it, and the note says so.
    holiday = service.session_day("2025-10-22", moment=datetime(2025, 10, 25, 11, 0, tzinfo=IST))
    assert holiday["day"] == date(2025, 10, 21) and holiday["replay"] and holiday["moved_from"] == "2025-10-22"
    assert holiday["note"].startswith("Wed 22 Oct 2025 was an NSE holiday - no session; showing Tue 21 Oct 2025, "
                                      "the session before it.")
    weekend = service.session_day("2025-10-19", moment=datetime(2025, 10, 25, 11, 0, tzinfo=IST))
    assert weekend["day"] == date(2025, 10, 17) and "Sun 19 Oct 2025 was a weekend" in weekend["note"]
    with pytest.raises(dt.PlanError, match="has not happened yet"):
        service.session_day("2025-10-27", moment=datetime(2025, 10, 25, 11, 0, tzinfo=IST))


def test_the_days_minutes_come_from_upstox_when_dhan_fails_or_sends_nothing(monkeypatch):
    from backend.market_data import dhan_client, live, upstox_client, upstox_history
    from backend.market_data.dhan_instruments import Instruments

    listed = Instruments(by_symbol={"TCS": 11536}, by_isin={})

    async def found():
        return listed

    monkeypatch.setattr("backend.market_data.dhan_instruments.instruments", found)
    monkeypatch.setattr(dhan_client, "configured", lambda: True)
    monkeypatch.setattr(upstox_client, "configured", lambda: True)
    monkeypatch.setattr(upstox_history, "equity_upstox_key", lambda listed_, symbol: "NSE_EQ|INE467B01029")
    rows = rows_of(DAY, MORNING)
    asked = []

    async def upstox(key, day, today):
        asked.append(("upstox", key))
        return rows

    monkeypatch.setattr(service, "_from_upstox", upstox)
    for dhan_answer, said in ((RuntimeError("DH-904 too many requests"), "Dhan: DH-904 too many requests"),
                              ([], "Dhan: no candles")):
        async def dhan(security_id, day, answer=dhan_answer):
            asked.append(("dhan", security_id))
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(service, "_from_dhan", dhan)
        live.cache.clear()
        got = asyncio.run(service.day_minutes("TCS", DAY, today=DAY))
        assert got["source"] == "Upstox" and got["rows"] == rows and got["errors"] == [said]

    async def dhan_ok(security_id, day):
        return rows

    monkeypatch.setattr(service, "_from_dhan", dhan_ok)
    live.cache.clear()
    asked.clear()
    assert asyncio.run(service.day_minutes("TCS", DAY, today=DAY))["source"] == "Dhan" and asked == []
    # Nothing from either: said, and not kept (the next look asks again).
    monkeypatch.setattr(upstox_client, "configured", lambda: False)

    async def dhan_empty(security_id, day):
        return []

    monkeypatch.setattr(service, "_from_dhan", dhan_empty)
    live.cache.clear()
    nothing = asyncio.run(service.day_minutes("TCS", DAY, today=DAY))
    assert nothing["rows"] == [] and nothing["errors"] == ["Dhan: no candles"]
    monkeypatch.setattr(service, "_from_dhan", dhan_ok)
    assert asyncio.run(service.day_minutes("TCS", DAY, today=DAY))["source"] == "Dhan"


@pytest.fixture
def trader(make_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(service, "now_ist", lambda: datetime(2025, 10, 24, 18, 0, tzinfo=IST))
    monkeypatch.setattr(service, "_calendar", lambda: Calendar())
    day_rows = rows_of(DAY, MORNING + [(103, 103.2, 102.8, 103, 1000)] * 68)

    async def minutes(symbol, day, today=None):
        return {"rows": day_rows if day == DAY else [], "source": "Dhan", "errors": []}

    monkeypatch.setattr(service, "day_minutes", minutes)

    async def past(symbol, day):
        return {"sessions": walk(25), "short": [], "note": None}

    monkeypatch.setattr(service, "past_sessions", past)
    client = make_client()
    assert _signup(client, "trader1").status_code == 303
    return client


def test_one_stocks_trade_through_the_route(trader):
    got = trader.get("/api/day-trader/stock/tcs", params={
        "day": DAY.isoformat(), "target": "1R", "budget": 50000, "max_loss_per_trade": 500, "max_order": 40000}).json()
    assert got["symbol"] == "TCS" and got["name"] == "Tata Consultancy Services Limited" and got["replay"]
    assert got["entry"]["status"] == "triggered" and got["entry"]["trigger"]["time"] == "09:45"
    plan = got["plan"]
    assert (plan["entry"], plan["stop"], plan["target"]) == (102.6, 100.0, 105.2)
    size = got["size"]
    assert size["qty"] == 192 and size["decided_by"] == "max loss" and size["max_loss"] == 499.2     # 500 // 2.6
    assert got["risk"]["verdict"] == "PASS"
    # Planned ahead at a price of your own, a day with no prices, a time that is not HH:MM, a stock that is not listed.
    ahead = trader.get("/api/day-trader/stock/TCS", params={"day": DAY.isoformat(), "entry": 103.5, "entry_time": "10:00",
                                                          "stop": "pct", "stop_value": 1}).json()
    assert ahead["plan"]["planned_ahead"] and ahead["plan"]["stop"] == 102.45
    empty = trader.get("/api/day-trader/stock/TCS", params={"day": "2025-10-21"}).json()
    assert empty["entry"]["status"] == "no-data" and "no entry yet" in empty["plan_error"]
    assert trader.get("/api/day-trader/stock/TCS", params={"flat_by": "late"}).status_code == 400
    assert trader.get("/api/day-trader/stock/NOPE").status_code == 404
    future = trader.get("/api/day-trader/stock/TCS", params={"day": "2025-10-25"})           # tomorrow
    assert future.status_code == 400 and "has not happened yet" in future.json()["detail"]
    sunday = trader.get("/api/day-trader/stock/TCS", params={"day": "2025-10-19"}).json()   # the Friday before it
    assert sunday["day"] == "2025-10-17" and "Sun 19 Oct 2025 was a weekend" in sunday["note"]


def test_the_time_machine_through_the_route(trader):
    got = trader.get("/api/day-trader/stock/TCS/time-machine", params={"day": DAY.isoformat(), "replays": 1000}).json()
    assert got["mc"]["replays"] == 1000 and got["mc"]["from"] == "09:45" and got["sessions"] == 25
    assert "sample_paths" not in got["mc"] and got["verdict"] and got["plan"]["entry"] == 102.6
    refused = trader.get("/api/day-trader/stock/TCS/time-machine", params={"day": "2025-10-21"})
    assert refused.status_code == 400 and "no entry yet" in refused.json()["detail"]


def test_the_daily_scan_reads_nses_closes(trader):
    db = get_state().db
    tcs = db.query_one("SELECT id FROM securities WHERE nse_symbol = 'TCS'")["id"]
    reliance = db.query_one("SELECT id FROM securities WHERE nse_symbol = 'RELIANCE'")["id"]
    db.execute("UPDATE securities SET index_membership_json = ? WHERE id IN (?, ?)", ['["NIFTY50"]', tcs, reliance])
    day = date(2025, 8, 1)
    n = 0
    while n < 35:
        if day.weekday() < 5:
            for security_id, close in ((tcs, 3000.0 if n < 34 else 3100.0), (reliance, 1400.0)):
                db.insert("daily_quotes", {"security_id": security_id, "trading_date": day.isoformat(), "close": close,
                                           "open": close, "high": close, "low": close, "volume": 500000,
                                           "created_at": to_db(datetime(2025, 10, 1, tzinfo=IST))})
            n += 1
        day += timedelta(days=1)
    got = trader.get("/api/day-trader/scan/daily", params={"universe": "nifty50"}).json()
    assert got["scanned"] == 2 and got["days_kept"] == 35 and [h["symbol"] for h in got["hits"]] == ["TCS"]
    assert got["hits"][0]["setups"] == ["breakout_20d"] and got["hits"][0]["names"] == ["20-day closing-high breakout"]
    thin = trader.get("/api/day-trader/scan/daily", params={"min_volume": 1000000}).json()
    assert thin["illiquid"] == 2 and thin["hits"] == []
    assert trader.get("/api/day-trader/scan/daily", params={"universe": "moon"}).status_code == 400


def test_the_opening_range_scan(monkeypatch):
    rows = {"TCS": rows_of(DAY, MORNING), "INFY": rows_of(DAY, [(100, 101, 99, 100, 1000)] * 7),
            "HOLE": rows_of(DAY, MORNING[:2]) + rows_of(DAY, MORNING[3:], first_slot=3)}

    async def minutes(symbol, day, today=None):
        return {"rows": rows.get(symbol, []), "source": "Dhan", "errors": [] if symbol in rows else ["Dhan: no candles"]}

    monkeypatch.setattr(service, "day_minutes", minutes)
    monkeypatch.setattr(service, "_calendar", lambda: Calendar())
    monkeypatch.setattr(service, "members", lambda db, universe: [
        {"id": i, "nse_symbol": s, "company_name": s} for i, s in enumerate(("TCS", "INFY", "HOLE", "GONE"))])
    got = asyncio.run(service.orb_scan(None, "nifty50", moment=datetime(2025, 10, 20, 9, 51, tzinfo=IST)))
    assert (got["requested"], got["fetched"], got["usable"]) == (4, 3, 2)        # a gap is a halt or a thin stock
    assert [(h["symbol"], h["time"], h["price"]) for h in got["hits"]] == [("TCS", "09:45", 102.6)]
    assert got["failed"] == ["GONE: Dhan: no candles"]
    with pytest.raises(dt.PlanError, match="too early"):
        asyncio.run(service.orb_scan(None, "nifty50", moment=datetime(2025, 10, 20, 9, 30, tzinfo=IST)))
    with pytest.raises(dt.PlanError, match="NIFTY 50 or the F&O"):
        asyncio.run(service.orb_scan(None, "nifty500"))


def test_nothing_here_places_an_order():
    import inspect

    from backend.api.routes import day_trader as route

    source = inspect.getsource(dt) + inspect.getsource(service) + inspect.getsource(route)
    for word in ("place_order", "/orders", "placeorder", "order/place"):
        assert word not in source.lower()
    assert {r.path for r in route.router.routes} == {"/day-trader/scan/daily", "/day-trader/scan/orb",
                                                     "/day-trader/jobs/{job_id}", "/day-trader/stock/{symbol}",
                                                     "/day-trader/stock/{symbol}/time-machine"}
