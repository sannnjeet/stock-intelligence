"""Upstox API client - quotes and candles only, with an Analytics Token.

The second source of live prices and of history, used for whatever Dhan does not
give (no Dhan token, an expired one, a lapsed Data API plan, a segment the plan
leaves out).

What it is allowed to do, and nothing else:

* **Market data only.** Every path is checked before a request is built: the
  quote endpoints (:data:`ALLOWED_PATHS`) and the candle endpoints
  (:data:`CANDLE_PATH`: ``/v3/historical-candle/...``, and its ``intraday/``
  form for today). So this client *cannot* read the account behind the token -
  holdings, positions, orders, funds or the profile - even by mistake. The
  Analytics Token is read-only on Upstox's side as well; this is the second lock.
* **The token stays secret.** ``UPSTOX_ANALYTICS_TOKEN`` is read from ``.env`` on
  every call (a new token needs no restart), sent only to ``api.upstox.com`` in
  the Authorization header, and never logged, stored, returned to the dashboard
  or put in an error message.
* **Upstox's limits are kept**: at most one request a second (its standard
  limits are 50 a second, 500 a minute and 2,000 per 30 minutes), up to 500
  instruments a request, and the quote cache in :mod:`live` means ten people
  watching cost the same as one.
* **A rejected token is reported, not worked around.** An Analytics Token lasts a
  year; a rejection says to generate a new one.

Upstox's free Analytics Token: account.upstox.com -> My Account -> Apps (Developer
Apps) -> Analytics -> Generate. One per account, valid for a year.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import httpx

from backend.utils.envfile import env_value
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

BASE_URL = "https://api.upstox.com"
TOKEN_NAME = "UPSTOX_ANALYTICS_TOKEN"

#: The quote and option-chain paths this client will call (all GET).
ALLOWED_PATHS: frozenset[str] = frozenset({"/v2/market-quote/quotes", "/v2/market-quote/ltp", "/v2/option/chain",
                                           "/v3/market-quote/quotes"})
#: The candle paths: ``/v3/historical-candle/<key>/<unit>/<interval>/<to>/<from>`` and,
#: for today, ``/v3/historical-candle/intraday/<key>/<unit>/<interval>`` - the
#: instrument key percent-encoded (``NSE_FO%7C50978``), nothing else in the path.
CANDLE_PATH = re.compile(
    r"/v3/historical-candle/(?:intraday/)?[A-Z_]+%7C[A-Za-z0-9%._-]+/(?:minutes|hours|days|weeks|months)/\d{1,3}"
    r"(?:/\d{4}-\d{2}-\d{2}){0,2}"
)


def allowed(path: str) -> bool:
    """A quote or candle endpoint - nothing that reads the account."""
    return path in ALLOWED_PATHS or CANDLE_PATH.fullmatch(path) is not None

#: Instruments in one quote request (Upstox's maximum).
MAX_KEYS = 500
#: Seconds between requests - under every Upstox limit.
MIN_GAP_SECONDS = 1.0

TOKEN_ACTION = (
    "Upstox rejected the analytics token - it lasts a year. Generate a new one at "
    "account.upstox.com -> Apps -> Analytics, and put it in .env as UPSTOX_ANALYTICS_TOKEN "
    "(no restart needed)."
)


class UpstoxError(Exception):
    """An Upstox request that did not succeed. Never carries the token."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def token_problem(self) -> bool:
        return self.status == 401

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status == 429 or self.status >= 500


class UpstoxRefused(UpstoxError):
    """A path outside the quote allowlist: refused before any request."""


class UpstoxNotConfigured(UpstoxError):
    """No analytics token in .env."""


def token() -> str | None:
    return env_value(TOKEN_NAME)


def configured() -> bool:
    return token() is not None


class _Gate:
    """Spaces requests across the whole process (one per event loop)."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.next_at = 0.0

    async def wait(self) -> None:
        async with self.lock:
            now = time.monotonic()
            if now < self.next_at:
                await asyncio.sleep(self.next_at - now)
            self.next_at = time.monotonic() + MIN_GAP_SECONDS


_GATES: dict[int, _Gate] = {}


def _gate() -> _Gate:
    key = id(asyncio.get_running_loop())
    gate = _GATES.get(key)
    if gate is None:
        gate = _GATES[key] = _Gate()
    return gate


class UpstoxClient:
    """``async with UpstoxClient() as upstox: await upstox.get("/v2/market-quote/quotes", {...})``."""

    #: Last outcome, for the dashboard's data-source line (process-wide).
    last_success_at: float | None = None
    last_error: str | None = None

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, base_url: str = BASE_URL) -> None:
        self._transport = transport
        self._base = base_url.rstrip("/")
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "UpstoxClient":
        self._client = httpx.AsyncClient(timeout=30, transport=self._transport)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def get(self, path: str, params: dict[str, Any]) -> Any:
        if not allowed(path):
            raise UpstoxRefused(f"{path} is not a quote or candle endpoint; account data is never requested")
        secret = token()
        if secret is None:
            raise UpstoxNotConfigured(f"{TOKEN_NAME} is not set in .env")
        if self._client is None:
            raise RuntimeError("use UpstoxClient as 'async with'")

        for attempt in range(3):
            await _gate().wait()
            try:
                response = await self._client.get(
                    f"{self._base}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
                )
            except httpx.TimeoutException:
                error = UpstoxError(f"{path}: Upstox did not answer in time")
            except httpx.HTTPError as exc:
                # The exception text can carry request details; keep only its kind.
                error = UpstoxError(f"{path}: could not reach Upstox ({type(exc).__name__})")
            else:
                error = self._error(path, response)
                if error is None:
                    UpstoxClient.last_success_at = time.time()
                    UpstoxClient.last_error = None
                    try:
                        return response.json()
                    except ValueError:
                        raise UpstoxError(f"{path}: Upstox sent something that is not JSON") from None
            if error.token_problem:
                UpstoxClient.last_error = TOKEN_ACTION
                raise UpstoxError(TOKEN_ACTION, status=error.status, code=error.code)
            if attempt < 2 and error.retryable:
                await asyncio.sleep(2.0 * (attempt + 1))
                continue
            UpstoxClient.last_error = str(error)
            raise error
        raise UpstoxError(f"{path}: gave up after retries")  # pragma: no cover

    @staticmethod
    def _error(path: str, response: httpx.Response) -> UpstoxError | None:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        failed = isinstance(payload, dict) and payload.get("status") == "error"
        if response.status_code < 400 and not failed:
            return None
        code = message = None
        if isinstance(payload, dict):
            first = (payload.get("errors") or [{}])[0] or {}
            code = first.get("errorCode") or first.get("error_code")
            message = first.get("message")
        return UpstoxError(
            f"{path}: HTTP {response.status_code} {code or ''} {message or ''}".strip(),
            status=response.status_code,
            code=str(code) if code else None,
        )


def status() -> dict[str, Any]:
    """For the dashboard: is Upstox set up, and did it last work? No token."""
    return {
        "configured": configured(),
        "last_success_at": UpstoxClient.last_success_at,
        "last_error": UpstoxClient.last_error,
    }


__all__ = [
    "ALLOWED_PATHS",
    "CANDLE_PATH",
    "allowed",
    "MAX_KEYS",
    "TOKEN_NAME",
    "UpstoxClient",
    "UpstoxError",
    "UpstoxNotConfigured",
    "UpstoxRefused",
    "configured",
    "status",
    "token",
]
