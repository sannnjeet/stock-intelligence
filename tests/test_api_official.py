"""API tests for the Phase 3 official routes.

What these hold to account:

* both exchange timestamps reach the client, and the gap between them is a
  field rather than something the UI has to work out;
* a corporate action arrives with the company it belongs to, and says its
  security is not resolved yet instead of implying it is;
* unconfirmed items are served by their own endpoint and cannot leak into a
  confirmed list.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
)
from backend.database.repositories.events import EventRepository
from backend.database.repositories.sources import SourceRepository
from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.utils.timeutils import IST

FILED = datetime(2026, 9, 24, 19, 40, 12, tzinfo=IST)
RECEIVED = datetime(2026, 9, 24, 19, 40, 9, tzinfo=IST)


@pytest.fixture
def seeded(db, registry):
    registry.sync_to_database(db)
    sources = SourceRepository(db)
    nse = sources.register(
        name="nse_api_test",
        adapter="nse_announcements",
        source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE,
        backfill_capability=BackfillCapability.DATE_RANGE,
    )

    filings = AnnouncementRepository(db)
    filings.store(
        source_id=nse,
        exchange="NSE",
        subject="Arihant Superstructures Limited has informed the Exchange about change in Management",
        external_id="nse:1",
        category="Change in Management",
        attachment_url="https://nsearchives.nseindia.com/corporate/A.pdf",
        exchange_received_at=RECEIVED,
        exchange_disseminated_at=FILED,
        announcement_at=RECEIVED,
        raw_metadata={
            "company_name": "Arihant Superstructures Limited",
            "symbol": "ARIHANTSUP",
            "isin": "INE643K01018",
        },
    )
    filings.store(
        source_id=nse,
        exchange="NSE",
        subject=(
            "Canarys Automations Limited has informed the Exchange about "
            "Rumour Verification - Regulation 30(11)"
        ),
        external_id="nse:2",
        category="Rumour Verification - Regulation 30(11)",
        exchange_disseminated_at=FILED,
        is_clarification=True,
        raw_metadata={"company_name": "Canarys Automations Limited"},
    )

    CorporateActionRepository(db).store(
        security_id=None,
        action_type="dividend",
        source_id=nse,
        purpose="Dividend - Rs 2.50 Per Share",
        ex_date="2099-09-24",
        record_date="2099-09-24",
        amount_per_share=2.5,
        currency="INR",
        company_name="Engineers India Limited",
        symbol="ENGINERSIN",
        isin="INE510A01010",
        status="announced",
    )

    events = EventRepository(db)
    for key, headline, status in (
        ("ev-rumour", "Unnamed company said to be in talks for a stake sale", ConfirmationStatus.RUMOUR),
        ("ev-reported", "Paper reports a large order win", ConfirmationStatus.REPORTED),
        ("ev-confirmed", "Exchange filing confirms the board meeting outcome", ConfirmationStatus.CONFIRMED),
    ):
        events.create(
            event_key=key,
            canonical_headline=headline,
            confirmation_status=status,
            event_at=FILED,
        )
    return nse


@pytest.fixture
def client(db, settings, calendar, registry, seeded):
    state = AppState(
        settings=settings,
        db=db,
        calendar=calendar,
        registry=registry,
        run_startup_jobs=False,
    )
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# announcements
# --------------------------------------------------------------------------- #

def test_announcements_route_exposes_both_exchange_times(client):
    payload = client.get("/api/announcements").json()
    row = next(r for r in payload["announcements"] if r["symbol"] == "ARIHANTSUP")

    assert row["exchange_received_at"] is not None
    assert row["exchange_disseminated_at"] is not None
    # Spec section 9: the gap is the point, so it is computed for the client.
    assert row["dissemination_lag_seconds"] == 3


def test_a_filing_published_on_receipt_reports_no_lag(client, db, seeded):
    AnnouncementRepository(db).store(
        source_id=seeded,
        exchange="NSE",
        subject="Instant filing",
        external_id="nse:instant",
        exchange_received_at=FILED,
        exchange_disseminated_at=FILED,
    )
    payload = client.get("/api/announcements").json()
    row = next(r for r in payload["announcements"] if r["subject"] == "Instant filing")
    assert row["dissemination_lag_seconds"] is None


def test_announcements_carry_the_security_identity(client):
    """Stored in raw metadata until Phase 4, but the client still needs it."""
    payload = client.get("/api/announcements").json()
    row = next(r for r in payload["announcements"] if r["symbol"] == "ARIHANTSUP")

    assert row["company_name"] == "Arihant Superstructures Limited"
    assert row["isin"] == "INE643K01018"


def test_a_linked_filing_shows_the_security_it_was_linked_to(client, db):
    """Phase 8: the linker's work reaches the page.

    The Canarys filing states no symbol in its raw metadata. Once the entity
    layer links it, the payload must name the security - otherwise the row
    can neither show a symbol nor offer the Hot Stocks action.
    """
    from backend.database.repositories.securities import SecurityRepository

    canarys, _, _ = SecurityRepository(db).upsert_from_exchange(
        isin="INE0C4001014", nse_symbol="CANARYS",
        company_name="Canarys Automations Limited",
    )
    db.execute(
        "UPDATE announcements SET security_id = ? WHERE external_id = 'nse:2'", [canarys]
    )

    payload = client.get("/api/announcements").json()
    row = next(r for r in payload["announcements"] if "Canarys" in r["subject"])
    assert row["symbol"] == "CANARYS"
    assert row["isin"] == "INE0C4001014"
    assert row["security_id"] == canarys


def test_what_the_exchange_stated_wins_over_the_link(client, db):
    """A link fills gaps; it never overwrites what the exchange published."""
    from backend.database.repositories.securities import SecurityRepository

    other, _, _ = SecurityRepository(db).upsert_from_exchange(
        isin="INE999Z01019", nse_symbol="OTHERCO", company_name="Other Company Limited",
    )
    db.execute(
        "UPDATE announcements SET security_id = ? WHERE external_id = 'nse:1'", [other]
    )

    payload = client.get("/api/announcements").json()
    row = next(r for r in payload["announcements"] if "Arihant" in r["subject"])
    assert row["symbol"] == "ARIHANTSUP"
    assert row["isin"] == "INE643K01018"


def test_an_unlinked_filing_with_no_stated_symbol_stays_blank(client):
    payload = client.get("/api/announcements").json()
    row = next(r for r in payload["announcements"] if "Canarys" in r["subject"])
    assert row["symbol"] is None
    assert row["security_id"] is None


def test_announcements_can_be_filtered_by_exchange(client):
    assert client.get("/api/announcements?exchange=NSE").json()["count"] == 2
    assert client.get("/api/announcements?exchange=BSE").json()["count"] == 0


def test_announcements_reject_a_malformed_date(client):
    assert client.get("/api/announcements?date=24-09-2026").status_code == 400


def test_announcements_reject_a_year_with_no_calendar(client):
    assert client.get("/api/announcements?date=2031-03-04").status_code == 422


def test_clarifications_say_when_no_parent_was_found(client):
    """An unlinked clarification is reported, not quietly dropped.

    It means the report it answers came from outside the configured sources,
    which is a coverage fact worth surfacing.
    """
    payload = client.get("/api/announcements/clarifications").json()
    assert payload["count"] == 1
    assert payload["unlinked"] == 1
    assert "not in the collected set" in payload["unlinked_reason"]
    assert payload["clarifications"][0]["answers"] is None


def test_dissemination_lag_route_ranks_the_largest_gap_first(client, db, seeded):
    AnnouncementRepository(db).store(
        source_id=seeded,
        exchange="NSE",
        subject="Slow filing",
        external_id="nse:slow",
        exchange_received_at=RECEIVED,
        exchange_disseminated_at=RECEIVED + timedelta(seconds=45),
    )
    payload = client.get("/api/announcements/dissemination-lag").json()
    assert payload["max_lag_seconds"] == 45
    assert payload["lags"][0]["lag_seconds"] == 45


# --------------------------------------------------------------------------- #
# corporate actions
# --------------------------------------------------------------------------- #

def test_corporate_actions_name_the_company(client):
    """A dividend with no company attached is not usable information."""
    payload = client.get("/api/corporate-actions").json()
    action = payload["corporate_actions"][0]

    assert action["company_name"] == "Engineers India Limited"
    assert action["symbol"] == "ENGINERSIN"
    assert action["amount_per_share"] == 2.5
    assert action["ex_date"] == "2099-09-24"


def test_corporate_actions_admit_the_security_is_not_resolved(client):
    """Phase 4 builds the security master; until then this says so."""
    payload = client.get("/api/corporate-actions").json()
    assert payload["corporate_actions"][0]["security_id"] is None
    assert "Phase 4" in payload["unresolved_reason"]


def test_corporate_actions_filter_by_type(client):
    assert client.get("/api/corporate-actions?action_type=dividend").json()["count"] == 1
    assert client.get("/api/corporate-actions?action_type=buyback").json()["count"] == 0


# --------------------------------------------------------------------------- #
# the confirmed / unconfirmed separation
# --------------------------------------------------------------------------- #

def test_rumours_route_never_returns_a_confirmed_item(client):
    """Spec section 6: the one thing that must not happen.

    A caller cannot forget a filter here, because the endpoint has no
    parameter that would include confirmed items.
    """
    payload = client.get("/api/rumours").json()
    statuses = {event["status"] for event in payload["events"]}

    assert statuses
    assert ConfirmationStatus.CONFIRMED.value not in statuses
    assert statuses <= set(payload["statuses_included"])


def test_rumours_are_ordered_weakest_first(client):
    """A rumour needs more scrutiny than a report, so it leads."""
    payload = client.get("/api/rumours").json()
    assert payload["events"][0]["status"] == ConfirmationStatus.RUMOUR.value


def test_rumours_route_states_that_nothing_in_it_is_confirmed(client):
    payload = client.get("/api/rumours").json()
    assert "not confirmed" in payload["note"] or "leads" in payload["note"]


def test_the_two_phase_three_sections_are_now_live(client):
    payload = client.get("/api/sections").json()
    by_id = {section["id"]: section for section in payload["sections"]}

    assert by_id["announcements"]["available"] is True
    assert by_id["rumours"]["available"] is True
    assert "separate" in by_id["rumours"]["description"].lower()
