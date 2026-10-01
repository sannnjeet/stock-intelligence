"""Hot Stocks -> Upgrades & Downgrades: brokers' calls read from headlines.

What must hold:

* only a headline in a recognised shape, naming a recognised broker and one
  stock, is a call - a broker's own news, or a list of picks, is not;
* a call is matched to a listed stock only when the name is certain;
* the same call from several outlets is one row with every link kept;
* an upgrade or downgrade is what the headline says, or a rating better or
  worse than that broker's previous call on the stock;
* upside is the target against the last close, and says so.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from backend.brokers import board
from backend.brokers.calls import parse
from backend.database.repositories.articles import ArticleRepository
from backend.database.repositories.market import DailyQuoteRepository
from backend.database.repositories.securities import SecurityRepository
from backend.models.enums import ConfirmationStatus
from backend.sources.base import RawItem
from backend.api.state import set_state
from backend.utils.timeutils import now_utc
from tests.test_api_market import StubProvider, make_client
from tests.test_global_news import _register


@pytest.mark.parametrize("headline, expected", [
    ("Buy Petronet LNG; target of Rs 362: Motilal Oswal", ("Petronet LNG", "Motilal Oswal", "BUY", "call", 362.0, None)),
    ("Accumulate Voltas; target of Rs 1,258: Prabhudas Lilladher", ("Voltas", "Prabhudas Lilladher", "ACCUMULATE", "call", 1258.0, None)),
    ("Neutral PB Fintech; target of Rs 1150: Motilal Oswal", ("PB Fintech", "Motilal Oswal", "NEUTRAL", "call", 1150.0, None)),
    ("Nomura initiates coverage on Allied Blenders with Buy rating, sees up to 20% upside",
     ("Allied Blenders", "Nomura", "BUY", "initiate", None, None)),
    ("JPMorgan downgrades Syrma SGS to 'Neutral' after a strong run", ("Syrma SGS", "JPMorgan", "NEUTRAL", "downgrade", None, None)),
    ("Bajaj Finance shares rise 3% as UBS upgrades to 'neutral', raises target price",
     ("Bajaj Finance", "UBS", "NEUTRAL", "upgrade", None, None)),
    ("Great Eastern Shipping rises 3% as Nomura retains Buy; projects up to 28%", ("Great Eastern Shipping", "Nomura", "BUY", "maintain", None, None)),
    ("Goldman Sachs raises target price on Eternal to Rs 400", ("Eternal", "Goldman Sachs", None, "target_raised", 400.0, None)),
    ("Allied Blenders in high spirits: Nomura sees 18% upside from premiumisation push",
     ("Allied Blenders", "Nomura", None, "call", None, 18.0)),
])
def test_calls_are_read_from_headlines(headline, expected):
    call = parse(headline)
    assert call is not None
    assert (call.stock, call.broker, call.rating, call.action, call.target, call.upside_stated) == expected


@pytest.mark.parametrize("headline", [
    "Jefferies quarterly profit jumps on deal surge, equities trading strength",
    "HSBC makes big India push for affluent clients",
    "6 'Buy' recommendations by Nuvama, with 17% to 51% upside potential",
    "Syrma, Cyient, Avalon: JPMorgan downgrades all 3 despite 47% EPS growth",
    "Suzlon to Premier Energies: Ambit sees up to 40% upside but flags solar margin risks",
    "ITC Hotels vs Leela Hotels: Jefferies sees up to 32% upside in one",
    "Motilal Oswal sees up to 54% upside in this plastic product stock under Rs 300",
    "Buy Sambhv Steel Tubes; target of Rs 210: Some Unknown Advisers",
    "Nifty ends higher; banks lead",
])
def test_these_are_not_one_brokers_call_on_one_stock(headline):
    assert parse(headline) is None


# --------------------------------------------------------------------------- #
# the board
# --------------------------------------------------------------------------- #

@pytest.fixture
def market(db):
    # The registry is not synced first: the test's sources are registered by
    # add_articles, and re-registering an existing one does not return its id.
    securities = SecurityRepository(db)
    quotes = DailyQuoteRepository(db)
    ids = {}
    for n, (symbol, name) in enumerate((("PETRONET", "Petronet LNG Limited"), ("VOLTAS", "Voltas Limited"),
                                        ("ABDL", "Allied Blenders and Distillers Limited"))):
        ids[symbol], _, _ = securities.upsert_from_exchange(isin=f"INE30000{n}A01", nse_symbol=symbol, company_name=name)
    quotes.store(security_id=ids["PETRONET"], trading_date="2026-09-30", prev_close=290.0, open=290.0, high=291.0,
                 low=288.0, close=289.6, volume=1000, provider="nse_bhavcopy")
    return ids


def add_articles(db, items):
    sources = {}
    repo = ArticleRepository(db)
    now = now_utc()
    for source, headline, days_ago in items:
        if source not in sources:
            sources[source] = _register(db, source, group="news")
        repo.store(
            RawItem(source_name="x", original_headline=headline, url=f"https://example.test/{source}/{abs(hash(headline)) % 10**8}",
                    published_at=now - timedelta(days=days_ago)),
            source_id=sources[source], status=ConfirmationStatus.REPORTED, display_headline=headline, is_relevant=True,
        )


def test_the_board(db, market):
    add_articles(db, [
        ("moneycontrol_news_sitemap", "Accumulate Petronet LNG; target of Rs 302: Prabhudas Lilladher", 20),
        ("moneycontrol_news_sitemap", "Buy Petronet LNG; target of Rs 362: Prabhudas Lilladher", 2),
        ("economic_times_markets", "Nomura initiates coverage on Allied Blenders with Buy rating", 1),
        ("financial_express_news_sitemap", "Nomura initiates coverage on Allied Blenders with Buy rating", 1),
        ("mint_markets", "Buy National Stock Exchange; target of Rs 2050: Emkay Global Financial", 3),
        ("mint_markets", "Nifty ends higher; banks lead", 1),
    ])
    assert board.scan(db) == 5
    assert board.scan(db) == 0  # only new articles are read

    result = board.board(db, period="1M")
    calls: dict = {}
    for call in result["calls"]:  # newest first: keep each stock's latest
        calls.setdefault(call["stock"], call)
    assert set(calls) == {"Petronet LNG", "Allied Blenders", "National Stock Exchange"}

    petronet = calls["Petronet LNG"]
    assert petronet["symbol"] == "PETRONET" and petronet["action"] == "upgrade" and petronet["derived"]
    assert petronet["previous"]["rating"] == "ACCUMULATE"
    assert petronet["upside_pct"] == pytest.approx((362 / 289.6 - 1) * 100, abs=0.05)
    assert petronet["upside_from"] == "last close"

    allied = calls["Allied Blenders"]
    assert allied["symbol"] == "ABDL" and allied["action"] == "initiate" and len(allied["also_in"]) == 1

    assert calls["National Stock Exchange"]["symbol"] is None  # not listed: left unmatched

    assert [c["stock"] for c in board.board(db, kind="upgrades")["calls"]] == ["Petronet LNG"]
    assert [c["stock"] for c in board.board(db, kind="initiations")["calls"]] == ["Allied Blenders"]
    assert board.board(db, kind="sell")["calls"] == []
    assert [c["stock"] for c in board.board(db, broker="Nomura")["calls"]] == ["Allied Blenders"]
    assert [c["rating"] for c in board.board(db, q="petronet")["calls"]] == ["BUY", "ACCUMULATE"]
    # The Accumulate call is older than a week.
    assert {s["rating"]: s["calls"] for s in board.board(db, period="1W")["sentiment"]}["BUY"] == 3
    assert result["counts"]["all"] == 4 and result["most"]["buys"][0]["stock"] in {"PETRONET", "ABDL"}


def test_a_new_parser_reads_everything_again(db, market, monkeypatch):
    add_articles(db, [("mint_markets", "Buy Voltas; target of Rs 1300: Motilal Oswal", 1)])
    board.scan(db)
    monkeypatch.setattr(board, "PARSER_VERSION", board.PARSER_VERSION + 1)
    assert board.scan(db) == 1
    assert db.scalar("SELECT COUNT(*) FROM broker_calls") == 1


def test_the_endpoint(db, settings, calendar, registry, market):
    add_articles(db, [("mint_markets", "Buy Voltas; target of Rs 1300: Motilal Oswal", 1)])
    with make_client(db, settings, calendar, registry, provider=StubProvider("eod")) as client:
        payload = client.get("/api/brokers/calls", params={"period": "1W"}).json()
        assert [c["symbol"] for c in payload["calls"]] == ["VOLTAS"]
        assert client.get("/api/brokers/calls", params={"period": "2D"}).status_code == 400
        assert client.get("/api/brokers/calls", params={"kind": "hot"}).status_code == 400
    set_state(None)
