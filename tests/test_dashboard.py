"""Dashboard tests (Phase 8).

Phase 8 is the phase where the spec's dashboard section stops being a list of
tabs and starts being a list of *columns*, so most of what is worth testing
here is "does the thing section 15 asks for actually reach the page, and does
it say so honestly when it cannot".

Three ideas run through the file:

* **A derived number says what it was derived from.** Volume anomaly and
  volatility come from stored end-of-day bars. Where too little history exists
  they are null *with a reason*, never a plausible-looking figure.
* **Absence is stated, not implied.** An un-investigated movement, a
  corporate-action group with nothing in it, a stock row with no identified
  security - each is reported as such rather than rendered blank.
* **Config that is read is acted on.** Three dashboard flags were validated
  and then ignored for seven phases. A flag that does nothing is a lie about
  what the user controls.

The frontend assertions read ``app.js`` as text. That is a deliberately cheap
check and it is not a substitute for opening the page - what it does buy is
that the requirement in section 15.10 ("every stock row on the other tabs")
cannot be quietly dropped from one table without a test noticing.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.market import (
    MIN_BASELINE_DAYS,
    DailyQuoteRepository,
)
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.models.enums import (
    ConfirmationStatus,
    MovementDirection,
    ReferenceType,
    Sentiment,
    TriggerType,
)
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.movement_scanner.scanner import Trigger
from backend.utils.timeutils import IST

from tests.test_api_market import StubProvider, make_client
from tests.test_premarket_report import make_event

APP_JS = Path(__file__).resolve().parents[1] / "frontend" / "static" / "js" / "app.js"
INDEX_HTML = Path(__file__).resolve().parents[1] / "frontend" / "static" / "index.html"

TRIGGER_TIME = datetime(2026, 9, 25, 11, 30, tzinfo=IST)
BASE_DAY = datetime(2026, 9, 25).date()


@pytest.fixture
def seeded(db, registry):
    """One watched stock with enough daily history to derive from, one without.

    The asymmetry is the point: the derived columns must produce a number for
    the first and an explained blank for the second.
    """
    registry.sync_to_database(db)
    securities = SecurityRepository(db)
    daily = DailyQuoteRepository(db)

    reliance, _, _ = securities.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE",
        company_name="Reliance Industries Limited", indices=["NIFTY50"],
    )
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited", indices=["NIFTY50"],
    )
    WatchlistRepository(db).add(security_id=reliance)
    WatchlistRepository(db).add(security_id=tcs)

    # RELIANCE: twelve sessions, so both the volume baseline (5 minimum) and
    # the return series have enough to work with.
    for offset in range(12):
        day = BASE_DAY - timedelta(days=offset + 1)
        daily.store(
            security_id=reliance, trading_date=day.isoformat(),
            prev_close=1200.0 + offset, open=1205.0 + offset,
            high=1230.0 + offset, low=1190.0 + offset,
            close=1210.0 + (offset * 4 if offset % 2 else -offset * 3),
            volume=9_000_000 + offset * 100_000,
            provider="nse_bhavcopy",
        )
    daily.store(
        security_id=reliance, trading_date=BASE_DAY.isoformat(),
        prev_close=1219.2, open=1210.5, high=1230.0, low=1208.0, close=1226.0,
        volume=13_138_735, avg_volume_20d=9_000_000.0, delivery_pct=63.26,
        provider="nse_bhavcopy",
    )

    # TCS: a single session. Too little for either derivation, and the payload
    # has to say so rather than compute one from one day.
    daily.store(
        security_id=tcs, trading_date=BASE_DAY.isoformat(),
        prev_close=3000.0, open=3010.0, high=3050.0, low=2990.0, close=3040.0,
        volume=2_000_000, provider="nse_bhavcopy",
    )

    MovementAlertRepository(db).store(
        Trigger(
            security_id=reliance, symbol="RELIANCE",
            trigger_type=TriggerType.PRICE_WINDOW.value,
            direction=MovementDirection.UP.value,
            reference_type=ReferenceType.ROLLING_LOW.value,
            window_minutes=120, threshold_pct=7.0,
            start_time=TRIGGER_TIME - timedelta(minutes=110),
            trigger_time=TRIGGER_TIME,
            price_start=1150.0, price_trigger=1232.0, change_pct=7.13,
            change_from_prev_close_pct=1.05, change_from_open_pct=1.78,
            volume=13_138_735, volume_ratio=1.46, price_band_pct=None,
            on_watchlist=True,
        )
    )

    # A confirmed filing and an unconfirmed rumour about the same stock: the
    # live tab's "related news" must carry the status, not just the headline.
    make_event(
        db,
        event_key="ev-order",
        canonical_headline="Reliance Industries wins a Rs 1,200 crore order",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=TRIGGER_TIME - timedelta(hours=3),
        event_type="big_order", category="business_event",
        primary_security_id=reliance, official_source_count=1,
    )
    rumour = make_event(
        db,
        event_key="ev-rumour",
        canonical_headline="TCS said to be exploring a large acquisition",
        confirmation_status=ConfirmationStatus.RUMOUR,
        event_at=TRIGGER_TIME - timedelta(hours=1),
        event_type="acquisition", category="corporate_action",
        primary_security_id=tcs,
    )
    # And one nobody could place, so "not identified" stays testable.
    make_event(
        db,
        event_key="ev-unplaced",
        canonical_headline="Unknown promoter said to be raising a stake",
        confirmation_status=ConfirmationStatus.UNCONFIRMED,
        event_at=TRIGGER_TIME - timedelta(hours=2),
        event_type="stake_purchase", category="corporate_action",
    )

    return {"reliance": reliance, "tcs": tcs, "rumour": rumour}


@pytest.fixture
def client(db, settings, calendar, registry, seeded):
    made = make_client(
        db, settings, calendar, registry, provider=StubProvider("eod", delayed=True,
                                                                serves=("RELIANCE", "TCS"))
    )
    with made as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# the three config flags that were read and then ignored
# --------------------------------------------------------------------------- #

def test_the_dashboard_flags_reach_the_client(client):
    """A flag the page never receives cannot be honoured by the page."""
    payload = client.get("/api/sections").json()
    for flag in ("separate_rumour_section", "show_source_status_panel",
                 "show_coverage_panel", "refresh_seconds", "default_tab"):
        assert flag in payload, f"{flag} is configurable but not published"


def test_every_published_flag_is_acted_on_by_the_page():
    """Config read, validated, then ignored tells the user a lie.

    Each flag the API publishes has to be referenced by app.js. This is a
    cheap text check on purpose: its job is to fail when a sixth flag is added
    and wired to nothing, which is what happened to three of these.
    """
    source = APP_JS.read_text(encoding="utf-8")
    for flag in ("refresh_seconds", "default_tab", "separate_rumour_section",
                 "show_source_status_panel", "show_coverage_panel"):
        assert flag in source, f"{flag} is published but app.js never reads it"


def test_the_panels_the_flags_hide_actually_exist():
    """A flag that targets a missing element silently does nothing."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'id="coverage-wrap"' in html
    assert 'id="sources-wrap"' in html


def test_turning_off_the_rumour_tab_does_not_mix_rumours_in():
    """``separate_rumour_section: false`` may remove the tab, never the wall.

    The spec forbids presenting rumours alongside confirmed news outright, so
    the flag cannot mean "merge the lists". app.js has to route them into
    their own block instead, and the endpoint they come from is the one that
    only ever returns unconfirmed statuses.
    """
    source = APP_JS.read_text(encoding="utf-8")
    assert "separateRumourSection" in source
    # The rumour block, wherever it is rendered, is fed by /api/rumours -
    # never by a widened /api/events query.
    assert "renderRumoursInto" in source
    assert '"/api/rumours' in source


# --------------------------------------------------------------------------- #
# section 15.2: the live market view's full column list
# --------------------------------------------------------------------------- #

def test_the_live_view_carries_every_column_the_spec_names(client):
    """Price, change %, volume, volume anomaly, volatility, alerts, news."""
    payload = client.get("/api/live").json()
    assert payload["quotes"]
    row = payload["quotes"][0]
    for field in ("last_price", "change_from_prev_close_pct", "volume",
                  "volume_ratio", "volatility_pct", "alert_count", "related_news"):
        assert field in row, f"section 15.2 names {field} and the payload omits it"


def test_volume_anomaly_is_computed_where_a_baseline_exists(client):
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}
    assert rows["RELIANCE"]["volume_ratio"] is not None
    assert rows["RELIANCE"]["avg_volume_20d"] is not None


def test_volume_anomaly_is_blank_rather_than_invented(client):
    """One session is not a baseline. TCS gets no ratio at all."""
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}
    assert rows["TCS"]["volume_ratio"] is None
    assert rows["TCS"]["avg_volume_20d"] is None


def test_volatility_says_what_it_was_computed_from(client):
    """Daily bars cannot yield an intraday volatility, so it must not claim to."""
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}
    reliance = rows["RELIANCE"]
    assert reliance["volatility_pct"] is not None
    assert "daily close-to-close" in reliance["volatility_basis"]
    assert "intraday" not in reliance["volatility_basis"]


def test_volatility_is_null_with_a_reason_when_history_is_short(client):
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}
    tcs = rows["TCS"]
    assert tcs["volatility_pct"] is None
    assert "not enough stored daily history" in tcs["volatility_basis"]
    assert str(MIN_BASELINE_DAYS) in tcs["volatility_basis"]


def test_related_news_carries_its_confirmation_status(client):
    """A rumour offered as "related news" must not read as established fact."""
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}

    assert rows["RELIANCE"]["related_news"]["status"] == ConfirmationStatus.CONFIRMED.value
    assert rows["TCS"]["related_news"]["status"] == ConfirmationStatus.RUMOUR.value


def test_related_news_is_the_most_recent_one(client):
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}
    assert "order" in rows["RELIANCE"]["related_news"]["headline"].lower()


def test_the_alert_count_is_per_stock(client):
    rows = {row["symbol"]: row for row in client.get("/api/live").json()["quotes"]}
    assert rows["RELIANCE"]["alert_count"] == 1
    assert rows["TCS"]["alert_count"] == 0


def test_the_live_view_states_that_the_derived_columns_are_end_of_day(client):
    """Two columns on a "live market" page are not live. It has to say so."""
    payload = client.get("/api/live").json()
    derived = payload["derived_from"]
    assert "stored daily bars" in derived["note"]
    assert derived["min_days"] == MIN_BASELINE_DAYS


# --------------------------------------------------------------------------- #
# section 15.7: investigation status beside the movement
# --------------------------------------------------------------------------- #

def test_an_uninvestigated_move_says_so_rather_than_looking_empty(client):
    payload = client.get("/api/movers").json()
    assert payload["alerts"]
    assert payload["alerts"][0]["investigation"] is None


def test_an_investigated_move_carries_its_conclusion_code(client, db, seeded):
    """Section 15.7 asks for investigation status, not just the movement."""
    alert_id = db.scalar("SELECT id FROM movement_alerts LIMIT 1")
    response = client.post("/api/investigations", json={"movement_alert_id": alert_id})
    assert response.status_code in (200, 201), response.text

    alert = client.get("/api/movers").json()["alerts"][0]
    assert alert["investigation"] is not None
    assert alert["investigation"]["conclusion_code"]
    # The conclusion travels with it, and it is still evidence-based wording.
    conclusion = (alert["investigation"]["conclusion"] or "").lower()
    for causal in ("caused", "because of", "due to", "driven by"):
        assert causal not in conclusion


# --------------------------------------------------------------------------- #
# section 15.10: the action on every stock row
# --------------------------------------------------------------------------- #

def test_every_stock_table_offers_the_hot_stocks_action():
    """Section 15.10, stated outright: "every stock row on the other tabs".

    Named per renderer rather than counted, so a table that loses the action
    fails with the name of the tab that lost it.
    """
    source = APP_JS.read_text(encoding="utf-8")
    renderers = {
        "renderNewsSection": "News Feed",
        "renderAnnouncementsSection": "Official Announcements",
        "renderRumoursInto": "Unofficial / Rumours",
        "renderCorporateActionsSection": "Corporate Actions",
        "renderBusinessEventsSection": "Big Orders / Business Events",
        "renderLiveSection": "Live Market",
        "renderMoversSection": "Stock Movers",
        "premarketStockTable": "Pre-Market",
    }
    for function, tab in renderers.items():
        start = source.index(f"function {function}")
        # Up to the next top-level function, which is where this one ends.
        end = source.find("\nasync function ", start + 10)
        alt = source.find("\nfunction ", start + 10)
        if alt != -1 and (end == -1 or alt < end):
            end = alt
        body = source[start : end if end != -1 else len(source)]
        assert "hotStockCell(" in body, f"{tab} has no Add to Hot Stocks action"


def test_the_action_goes_through_the_same_endpoint_as_the_tab():
    """So it inherits the ambiguity rule instead of reimplementing it."""
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("async function addToHotStocksFromRow")
    body = source[start : start + 3000]
    assert '"/api/watchlist"' in body
    assert "409" in body, "an ambiguous input must be surfaced, not resolved"
    assert "candidates" in body


def test_a_row_with_no_identified_security_offers_no_button():
    """Otherwise the button would resolve whatever the headline mentioned."""
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function hotStockCell")
    body = source[start : start + 800]
    assert "if (!key) return cell" in body


def test_adding_an_ambiguous_name_from_a_row_is_refused_with_candidates(client, db):
    """The endpoint behind the row action never guesses between two matches.

    "Limited" and "Ltd" normalise to the same alias key, so these two are
    genuinely indistinguishable by name. Both must come back as candidates -
    the one thing the row action must never do is pick one.
    """
    securities = SecurityRepository(db)
    securities.upsert_from_exchange(
        isin="INE100X01011", nse_symbol="ALPHAONE",
        company_name="Alpha Industries Limited",
    )
    securities.upsert_from_exchange(
        isin="INE100X01029", nse_symbol="ALPHATWO",
        company_name="Alpha Industries Ltd",
    )

    response = client.post("/api/watchlist", json={"query": "Alpha Industries"})
    assert response.status_code == 409

    detail = response.json()["detail"]
    assert detail["error"] == "ambiguous"
    symbols = {candidate["nse_symbol"] for candidate in detail["candidates"]}
    assert symbols == {"ALPHAONE", "ALPHATWO"}

    # And nothing was added while the choice was outstanding.
    watched = {
        entry["nse_symbol"] for entry in client.get("/api/watchlist").json()["entries"]
    }
    assert not symbols & watched

    # Choosing one by ISIN - what the candidate buttons do - resolves it.
    chosen = client.post("/api/watchlist", json={"query": "INE100X01029"})
    assert chosen.status_code in (200, 201)
    assert chosen.json()["entry"]["nse_symbol"] == "ALPHATWO"


def test_a_name_matching_nothing_is_a_404_not_a_near_miss(client, db):
    """A partial name must not be stretched to fit the closest security."""
    SecurityRepository(db).upsert_from_exchange(
        isin="INE100X01011", nse_symbol="ALPHAONE",
        company_name="Alpha Industries Limited",
    )
    response = client.post("/api/watchlist", json={"query": "Alpha"})
    assert response.status_code == 404
    assert "exactly" in response.json()["detail"]["reason"]


def test_an_added_stock_appears_on_the_watchlist(client, db):
    securities = SecurityRepository(db)
    securities.upsert_from_exchange(
        isin="INE200Y01019", nse_symbol="NEWSTOCK", company_name="New Stock Limited",
    )
    assert client.post("/api/watchlist", json={"query": "NEWSTOCK"}).status_code in (200, 201)
    symbols = {
        entry["nse_symbol"] for entry in client.get("/api/watchlist").json()["entries"]
    }
    assert "NEWSTOCK" in symbols


# --------------------------------------------------------------------------- #
# section 15.6: rumour rows can name their stock
# --------------------------------------------------------------------------- #

def test_rumour_rows_carry_the_security_they_are_about(client):
    payload = client.get("/api/rumours").json()
    by_headline = {row["headline"]: row for row in payload["events"]}
    tcs_rumour = next(row for head, row in by_headline.items() if "TCS" in head)
    assert tcs_rumour["nse_symbol"] == "TCS"
    assert tcs_rumour["isin"] == "INE467B01029"


def test_an_unplaced_rumour_reports_null_rather_than_a_guess(client):
    payload = client.get("/api/rumours").json()
    unplaced = next(
        row for row in payload["events"] if "Unknown promoter" in row["headline"]
    )
    assert unplaced["security_id"] is None
    assert unplaced["nse_symbol"] is None
    assert unplaced["company_name"] is None


def test_the_rumour_list_is_still_only_unconfirmed(client):
    """Adding security fields must not have widened what this returns."""
    payload = client.get("/api/rumours").json()
    assert payload["events"]
    for row in payload["events"]:
        assert row["status"] in payload["statuses_included"]
        assert row["status"] != ConfirmationStatus.CONFIRMED.value


# --------------------------------------------------------------------------- #
# sections 15.3 and 15.4: the groupings the spec names
# --------------------------------------------------------------------------- #

def test_all_nine_corporate_action_groups_are_listed():
    """"No buyback was announced" and "buybacks are not shown" differ."""
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("const CORPORATE_ACTION_GROUPS")
    block = source[start : source.index("];", start)]
    for group in ("M&A", "Split", "Bonus", "Dividend", "Buyback", "Rights",
                  "Preferential", "QIP", "Fund raising"):
        assert f'"{group}"' in block, f"section 15.3 separates {group}"


def test_an_empty_corporate_action_group_states_it_is_empty():
    source = APP_JS.read_text(encoding="utf-8")
    assert "None published in the collected set." in source


def test_an_unclaimed_action_type_is_still_shown():
    """A type none of the nine groups claim must not vanish from the tab."""
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function renderCorporateActionsSection")
    body = source[start : start + 3000]
    assert "claimed.has(type)" in body


def test_all_seven_business_event_kinds_are_counted():
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("const BUSINESS_EVENT_KINDS")
    block = source[start : source.index("];", start)]
    for kind in ("Orders", "Contracts", "Government orders", "Projects",
                 "Expansion", "Capex", "Partnerships"):
        assert f'"{kind}"' in block, f"section 15.4 names {kind}"


# --------------------------------------------------------------------------- #
# section 15.1: global factors
# --------------------------------------------------------------------------- #

def test_the_premarket_tab_renders_global_factors():
    source = APP_JS.read_text(encoding="utf-8")
    assert "Global Factors" in source
    assert "global_factors" in source


def test_the_premarket_tab_says_when_no_global_factors_were_collected():
    """An absent heading would read as "not part of this report"."""
    source = APP_JS.read_text(encoding="utf-8")
    assert "No global-factor items were collected in this window." in source


def test_all_ten_sections_the_spec_lists_are_present(client):
    """Nine tabs plus History, which Phase 9 fills."""
    payload = client.get("/api/sections").json()
    ids = {section["id"] for section in payload["sections"]}
    for section_id in ("premarket", "live", "corporate_actions", "business_events",
                       "announcements", "rumours", "movers", "investigation",
                       "history", "hot_stocks"):
        assert section_id in ids


def test_every_section_is_available(client):
    """All ten of section 15's tabs, History included since Phase 9."""
    payload = client.get("/api/sections").json()
    for section in payload["sections"]:
        assert section["available"] is True, f"{section['id']} is not available"
