"""The Hot Stocks watchlist and its API (spec section 17).

Three behaviours the spec states outright, pinned here:

* adding by symbol, ISIN, BSE code or name all land on one entry;
* an ambiguous name is refused with its candidates, never resolved to a guess;
* removing keeps the row, so later research can ask how a watched stock
  behaved after it was added.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.api.app import build_app
from backend.api.state import AppState, set_state
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.utils.timeutils import now_utc


@pytest.fixture
def securities(db):
    repo = SecurityRepository(db)
    reliance, _, _ = repo.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE",
        company_name="Reliance Industries Limited",
    )
    repo.set_bse_code(reliance, "500325", source="test")
    repo.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited",
    )
    # One company, two share classes: a real ambiguity.
    repo.upsert_from_exchange(
        isin="INE175A01038", nse_symbol="JISLJALEQS",
        company_name="Jain Irrigation Systems Limited",
    )
    repo.upsert_from_exchange(
        isin="INE175A01046", nse_symbol="JISLDVREQS",
        company_name="Jain Irrigation Systems Limited",
    )
    return repo


@pytest.fixture
def client(db, settings, calendar, registry, securities):
    state = AppState(
        settings=settings, db=db, calendar=calendar, registry=registry,
        run_startup_jobs=False,
    )
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


# --------------------------------------------------------------------------- #
# adding
# --------------------------------------------------------------------------- #

def test_every_identifier_form_adds_the_same_entry(client):
    """Symbol, ISIN, BSE code and name are one security, so one entry."""
    first = client.post("/api/watchlist", json={"query": "RELIANCE"}).json()
    assert first["created"]

    for query in ("INE002A01018", "500325", "Reliance Industries Ltd"):
        again = client.post("/api/watchlist", json={"query": query}).json()
        assert not again["created"], f"{query} created a second entry"
        assert again["entry"]["security_id"] == first["entry"]["security_id"]

    assert client.get("/api/watchlist").json()["count"] == 1


def test_an_ambiguous_name_is_refused_with_its_candidates(client):
    response = client.post("/api/watchlist", json={"query": "Jain Irrigation Systems"})
    assert response.status_code == 409

    detail = response.json()["detail"]
    assert detail["error"] == "ambiguous"
    assert len(detail["candidates"]) == 2
    symbols = {c["nse_symbol"] for c in detail["candidates"]}
    assert symbols == {"JISLJALEQS", "JISLDVREQS"}
    # Nothing was added on the caller's behalf.
    assert client.get("/api/watchlist").json()["count"] == 0


def test_choosing_a_candidate_then_works(client):
    client.post("/api/watchlist", json={"query": "Jain Irrigation Systems"})
    response = client.post("/api/watchlist", json={"query": "JISLJALEQS"})
    assert response.status_code == 200
    assert response.json()["created"]


def test_an_unknown_stock_is_a_404_with_the_reason(client):
    response = client.post("/api/watchlist", json={"query": "Not A Real Company"})
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["error"] == "not_found"
    assert detail["reason"]


def test_adding_with_no_query_is_rejected(client):
    assert client.post("/api/watchlist", json={}).status_code == 400


def test_a_note_and_tags_are_stored(client):
    client.post(
        "/api/watchlist",
        json={"query": "TCS", "note": "Q2 results", "tags": ["results-week"], "pinned": True},
    )
    entry = client.get("/api/watchlist").json()["entries"][0]
    assert entry["note"] == "Q2 results"
    assert entry["tags"] == ["results-week"]
    assert entry["pinned"] is True


def test_the_price_field_says_prices_are_not_collected_yet(client):
    """A blank price would read as a stock with no price."""
    client.post("/api/watchlist", json={"query": "TCS"})
    entry = client.get("/api/watchlist").json()["entries"][0]
    assert entry["price"] is None
    assert "Phase 6" in entry["price_status"]


# --------------------------------------------------------------------------- #
# removing and reviving
# --------------------------------------------------------------------------- #

def test_removing_keeps_the_row(client, db):
    added = client.post("/api/watchlist", json={"query": "RELIANCE"}).json()
    security_id = added["entry"]["security_id"]

    assert client.delete(f"/api/watchlist/{security_id}").json()["removed"]
    assert client.get("/api/watchlist").json()["count"] == 0
    # The row is still there, with removed_at set.
    assert db.count("watchlist") == 1
    assert client.get("/api/watchlist?include_removed=true").json()["count"] == 1


def test_re_adding_revives_the_original_row(client, db):
    added = client.post("/api/watchlist", json={"query": "RELIANCE"}).json()
    security_id = added["entry"]["security_id"]
    original_added_at = added["entry"]["added_at"]

    client.delete(f"/api/watchlist/{security_id}")
    again = client.post("/api/watchlist", json={"query": "RELIANCE"}).json()

    assert not again["created"]
    # The original added_at survives, because when it was first watched is
    # part of the record.
    assert again["entry"]["added_at"] == original_added_at
    assert db.count("watchlist") == 1


def test_removing_a_stock_that_is_not_watched_is_a_404(client):
    assert client.delete("/api/watchlist/9999").status_code == 404


def test_editing_a_watched_stock(client):
    added = client.post("/api/watchlist", json={"query": "TCS"}).json()
    security_id = added["entry"]["security_id"]

    client.patch(f"/api/watchlist/{security_id}", json={"pinned": True, "note": "new note"})
    entry = client.get("/api/watchlist").json()["entries"][0]
    assert entry["pinned"] is True
    assert entry["note"] == "new note"


# --------------------------------------------------------------------------- #
# CSV
# --------------------------------------------------------------------------- #

def test_csv_export_and_import_round_trip(client):
    client.post(
        "/api/watchlist",
        json={"query": "RELIANCE", "note": "core holding", "tags": ["large-cap"]},
    )
    client.post("/api/watchlist", json={"query": "TCS"})

    exported = client.get("/api/watchlist/export")
    assert exported.status_code == 200
    assert "isin,nse_symbol,company_name" in exported.text
    assert "INE002A01018" in exported.text

    result = client.post("/api/watchlist/import", json={"csv": exported.text}).json()
    # Everything was already watched, so nothing new and nothing skipped.
    assert result["added"] == 0
    assert result["already_watched"] == 2
    assert result["skipped"] == 0


def test_a_bulk_import_skips_an_ambiguous_row_rather_than_guessing(client):
    """A bulk import is exactly where a silent wrong match would go unnoticed."""
    csv_text = (
        "isin,nse_symbol,company_name,note,tags,pinned\n"
        ",,Jain Irrigation Systems Limited,,,\n"
        ",TCS,Tata Consultancy Services Limited,,,\n"
        ",,Not A Real Company,,,\n"
        ",,,,,\n"
    )
    result = client.post("/api/watchlist/import", json={"csv": csv_text}).json()

    assert result["added"] == 1
    assert result["skipped"] == 3

    reasons = {item["reason"] for item in result["details"]["skipped"]}
    assert "ambiguous" in reasons
    ambiguous = next(i for i in result["details"]["skipped"] if i["reason"] == "ambiguous")
    assert len(ambiguous["candidates"]) == 2


def test_importing_without_csv_text_is_rejected(client):
    assert client.post("/api/watchlist/import", json={}).status_code == 400


# --------------------------------------------------------------------------- #
# the repository directly
# --------------------------------------------------------------------------- #

def test_expiry_removes_due_entries_but_never_a_pinned_one(db, securities):
    repo = WatchlistRepository(db)
    reliance = int(securities.by_isin("INE002A01018")["id"])
    tcs = int(securities.by_isin("INE467B01029")["id"])

    past = repo.default_expiry(days=-1)
    repo.add(security_id=reliance, expires_at=past)
    repo.add(security_id=tcs, expires_at=past, pinned=True)

    assert repo.expire_due() == 1
    active = {int(row["security_id"]) for row in repo.active()}
    assert active == {tcs}


def test_watched_ids_are_what_the_scanner_always_includes(db, securities):
    """Spec section 16: watchlist stocks are monitored whatever the cap."""
    repo = WatchlistRepository(db)
    reliance = int(securities.by_isin("INE002A01018")["id"])
    repo.add(security_id=reliance)

    assert repo.watched_security_ids() == {reliance}
    assert repo.is_watched(reliance)
    repo.remove(reliance)
    assert repo.watched_security_ids() == set()
