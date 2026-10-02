"""The Stock Analysis tab's search and company data.

What must hold:

* search finds a stock by exact or partial symbol or name, and by a close
  spelling ("relaince" -> RELIANCE first), saying when it guessed;
* the profile comes from Wikidata (found by ISIN) and Wikipedia's summary,
  with the names of the people and places, the website and the links;
* BharatStock's ratios, statements and shareholding are fetched with the key
  in a header only, kept (a second look asks nothing), and its refusals are
  explained without the key; an older copy is shown when a fresh one fails;
* without a key the page is told what is needed.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from backend.analysis import company, stock
from backend.api.state import get_state
from backend.database.repositories.securities import SecurityRepository
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures


@pytest.fixture
def listed(db):
    repo = SecurityRepository(db)
    for isin, symbol, name in (("INE002A01018", "RELIANCE", "Reliance Industries Limited"),
                               ("INE330H01018", "RCOM", "Reliance Communications Limited"),
                               ("INE009A01021", "INFY", "Infosys Limited"),
                               ("INE040A01034", "HDFCBANK", "HDFC Bank Limited")):
        repo.upsert_from_exchange(isin=isin, nse_symbol=symbol, company_name=name)
    stock._UNIVERSE = None
    return db


@pytest.mark.parametrize("text, first, guessed", [
    ("RELIANCE", "RELIANCE", False), ("relaince", "RELIANCE", True), ("infosis", "INFY", True),
    ("hdfc bnk", "HDFCBANK", True), ("infos", "INFY", False),
])
def test_search_finds_close_spellings(listed, text, first, guessed):
    found = stock.search(listed, text)
    assert found[0]["symbol"] == first and found[0]["close_spelling"] is guessed
    assert stock.search(listed, "x") == []


def wiki_transport(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url)
        if "query.wikidata.org" in url:
            return httpx.Response(200, json={"results": {"bindings": [{"item": {"value": "http://www.wikidata.org/entity/Q908931"}}]}})
        if "EntityData" in url:
            claim = lambda value: {"mainsnak": {"datavalue": {"value": value}}, "rank": "normal"}  # noqa: E731
            return httpx.Response(200, json={"entities": {"Q908931": {
                "descriptions": {"en": {"value": "Indian company"}},
                "claims": {"P452": [claim({"id": "Q862571"})], "P159": [claim({"id": "Q1156"})],
                           "P169": [claim({"id": "Q298547"})], "P571": [claim({"time": "+1958-00-00T00:00:00Z"})],
                           "P1128": [claim({"amount": "+389414"})], "P856": [claim("https://www.ril.com/")]},
                "sitelinks": {"enwiki": {"title": "Reliance Industries"}}}}})
        if "wbgetentities" in url:
            return httpx.Response(200, json={"entities": {
                "Q862571": {"labels": {"en": {"value": "conglomerate"}}}, "Q1156": {"labels": {"en": {"value": "Mumbai"}}},
                "Q298547": {"labels": {"en": {"value": "Mukesh Ambani"}}}}})
        if "wikipedia.org" in url:
            return httpx.Response(200, json={"extract": "Reliance Industries Limited is an Indian conglomerate.",
                                             "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Reliance_Industries"}}})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_the_profile_from_wikidata_and_wikipedia():
    seen = []

    async def go():
        async with httpx.AsyncClient(transport=wiki_transport(seen)) as client:
            return await company.profile("INE002A01018", client=client)

    about = asyncio.run(go())
    assert about["about"].startswith("Reliance Industries Limited") and about["industry"] == ["conglomerate"]
    assert (about["headquarters"], about["ceo"], about["founded"], about["employees"]) == (["Mumbai"], ["Mukesh Ambani"], "1958", "389414")
    assert about["website"] == "https://www.ril.com/" and about["wikipedia"].endswith("Reliance_Industries")
    assert all("StockIntelligence" in r.headers["user-agent"] for r in seen)
    assert asyncio.run(company.profile("not an isin", client=None)) is None   # never put into the query


def bharat_transport(calls, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if status != 200:
            return httpx.Response(status, json={"detail": "nope"})
        path = request.url.path
        if path.endswith("/shareholding"):
            return httpx.Response(200, json={"data": [{"as_on_date": "2026-06-30", "promoter_pct": 50.1, "fii_pct": 19.2,
                                                       "dii_pct": 17.5, "public_pct": 49.9}], "pagination": {}})
        if path.endswith("/financials"):
            kind = request.url.params["period_type"]
            return httpx.Response(200, json={"data": [{"period_type": kind, "fiscal_year": "2025-26", "revenue": 100.0,
                                                       "net_profit": 9.0, "total_assets": 500.0, "cash_flow_operating": 20.0}],
                                             "pagination": {}})
        return httpx.Response(200, json={"symbol": "RELIANCE", "company_name": "Reliance Industries", "sector": "Energy",
                                         "metrics": {"pe_ratio": 25.0, "roe": 9.5, "promoter_holding": 50.1}})
    return httpx.MockTransport(handler)


def test_fundamentals_are_fetched_once_and_kept(db):
    calls = []

    async def go():
        async with httpx.AsyncClient(transport=bharat_transport(calls)) as client:
            return await company.fundamentals(db, "RELIANCE", key="secret-key", client=client)

    first = asyncio.run(go())
    assert first["detail"]["metrics"]["pe_ratio"] == 25.0 and first["annual"][0]["total_assets"] == 500.0
    assert first["quarterly"][0]["period_type"] == "quarterly" and first["shareholding"][0]["promoter_pct"] == 50.1
    assert first["credit"] == "Data via BharatStock API" and not first["problems"]
    assert len(calls) == 4 and all(c.headers["x-api-key"] == "secret-key" and "secret-key" not in str(c.url) for c in calls)
    asyncio.run(go())
    assert len(calls) == 4, "kept: a second look asks BharatStock nothing"


@pytest.mark.parametrize("status, message", [(401, "rejected the key"), (429, "daily request limit"), (404, "no data")])
def test_bharatstock_refusals_are_explained(db, status, message):
    calls = []

    async def go():
        async with httpx.AsyncClient(transport=bharat_transport(calls, status)) as client:
            return await company.fundamentals(db, "TCS", key="secret-key", client=client)

    result = asyncio.run(go())
    assert any(message in p for p in result["problems"]) and not any("secret-key" in p for p in result["problems"])


def test_the_company_view(make_client, monkeypatch):  # noqa: F811
    client = make_client()
    assert _signup(client, "asha1").status_code == 303

    async def fake_profile(isin, *, client):
        return {"about": "An Indian conglomerate.", "industry": ["conglomerate"], "website": "https://www.ril.com/"}

    monkeypatch.setattr(company, "profile", fake_profile)
    monkeypatch.setattr(company, "bharatstock_key", lambda: None)
    view = client.get("/api/stock-analysis/RELIANCE/company").json()
    assert view["profile"]["about"] == "An Indian conglomerate." and view["needs_key"] and view["fundamentals"] is None
    stored = get_state().db.query_one("SELECT data_json FROM company_data WHERE symbol = 'RELIANCE' AND kind = 'profile'")
    assert json.loads(stored["data_json"])["website"] == "https://www.ril.com/"
    found = client.get("/api/stock-analysis/search", params={"q": "relaince"}).json()["results"]
    assert found[0]["symbol"] == "RELIANCE"
    assert client.get("/api/stock-analysis/NOSUCH/company").status_code == 404
