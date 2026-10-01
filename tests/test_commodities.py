"""The Commodities tab: MCX prices and commodity news.

What must hold:

* a story is a commodity story because it names a commodity or its market -
  "Oil India" or "Goldman Sachs" do not make it one;
* the commodity feeds show on this tab, not in Global News;
* each commodity is priced through its nearest contract with more than three
  days left, named on the row; without a Dhan token no price is invented.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.commodities import market
from backend.commodities.news import classify
from backend.database.repositories.articles import ArticleRepository
from backend.market_data import dhan_client, live
from backend.market_data.dhan_instruments import Instruments, parse_master
from backend.models.enums import ConfirmationStatus
from backend.sources.base import RawItem
from backend.utils.timeutils import now_utc
from tests.test_global_news import _register


@pytest.mark.parametrize("headline, families", [
    ("Gold prices flat ahead of US jobs data", ["precious"]),
    ("Oil prices rise as OPEC+ weighs output cuts", ["energy"]),
    ("Copper hits two-year high on China demand", ["base"]),
    ("Cotton sowing lags as monsoon stalls", ["agri"]),
    ("Gold and crude rally as the dollar weakens", ["precious", "energy"]),
    ("MCX to launch new electricity futures contract", ["other"]),
    ("Oil India Q2 profit rises 12%", []),
    ("Goldman Sachs upgrades Infosys", []),
    ("Reliance price target raised by Jefferies", []),
])
def test_what_is_a_commodity_story(headline, families):
    assert classify(headline) == families


def test_everything_from_a_commodity_feed_is_kept():
    assert classify("Russia steps up exports to China", source="commodity_businessline") == ["other"]
    assert classify("Russia steps up exports to China", "sunflower oil shipments", source="commodity_businessline") == ["agri"]


def test_a_passing_word_in_a_news_summary_does_not_make_a_commodity_story():
    assert classify("Multi-agency rescue averts major incident off Odisha coast", "a crude oil tanker ran aground") == []
    assert classify("Why is oil at $100 if Trump is winning?") == ["energy"]


MASTER = (
    "EXCH_ID,SEGMENT,SECURITY_ID,ISIN,INSTRUMENT,UNDERLYING_SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,"
    "DISPLAY_NAME,INSTRUMENT_TYPE,SERIES,LOT_SIZE,SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE\n"
    "MCX,M,559933,,FUTCOM,,GOLD,GOLD,GOLD FEB FUT,FUTCOM,,1.0,2027-02-05,,\n"
    "MCX,M,483079,,FUTCOM,,GOLD,GOLD,GOLD OCT FUT,FUTCOM,,1.0,2026-10-05,,\n"
    "MCX,M,495213,,FUTCOM,,GOLD,GOLD,GOLD DEC FUT,FUTCOM,,1.0,2026-12-04,,\n"
    "MCX,M,569900,,FUTCOM,,CRUDEOIL,CRUDEOIL,CRUDEOIL OCT FUT,FUTCOM,,1.0,2026-10-19,,\n"
)


def test_mcx_futures_are_read_from_the_instrument_list():
    parsed = parse_master(MASTER)
    assert [c["name"] for c in parsed.commodities["GOLD"]] == ["GOLD OCT FUT", "GOLD DEC FUT", "GOLD FEB FUT"]


def test_a_contract_about_to_expire_is_rolled():
    gold = parse_master(MASTER).commodities["GOLD"]
    assert market.pick_contract(gold, date(2026, 10, 1))["name"] == "GOLD OCT FUT"   # 4 days left
    assert market.pick_contract(gold, date(2026, 10, 2))["name"] == "GOLD DEC FUT"   # 3 days left: rolled
    assert market.pick_contract(gold, date(2027, 3, 1)) is None


def test_without_a_token_no_price_is_shown():
    result = asyncio.run(market.prices(parse_master(MASTER), today=date(2026, 10, 1)))
    gold = next(item for item in result["items"] if item["symbol"] == "GOLD")
    assert gold["contract"] == "GOLD OCT FUT" and "last" not in gold
    assert not result["live"] and "Dhan token" in result["note"]
    silver = next(item for item in result["items"] if item["symbol"] == "SILVER")
    assert silver["contract"] is None  # not in this list


def test_live_mcx_prices(monkeypatch):
    monkeypatch.setattr(dhan_client, "credentials", lambda: ("1100000001", "token"))
    asked = {}

    async def quotes(segment, ids, *, full=False):
        asked.update(segment=segment, ids=sorted(ids))
        return {483079: {"last_price": 75500.0, "ohlc": {"open": 75000, "high": 75800, "low": 74900, "close": 75000.0},
                         "volume": 1200, "oi": 9000}}

    monkeypatch.setattr(live, "dhan_quotes", quotes)
    result = asyncio.run(market.prices(parse_master(MASTER), today=date(2026, 10, 1)))
    assert asked == {"segment": "MCX_COMM", "ids": [483079, 569900]}
    gold = next(item for item in result["items"] if item["symbol"] == "GOLD")
    assert gold["last"] == 75500.0 and gold["change_pct"] == pytest.approx(0.67) and gold["oi"] == 9000
    assert result["live"] and result["priced"] == 1


# --------------------------------------------------------------------------- #
# /api/commodities
# --------------------------------------------------------------------------- #

@pytest.fixture
def client(db, settings, calendar, registry, monkeypatch):
    feed = _register(db, "commodity_businessline")
    world = _register(db, "cnbc_markets")
    paper = _register(db, "economic_times_markets", group="news")
    repo = ArticleRepository(db)
    now = now_utc()
    for source_id, headline, minutes in (
        (feed, "Today's Gold Rate in India: gold prices down in Delhi", 5),
        (world, "Oil prices climb as OPEC+ holds output steady", 10),
        (paper, "Oil prices climb as OPEC+ holds output steady", 12),
        (paper, "Copper and zinc rally on Chinese stimulus", 20),
        (paper, "Nifty ends higher; banks lead", 25),
        (world, "Nasdaq hits record high", 30),
    ):
        repo.store(
            RawItem(source_name="x", original_headline=headline, url=f"https://example.test/{source_id}/{minutes}",
                    published_at=now - timedelta(minutes=minutes)),
            source_id=source_id, status=ConfirmationStatus.REPORTED, display_headline=headline, is_relevant=True,
        )
    from backend.api.routes import commodities as route

    async def no_instruments():
        return Instruments()

    monkeypatch.setattr(route, "instruments", no_instruments)
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry, run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


def test_commodity_news_is_grouped_and_deduplicated(client):
    payload = client.get("/api/commodities/news").json()
    headlines = [item["headline"] for item in payload["items"]]
    assert headlines == [
        "Today's Gold Rate in India: gold prices down in Delhi",
        "Oil prices climb as OPEC+ holds output steady",
        "Copper and zinc rally on Chinese stimulus",
    ]
    oil = payload["items"][1]
    assert oil["families"] == ["energy"] and len(oil["also_in"]) == 1
    counts = {f["id"]: f["count"] for f in payload["families"]}
    assert counts == {"all": 3, "precious": 1, "energy": 1, "base": 1, "agri": 0, "other": 0}
    energy = client.get("/api/commodities/news", params={"family": "energy"}).json()
    assert [item["headline"] for item in energy["items"]] == ["Oil prices climb as OPEC+ holds output steady"]
    assert client.get("/api/commodities/news", params={"family": "crypto"}).status_code == 400


def test_commodity_feeds_stay_out_of_global_news(client):
    headlines = [item["headline"] for item in client.get("/api/global", params={"section": "news"}).json()["items"]]
    assert "Today's Gold Rate in India: gold prices down in Delhi" not in headlines
    assert "Nasdaq hits record high" in headlines


def test_the_market_view_and_the_tab(client):
    payload = client.get("/api/commodities/market").json()
    assert not payload["live"] and len(payload["items"]) == len(market.CONTRACTS)
    ids = [section["id"] for section in client.get("/api/sections").json()["sections"]]
    assert "commodities" in ids


def test_the_commodity_feeds_are_configured(registry):
    names = {spec.name for spec in registry.specs(group="global") if spec.name.startswith("commodity_")}
    assert names == {"commodity_economic_times", "commodity_businessline", "commodity_oilprice"}
