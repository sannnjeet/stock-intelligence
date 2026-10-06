"""Nifty 500 in the news lists.

What must hold:

* the News Feed's Nifty 500 sub-tab (``/api/events?nifty500=true``) lists only
  events whose linked stock is in NSE's Nifty 500 list, with its own counts;
* every event, filing, corporate action and rumour says whether its stock is a
  member, so the sub-tabs can highlight it - by security id, or by the NSE
  symbol or ISIN the exchange stated; an item with no identified stock is never
  marked;
* the Pre-Market report marks its members and lists them, a stock under two
  sectors once, most important first - a report stored before this too.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
)
from backend.database.repositories.events import EventRepository
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.sources import SourceRepository
from backend.entities import nifty500
from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.utils.timeutils import IST

AT = datetime(2026, 10, 5, 19, 40, tzinfo=IST)


@pytest.fixture
def ids(db, registry):
    registry.sync_to_database(db)
    securities = SecurityRepository(db)
    big, _, _ = securities.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE", company_name="Reliance Industries Limited",
        indices=["NIFTY50", "NIFTY500"],
    )
    small, _, _ = securities.upsert_from_exchange(
        isin="INE643K01018", nse_symbol="ARIHANTSUP", company_name="Arihant Superstructures Limited",
        indices=[],
    )
    events = EventRepository(db)
    made = {}
    for key, headline, status, security in (
        ("big-order", "Reliance wins a large order", ConfirmationStatus.CONFIRMED, big),
        ("big-rumour", "Reliance said to weigh a stake sale", ConfirmationStatus.RUMOUR, big),
        ("small-order", "Arihant wins an order", ConfirmationStatus.CONFIRMED, small),
        ("small-rumour", "Arihant said to be in talks", ConfirmationStatus.RUMOUR, small),
        ("market", "Markets open higher", ConfirmationStatus.REPORTED, None),
    ):
        made[key] = events.create(event_key=key, canonical_headline=headline, confirmation_status=status,
                                  event_at=AT, category="business_event", event_type="big_order")
        if security:
            db.execute("UPDATE events SET primary_security_id = ? WHERE id = ?", [security, made[key]])

    nse = SourceRepository(db).register(
        name="nse_n500_test", adapter="nse_announcements", source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.DATE_RANGE,
    )
    filings = AnnouncementRepository(db)
    # Stated by symbol only, never linked: still known as a member.
    filings.store(source_id=nse, exchange="NSE", subject="Reliance Industries Limited - Outcome of Board Meeting",
                  external_id="nse:r", exchange_disseminated_at=AT,
                  raw_metadata={"company_name": "Reliance Industries Limited", "symbol": "RELIANCE"})
    filings.store(source_id=nse, exchange="NSE", subject="Arihant Superstructures Limited - Change in Management",
                  external_id="nse:a", exchange_disseminated_at=AT,
                  raw_metadata={"company_name": "Arihant Superstructures Limited", "symbol": "ARIHANTSUP"})
    filings.store(source_id=nse, exchange="NSE", subject="A filing naming no company", external_id="nse:x",
                  exchange_disseminated_at=AT, raw_metadata={})
    actions = CorporateActionRepository(db)
    # By ISIN, in lower case as some feeds send it.
    actions.store(security_id=None, action_type="dividend", source_id=nse, purpose="Dividend - Rs 5.50 Per Share",
                  ex_date="2099-10-10", company_name="Reliance Industries Limited", isin="ine002a01018",
                  status="announced")
    actions.store(security_id=None, action_type="dividend", source_id=nse, purpose="Dividend - Re 1 Per Share",
                  ex_date="2099-10-11", company_name="Arihant Superstructures Limited", symbol="ARIHANTSUP",
                  isin="INE643K01018", status="announced")
    return {"big": big, "small": small, **made}


@pytest.fixture
def client(db, settings, calendar, registry, ids):
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry, run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


def test_the_nifty500_view_lists_only_members(client, ids):
    payload = client.get("/api/events?nifty500=true").json()
    assert {e["id"] for e in payload["events"]} == {ids["big-order"], ids["big-rumour"]}
    assert all(e["nifty500"] and e["nse_symbol"] == "RELIANCE" for e in payload["events"])
    stats = payload["nifty500_stats"]
    assert stats["members"] == 1 and stats["total"] == 2 and stats["stocks"] == 1
    assert stats["confirmed"] == 1 and stats["rumour"] == 1
    # It combines with the other filters.
    assert [e["id"] for e in client.get("/api/events?nifty500=true&status=RUMOUR").json()["events"]] == [ids["big-rumour"]]
    assert client.get("/api/events?nifty500=true&q=Arihant").json()["events"] == []


def test_every_event_says_whether_its_stock_is_a_member(client, ids):
    payload = client.get("/api/events?category=business_event").json()
    marks = {e["id"]: e["nifty500"] for e in payload["events"]}
    assert marks == {ids["big-order"]: True, ids["big-rumour"]: True, ids["small-order"]: False,
                     ids["small-rumour"]: False, ids["market"]: False}
    assert payload["nifty500_stats"] is None


def test_rumours_mark_members(client, ids):
    marks = {e["id"]: e["nifty500"] for e in client.get("/api/rumours").json()["events"]}
    assert marks[ids["big-rumour"]] is True
    assert marks[ids["small-rumour"]] is False and marks[ids["market"]] is False


def test_filings_and_corporate_actions_mark_members_by_what_the_exchange_stated(client):
    filings = {row["subject"]: row["nifty500"] for row in client.get("/api/announcements").json()["announcements"]}
    assert filings["Reliance Industries Limited - Outcome of Board Meeting"] is True
    assert filings["Arihant Superstructures Limited - Change in Management"] is False
    assert filings["A filing naming no company"] is False
    actions = {row["company_name"]: row["nifty500"]
               for row in client.get("/api/corporate-actions").json()["corporate_actions"]}
    assert actions == {"Reliance Industries Limited": True, "Arihant Superstructures Limited": False}


def test_members_are_found_by_id_symbol_or_isin(db, ids):
    found = nifty500.members(db)
    assert len(found) == 1
    assert found.has(security_id=ids["big"]) and found.has(security_id=str(ids["big"]))
    assert found.has(symbol=" reliance ") and found.has(isin="ine002a01018")
    assert not found.has(security_id=ids["small"]) and not found.has(symbol="ARIHANTSUP")
    assert not found.has() and not found.has(security_id="not a number")


def test_the_premarket_report_marks_and_lists_its_members(db, ids):
    def item(event_id, importance, security):
        return {"event_id": event_id, "importance": importance, "security_id": security}

    payload = {
        "sectors": [
            {"stocks": [
                {"security_id": ids["big"], "company_name": "Reliance Industries Limited", "nse_symbol": "RELIANCE",
                 "items": [item(1, 40, ids["big"])]},
                {"security_id": ids["small"], "company_name": "Arihant Superstructures Limited",
                 "nse_symbol": "ARIHANTSUP", "items": [item(2, 90, ids["small"])]},
            ]},
            # The same member listed under a second sector: shown once, with everything.
            {"stocks": [{"security_id": ids["big"], "company_name": "Reliance Industries Limited",
                         "nse_symbol": "RELIANCE", "items": [item(3, 70, ids["big"])]}]},
        ],
        "hot_stocks": [{"security_id": ids["small"], "nse_symbol": "ARIHANTSUP", "items": []}],
        "unofficial": [item(4, 10, ids["big"]), item(5, 10, None)],
    }
    nifty500.mark_report(payload, nifty500.members(db))
    first, second = payload["sectors"][0]["stocks"]
    assert first["nifty500"] and first["items"][0]["nifty500"]
    assert not second["nifty500"] and not second["items"][0]["nifty500"]
    assert payload["hot_stocks"][0]["nifty500"] is False
    assert [i["nifty500"] for i in payload["unofficial"]] == [True, False]
    (listed,) = payload["nifty500_stocks"]
    assert listed["nse_symbol"] == "RELIANCE" and [i["event_id"] for i in listed["items"]] == [3, 1]
    assert listed["top_importance"] == 70 and payload["nifty500_members"] == 1
    # The sector listing itself is left as it was.
    assert [i["event_id"] for i in payload["sectors"][0]["stocks"][0]["items"]] == [1]


def test_the_premarket_route_carries_the_marks(client):
    payload = client.get("/api/premarket?refresh=true&store=false").json()
    assert "nifty500_stocks" in payload and payload["nifty500_members"] == 1


def _report_markdown():
    return "\n".join([
        "# Pre-Market Report",
        "",
        "## 📌 HOT STOCKS",
        "",
        "*No stocks on the Hot Stocks watchlist yet.*",
        "",
        "## Sector → Stock → News",
        "",
        "### Energy",
        "",
        "- **Reliance Industries Limited (RELIANCE)**",
        "  - Reliance wins a large order — **Monday 07:40 PM**",
        "- **Arihant Superstructures Limited (ARIHANTSUP)**",
        "  - Arihant wins an order — **Monday 07:40 PM**",
        "",
        "## Unofficial / Rumours",
        "",
    ])


def _marked_payload(db, ids):
    item = {"event_id": 1, "headline": "Reliance wins a large order", "at_display": "Monday 07:40 PM",
            "status": "CONFIRMED", "importance": 60, "security_id": ids["big"], "sources": ["paper_a"]}
    payload = {"sectors": [{"stocks": [
        {"security_id": ids["big"], "company_name": "Reliance Industries Limited", "nse_symbol": "RELIANCE",
         "items": [item]},
        {"security_id": ids["small"], "company_name": "Arihant Superstructures Limited",
         "nse_symbol": "ARIHANTSUP", "items": [{**item, "event_id": 2, "security_id": ids["small"]}]},
    ]}], "hot_stocks": [], "hot_stocks_quiet": []}
    return nifty500.mark_report(payload, nifty500.members(db))


def test_the_markdown_gets_a_nifty500_block_and_marks(db, ids):
    from backend.premarket.personal import personalise_markdown
    from backend.rendering.markdown import NIFTY500_HEADING, with_nifty500

    payload = _marked_payload(db, ids)
    text = with_nifty500(_report_markdown(), payload)
    lines = text.split("\n")
    # After HOT STOCKS, before the sectors, listing the member only.
    assert lines.index("## 📌 HOT STOCKS") < lines.index(NIFTY500_HEADING) < lines.index("## Sector → Stock → News")
    block = text.split(NIFTY500_HEADING)[1].split("## Sector")[0]
    assert "1 Nifty 500 stock(s) had news" in block
    assert "- **Reliance Industries Limited (RELIANCE)**" in block and "Arihant" not in block
    assert "  - Reliance wins a large order — **Monday 07:40 PM**" in block
    # Marked in the sector listing; the other stock is not.
    assert "- **Reliance Industries Limited (RELIANCE)** `Nifty 500`" in lines
    assert "- **Arihant Superstructures Limited (ARIHANTSUP)**" in lines
    # Read again (a stored report), it is replaced, never doubled; a reader's
    # Hot Stocks block keeps it and the marks.
    assert with_nifty500(text, payload) == text
    again = with_nifty500(personalise_markdown(text, payload), payload)
    assert again.count(NIFTY500_HEADING) == 1 and again.count("`Nifty 500`") == 2


def test_the_markdown_says_when_no_member_had_news(db, ids):
    from backend.rendering.markdown import with_nifty500

    text = with_nifty500(_report_markdown(), {"sectors": [], "nifty500_stocks": [], "nifty500_members": 1})
    assert "*No Nifty 500 stock had news in this window.*" in text
    text = with_nifty500(_report_markdown(), {"sectors": [], "nifty500_stocks": [], "nifty500_members": 0})
    assert "The Nifty 500 list is not loaded yet" in text


def test_the_markdown_route_has_the_block_once(client):
    from backend.rendering.markdown import NIFTY500_HEADING

    generated = client.get("/api/premarket/markdown?refresh=true").text
    assert generated.count(NIFTY500_HEADING) == 1
    assert generated.index(NIFTY500_HEADING) < generated.index("## Sector → Stock → News")
    client.get("/api/premarket?refresh=true")                       # stored, with the block
    assert client.get("/api/premarket/markdown").text.count(NIFTY500_HEADING) == 1


DAYBOOK = "\n".join([
    "India Daybook – Stocks in News",
    "==============================",
    "",
    "Friday 03 Oct, 03:00 PM → Monday 06 Oct, 08:30 AM IST",
    "",
    "NOTE: window coverage is incomplete - some sources did not cover the whole window, so qualifying stocks may be missing.",
    "",
    "Reliance Industries Limited: Reliance wins a large order. (Positive)",
    "Arihant Superstructures Limited: Arihant wins an order. (Positive) [REPORTED]",
    "",
    "Daybook Summary",
    "---------------",
    "Positive: 2",
    "Neutral : 0",
    "Negative: 0",
    "Total   : 2",
    "",
    "Generated Monday 06 Oct 2026, 08:25 AM IST.",
])


def test_the_daybook_tags_and_counts_nifty500_stocks(db, ids):
    from backend.rendering.daybook import with_nifty500

    payload = _marked_payload(db, ids)
    text = with_nifty500(DAYBOOK, payload)
    lines = text.split("\n")
    assert "Reliance Industries Limited: Reliance wins a large order. (Positive) [Nifty 500]" in lines
    assert "Arihant Superstructures Limited: Arihant wins an order. (Positive) [REPORTED]" in lines
    assert lines[lines.index("Total   : 2") + 1] == "Nifty 500: 1"
    assert lines[5].startswith("NOTE: window") and not lines[5].endswith("[Nifty 500]")
    # Read again (a stored Daybook), nothing is doubled; a stock that left the
    # index loses its tag.
    assert with_nifty500(text, payload) == text
    for stock in payload["sectors"][0]["stocks"]:
        stock["nifty500"] = False
    cleared = with_nifty500(text, payload)
    assert "[Nifty 500]" not in cleared and "Nifty 500: 0" in cleared


def test_a_rumour_line_is_tagged_when_the_daybook_includes_rumours(db, ids):
    from backend.rendering.daybook import with_nifty500

    daybook = DAYBOOK.replace("Arihant Superstructures Limited: Arihant", "Reliance Retail Limited: Reliance Retail")
    payload = {"sectors": [], "unofficial": [{"company_name": "Reliance Retail Limited", "nifty500": True}]}
    assert "Reliance Retail Limited: Reliance Retail wins an order. (Positive) [REPORTED] [Nifty 500]" in \
        with_nifty500(daybook, payload).split("\n")


def test_the_daybook_route_is_tagged_stored_or_not(client):
    generated = client.get("/api/daybook?refresh=true").text
    assert generated.count("Nifty 500: ") == 1
    client.get("/api/premarket?refresh=true")
    assert client.get("/api/daybook").text.count("Nifty 500: ") == 1
