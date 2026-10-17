"""ICICI Direct's Breeze API - to test whether it serves 1-second option history (``run.py --breeze-check``).

Breeze is free with an ICICI Direct account. Its options history call lists a
"1second" interval (up to 1,000 rows a request); how far back it goes, and
whether expired contracts are served, is not documented - the check asks.

Keys (``.env`` on the server, never pasted anywhere else):

* ``ICICI_BREEZE_API_KEY`` - the app's API key (api.icicidirect.com -> Apps).
* ``ICICI_BREEZE_SESSION`` - the day's session key: open the login link
  ``run.py --breeze-check`` prints, sign in on ICICI's own page, and copy the
  ``apisession`` value from the address it sends you to. Valid for the day.

The password never comes here. Only two calls are made, nothing else is allowed:
``customerdetails`` (turns the session key into the token each request carries -
the account holder's details it also returns are not read, kept or shown) and
``historicalcharts`` (prices).
"""

from __future__ import annotations

import os
import threading
import time
from datetime import date, datetime
from typing import Any, Awaitable, Callable

import httpx

from backend.config import paths

CUSTOMER_URL = "https://api.icicidirect.com/breezeapi/api/v1/customerdetails"
HISTORY_URL = "https://breezeapi.icicidirect.com/api/v2/historicalcharts"
ALLOWED = (CUSTOMER_URL, HISTORY_URL)
LOGIN_URL = "https://api.icicidirect.com/apiuser/login?api_key=<your ICICI_BREEZE_API_KEY, URL-encoded>"
#: Rows a request may return.
MOST_ROWS = 1000
#: Breeze allows 100 requests a minute and 5,000 a day; everything here keeps under both, together.
PER_MINUTE = 85
PER_DAY = 4500
_gate = threading.Lock()
_next_turn = 0.0


class BreezeError(Exception):
    """Breeze did not answer; the message says why (never a key). ``passing``: a timeout, the
    network or Breeze's own server failing (HTTP 5xx, "Something went wrong") - worth asking
    again in a while."""

    def __init__(self, message: str, *, passing: bool = False) -> None:
        super().__init__(message)
        self.passing = passing


def _env(name: str) -> str | None:
    value = ""
    env_file = paths.PROJECT_ROOT / ".env"
    if env_file.exists():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get(name) or ""
    value = (value or os.environ.get(name) or "").strip()
    return value or None


def keys() -> tuple[str | None, str | None]:
    return _env("ICICI_BREEZE_API_KEY"), _env("ICICI_BREEZE_SESSION")


async def _get(client: httpx.AsyncClient, url: str, **kwargs: Any) -> dict[str, Any]:
    if url not in ALLOWED:
        raise BreezeError("only Breeze's customerdetails and historicalcharts may be called")
    try:
        response = await client.request("GET", url, **kwargs)
    except httpx.HTTPError as exc:
        raise BreezeError(f"Breeze could not be reached ({type(exc).__name__})", passing=True) from None
    try:
        payload = response.json()
    except ValueError:
        raise BreezeError(f"Breeze answered HTTP {response.status_code}, not JSON",
                          passing=response.status_code >= 500) from None
    if response.status_code != 200 or payload.get("Error"):
        said = str(payload.get("Error") or "")
        raise BreezeError((said or f"HTTP {response.status_code}")[:300],
                          passing=(response.status_code >= 500 and not said) or _server_failing(said))
    return payload


#: Breeze's words for its own server failing (not the request's fault) - asked again in a while.
SERVER_FAILING = ("something went wrong",)


def _server_failing(said: str) -> bool:
    return any(words in said.lower() for words in SERVER_FAILING)


async def wait_turn(sleep: Callable[[float], Awaitable[Any]]) -> None:
    """Paces every request to :data:`PER_MINUTE` a minute - the backtest's fetch and the backfill
    together, whichever thread or event loop asks."""
    global _next_turn
    with _gate:
        now = time.monotonic()
        wait = max(0.0, _next_turn - now)
        _next_turn = max(now, _next_turn) + 60 / PER_MINUTE
    if wait:
        await sleep(wait)


def today_ist() -> str:
    from backend.market_data.history_store import IST

    return datetime.now(IST).date().isoformat()


def used_today(store: Any) -> int:
    """Breeze requests made today (IST) - by the backtest's fetch and the backfill together."""
    return store.calls_used("breeze", today_ist())


def spend(store: Any, n: int = 1) -> int:
    return store.add_calls("breeze", today_ist(), n)


async def session_token(client: httpx.AsyncClient, api_key: str, session: str) -> str:
    """The token every request carries, from the day's session key. Only this is read from the answer."""
    import json

    payload = await _get(client, CUSTOMER_URL, headers={"Content-Type": "application/json"},
                         content=json.dumps({"SessionToken": session, "AppKey": api_key}, separators=(",", ":")))
    token = ((payload.get("Success") or {}) if isinstance(payload.get("Success"), dict) else {}).get("session_token")
    if not token:
        raise BreezeError("Breeze did not accept the session key - log in again for today's (ICICI_BREEZE_SESSION)")
    return str(token)


def _stamp(moment: datetime | date, at: str | None = None) -> str:
    if isinstance(moment, datetime):
        return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return f"{moment.isoformat()}T{at or '07:00:00'}.000Z"


async def option_seconds(client: httpx.AsyncClient, api_key: str, token: str, *, stock_code: str, exchange: str,
                         expiry: date, right: str, strike: float, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """An option's 1-second candles between ``start`` and ``end`` (IST clock times; at most 1,000)."""
    payload = await _get(client, HISTORY_URL, headers={"Content-Type": "application/json", "X-SessionToken": token,
                                                       "apikey": api_key},
                         params={"interval": "1second", "from_date": _stamp(start), "to_date": _stamp(end),
                                 "stock_code": stock_code, "exch_code": exchange, "product_type": "options",
                                 "expiry_date": _stamp(expiry), "right": right, "strike_price": f"{strike:g}"})
    rows = payload.get("Success")
    return rows if isinstance(rows, list) else []


__all__ = ["BreezeError", "LOGIN_URL", "MOST_ROWS", "PER_DAY", "PER_MINUTE", "keys", "option_seconds",
           "session_token", "spend", "today_ist", "used_today", "wait_turn"]
