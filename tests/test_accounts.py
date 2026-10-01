"""Personal accounts and private Hot Stocks.

What must hold:

* anyone with the link can create an account - a username of letters and
  numbers and a password, nothing else - within limits: reserved names, one
  account per name whatever its case, a few new accounts per address an hour,
  a ceiling on accounts, and a switch that closes sign-ups;
* each person's Hot Stocks are theirs alone: nobody else's list, "watched"
  marks or Pre-Market Hot Stocks block shows them - the master account's
  included;
* the master account sees how many accounts exist and how many stocks each
  watches, never which, and can reset a password or block an account, which
  signs that one person out;
* the Hot Stocks list from before accounts existed becomes the owner's.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api import auth
from backend.database.repositories.reports import PreMarketReportRepository
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.users import UserRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.premarket.personal import personalise, personalise_markdown
from backend.utils.timeutils import IST

MASTER = "admin"
MASTER_PASSWORD = "correct horse battery"
THIS_PC = ("127.0.0.1", 50000)
PHONE = ("192.168.0.50", 50123)


@pytest.fixture
def auth_file(tmp_path, monkeypatch):
    path = tmp_path / "auth.json"
    monkeypatch.setenv("STOCK_INTEL_AUTH_FILE", str(path))
    auth.AuthStore(path).set_password(MASTER_PASSWORD)
    return path


@pytest.fixture
def stocks(db):
    repo = SecurityRepository(db)
    reliance, _, _ = repo.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE", company_name="Reliance Industries Limited"
    )
    tcs, _, _ = repo.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS", company_name="Tata Consultancy Services Limited"
    )
    return {"RELIANCE": int(reliance), "TCS": int(tcs)}


@pytest.fixture
def make_client(db, settings, calendar, registry, auth_file, stocks):
    """Clients for a server reached through a tunnel: everyone signs in."""
    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    clients = []

    def make(*, address=PHONE, accounts=None, server=True):
        updates = {}
        if server:
            updates["app"] = settings.app.model_copy(update={"require_login_on_this_machine": True})
        if accounts:
            updates["accounts"] = settings.accounts.model_copy(update=accounts)
        state = AppState(
            settings=settings.model_copy(update=updates), db=db, calendar=calendar,
            registry=registry, run_startup_jobs=False,
        )
        set_state(state)
        client = TestClient(build_app(state), client=address, follow_redirects=False)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)
    set_state(None)


def _signup(client, username, password="a good password", confirm=None):
    return client.post(
        "/signup",
        data={"username": username, "password": password, "confirm": confirm or password, "next": "/"},
    )


def _login(client, username, password):
    return client.post("/login", data={"username": username, "password": password, "next": "/"})


# --------------------------------------------------------------------------- #
# creating an account
# --------------------------------------------------------------------------- #

def test_creating_an_account_signs_you_in(make_client):
    ravi = make_client()
    assert "Create an account" in ravi.get("/login").text
    response = _signup(ravi, "Ravi1")
    assert response.status_code == 303 and response.headers["location"] == "/"
    me = ravi.get("/api/me").json()
    assert me["username"] == "Ravi1"
    assert me["is_admin"] is False and me["can_sign_out"] is True
    # And the account works on its own next time.
    fresh = make_client()
    assert _login(fresh, "ravi1", "a good password").status_code == 303


@pytest.mark.parametrize(
    ("username", "password", "confirm", "status", "message"),
    [
        ("ab", "a good password", None, 400, "3-20 letters and numbers"),
        ("ravi kumar", "a good password", None, 400, "3-20 letters and numbers"),
        ("ravi_1", "a good password", None, 400, "3-20 letters and numbers"),
        ("x" * 21, "a good password", None, 400, "3-20 letters and numbers"),
        ("admin", "a good password", None, 409, "taken"),
        ("ADMIN", "a good password", None, 409, "taken"),
        ("root", "a good password", None, 409, "taken"),
        ("meena", "short", None, 400, "at least 8"),
        ("meena", "a good password", "a different one", 400, "not the same"),
    ],
)
def test_account_rules(make_client, username, password, confirm, status, message):
    client = make_client()
    response = _signup(client, username, password, confirm)
    assert response.status_code == status
    assert message in response.text


def test_one_account_per_name_whatever_the_case(make_client):
    assert _signup(make_client(), "Meena").status_code == 303
    again = _signup(make_client(), "MEENA")
    assert again.status_code == 409 and "taken" in again.text


def test_new_accounts_per_address_are_limited(make_client):
    client = make_client(accounts={"signups_per_hour": 2})
    assert _signup(client, "first1").status_code == 303
    client.cookies.clear()
    assert _signup(client, "second2").status_code == 303
    client.cookies.clear()
    third = _signup(client, "third3")
    assert third.status_code == 429 and "Too many new accounts" in third.text


def test_there_is_a_ceiling_on_accounts(make_client):
    assert _signup(make_client(accounts={"max_users": 1}), "first1").status_code == 303
    full = _signup(make_client(accounts={"max_users": 1}), "second2")
    assert full.status_code == 403 and "No new accounts" in full.text


def test_sign_ups_can_be_closed(make_client):
    client = make_client(accounts={"allow_signup": False})
    assert "Create an account" not in client.get("/login").text
    assert client.get("/signup").status_code == 403
    assert _signup(client, "ravi1").status_code == 403


def test_the_master_account_signs_in_with_the_set_password(make_client):
    owner = make_client()
    assert _login(owner, "Admin", MASTER_PASSWORD).status_code == 303
    me = owner.get("/api/me").json()
    assert me["username"] == MASTER and me["is_admin"] is True
    assert me["can_change_password"] is False


def test_this_pc_is_the_owner_without_signing_in(make_client):
    pc = make_client(address=THIS_PC, server=False)
    me = pc.get("/api/me").json()
    assert me["is_admin"] is True and me["local"] is True and me["can_sign_out"] is False


# --------------------------------------------------------------------------- #
# private Hot Stocks
# --------------------------------------------------------------------------- #

@pytest.fixture
def two_people(make_client):
    ravi, meena = make_client(), make_client()
    assert _signup(ravi, "ravi1").status_code == 303
    assert _signup(meena, "meena2").status_code == 303
    return ravi, meena


def _watched(client):
    return {entry["nse_symbol"] for entry in client.get("/api/watchlist").json()["entries"]}


def test_each_person_sees_only_their_own_hot_stocks(two_people, stocks):
    ravi, meena = two_people
    assert ravi.post("/api/watchlist", json={"query": "RELIANCE"}).json()["created"]
    assert meena.post("/api/watchlist", json={"query": "TCS"}).json()["created"]
    # The same stock on two lists is two entries, not one shared one.
    assert meena.post("/api/watchlist", json={"query": "RELIANCE"}).json()["created"]

    assert _watched(ravi) == {"RELIANCE"}
    assert _watched(meena) == {"RELIANCE", "TCS"}

    # The "watched" marks follow the reader.
    tcs = ravi.get(f"/api/securities/{stocks['TCS']}").json()
    assert tcs["security"]["watched"] is False
    assert meena.get(f"/api/securities/{stocks['TCS']}").json()["security"]["watched"] is True
    search = {row["nse_symbol"]: row["watched"] for row in ravi.get("/api/securities?q=TCS").json()["securities"]}
    assert search.get("TCS") is False

    # Nobody can change another person's list.
    assert ravi.delete(f"/api/watchlist/{stocks['TCS']}").status_code == 404
    assert _watched(meena) == {"RELIANCE", "TCS"}
    assert "TCS" not in ravi.get("/api/watchlist/export").text


def test_the_master_account_sees_counts_never_stocks(two_people, make_client):
    ravi, meena = two_people
    ravi.post("/api/watchlist", json={"query": "RELIANCE"})
    meena.post("/api/watchlist", json={"query": "TCS"})
    meena.post("/api/watchlist", json={"query": "RELIANCE"})

    owner = make_client()
    _login(owner, MASTER, MASTER_PASSWORD)
    response = owner.get("/api/admin/users")
    assert response.status_code == 200
    payload = response.json()
    counts = {user["username"]: user["hot_stocks"] for user in payload["users"]}
    assert counts == {MASTER: 0, "ravi1": 1, "meena2": 2}
    assert payload["summary"]["total"] == 2 and payload["summary"]["new_24h"] == 2
    assert "RELIANCE" not in response.text and "TCS" not in response.text
    # And the owner's own Hot Stocks are just the owner's.
    assert _watched(owner) == set()

    assert ravi.get("/api/admin/users").status_code == 403


def test_a_password_reset_signs_only_that_person_out(two_people, make_client):
    ravi, meena = two_people
    owner = make_client()
    _login(owner, MASTER, MASTER_PASSWORD)
    ravi_id = next(u["id"] for u in owner.get("/api/admin/users").json()["users"] if u["username"] == "ravi1")

    assert owner.post(f"/api/admin/users/{ravi_id}/password", json={"password": "short"}).status_code == 400
    assert owner.post(f"/api/admin/users/{ravi_id}/password", json={"password": "brand new pass"}).json()["reset"]

    assert ravi.get("/api/me").status_code == 401
    assert meena.get("/api/me").status_code == 200
    assert _login(make_client(), "ravi1", "a good password").status_code == 401
    assert _login(make_client(), "ravi1", "brand new pass").status_code == 303

    # The master account's own password is not reset from here.
    master_id = next(u["id"] for u in owner.get("/api/admin/users").json()["users"] if u["is_admin"])
    assert owner.post(f"/api/admin/users/{master_id}/password", json={"password": "whatever123"}).status_code == 400


def test_a_blocked_account_cannot_get_in(two_people, make_client):
    ravi, _ = two_people
    owner = make_client()
    _login(owner, MASTER, MASTER_PASSWORD)
    ravi_id = next(u["id"] for u in owner.get("/api/admin/users").json()["users"] if u["username"] == "ravi1")

    owner.post(f"/api/admin/users/{ravi_id}/block", json={"blocked": True})
    assert ravi.get("/api/me").status_code == 401
    blocked = _login(make_client(), "ravi1", "a good password")
    assert blocked.status_code == 403 and "blocked" in blocked.text

    owner.post(f"/api/admin/users/{ravi_id}/block", json={"blocked": False})
    assert _login(make_client(), "ravi1", "a good password").status_code == 303


def test_changing_your_own_password(two_people, make_client):
    ravi, meena = two_people
    wrong = ravi.post("/api/me/password", json={"current": "not it", "new": "another good one"})
    assert wrong.status_code == 403
    ok = ravi.post("/api/me/password", json={"current": "a good password", "new": "another good one"})
    assert ok.status_code == 200
    # Signed out everywhere, including here; everyone else is untouched.
    assert ravi.get("/api/me").status_code == 401
    assert meena.get("/api/me").status_code == 200
    assert _login(make_client(), "ravi1", "another good one").status_code == 303


def test_the_list_from_before_accounts_is_the_owners(db, make_client, stocks):
    WatchlistRepository(db).add(security_id=stocks["RELIANCE"])
    owner = make_client(address=THIS_PC, server=False)
    assert _watched(owner) == {"RELIANCE"}
    rows = db.query("SELECT user_id FROM watchlist")
    master = UserRepository(db).master()
    assert [row["user_id"] for row in rows] == [master["id"]]


def test_an_early_registrant_does_not_take_the_owners_name(db):
    users = UserRepository(db)
    early = users.create(username="admin", password_hash=None)
    master_id = users.ensure_master("admin")
    assert master_id != early
    assert users.get(master_id)["username"] == "admin"
    assert users.get(early)["username"] == f"admin{early}"


# --------------------------------------------------------------------------- #
# the Pre-Market report's Hot Stocks block
# --------------------------------------------------------------------------- #

def _item(security_id, company, symbol, headline, importance):
    return {
        "event_id": security_id * 10, "headline": headline, "summary": None,
        "security_id": security_id, "company_name": company, "nse_symbol": symbol,
        "at": None, "at_display": "Mon 08:00", "status": "REPORTED", "sentiment": "Positive",
        "event_type": "big_order", "event_type_display": "Big order", "category": "business_event",
        "sources": ["economic_times_markets"], "source_count": 1, "official_source_count": 0,
        "financial_value": None, "financial_value_text": None, "importance": importance,
        "importance_detail": {}, "denied": False, "watched": True, "ai": None,
    }


def _stock(security_id, company, symbol, headline, importance):
    return {
        "security_id": security_id, "company_name": company, "nse_symbol": symbol,
        "bse_code": None, "isin": None, "watched": True, "top_importance": importance,
        "items": [_item(security_id, company, symbol, headline, importance)],
    }


@pytest.fixture
def stored_report(db, stocks):
    """A report built for everybody: both stocks in its Hot Stocks block."""
    reliance = _stock(stocks["RELIANCE"], "Reliance Industries Limited", "RELIANCE", "Reliance wins order", 70)
    tcs = _stock(stocks["TCS"], "Tata Consultancy Services Limited", "TCS", "TCS signs deal", 60)
    payload = {
        "trading_date": "2025-08-11",
        "hot_stocks": [reliance, tcs],
        "hot_stocks_quiet": [],
        "sectors": [
            {"sector": "energy", "display_name": "Energy", "stocks": [dict(reliance)]},
            {"sector": "it", "display_name": "IT", "stocks": [dict(tcs)]},
        ],
        "key_risks": [_item(stocks["TCS"], "Tata Consultancy Services Limited", "TCS", "TCS signs deal", 60)],
    }
    markdown = "\n".join([
        "# Pre-Market Report",
        "",
        "## 📌 HOT STOCKS",
        "",
        "- **Reliance Industries Limited (RELIANCE)** 📌",
        "  - Reliance wins order — **Mon 08:00**",
        "- **Tata Consultancy Services Limited (TCS)** 📌",
        "  - TCS signs deal — **Mon 08:00**",
        "",
        "## Sector → Stock → News",
        "",
        "### Energy",
        "",
        "- **Reliance Industries Limited (RELIANCE)** 📌",
        "  - Reliance wins order — **Mon 08:00**",
        "",
        "### IT",
        "",
        "- **Tata Consultancy Services Limited (TCS)** 📌",
        "  - TCS signs deal — **Mon 08:00**",
        "",
    ])
    PreMarketReportRepository(db).store(
        trading_date="2025-08-11",
        window_start=datetime(2025, 8, 8, 15, 0, tzinfo=IST),
        window_end=datetime(2025, 8, 11, 8, 30, tzinfo=IST),
        generated_at=datetime(2025, 8, 11, 8, 25, tzinfo=IST),
        report_json=payload,
        report_markdown=markdown,
    )
    return payload


def test_each_reader_gets_their_own_hot_stocks_block(two_people, stored_report, stocks):
    ravi, meena = two_people
    ravi.post("/api/watchlist", json={"query": "RELIANCE"})
    meena.post("/api/watchlist", json={"query": "TCS"})

    for client, mine, other in ((ravi, "RELIANCE", "TCS"), (meena, "TCS", "RELIANCE")):
        report = client.get("/api/premarket?date=2025-08-11").json()
        assert [s["nse_symbol"] for s in report["hot_stocks"]] == [mine]
        pins = {
            stock["nse_symbol"]: stock["watched"]
            for sector in report["sectors"] for stock in sector["stocks"]
        }
        assert pins == {mine: True, other: False}

        markdown = client.get("/api/premarket/markdown?date=2025-08-11").text
        hot, sectors = markdown.split("## Sector → Stock → News")
        assert f"({mine})** 📌" in hot and f"({other})" not in hot
        assert f"({mine})** 📌" in sectors
        assert f"({other})** 📌" not in sectors and f"({other})**" in sectors


def test_a_watched_stock_with_no_news_is_listed_as_quiet():
    payload = {"sectors": [], "hot_stocks": [], "hot_stocks_quiet": ["SOMEONE ELSES"]}
    rows = [{"security_id": 5, "nse_symbol": "INFY", "company_name": "Infosys"}]
    result = personalise(payload, {5}, rows)
    assert result["hot_stocks"] == [] and result["hot_stocks_quiet"] == ["INFY"]
    text = personalise_markdown("x\n## 📌 HOT STOCKS\n\nold\n## Sector → Stock → News\n", result)
    assert "No new items in window: INFY" in text and "old" not in text


# --------------------------------------------------------------------------- #
# paused tabs
# --------------------------------------------------------------------------- #

def test_the_live_price_tabs_wait_for_a_dhan_token(make_client, monkeypatch):
    from backend.market_data import dhan_client

    monkeypatch.setattr(dhan_client, "configured", lambda: False)
    pc = make_client(address=THIS_PC, server=False)
    payload = pc.get("/api/sections").json()
    paused = {section["id"] for section in payload["sections"] if section["paused"]}
    assert paused == {"live", "movers", "investigation"}
    assert "Dhan token" in payload["paused_note"]

    monkeypatch.setattr(dhan_client, "configured", lambda: True)
    payload = pc.get("/api/sections").json()
    assert not any(section["paused"] for section in payload["sections"])
    assert payload["paused_note"] is None
