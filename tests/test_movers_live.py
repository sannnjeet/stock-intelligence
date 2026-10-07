"""Stock Movers and "Why Is This Stock Moving?" with live prices.

What must hold:

* a stock's move from the previous close alerts as it crosses each step (5%, 7%,
  10% ...) - once a step a day, the next step even inside the cooldown, and not
  again after a restart (the steps already alerted are read back);
* a volatility alert needs a real price move behind it, not a quiet stock's few
  trades after a still stretch;
* "market-wide" counts other stocks' price moves the same way - not volume or
  volatility readings, not moves the other way - and needs 25 of them;
* the investigations list searches every investigation, shows each stock's move
  now (live) beside its move then, and "Investigate now" runs one from the live
  price, dated from the day's low.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from backend.investigation.engine import MARKET_WIDE_MIN_STOCKS
from backend.models.enums import ConclusionCode, MovementDirection, ReferenceType, TriggerType
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.movement_scanner.scanner import MovementScanner, PricePoint, Series, Trigger
from backend.utils.timeutils import IST
from tests.test_investigation import MOVE_START, MOVE_TRIGGER, investigate, world  # noqa: F401 - fixture

START = datetime(2026, 10, 7, 10, 0, tzinfo=IST)


def scanner_of(settings, **changes):
    config = deepcopy(settings.movement_alerts)
    config.windows = config.windows[:1]
    for key, value in changes.items():
        setattr(config, key, value)
    return MovementScanner(config)


def series_at(price, *, prev_close=100.0, minutes=0, points=None):
    series = Series(security_id=7, symbol="PVRINOX", prev_close=prev_close, day_open=prev_close)
    for k, p in enumerate(points or [price]):
        series.add(PricePoint(ts=START + timedelta(minutes=minutes + k), price=p), keep_minutes=600)
    return series


def day_moves(result):
    return [t for t in result.triggers if t.trigger_type == TriggerType.DAY_MOVE.value]


def test_each_step_of_the_days_move_alerts_once(settings):
    scanner = scanner_of(settings)
    climb = [100.0, 101.0, 102.5, 104.0, 105.5]
    first = day_moves(scanner.scan({7: series_at(None, points=climb)}, now=START + timedelta(minutes=5)))
    assert [(t.threshold_pct, round(t.change_pct, 1)) for t in first] == [(5.0, 5.5)]
    assert first[0].reference_type == ReferenceType.PREV_CLOSE.value and first[0].start_time == START
    assert "past 5% from the previous close" in first[0].describe()
    # The same step again: nothing. The next step ten minutes later - inside the cooldown - alerts.
    assert not day_moves(scanner.scan({7: series_at(None, points=climb + [106.0])}, now=START + timedelta(minutes=6)))
    later = day_moves(scanner.scan({7: series_at(None, points=climb + [106.0, 109.2])}, now=START + timedelta(minutes=16)))
    assert [t.threshold_pct for t in later] == [7.0]


def test_steps_already_alerted_are_not_alerted_again_after_a_restart(settings):
    scanner = scanner_of(settings)
    scanner.remember_day_moves([(7, "2026-10-07", "up", 7.0)])
    assert not day_moves(scanner.scan({7: series_at(109.0)}, now=START))
    assert [t.threshold_pct for t in day_moves(scanner.scan({7: series_at(110.5)}, now=START))] == [10.0]


def test_a_step_beyond_the_stocks_band_is_skipped(settings):
    scanner = scanner_of(settings)
    banded = series_at(106.0)
    banded.price_band_pct = 5.0
    assert [t.threshold_pct for t in day_moves(scanner.scan({7: banded}, now=START))] == [5.0]
    banded = series_at(108.0, minutes=1)
    banded.price_band_pct = 5.0
    assert not day_moves(scanner.scan({7: banded}, now=START + timedelta(minutes=1)))


def _volatility(result):
    return [t for t in result.triggers if t.trigger_type == TriggerType.VOLATILITY_EXPANSION.value]


def test_a_volatility_alert_needs_a_real_move(settings):
    scanner = scanner_of(settings, day_move_steps=[])
    quiet = [100.0] * 14 + [100.0, 100.05, 99.95, 100.1, 99.9, 100.2, 100.0]          # big ratio, tiny move
    assert not _volatility(scanner.scan({7: series_at(None, points=quiet)}, now=START + timedelta(minutes=21)))
    real = [100.0, 100.02] * 7 + [100.0, 100.4, 100.1, 100.9, 100.5, 101.4, 101.6]      # 1.6% in the last stretch
    assert _volatility(scanner.scan({7: series_at(None, points=real)}, now=START + timedelta(minutes=21)))


def _alert(db, security, trigger_type, direction=MovementDirection.UP.value):
    from backend.database.repositories.securities import SecurityRepository  # noqa: F401

    MovementAlertRepository(db).store(Trigger(
        security_id=security, symbol=f"S{security}", trigger_type=trigger_type, direction=direction,
        reference_type=ReferenceType.ROLLING_LOW.value, window_minutes=None, threshold_pct=2.5,
        start_time=MOVE_START, trigger_time=MOVE_TRIGGER, price_start=100.0, price_trigger=101.0, change_pct=1.0))


def _others(db, count, tag):
    from backend.database.repositories.securities import SecurityRepository

    repo = SecurityRepository(db)
    return [repo.upsert_from_exchange(isin=f"INE{tag}{i:03d}A01019", nse_symbol=f"{tag}{i}",
                                      company_name=f"{tag} {i} Limited")[0] for i in range(count)]


def test_market_wide_counts_only_price_moves_the_same_way(db, world):  # noqa: F811
    assert MARKET_WIDE_MIN_STOCKS == 25
    for other in _others(db, 40, "VOL"):
        _alert(db, other, TriggerType.VOLATILITY_EXPANSION.value)       # readings, not moves
    for other in _others(db, 30, "DWN"):
        _alert(db, other, TriggerType.PRICE_WINDOW.value, MovementDirection.DOWN.value)   # the other way
    result = investigate(db, world)
    assert result.market_movers == 0 and result.conclusion_code != ConclusionCode.MARKET_WIDE_MOVEMENT.value
    for other in _others(db, 25, "UPM"):
        _alert(db, other, TriggerType.DAY_MOVE.value)
    assert investigate(db, world).conclusion_code == ConclusionCode.MARKET_WIDE_MOVEMENT.value


# --------------------------------------------------------------------------- #
# the tab's API
# --------------------------------------------------------------------------- #

@pytest.fixture
def client(db, settings, calendar, registry, world):  # noqa: F811
    from fastapi.testclient import TestClient

    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry, run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


def test_the_list_searches_and_shows_the_move_now(client, db, world, monkeypatch):  # noqa: F811
    from backend.investigation import InvestigationService
    from backend.market_data import live, live_session

    service = InvestigationService(db)
    service.investigate_security(world["tcs"], movement_start_at=MOVE_START, change_pct=4.93)
    monkeypatch.setattr(live, "configured", lambda: True)

    async def quotes(members):
        return {m["id"]: {"last": 3520.0, "change_pct": 9.1, "source": "Upstox"} for m in members}

    monkeypatch.setattr(live_session, "equity_quotes", quotes)
    payload = client.get("/api/investigations", params={"q": "tcs"}).json()
    (row,) = payload["investigations"]
    assert row["change_pct"] == 4.93 and row["now"] == {"last": 3520.0, "change_pct": 9.1, "source": "Upstox"}
    assert payload["live_as_of"]
    assert client.get("/api/investigations", params={"q": "nothing-like-it"}).json()["investigations"] == []


def test_investigate_now_from_the_live_price(client, db, world, monkeypatch):  # noqa: F811
    from backend.api.routes import investigations as route
    from backend.market_data import live, live_session

    monkeypatch.setattr(live, "configured", lambda: True)
    asked = {}

    async def quotes(members):
        asked["members"] = members
        return {m["id"]: {"last": 3520.0, "change_pct": 9.1, "volume": 4000, "source": "Upstox"} for m in members}

    monkeypatch.setattr(live_session, "equity_quotes", quotes)
    low_at = datetime(2026, 10, 7, 10, 41, tzinfo=IST)

    async def move_start(isin, up, today_open):
        asked["up"] = up
        return low_at, "the day's low"

    monkeypatch.setattr(route, "_move_start", move_start)
    symbol = db.query_one("SELECT nse_symbol FROM securities WHERE id = ?", [world["tcs"]])["nse_symbol"]
    body = client.post("/api/investigations/now", json={"symbol": symbol.lower()}).json()
    assert body["investigation_id"] and body["movement"]["change_pct"] == 9.1
    assert body["live"]["change_pct"] == 9.1 and body["live"]["move_began"] == "the day's low" and asked["up"] is True
    assert asked["members"][0]["symbol"] == symbol
    stored = client.get(f"/api/investigations/{body['investigation_id']}").json()
    assert stored["movement"]["start_at"].startswith("2026-10-07")

    assert client.post("/api/investigations/now", json={"symbol": "NOSUCH"}).status_code == 404
    monkeypatch.setattr(live, "configured", lambda: False)
    assert client.post("/api/investigations/now", json={"symbol": symbol}).status_code == 409


def test_the_move_begins_at_the_days_low(monkeypatch):
    from backend.api.routes import investigations as route
    from backend.market_data import upstox_client, upstox_history

    monkeypatch.setattr(upstox_client, "token", lambda: "eyJ-UPSTOX")
    base = int(datetime(2026, 10, 7, 9, 15, tzinfo=IST).timestamp())

    async def candles(upstox, key, unit, interval, start, end, today):
        assert key == "NSE_EQ|INE000000001"
        return {"timestamp": [base, base + 60, base + 120], "low": [1500.0, 1490.0, 1520.0],
                "high": [1510.0, 1500.0, 1600.0]}

    monkeypatch.setattr(upstox_history, "candles", candles)
    opening = datetime(2026, 10, 7, 9, 15, tzinfo=IST)
    start, began = asyncio.run(route._move_start("INE000000001", True, opening))
    assert start == datetime.fromtimestamp(base + 60, tz=IST) and began == "the day's low"
    start, began = asyncio.run(route._move_start(None, True, opening))
    assert start == opening and began.startswith("the open")
