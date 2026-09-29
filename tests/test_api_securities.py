"""Entity linking and the security/sector API (Phase 4)."""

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
from backend.database.repositories.securities import SectorRepository, SecurityRepository
from backend.database.repositories.sources import SourceRepository
from backend.entities.linker import EntityLinker
from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.utils.timeutils import IST

FILED = datetime(2026, 9, 24, 19, 40, 12, tzinfo=IST)


@pytest.fixture
def seeded(db, registry):
    registry.sync_to_database(db)
    sources = SourceRepository(db)
    nse = sources.register(
        name="nse_api_test", adapter="nse_announcements", source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.DATE_RANGE,
    )

    securities = SecurityRepository(db)
    sectors = SectorRepository(db)
    it_sector = sectors.get_or_create(
        sector="Information Technology", display_name="IT", importance=1.2
    )
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited", sector_id=it_sector,
        in_fno=True,
    )
    # No sector: NSE publishes an industry only for index constituents.
    securities.upsert_from_exchange(
        isin="INE000S01018", nse_symbol="SMALLCO", company_name="Small Company Limited",
    )

    filings = AnnouncementRepository(db)
    # States its own identity, so it links by lookup.
    filings.store(
        source_id=nse, exchange="NSE",
        subject="Tata Consultancy Services Limited has informed the Exchange about a board meeting",
        external_id="nse:1", exchange_disseminated_at=FILED,
        raw_metadata={
            "isin": "INE467B01029", "symbol": "TCS",
            "company_name": "Tata Consultancy Services Limited",
        },
    )
    # A BSE filing whose title carried the scrip code: this is how BSE codes
    # are learnt, since BSE's scrip master needs a browser session.
    filings.store(
        source_id=nse, exchange="BSE", subject="Board meeting intimation",
        external_id="bse:1", exchange_disseminated_at=FILED,
        raw_metadata={
            "bse_code": "532540",
            "company_name": "Tata Consultancy Services Ltd",
        },
    )
    # Market-wide: names no security, and must stay unlinked.
    filings.store(
        source_id=nse, exchange="SEBI", subject="SEBI board meeting outcome",
        external_id="sebi:1", exchange_disseminated_at=FILED, raw_metadata={},
    )

    CorporateActionRepository(db).store(
        security_id=None, action_type="dividend", source_id=nse,
        purpose="Dividend - Rs 10 Per Share", ex_date="2099-01-10",
        amount_per_share=10.0, company_name="Tata Consultancy Services Limited",
        symbol="TCS", isin="INE467B01029",
    )

    events = EventRepository(db)
    events.create(
        event_key="ev-tcs", canonical_headline="Tata Consultancy Services Limited wins a large deal",
        confirmation_status=ConfirmationStatus.REPORTED, event_at=FILED,
        category="business_event", event_type="big_order",
    )
    events.create(
        event_key="ev-macro", canonical_headline="Sensex ends higher on global cues",
        confirmation_status=ConfirmationStatus.REPORTED, event_at=FILED,
        category="general_market",
    )
    return {"nse": nse, "tcs": tcs}


@pytest.fixture
def client(db, settings, calendar, registry, seeded):
    state = AppState(
        settings=settings, db=db, calendar=calendar, registry=registry,
        run_startup_jobs=False,
    )
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# linking
# --------------------------------------------------------------------------- #

def test_linking_attaches_filings_actions_and_events(db, seeded):
    report = EntityLinker(db).run()

    assert report.announcements_linked >= 2
    assert report.actions_linked == 1
    assert report.events_linked == 1

    # The market-wide SEBI release names no security and stays unlinked.
    assert report.announcements_unresolved >= 1
    # As does the index headline.
    assert report.events_unresolved >= 1


def test_a_bse_scrip_code_is_learnt_from_a_filing(db, seeded):
    """BSE's scrip master needs a browser session, so codes come from filings."""
    assert EntityLinker(db).run().bse_codes_learnt == 1

    securities = SecurityRepository(db)
    assert securities.get(seeded["tcs"])["bse_code"] == "532540"
    # And that code now resolves.
    assert securities.by_bse_code("532540") is not None


def test_a_corporate_action_gets_its_security(db, seeded):
    """Phase 3 had to leave security_id null; Phase 4 fills it."""
    EntityLinker(db).run()
    row = db.query_one("SELECT security_id FROM corporate_actions LIMIT 1")
    assert row["security_id"] == seeded["tcs"]


def test_an_unidentifiable_event_is_counted_not_guessed(db, seeded):
    EntityLinker(db).run()
    macro = db.query_one("SELECT * FROM events WHERE event_key = 'ev-macro'")
    assert macro["primary_security_id"] is None


def test_linking_is_idempotent(db, seeded):
    first = EntityLinker(db).run()
    second = EntityLinker(db).run()

    assert first.events_linked >= 1
    # Nothing left to do the second time round.
    assert second.events_linked == 0
    assert second.actions_linked == 0


def test_a_linking_failure_does_not_lose_the_other_steps(db, seeded, monkeypatch):
    """One broken step must not abort the rest."""
    linker = EntityLinker(db)

    def boom(report, limit):
        raise RuntimeError("deliberate")

    monkeypatch.setattr(linker, "_learn_bse_codes", boom)
    report = linker.run()

    assert report.errors and "deliberate" in report.errors[0]
    # The later steps still ran.
    assert report.events_linked >= 1


# --------------------------------------------------------------------------- #
# the API
# --------------------------------------------------------------------------- #

def test_securities_route_states_its_sector_coverage(client):
    payload = client.get("/api/securities").json()
    assert payload["stats"]["total"] == 2
    assert payload["stats"]["with_sector"] == 1
    assert payload["stats"]["without_sector"] == 1
    # Said plainly, so 1 of 2 unclassified does not look like a bug.
    assert "index constituents" in payload["sector_coverage_note"]
    assert "config/sectors.yaml" in payload["sector_coverage_note"]


def test_resolve_route_returns_candidates_not_a_choice(client, db):
    SecurityRepository(db).upsert_from_exchange(
        isin="INE467B01030", nse_symbol="TCSDVR",
        company_name="Tata Consultancy Services Limited",
    )
    payload = client.get("/api/securities/resolve?q=Tata Consultancy Services Limited").json()

    assert payload["resolved"] is False
    assert payload["ambiguous"] is True
    assert payload["security_id"] is None
    assert len(payload["candidates"]) == 2
    assert "choose one" in payload["note"]


def test_resolve_route_resolves_an_unambiguous_symbol(client):
    payload = client.get("/api/securities/resolve?q=TCS").json()
    assert payload["resolved"] is True
    assert payload["isin"] == "INE467B01029"
    assert payload["candidates"][0]["matched_on"] == "nse_symbol"


def test_security_detail_carries_its_history_and_counts(client, db, seeded):
    EntityLinker(db).run()
    payload = client.get(f"/api/securities/{seeded['tcs']}").json()

    assert payload["security"]["nse_symbol"] == "TCS"
    assert payload["security"]["sector_display"] == "IT"
    assert payload["security"]["in_fno"] is True
    assert payload["counts"]["corporate_actions"] == 1
    assert payload["counts"]["filings"] >= 1
    assert any(a["type"] == "isin" for a in payload["aliases"])


def test_a_missing_security_is_a_404(client):
    assert client.get("/api/securities/99999").status_code == 404


def test_sectors_route_reports_what_is_unclassified(client):
    payload = client.get("/api/sectors").json()

    assert payload["count"] == 1
    assert payload["unclassified_securities"] == 1
    assert payload["editable_file"] == "config/sectors.yaml"
    assert "not published for download" in payload["source"]

    sector = payload["sectors"][0]
    assert sector["sector"] == "Information Technology"
    assert sector["importance"] == 1.2
    assert sector["security_count"] == 1


def test_events_can_be_filtered_by_category_and_security(client, db, seeded):
    EntityLinker(db).run()

    business = client.get("/api/events?category=business_event").json()
    assert business["count"] == 1
    assert business["events"][0]["nse_symbol"] == "TCS"
    assert business["events"][0]["sector"] == "IT"

    by_security = client.get(f"/api/events?security_id={seeded['tcs']}").json()
    assert by_security["count"] == 1

    identified = client.get("/api/events?identified_only=true").json()
    assert identified["count"] == 1


def test_an_unknown_category_is_rejected(client):
    assert client.get("/api/events?category=nonsense").status_code == 400


def test_an_unidentified_event_still_appears_with_null_security(client, db):
    """It must not vanish from the list just because its subject is unknown."""
    EntityLinker(db).run()
    payload = client.get("/api/events?category=general_market").json()
    assert payload["count"] == 1
    assert payload["events"][0]["security_id"] is None
    assert payload["events"][0]["company_name"] is None


def test_the_phase_four_sections_are_now_live(client):
    payload = client.get("/api/sections").json()
    by_id = {section["id"]: section for section in payload["sections"]}

    for section_id in ("hot_stocks", "corporate_actions", "business_events"):
        assert by_id[section_id]["available"] is True

    # Phases 5 and 6 delivered the pre-market report and the market engine.
    for section_id in ("premarket", "live", "movers"):
        assert by_id[section_id]["available"] is True
    # Phase 7 delivered investigations; Phase 9 delivered History.
    assert by_id["investigation"]["available"] is True
    assert by_id["history"]["available"] is True
