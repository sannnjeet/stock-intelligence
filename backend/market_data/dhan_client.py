"""DhanHQ API client - market data only.

What it is allowed to do, and nothing else:

* **Market-data endpoints only.** Quotes, candles, the option chain and
  expired-options history. Every path is checked against :data:`ALLOWED_PATHS`
  before a request is built, so this client *cannot* read the account behind
  the token - holdings, positions, orders, funds, the profile or Dhan
  watchlists - even by mistake. Nothing personal from the Dhan account is ever
  fetched, stored or shown.
* **Credentials stay secret.** ``DHAN_CLIENT_ID`` and ``DHAN_ACCESS_TOKEN`` are
  read from ``.env`` on every call (a token generated each morning needs no
  restart), sent only to ``api.dhan.co``, and never logged, stored, returned
  to the dashboard or put in an error message.
* **Dhan's rate limits are kept**: quotes 1 request a second, candles 5 a
  second (4 used), the option chain 1 every 3 seconds.
* **An expired token is reported, not worked around.** Dhan's web-generated
  token lasts 24 hours; a rejection says to generate a new one.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from backend.utils.envfile import env_value
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

BASE_URL = "https://api.dhan.co/v2"

#: The only paths this client will call, with their rate-limit bucket.
ALLOWED_PATHS: dict[str, str] = {
    "/marketfeed/ltp": "quote",
    "/marketfeed/ohlc": "quote",
    "/marketfeed/quote": "quote",
    "/charts/historical": "data",
    "/charts/intraday": "data",
    "/charts/rollingoption": "data",
    "/optionchain": "optionchain",
    "/optionchain/expirylist": "optionchain",
}

#: Seconds between requests in each bucket (Dhan: quote 1/s, data 5/s,
#: option chain one every 3 s) - each a little slower than the limit.
MIN_GAP_SECONDS = {"quote": 1.05, "data": 0.25, "optionchain": 3.1}

TOKEN_ACTION = (
    "Dhan rejected the access token - it lasts 24 hours. Generate a new one at "
    "web.dhan.co -> My Profile -> Access DhanHQ APIs, and put it in .env as "
    "DHAN_ACCESS_TOKEN (no restart needed)."
)
SUBSCRIPTION_ACTION = (
    "Dhan says this account has no access to the Data APIs - the Data API plan "
    "may have ended."
)


class DhanError(Exception):
    """A Dhan request that did not succeed. Never carries a credential."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def token_problem(self) -> bool:
        return self.status == 401 or self.code in {"DH-901", "807", "808", "809", "810"}

    @property
    def rate_limited(self) -> bool:
        return self.status == 429 or self.code in {"DH-904", "805"}


class DhanRefused(DhanError):
    """A path outside the market-data allowlist: refused before any request."""


class DhanNotConfigured(DhanError):
    """No client id or access token in .env."""


def credentials() -> tuple[str, str] | None:
    client_id = env_value("DHAN_CLIENT_ID")
    token = env_value("DHAN_ACCESS_TOKEN")
    return (client_id, token) if client_id and token else None


def configured() -> bool:
    return credentials() is not None


class _Gate:
    """Spaces requests in one rate-limit bucket, across the whole process."""

    def __init__(self, gap: float) -> None:
        self.gap = gap
        self.lock = asyncio.Lock()
        self.next_at = 0.0

    async def wait(self) -> None:
        async with self.lock:
            now = time.monotonic()
            if now < self.next_at:
                await asyncio.sleep(self.next_at - now)
            self.next_at = time.monotonic() + self.gap


_GATES: dict[tuple[int, str], _Gate] = {}


def _gate(bucket: str) -> _Gate:
    # One gate per event loop: asyncio locks belong to the loop that made them.
    key = (id(asyncio.get_running_loop()), bucket)
    gate = _GATES.get(key)
    if gate is None:
        gate = _GATES[key] = _Gate(MIN_GAP_SECONDS[bucket])
    return gate


class DhanClient:
    """``async with DhanClient() as dhan: await dhan.post("/marketfeed/ltp", {...})``."""

    #: Last outcome, for the dashboard's data-source line (process-wide).
    last_success_at: float | None = None
    last_error: str | None = None

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, base_url: str = BASE_URL) -> None:
        self._transport = transport
        self._base = base_url.rstrip("/")
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "DhanClient":
        self._client = httpx.AsyncClient(timeout=30, transport=self._transport)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def is_open(self) -> bool:
        return self._client is not None

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        bucket = ALLOWED_PATHS.get(path)
        if bucket is None:
            raise DhanRefused(f"{path} is not a market-data endpoint; account data is never requested")
        creds = credentials()
        if creds is None:
            raise DhanNotConfigured("DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN are not set in .env")
        client_id, token = creds
        if self._client is None:
            raise RuntimeError("use DhanClient as 'async with'")

        for attempt in range(3):
            await _gate(bucket).wait()
            try:
                response = await self._client.post(
                    f"{self._base}{path}",
                    json=body,
                    headers={
                        "access-token": token,
                        "client-id": client_id,
                        "dhanClientId": client_id,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                )
            except httpx.TimeoutException:
                error = DhanError(f"{path}: Dhan did not answer in time")
            except httpx.HTTPError as exc:
                # The exception text can carry request details; keep only its kind.
                error = DhanError(f"{path}: could not reach Dhan ({type(exc).__name__})")
            else:
                error = self._error(path, response)
                if error is None:
                    DhanClient.last_success_at = time.time()
                    DhanClient.last_error = None
                    try:
                        return response.json()
                    except ValueError:
                        raise DhanError(f"{path}: Dhan sent something that is not JSON") from None
            if error.token_problem:
                DhanClient.last_error = TOKEN_ACTION
                raise DhanError(TOKEN_ACTION, status=error.status, code=error.code)
            if error.code == "DH-902":
                DhanClient.last_error = SUBSCRIPTION_ACTION
                raise DhanError(SUBSCRIPTION_ACTION, status=error.status, code=error.code)
            if attempt < 2 and (error.rate_limited or error.status is None or (error.status or 0) >= 500):
                await asyncio.sleep(2.0 * (attempt + 1))
                continue
            DhanClient.last_error = str(error)
            raise error
        raise DhanError(f"{path}: gave up after retries")  # pragma: no cover

    @staticmethod
    def _error(path: str, response: httpx.Response) -> DhanError | None:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code < 400:
            # Dhan sometimes answers 200 with an error body.
            if isinstance(payload, dict) and payload.get("errorCode") and payload.get("status") != "success":
                return DhanError(
                    f"{path}: {payload.get('errorCode')} {payload.get('errorMessage') or ''}".strip(),
                    status=response.status_code,
                    code=str(payload.get("errorCode")),
                )
            return None
        code = None
        message = ""
        if isinstance(payload, dict):
            # Two shapes: {"errorCode": "DH-901", "errorMessage": ...} for
            # trading-style errors, {"data": {"805": "..."}, "status": "failed"}
            # for market data.
            code = payload.get("errorCode")
            message = str(payload.get("errorMessage") or payload.get("remarks") or "")
            data = payload.get("data")
            if not code and isinstance(data, dict) and data:
                code, first = next(iter(data.items()))
                message = message or str(first)
        return DhanError(
            f"{path}: HTTP {response.status_code} {code or ''} {message}".strip(),
            status=response.status_code,
            code=str(code) if code else None,
        )


def status() -> dict[str, Any]:
    """For the dashboard: is Dhan set up, and did it last work? No credentials."""
    return {
        "configured": configured(),
        "last_success_at": DhanClient.last_success_at,
        "last_error": DhanClient.last_error,
    }


__all__ = [
    "ALLOWED_PATHS",
    "DhanClient",
    "DhanError",
    "DhanNotConfigured",
    "DhanRefused",
    "configured",
    "status",
]
