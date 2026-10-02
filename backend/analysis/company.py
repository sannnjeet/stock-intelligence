"""A company's profile and fundamentals, for the Stock Analysis tab.

* **Profile** - what the company does, its industry, when it was founded,
  where it is, its website, employees and key people - from Wikidata
  (found by the stock's ISIN; CC0) and the English Wikipedia summary
  (CC BY-SA 4.0, credited and linked). Kept for 30 days. These are
  encyclopaedia entries: they can be out of date, and the page says so.
* **Fundamentals** - ratios, shareholding (promoter, FII, DII, mutual funds,
  public) by quarter, quarterly results, and the yearly profit & loss,
  balance sheet and cash flow - from the BharatStock API, which takes them
  from companies' statutory filings (SEBI LODR) and the exchanges, under a
  licence that allows showing them in your own application with the credit
  "Data via BharatStock API". Needs ``BHARATSTOCK_API_KEY`` in ``.env``
  (read on every use, never logged or shown). Kept for a day (ratios) or a
  few days (statements, shareholding), so the free plan's 50 requests a day
  go a long way.

Annual reports are on each company's own website; the profile links it.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from backend.config import paths
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

USER_AGENT = "StockIntelligence/0.1 (personal research dashboard; https://github.com/sannnjeet/stock-intelligence)"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKIDATA_ENTITY = "https://www.wikidata.org/wiki/Special:EntityData/{id}.json"
WIKIPEDIA_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/{title}"
BHARATSTOCK = "https://bharatstockapi.com/v1"
CREDIT = "Data via BharatStock API"
#: How long each kind of data is kept before it is asked for again.
KEEP = {"profile": timedelta(days=30), "detail": timedelta(days=1), "annual": timedelta(days=7),
        "quarterly": timedelta(days=3), "shareholding": timedelta(days=7)}
#: Wikidata properties shown, and how.
FACTS = {"P452": "industry", "P159": "headquarters", "P169": "ceo", "P488": "chair", "P1037": "managers",
         "P3320": "board", "P112": "founders", "P127": "owners", "P355": "subsidiaries"}


class FundamentalsError(Exception):
    """BharatStock did not give the data; the message says why, never the key."""


def bharatstock_key() -> str | None:
    """BHARATSTOCK_API_KEY from .env (read now: no restart needed) or the environment."""
    value = ""
    env_file = paths.PROJECT_ROOT / ".env"
    if env_file.exists():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get("BHARATSTOCK_API_KEY") or ""
    value = (value or os.environ.get("BHARATSTOCK_API_KEY") or "").strip()
    return value or None


# --------------------------------------------------------------------------- #
# the cache (company_data)
# --------------------------------------------------------------------------- #

def cached(db: Any, symbol: str, kind: str, *, stale_ok: bool = False) -> Any | None:
    row = db.query_one("SELECT fetched_at, data_json FROM company_data WHERE symbol = ? AND kind = ?", [symbol, kind])
    if row is None:
        return None
    fetched = datetime.fromisoformat(row["fetched_at"])
    if not stale_ok and datetime.now(timezone.utc) - fetched > KEEP[kind]:
        return None
    return json.loads(row["data_json"])


def keep(db: Any, symbol: str, kind: str, data: Any) -> None:
    db.execute("INSERT OR REPLACE INTO company_data (symbol, kind, fetched_at, data_json) VALUES (?, ?, ?, ?)",
               [symbol, kind, datetime.now(timezone.utc).isoformat(), json.dumps(data)])


# --------------------------------------------------------------------------- #
# Wikidata / Wikipedia
# --------------------------------------------------------------------------- #

def _values(claims: dict[str, Any], prop: str) -> list[Any]:
    out = []
    for claim in claims.get(prop, []):
        value = (claim.get("mainsnak") or {}).get("datavalue", {}).get("value")
        if value is not None and claim.get("rank") != "deprecated":
            out.append(value)
    return out


async def profile(isin: str | None, *, client: httpx.AsyncClient) -> dict[str, Any] | None:
    """The company's encyclopaedia entry, found by ISIN; None when Wikidata has none."""
    if not isin or not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        return None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    query = f'SELECT ?item WHERE {{ ?item wdt:P946 "{isin}" . }} LIMIT 1'
    found = await client.get(WIKIDATA_SPARQL, params={"query": query, "format": "json"}, headers=headers)
    found.raise_for_status()
    bindings = found.json().get("results", {}).get("bindings", [])
    if not bindings:
        return None
    item = bindings[0]["item"]["value"].rsplit("/", 1)[-1]
    entity = (await client.get(WIKIDATA_ENTITY.format(id=item), headers=headers)).json()["entities"][item]
    claims = entity.get("claims", {})
    linked = {prop: [v["id"] for v in _values(claims, prop) if isinstance(v, dict) and "id" in v] for prop in FACTS}
    ids = sorted({i for values in linked.values() for i in values})[:50]
    labels: dict[str, str] = {}
    if ids:
        answer = await client.get(WIKIDATA_API, headers=headers, params={
            "action": "wbgetentities", "ids": "|".join(ids), "props": "labels", "languages": "en", "format": "json"})
        for key, value in (answer.json().get("entities") or {}).items():
            label = ((value.get("labels") or {}).get("en") or {}).get("value")
            if label:
                labels[key] = label
    founded = next((v.get("time", "")[1:5] for v in _values(claims, "P571") if isinstance(v, dict)), None)
    employees = next((v.get("amount", "").lstrip("+") for v in _values(claims, "P1128") if isinstance(v, dict)), None)
    website = next((v for v in _values(claims, "P856") if isinstance(v, str)), None)
    out: dict[str, Any] = {
        "wikidata": f"https://www.wikidata.org/wiki/{item}",
        "short": ((entity.get("descriptions") or {}).get("en") or {}).get("value"),
        "founded": founded, "employees": employees, "website": website,
        **{name: [labels.get(i, i) for i in linked[prop]][:12] for prop, name in FACTS.items()},
    }
    title = ((entity.get("sitelinks") or {}).get("enwiki") or {}).get("title")
    if title:
        summary = await client.get(WIKIPEDIA_SUMMARY.format(title=title.replace(" ", "_")), headers=headers)
        if summary.status_code == 200:
            data = summary.json()
            out["about"] = data.get("extract")
            out["wikipedia"] = ((data.get("content_urls") or {}).get("desktop") or {}).get("page")
    return out


# --------------------------------------------------------------------------- #
# BharatStock
# --------------------------------------------------------------------------- #

async def _bharatstock(client: httpx.AsyncClient, key: str, path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        response = await client.get(f"{BHARATSTOCK}{path}", params=params or {}, headers={"X-API-Key": key,
                                                                                          "User-Agent": USER_AGENT})
    except httpx.HTTPError as exc:
        raise FundamentalsError(f"BharatStock could not be reached ({type(exc).__name__})") from None
    if response.status_code in (401, 403):
        raise FundamentalsError("BharatStock rejected the key - check BHARATSTOCK_API_KEY in .env")
    if response.status_code == 404:
        raise FundamentalsError("BharatStock has no data for this stock")
    if response.status_code == 429:
        raise FundamentalsError("BharatStock's daily request limit is used up - more tomorrow (or a bigger plan)")
    if response.status_code != 200:
        raise FundamentalsError(f"BharatStock answered HTTP {response.status_code}")
    return response.json()


async def fundamentals(db: Any, symbol: str, *, key: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Ratios, statements and shareholding, from the cache or BharatStock."""
    calls = {
        "detail": (f"/stocks/{symbol}", None),
        "annual": (f"/stocks/{symbol}/financials", {"period_type": "annual", "page_size": 10}),
        "quarterly": (f"/stocks/{symbol}/financials", {"period_type": "quarterly", "page_size": 8}),
        "shareholding": (f"/stocks/{symbol}/shareholding", {"page_size": 12}),
    }
    out: dict[str, Any] = {"credit": CREDIT}
    problems = []
    for kind, (path, params) in calls.items():
        data = cached(db, symbol, kind)
        if data is None:
            try:
                answer = await _bharatstock(client, key, path, params)
                data = answer.get("data", answer) if isinstance(answer, dict) and kind != "detail" else answer
                keep(db, symbol, kind, data)
            except FundamentalsError as exc:
                problems.append(str(exc))
                data = cached(db, symbol, kind, stale_ok=True)  # an older copy is better than none
                if kind == "detail" and "no data" in str(exc):
                    break
        out[kind] = data
    out["problems"] = sorted(set(problems))
    return out


__all__ = ["CREDIT", "FundamentalsError", "bharatstock_key", "cached", "fundamentals", "keep", "profile"]
