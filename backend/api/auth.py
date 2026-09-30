"""Login for the dashboard when it is opened from another device.

On this PC nothing changes: requests from the machine itself (loopback)
never need a password, and act as the master account. From any other device
- a phone on the Wi-Fi, another PC, anything through a tunnel - every page
and API call needs a signed-in session, because the dashboard can change data
(each person's Hot Stocks, report generation, local-AI decisions).

Everyone signs in with their own account (``backend.database.repositories.
users``): a username of letters and numbers, and a password. The master
account is the owner's; its password is the one kept here.

What is stored, in ``data/.dashboard_auth.json``:

* a PBKDF2-SHA256 hash of the master password, salted - never the password;
* a random key that signs session cookies. Setting a new master password
  replaces it, which signs every device of every account out.

The master password is set with ``python run.py --set-password``, typed in the
user's own terminal with echo off. Other accounts' hashes are in the
``users`` table, made the same way.

A session cookie names its account and is signed with that account's own
``session_key`` as well as the shared key, so resetting one person's password
signs that person out everywhere and nobody else.

Two traps this module avoids:

* **Tunnels look local.** A tunnel (cloudflared, ngrok, Tailscale Funnel)
  connects to the dashboard from this machine, so its requests arrive from
  127.0.0.1. Any request carrying a forwarding header is treated as remote,
  so a tunnel can never bypass the login.
* **Guessing.** Failed logins are limited per address; after five in fifteen
  minutes that address has to wait.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Callable

from backend.config import paths

#: Where the password hash lives. STOCK_INTEL_AUTH_FILE points it elsewhere -
#: used by the tests so they never touch a real password.
AUTH_FILE = Path(os.environ.get("STOCK_INTEL_AUTH_FILE") or paths.DATA_DIR / ".dashboard_auth.json")
COOKIE_NAME = "si_session"
SESSION_DAYS = 30
MIN_PASSWORD_LENGTH = 8
PBKDF2_ITERATIONS = 600_000

#: Failed logins allowed per address in the window before it must wait.
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 15 * 60

#: Headers a proxy or tunnel adds. Their presence means the request did not
#: come from a person at this machine, whatever the socket address says.
FORWARDING_HEADERS = (
    "x-forwarded-for",
    "x-real-ip",
    "forwarded",
    "cf-connecting-ip",
    "true-client-ip",
    "tailscale-user-login",
)


# --------------------------------------------------------------------------- #
# passwords
# --------------------------------------------------------------------------- #

def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(
        iterations,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str | None) -> bool:
    try:
        scheme, iterations, salt_b64, digest_b64 = (stored or "").split("$")
        if scheme != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# --------------------------------------------------------------------------- #
# the stored settings
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class AuthSettings:
    password_hash: str | None
    session_secret: str | None

    @property
    def configured(self) -> bool:
        return bool(self.password_hash and self.session_secret)


class AuthStore:
    """Reads ``.dashboard_auth.json``, re-reading it when it changes on disk,
    so a password set while the dashboard is running takes effect at once."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(os.environ.get("STOCK_INTEL_AUTH_FILE") or AUTH_FILE)
        self._cached: AuthSettings | None = None
        self._mtime: float | None = None
        self._lock = threading.Lock()

    def load(self) -> AuthSettings:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except OSError:
                self._cached, self._mtime = AuthSettings(None, None), None
                return self._cached
            if self._cached is None or mtime != self._mtime:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {}
                self._cached = AuthSettings(data.get("password_hash"), data.get("session_secret"))
                self._mtime = mtime
            return self._cached

    def set_password(self, password: str) -> None:
        """Store a new password hash and a new session key (signs everyone out)."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"use at least {MIN_PASSWORD_LENGTH} characters")
        record = {
            "password_hash": hash_password(password),
            "session_secret": secrets.token_urlsafe(32),
            "set_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record), encoding="utf-8")
        temporary.replace(self.path)
        with self._lock:
            self._cached = None


# --------------------------------------------------------------------------- #
# sessions
# --------------------------------------------------------------------------- #

def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def issue_session(
    settings: AuthSettings, *, user_id: int, user_key: str, now: float | None = None
) -> str:
    """A cookie value for one account: ``user.issued.nonce.signature``."""
    issued = int(now if now is not None else time.time())
    payload = f"{int(user_id)}.{issued}.{secrets.token_urlsafe(12)}"
    return f"{payload}.{_sign(settings.session_secret or '', f'{payload}.{user_key}')}"


def session_user_id(
    settings: AuthSettings,
    token: str | None,
    *,
    key_for: Callable[[int], str | None],
    now: float | None = None,
) -> int | None:
    """The account a cookie belongs to, or None.

    ``key_for`` returns an account's current session key, or None when the
    account does not exist or is blocked - either way the cookie is refused.
    A cookie from before accounts existed has three parts and is refused too.
    """
    if not token or not settings.configured:
        return None
    try:
        user_part, issued, nonce, signature = token.split(".")
        user_id = int(user_part)
        age = (now if now is not None else time.time()) - int(issued)
    except ValueError:
        return None
    if age < 0 or age > SESSION_DAYS * 86400:
        return None
    key = key_for(user_id)
    if key is None:
        return None
    expected = _sign(settings.session_secret or "", f"{user_id}.{issued}.{nonce}.{key}")
    return user_id if hmac.compare_digest(signature, expected) else None


_DUMMY_HASH: str | None = None


def verify_or_waste_time(password: str, stored: str | None) -> bool:
    """``verify_password``, taking as long when there is no such account.

    Without this, a wrong username answers faster than a wrong password,
    which tells a guesser which names exist.
    """
    global _DUMMY_HASH
    if stored:
        return verify_password(password, stored)
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY_HASH)
    return False


# --------------------------------------------------------------------------- #
# who is asking
# --------------------------------------------------------------------------- #

def is_local_request(client_host: str | None, headers: Any) -> bool:
    """A person at this machine: a loopback address and no proxy in between."""
    if any(headers.get(name) for name in FORWARDING_HEADERS):
        return False
    try:
        return ip_address((client_host or "").split("%")[0]).is_loopback
    except ValueError:
        return False


def client_key(client_host: str | None, headers: Any) -> str:
    """Whose guesses these are, for limiting wrong passwords.

    Behind a proxy on this machine (a tunnel), every connection comes from
    127.0.0.1, so the connecting address would put every visitor in one
    bucket and one person guessing would lock everyone out. There the
    visitor's address is the one the proxy appended last to
    X-Forwarded-For - the only entry this machine's own proxy vouches for.
    """
    host = (client_host or "unknown").split("%")[0]
    try:
        from_this_machine = ip_address(host).is_loopback
    except ValueError:
        from_this_machine = False
    forwarded = headers.get("x-forwarded-for") if from_this_machine else None
    if forwarded:
        last = forwarded.split(",")[-1].strip()
        if last:
            return last
    return host


class LoginLimiter:
    """At most MAX_FAILURES failed logins per address per window."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        kept = [t for t in self._failures.get(key, []) if now - t < FAILURE_WINDOW_SECONDS]
        self._failures[key] = kept
        return kept

    def blocked_for(self, key: str, *, now: float | None = None) -> int:
        """Seconds this address must wait, or 0."""
        now = now if now is not None else time.time()
        with self._lock:
            recent = self._recent(key, now)
            if len(recent) < MAX_FAILURES:
                return 0
            return int(FAILURE_WINDOW_SECONDS - (now - recent[0])) + 1

    def failed(self, key: str, *, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        with self._lock:
            self._recent(key, now).append(now)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class SignupLimiter:
    """At most ``per_hour`` new accounts from one address in an hour."""

    WINDOW_SECONDS = 3600

    def __init__(self) -> None:
        self._created: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        kept = [t for t in self._created.get(key, []) if now - t < self.WINDOW_SECONDS]
        self._created[key] = kept
        return kept

    def blocked_for(self, key: str, per_hour: int, *, now: float | None = None) -> int:
        now = now if now is not None else time.time()
        with self._lock:
            recent = self._recent(key, now)
            if len(recent) < per_hour:
                return 0
            return int(self.WINDOW_SECONDS - (now - recent[0])) + 1

    def created(self, key: str, *, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        with self._lock:
            self._recent(key, now).append(now)


__all__ = [
    "AUTH_FILE",
    "AuthSettings",
    "AuthStore",
    "COOKIE_NAME",
    "LoginLimiter",
    "SignupLimiter",
    "client_key",
    "hash_password",
    "is_local_request",
    "issue_session",
    "session_user_id",
    "verify_or_waste_time",
    "verify_password",
]
