"""Opening the dashboard from a phone or another PC.

What these hold:

* on this PC nothing changes - no login;
* from any other device every page and API call needs a signed-in session,
  and with no password set nothing gets in at all;
* a tunnel, which connects from this machine, can never skip the login;
* only a salted hash of the password is stored, a new master password signs
  every device out, a session belongs to one account, and guessing is
  rate-limited;
* ``--remote`` refuses to start without a password, and ``--set-password``
  never accepts a mistyped or too-short one.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from backend.api import auth

PHONE = ("192.168.0.50", 50123)
THIS_PC = ("127.0.0.1", 50000)
PASSWORD = "correct horse battery"
#: The master account's name in the shipped config.yaml.
MASTER = "admin"


# --------------------------------------------------------------------------- #
# the pieces
# --------------------------------------------------------------------------- #

def test_a_password_is_stored_only_as_a_salted_hash(tmp_path):
    store = auth.AuthStore(tmp_path / "auth.json")
    store.set_password(PASSWORD)
    text = (tmp_path / "auth.json").read_text()
    assert PASSWORD not in text
    settings = store.load()
    assert settings.password_hash.startswith("pbkdf2_sha256$")
    assert auth.verify_password(PASSWORD, settings.password_hash)
    assert not auth.verify_password("wrong", settings.password_hash)
    # Salted: the same password never gives the same hash.
    assert auth.hash_password(PASSWORD, iterations=1000) != auth.hash_password(PASSWORD, iterations=1000)


def test_a_short_password_is_refused(tmp_path):
    with pytest.raises(ValueError):
        auth.AuthStore(tmp_path / "auth.json").set_password("short")


def test_a_malformed_stored_hash_never_verifies():
    for stored in (None, "", "plain-text-password", "md5$1$x$y"):
        assert not auth.verify_password("anything", stored)


def test_sessions_are_signed_and_expire(tmp_path):
    store = auth.AuthStore(tmp_path / "auth.json")
    store.set_password(PASSWORD)
    settings = store.load()
    keys = {7: "key-of-seven"}
    token = auth.issue_session(settings, user_id=7, user_key=keys[7], now=1_000_000)

    def valid(value, now=1_000_060):
        return auth.session_user_id(settings, value, key_for=keys.get, now=now)

    assert valid(token) == 7
    assert valid(token + "x") is None
    user, issued, nonce, signature = token.split(".")
    # Another account's id, or a later issue time, breaks the signature.
    keys[8] = "key-of-seven"
    assert valid(f"8.{issued}.{nonce}.{signature}") is None
    assert valid(f"{user}.{int(issued) + 1}.{nonce}.{signature}") is None
    assert valid(token, now=1_000_000 + auth.SESSION_DAYS * 86400 + 1) is None
    assert valid(None) is None
    # A cookie from before accounts existed has no account in it.
    assert valid(f"{issued}.{nonce}.{signature}") is None


def test_a_new_account_key_signs_only_that_account_out(tmp_path):
    store = auth.AuthStore(tmp_path / "auth.json")
    store.set_password(PASSWORD)
    settings = store.load()
    keys = {1: "one", 2: "two"}
    first = auth.issue_session(settings, user_id=1, user_key="one")
    second = auth.issue_session(settings, user_id=2, user_key="two")
    keys[1] = "one, after a password reset"
    assert auth.session_user_id(settings, first, key_for=keys.get) is None
    assert auth.session_user_id(settings, second, key_for=keys.get) == 2
    # A blocked or deleted account has no key at all.
    del keys[2]
    assert auth.session_user_id(settings, second, key_for=keys.get) is None


def test_a_new_master_password_signs_every_device_out(tmp_path):
    store = auth.AuthStore(tmp_path / "auth.json")
    store.set_password(PASSWORD)
    token = auth.issue_session(store.load(), user_id=1, user_key="k")
    store.set_password("a completely new password")
    assert auth.session_user_id(store.load(), token, key_for=lambda _: "k") is None


@pytest.mark.parametrize(
    ("host", "headers", "local"),
    [
        ("127.0.0.1", {}, True),
        ("::1", {}, True),
        ("192.168.0.50", {}, False),
        ("100.101.102.103", {}, False),  # Tailscale
        ("testclient", {}, False),
        (None, {}, False),
        # A tunnel connects from this machine but says who it is forwarding.
        ("127.0.0.1", {"x-forwarded-for": "8.8.8.8"}, False),
        ("127.0.0.1", {"cf-connecting-ip": "8.8.8.8"}, False),
        ("127.0.0.1", {"forwarded": "for=8.8.8.8"}, False),
        ("127.0.0.1", {"tailscale-user-login": "me@example.com"}, False),
    ],
)
def test_who_counts_as_this_pc(host, headers, local):
    assert auth.is_local_request(host, headers) is local


def test_guessing_is_limited_and_a_success_clears_it():
    limiter = auth.LoginLimiter()
    for _ in range(auth.MAX_FAILURES):
        assert limiter.blocked_for("1.2.3.4", now=100) == 0
        limiter.failed("1.2.3.4", now=100)
    assert limiter.blocked_for("1.2.3.4", now=101) > 0
    assert limiter.blocked_for("5.6.7.8", now=101) == 0  # per address
    assert limiter.blocked_for("1.2.3.4", now=100 + auth.FAILURE_WINDOW_SECONDS + 1) == 0
    limiter.failed("9.9.9.9", now=100)
    limiter.succeeded("9.9.9.9")
    assert limiter.blocked_for("9.9.9.9", now=100) == 0


# --------------------------------------------------------------------------- #
# the dashboard, reached from each kind of device
# --------------------------------------------------------------------------- #

@pytest.fixture
def auth_file(tmp_path, monkeypatch):
    path = tmp_path / "auth.json"
    monkeypatch.setenv("STOCK_INTEL_AUTH_FILE", str(path))
    return path


@pytest.fixture
def make_client(db, settings, calendar, registry, auth_file):
    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    registry.sync_to_database(db)
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry,
                     run_startup_jobs=False)
    set_state(state)
    clients = []

    def make(address, **kwargs):
        client = TestClient(build_app(state), client=address, **kwargs)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)
    set_state(None)


def _set_password(auth_file):
    auth.AuthStore(auth_file).set_password(PASSWORD)


def test_this_pc_needs_no_login(make_client, auth_file):
    _set_password(auth_file)
    client = make_client(THIS_PC)
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["access"]["local"] is True
    assert client.get("/").status_code == 200


def test_with_no_password_set_nothing_gets_in_from_outside(make_client):
    phone = make_client(PHONE)
    assert phone.get("/api/health").status_code == 401
    page = phone.get("/login")
    assert "none has" in page.text and "--set-password" in page.text
    assert phone.post("/login", data={"username": MASTER, "password": "anything"}).status_code == 403
    # Nor can anyone create an account before the owner has a password.
    assert phone.get("/signup").status_code == 403
    assert phone.post(
        "/signup", data={"username": "ravi1", "password": PASSWORD, "confirm": PASSWORD}
    ).status_code == 403


def test_another_device_must_sign_in(make_client, auth_file):
    _set_password(auth_file)
    phone = make_client(PHONE, follow_redirects=False)

    assert phone.get("/api/health").status_code == 401
    assert phone.get("/api/watchlist").status_code == 401
    assert phone.get("/docs").status_code == 401
    page = phone.get("/")
    assert page.status_code == 303 and page.headers["location"] == "/login?next=/"

    wrong = phone.post("/login", data={"username": MASTER, "password": "nope", "next": "/"})
    assert wrong.status_code == 401 and "do not match" in wrong.text
    # A name that does not exist gets exactly the same answer.
    nobody = phone.post("/login", data={"username": "nobody", "password": PASSWORD, "next": "/"})
    assert nobody.status_code == 401 and "do not match" in nobody.text

    right = phone.post("/login", data={"username": MASTER, "password": PASSWORD, "next": "/"})
    assert right.status_code == 303
    cookie = right.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie

    health = phone.get("/api/health")
    assert health.status_code == 200
    assert health.json()["access"]["local"] is False

    phone.get("/logout")
    assert phone.get("/api/health").status_code == 401


def test_a_tunnel_cannot_skip_the_login(make_client, auth_file):
    _set_password(auth_file)
    tunnel = make_client(THIS_PC)
    response = tunnel.get("/api/health", headers={"X-Forwarded-For": "8.8.8.8"})
    assert response.status_code == 401


def test_the_login_never_redirects_off_this_site(make_client, auth_file):
    _set_password(auth_file)
    phone = make_client(PHONE, follow_redirects=False)
    for target in ("//evil.example.com", "https://evil.example.com", "evil"):
        response = phone.post(
            "/login", data={"username": MASTER, "password": PASSWORD, "next": target}
        )
        assert response.headers["location"] == "/"


def test_wrong_guesses_are_cut_off(make_client, auth_file):
    _set_password(auth_file)
    phone = make_client(PHONE)
    codes = [phone.post("/login", data={"password": f"guess {i}"}).status_code for i in range(6)]
    assert codes[:5] == [401] * 5
    assert codes[5] == 429
    # Even the right password waits out the block.
    assert phone.post("/login", data={"username": MASTER, "password": PASSWORD}).status_code == 429


# --------------------------------------------------------------------------- #
# run.py
# --------------------------------------------------------------------------- #

def test_remote_mode_refuses_to_start_without_a_password(auth_file, capsys):
    import run

    assert run.main(["--remote", "--no-browser"]) == 2
    err = capsys.readouterr().err
    assert "needs a password first" in err and "--set-password" in err


def test_set_password_stores_it(auth_file, monkeypatch, capsys):
    import run

    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert run.main(["--set-password"]) == 0
    assert auth.verify_password(PASSWORD, json.loads(auth_file.read_text())["password_hash"])
    assert PASSWORD not in capsys.readouterr().out


@pytest.mark.parametrize("answers", [["short", "short"], [PASSWORD, "something else entirely"]])
def test_set_password_refuses_a_bad_entry(auth_file, monkeypatch, answers):
    import run

    feed = iter(answers)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(feed))
    assert run.main(["--set-password"]) == 2
    assert not auth_file.exists()


def test_the_phone_layout_only_applies_to_narrow_screens():
    """A PC keeps its layout: the phone rules live inside the narrow-screen query."""
    from pathlib import Path

    css = (Path(__file__).resolve().parents[1] / "frontend" / "static" / "css" / "styles.css").read_text(encoding="utf-8")
    narrow = css[css.index("@media (max-width: 640px)"):]
    narrow = narrow[: narrow.index("\n}\n")]
    assert "flex-wrap: nowrap" in narrow and "repeat(2, minmax(0, 1fr))" in narrow
    # Outside it, tabs still wrap.
    assert "flex-wrap: wrap" in css[: css.index("@media (max-width: 640px)")]


# --------------------------------------------------------------------------- #
# server mode: published through a tunnel (Tailscale Funnel)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("host", "headers", "key"),
    [
        # Behind this machine's own proxy: the visitor the proxy reports.
        ("127.0.0.1", {"x-forwarded-for": "203.0.113.7"}, "203.0.113.7"),
        # A visitor who sends their own header: the proxy appends the real
        # address last, and only that entry counts.
        ("127.0.0.1", {"x-forwarded-for": "1.1.1.1, 203.0.113.7"}, "203.0.113.7"),
        # Not through this machine's proxy: a header proves nothing.
        ("192.168.0.50", {"x-forwarded-for": "1.1.1.1"}, "192.168.0.50"),
        ("127.0.0.1", {}, "127.0.0.1"),
    ],
)
def test_whose_guesses_they_are(host, headers, key):
    assert auth.client_key(host, headers) == key


@pytest.fixture
def server_client(db, settings, calendar, registry, auth_file):
    """The dashboard as configured on a server published through a tunnel."""
    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    registry.sync_to_database(db)
    server_settings = settings.model_copy(
        update={"app": settings.app.model_copy(update={"require_login_on_this_machine": True})}
    )
    state = AppState(settings=server_settings, db=db, calendar=calendar, registry=registry,
                     run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=THIS_PC, follow_redirects=False) as client:
        yield client
    set_state(None)


def test_on_a_server_even_this_machine_must_sign_in(server_client, auth_file):
    """Funnel connects from the server itself; that must not mean "no login"."""
    _set_password(auth_file)
    assert server_client.get("/api/health").status_code == 401
    assert server_client.get("/").status_code == 303
    assert server_client.post(
        "/login", data={"username": MASTER, "password": PASSWORD}
    ).status_code == 303
    health = server_client.get("/api/health")
    assert health.status_code == 200 and health.json()["access"]["local"] is False


def test_the_liveness_check_needs_no_login_and_says_nothing_else(server_client):
    response = server_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_behind_a_tunnel_one_persons_guesses_do_not_lock_out_the_rest(server_client, auth_file):
    """Every visitor arrives from 127.0.0.1; the limit is per visitor."""
    _set_password(auth_file)
    guesser = {"X-Forwarded-For": "203.0.113.7"}
    colleague = {"X-Forwarded-For": "198.51.100.23"}
    codes = [
        server_client.post("/login", data={"password": f"guess {i}"}, headers=guesser).status_code
        for i in range(6)
    ]
    assert codes[-1] == 429
    ok = server_client.post(
        "/login", data={"username": MASTER, "password": PASSWORD}, headers=colleague
    )
    assert ok.status_code == 303
