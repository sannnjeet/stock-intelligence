"""Personal Telegram alerts.

What must hold:

* a chat connects to an account only through that account's one-time,
  short-lived link; an expired or reused link connects nobody;
* each person is told only about their own Hot Stocks - never anyone else's;
* nothing from before they connected, before they added the stock, or older
  than the lookback is sent, and nothing is sent twice - except once more when
  a report is later confirmed or denied;
* unconfirmed items are off by default and, when on, arrive in their own
  message marked as not verified; routine compliance filings are left out;
* a chat that blocked the bot is paused, /stop pauses, and the bot token never
  appears in an error.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.alerts import personal
from backend.alerts.personal import PersonalAlerts, render
from backend.alerts.telegram_bot import TelegramApi, TelegramError
from backend.database.repositories.securities import SecurityRepository
from backend.database.repositories.sources import SourceRepository
from backend.database.repositories.telegram import TelegramRepository
from backend.database.repositories.users import UserRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.models.enums import BackfillCapability, SourceTier
from backend.utils.timeutils import now_utc, to_db

TOKEN = "123456:SECRET-TOKEN"


class FakeTelegram:
    """Answers the Bot API like Telegram, and remembers what was sent."""

    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.sent: list[dict] = []
        self.refuse_chats: set[str] = set()
        self._next_update = 1

    def message(self, chat_id, text, *, first_name="Ravi", chat_type="private"):
        self.updates.append({
            "update_id": self._next_update,
            "message": {"message_id": self._next_update, "text": text,
                        "chat": {"id": chat_id, "type": chat_type, "first_name": first_name}},
        })
        self._next_update += 1

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        if method == "getUpdates":
            offset = body.get("offset") or 0
            pending = [u for u in self.updates if u["update_id"] >= offset]
            return httpx.Response(200, json={"ok": True, "result": pending})
        if method == "sendMessage":
            if str(body["chat_id"]) in self.refuse_chats:
                return httpx.Response(403, json={"ok": False, "description": "Forbidden: bot was blocked by the user"})
            self.sent.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent)}})
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "TestAlertsBot"}})
        return httpx.Response(404, json={"ok": False, "description": "Not Found"})

    def texts(self, chat_id) -> list[str]:
        return [m["text"] for m in self.sent if str(m["chat_id"]) == str(chat_id)]


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def alerts(db, settings, telegram):
    api = TelegramApi(TOKEN, transport=httpx.MockTransport(telegram.handler))
    return PersonalAlerts(db, settings, api=api)


@pytest.fixture
def world(db):
    """Two people, two stocks, a news source and an exchange source."""
    securities = SecurityRepository(db)
    reliance, _, _ = securities.upsert_from_exchange(
        isin="INE002A01018", nse_symbol="RELIANCE", company_name="Reliance Industries Limited")
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS", company_name="Tata Consultancy Services Limited")
    users = UserRepository(db)
    ravi = users.create(username="ravi1", password_hash=None)
    meena = users.create(username="meena2", password_hash=None)
    sources = SourceRepository(db)
    paper = sources.register(name="economic_times_markets", adapter="rss", source_group="news",
                             tier=SourceTier.CREDIBLE_NEWS,
                             backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY)
    exchange = sources.register(name="nse_announcements", adapter="nse_announcements",
                                source_group="exchange", tier=SourceTier.OFFICIAL_EXCHANGE,
                                backfill_capability=BackfillCapability.DATE_RANGE)
    return {"RELIANCE": int(reliance), "TCS": int(tcs), "ravi": ravi, "meena": meena,
            "paper": paper, "exchange": exchange}


def _watch(db, user_id, security_id, *, added=None):
    repo = WatchlistRepository(db, user_id=user_id)
    entry_id, _ = repo.add(security_id=security_id)
    if added is not None:
        db.execute("UPDATE watchlist SET added_at = ? WHERE id = ?", [to_db(added), entry_id])


def _connect(db, user_id, chat_id, *, at=None):
    repo = TelegramRepository(db)
    repo.link(user_id, chat_id=str(chat_id), chat_name="Test chat")
    if at is not None:
        db.execute("UPDATE telegram_links SET linked_at = ? WHERE user_id = ?", [to_db(at), user_id])


_counter = {"n": 0}


def _event(db, world, security, headline, *, status="REPORTED", seen=None, source="paper",
           filing_category=None, url="https://example.test/story"):
    """An event about one stock, with the article behind it."""
    _counter["n"] += 1
    n = _counter["n"]
    stamp = to_db(seen or now_utc())
    event_id = db.insert("events", {
        "event_key": f"test-{n}", "event_type": "big_order", "category": "business_event",
        "canonical_headline": headline, "first_seen_at": stamp, "last_seen_at": stamp,
        "event_at": stamp, "event_at_precision": "exact", "confirmation_status": status,
        "sentiment": "Positive", "importance_score": 50,
        "primary_security_id": world[security], "source_count": 1,
        "created_at": stamp, "updated_at": stamp,
    })
    article_id = db.insert("articles", {
        "source_id": world[source], "url": f"{url}/{n}", "url_hash": f"h{n}",
        "original_headline": headline, "display_headline": headline, "detected_at": stamp,
        "status": status, "is_relevant": 1, "created_at": stamp, "updated_at": stamp,
    })
    db.insert("article_events", {"article_id": article_id, "event_id": event_id, "added_at": stamp})
    if filing_category:
        db.insert("announcements", {
            "source_id": world["exchange"], "exchange": "NSE", "subject": headline,
            "category": filing_category, "article_id": article_id, "detected_at": stamp,
            "external_id": f"ann-{n}", "created_at": stamp,
        })
    return event_id


def run(coroutine):
    return asyncio.run(coroutine)


# --------------------------------------------------------------------------- #
# connecting
# --------------------------------------------------------------------------- #

def test_the_one_time_link_connects_that_account(db, world, alerts, telegram):
    code, _ = TelegramRepository(db).new_code(world["ravi"], minutes=15)
    telegram.message(111, f"/start {code}")
    assert run(alerts.poll()) == 1

    link = TelegramRepository(db).link_for(world["ravi"])
    assert link["chat_id"] == "111" and link["chat_name"] == "Ravi"
    assert "Connected to <b>ravi1</b>" in telegram.texts(111)[0]

    # Used once: the same link again connects nobody.
    telegram.message(222, f"/start {code}")
    run(alerts.poll())
    assert TelegramRepository(db).link_for(world["ravi"])["chat_id"] == "111"
    assert "expired" in telegram.texts(222)[0]


def test_an_expired_link_connects_nobody(db, world, alerts, telegram):
    code, _ = TelegramRepository(db).new_code(
        world["ravi"], minutes=15, at=now_utc() - timedelta(minutes=30))
    telegram.message(111, f"/start {code}")
    run(alerts.poll())
    assert TelegramRepository(db).link_for(world["ravi"]) is None
    assert "expired" in telegram.texts(111)[0]


def test_a_new_link_replaces_the_old_one(db, world, alerts, telegram):
    repo = TelegramRepository(db)
    first, _ = repo.new_code(world["ravi"], minutes=15)
    second, _ = repo.new_code(world["ravi"], minutes=15)
    telegram.message(111, f"/start {first}")
    run(alerts.poll())
    assert repo.link_for(world["ravi"]) is None
    telegram.message(111, f"/start {second}")
    run(alerts.poll())
    assert repo.link_for(world["ravi"]) is not None


def test_other_messages_are_explained_or_ignored(db, world, alerts, telegram):
    telegram.message(111, "/start")
    telegram.message(111, "/whatever")
    telegram.message(111, "hello")
    run(alerts.poll())
    texts = telegram.texts(111)
    assert len(texts) == 2 and all("To connect" in text for text in texts)
    # Every message was read, so none is read again next time.
    assert run(alerts.poll()) == 0


def test_stop_pauses_and_link_answers(db, world, alerts, telegram, tmp_path, monkeypatch):
    _connect(db, world["ravi"], 111)
    link_file = tmp_path / "public-link.txt"
    link_file.write_text("https://some-words.trycloudflare.com\n", encoding="utf-8")
    monkeypatch.setattr(personal, "PUBLIC_LINK_FILE", link_file)

    telegram.message(111, "/link")
    telegram.message(111, "/stop")
    telegram.message(999, "/link")
    run(alerts.poll())
    assert "https://some-words.trycloudflare.com" in telegram.texts(111)[0]
    assert "paused" in telegram.texts(111)[1]
    assert TelegramRepository(db).link_for(world["ravi"])["paused"] == 1
    # A chat nobody connected learns nothing.
    assert "No dashboard account" in telegram.texts(999)[0]


def test_it_waits_for_the_owners_chat(db, settings, monkeypatch):
    monkeypatch.setattr(personal, "bot_token", lambda: TOKEN)
    monkeypatch.setattr(personal, "owner_chat", lambda: None)
    assert PersonalAlerts(db, settings).ready() is False
    monkeypatch.setattr(personal, "owner_chat", lambda: "42")
    assert PersonalAlerts(db, settings).ready() is True


# --------------------------------------------------------------------------- #
# sending
# --------------------------------------------------------------------------- #

def test_each_person_hears_only_about_their_own_stocks(db, world, alerts, telegram):
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _watch(db, world["meena"], world["TCS"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    _connect(db, world["meena"], 222, at=earlier)
    _event(db, world, "RELIANCE", "Reliance wins a large order")
    _event(db, world, "TCS", "TCS signs a new deal", status="CONFIRMED", source="exchange")

    assert run(alerts.sweep())["sent"] == 2
    ravi, meena = telegram.texts(111), telegram.texts(222)
    assert len(ravi) == 1 and "Reliance wins a large order" in ravi[0] and "TCS" not in ravi[0]
    assert len(meena) == 1 and "TCS signs a new deal" in meena[0] and "Reliance" not in meena[0]
    assert "📰 REPORTED" in ravi[0] and "✅ CONFIRMED" in meena[0]

    # Nothing twice.
    assert run(alerts.sweep())["sent"] == 0


def test_nothing_from_before_connecting_adding_or_the_lookback(db, world, alerts, telegram):
    now = now_utc()
    _watch(db, world["ravi"], world["RELIANCE"], added=now - timedelta(hours=2))
    _connect(db, world["ravi"], 111, at=now - timedelta(minutes=30))
    _event(db, world, "RELIANCE", "Before connecting", seen=now - timedelta(hours=1))
    run(alerts.sweep())
    assert telegram.texts(111) == []

    # Connected long ago, but the event is older than the lookback.
    _connect(db, world["ravi"], 111, at=now - timedelta(days=3))
    _event(db, world, "RELIANCE", "Too old", seen=now - timedelta(hours=30))
    run(alerts.sweep())
    assert all("Too old" not in text for text in telegram.texts(111))

    # A stock added after the event.
    _watch(db, world["ravi"], world["TCS"], added=now)
    _event(db, world, "TCS", "Before adding TCS", seen=now - timedelta(minutes=5))
    run(alerts.sweep())
    assert all("Before adding" not in text for text in telegram.texts(111))


def test_unconfirmed_is_off_by_default_and_separate_when_on(db, world, alerts, telegram):
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    _event(db, world, "RELIANCE", "Reliance said to weigh a stake sale", status="RUMOUR")
    _event(db, world, "RELIANCE", "Reliance order reported", status="REPORTED")

    run(alerts.sweep())
    texts = telegram.texts(111)
    assert len(texts) == 1 and "stake sale" not in texts[0]

    TelegramRepository(db).set_preferences(world["ravi"], send_unconfirmed=True)
    run(alerts.sweep())
    texts = telegram.texts(111)
    assert len(texts) == 2
    rumour = texts[1]
    assert "Unconfirmed" in rumour and "not verified" in rumour and "stake sale" in rumour
    assert "Reliance order reported" not in rumour


def test_a_later_confirmation_is_sent_once_as_an_update(db, world, alerts, telegram):
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    event_id = _event(db, world, "RELIANCE", "Reliance order reported")
    run(alerts.sweep())

    db.execute("UPDATE events SET confirmation_status = 'CONFIRMED' WHERE id = ?", [event_id])
    run(alerts.sweep())
    texts = telegram.texts(111)
    assert len(texts) == 2 and "⬆️ Now ✅ CONFIRMED" in texts[1]
    run(alerts.sweep())
    assert len(telegram.texts(111)) == 2


def test_routine_filings_are_left_out(db, world, alerts, telegram):
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    _event(db, world, "RELIANCE", "Closure of trading window", status="CONFIRMED",
           source="exchange", filing_category="Trading Window")
    _event(db, world, "RELIANCE", "Board approves bonus issue", status="CONFIRMED",
           source="exchange", filing_category="Bonus")
    run(alerts.sweep())
    texts = telegram.texts(111)
    assert len(texts) == 1
    assert "bonus issue" in texts[0] and "trading window" not in texts[0].lower()
    # The official filing is the link to read.
    assert "example.test/story" in texts[0]


def test_paused_and_blocked_accounts_get_nothing(db, world, alerts, telegram):
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _watch(db, world["meena"], world["RELIANCE"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    _connect(db, world["meena"], 222, at=earlier)
    TelegramRepository(db).set_preferences(world["ravi"], paused=True)
    UserRepository(db).set_blocked(world["meena"], True)
    _event(db, world, "RELIANCE", "Reliance wins a large order")
    run(alerts.sweep())
    assert telegram.sent == []


def test_a_chat_that_blocked_the_bot_is_paused(db, world, alerts, telegram):
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    telegram.refuse_chats.add("111")
    _event(db, world, "RELIANCE", "Reliance wins a large order")
    assert run(alerts.sweep()) == {"sent": 0, "failed": 1}
    link = TelegramRepository(db).link_for(world["ravi"])
    assert link["paused"] == 1 and "blocked" in link["last_error"]


def test_headlines_cannot_inject_formatting():
    from backend.alerts.personal import Item

    text = render([Item(event_id=1, status="REPORTED", kind="new", symbol="X", company="X Ltd",
                        headline="<b>boom</b> & <a href='x'>", event_type=None, sentiment=None,
                        value_text=None, when="now")], unverified=False, link=None)
    assert "&lt;b&gt;boom&lt;/b&gt; &amp;" in text and "<a href='x'>" not in text


def test_a_nifty500_stock_is_tagged(db, world, alerts, telegram):
    db.execute("UPDATE securities SET index_membership_json = ? WHERE id = ?", ['["NIFTY50", "NIFTY500"]', world["RELIANCE"]])
    earlier = now_utc() - timedelta(hours=1)
    _watch(db, world["ravi"], world["RELIANCE"], added=earlier)
    _watch(db, world["ravi"], world["TCS"], added=earlier)
    _connect(db, world["ravi"], 111, at=earlier)
    _event(db, world, "RELIANCE", "Reliance wins a large order")
    _event(db, world, "TCS", "TCS signs a new deal")

    run(alerts.sweep())
    (text,) = telegram.texts(111)
    assert "<b>RELIANCE</b> · Reliance Industries Limited · 🟣 Nifty 500" in text
    assert "<b>TCS</b> · Tata Consultancy Services Limited\n" in text
    assert text.count("Nifty 500") == 1


def test_the_token_never_appears_in_an_error():
    def refuse(request):
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    api = TelegramApi(TOKEN, transport=httpx.MockTransport(refuse))
    with pytest.raises(TelegramError) as caught:
        run(api.send_message(1, "hi"))
    assert TOKEN not in str(caught.value) and "SECRET" not in repr(caught.value)


# --------------------------------------------------------------------------- #
# the dashboard's side
# --------------------------------------------------------------------------- #

@pytest.fixture
def client(db, settings, calendar, registry, world, telegram, monkeypatch):
    from backend.api.app import build_app
    from backend.api.routes import accounts
    from backend.api.state import AppState, set_state

    monkeypatch.setattr(accounts, "bot_token", lambda: TOKEN)
    monkeypatch.setattr(
        accounts, "TelegramApi",
        lambda token: TelegramApi(token, transport=httpx.MockTransport(telegram.handler)),
    )
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry,
                     run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


def test_connecting_from_the_dashboard(client, db, alerts, telegram):
    status = client.get("/api/me/telegram").json()
    assert status["available"] is True and status["link"] is None
    assert status["bot_username"] == "TestAlertsBot"

    made = client.post("/api/me/telegram/connect").json()
    assert made["url"].startswith("https://t.me/TestAlertsBot?start=")
    code = made["url"].split("start=", 1)[1]
    telegram.message(555, f"/start {code}")
    run(alerts.poll())

    status = client.get("/api/me/telegram").json()
    assert status["link"]["chat_name"] == "Ravi"
    assert status["link"]["send_unconfirmed"] is False

    changed = client.post("/api/me/telegram/preferences", json={"send_unconfirmed": True, "evil": 1}).json()
    assert changed["link"]["send_unconfirmed"] is True

    assert client.post("/api/me/telegram/test").json()["sent"] is True
    assert "Test message" in telegram.texts(555)[-1]

    assert client.delete("/api/me/telegram").json()["disconnected"] is True
    assert client.get("/api/me/telegram").json()["link"] is None


def test_without_a_bot_the_dashboard_says_so(client, monkeypatch):
    from backend.api.routes import accounts

    monkeypatch.setattr(accounts, "bot_token", lambda: None)
    assert client.get("/api/me/telegram").json()["available"] is False
    assert client.post("/api/me/telegram/connect").status_code == 409


def test_preferences_need_a_connection(client):
    assert client.post("/api/me/telegram/preferences", json={"paused": True}).status_code == 404
