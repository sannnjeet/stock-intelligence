"""Shared HTTP client for source adapters.

Enforces the rules that are non-negotiable for this system:

* **robots.txt is respected.** A disallowed path is not fetched; the adapter
  raises :class:`~backend.sources.base.SourceUnavailable` and the source is
  reported unavailable.
* **Per-host rate limiting**, so the system stays a polite client.
* **No protection is ever bypassed.** A 401/403, a login redirect, a paywall
  marker or a CAPTCHA/anti-bot page is treated as "this source is
  unavailable", never as something to work around.
* **Raw payloads are optionally stored** so items can be reprocessed without
  re-fetching.
"""

from __future__ import annotations

import asyncio
import hashlib
import time as _time
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.config import paths
from backend.sources.base import SourceUnavailable
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc

logger = get_logger(__name__)

#: Response markers that mean "you are being asked to authenticate or prove you
#: are human". Treated as unavailable, never as a challenge to solve.
_BLOCKED_STATUSES = {401, 402, 403, 407, 451}
_BLOCK_MARKERS = (
    "captcha",
    "recaptcha",
    "cf-challenge",
    "cloudflare",
    "are you a human",
    "enable javascript and cookies",
    "access denied",
    "request blocked",
    "subscribe to read",
    "subscriber-only",
)


@dataclass(slots=True)
class HttpResponse:
    """A fetched payload, plus where it came from and when."""

    url: str
    status_code: int
    text: str
    content: bytes
    headers: dict[str, str] = field(default_factory=dict)
    fetched_at: datetime = field(default_factory=now_utc)
    raw_path: str | None = None
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def last_modified(self) -> str | None:
        return self.headers.get("last-modified")

    @property
    def etag(self) -> str | None:
        return self.headers.get("etag")


class RobotsCache:
    """Cached robots.txt lookups, one parser per host."""

    def __init__(self, *, user_agent: str, ttl_seconds: int = 3600) -> None:
        self.user_agent = user_agent
        self.ttl_seconds = ttl_seconds
        self._parsers: dict[str, tuple[urllib.robotparser.RobotFileParser, float]] = {}
        self._lock = asyncio.Lock()

    async def allowed(self, url: str, client: httpx.AsyncClient) -> tuple[bool, str | None]:
        """``(allowed, reason)``. Unreachable robots.txt is treated as allowed,
        which is the conventional reading, but a fetched Disallow is obeyed."""
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return False, f"not an absolute URL: {url!r}"
        origin = f"{parsed.scheme}://{parsed.netloc}"

        async with self._lock:
            cached = self._parsers.get(origin)
            if cached and (_time.monotonic() - cached[1]) < self.ttl_seconds:
                parser = cached[0]
            else:
                parser = urllib.robotparser.RobotFileParser()
                robots_url = f"{origin}/robots.txt"
                try:
                    response = await client.get(robots_url, timeout=10.0)
                    if response.status_code == 200:
                        parser.parse(response.text.splitlines())
                    else:
                        # No usable robots.txt: nothing is disallowed.
                        parser.parse([])
                except httpx.HTTPError as exc:
                    logger.debug("robots.txt unreachable for %s: %s", origin, exc)
                    parser.parse([])
                self._parsers[origin] = (parser, _time.monotonic())

        if parser.can_fetch(self.user_agent, url):
            return True, None
        return False, f"robots.txt disallows {url}"

    def crawl_delay(self, url: str) -> float | None:
        origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
        cached = self._parsers.get(origin)
        if not cached:
            return None
        try:
            delay = cached[0].crawl_delay(self.user_agent)
        except Exception:  # pragma: no cover - parser quirks
            return None
        return float(delay) if delay else None


class RateLimiter:
    """Minimum gap between requests to the same host."""

    def __init__(self, default_seconds: float = 2.0) -> None:
        self.default_seconds = default_seconds
        self._last: dict[str, float] = {}
        self._overrides: dict[str, float] = {}
        self._lock = asyncio.Lock()

    def set_host_limit(self, host: str, seconds: float) -> None:
        self._overrides[host] = seconds

    async def wait(self, url: str, *, minimum: float | None = None) -> float:
        """Sleep as long as politeness requires. Returns seconds waited."""
        host = urlparse(url).netloc
        gap = minimum if minimum is not None else self._overrides.get(host, self.default_seconds)
        if gap <= 0:
            return 0.0
        async with self._lock:
            last = self._last.get(host)
            now = _time.monotonic()
            waited = 0.0
            if last is not None:
                remaining = gap - (now - last)
                if remaining > 0:
                    waited = remaining
            self._last[host] = now + waited
        if waited:
            await asyncio.sleep(waited)
        return waited


class HttpFetcher:
    """Polite async HTTP client shared by all adapters."""

    def __init__(
        self,
        *,
        user_agent: str | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        retry_backoff_seconds: float | None = None,
        respect_robots_txt: bool | None = None,
        default_rate_limit_seconds: float | None = None,
        store_raw: bool | None = None,
        raw_dir: str | Path | None = None,
    ) -> None:
        from backend.config.settings import get_settings

        cfg = get_settings().collection
        self.user_agent = user_agent or cfg.user_agent
        self.timeout_seconds = timeout_seconds or cfg.request_timeout_seconds
        self.max_retries = cfg.max_retries if max_retries is None else max_retries
        self.retry_backoff_seconds = (
            cfg.retry_backoff_seconds if retry_backoff_seconds is None else retry_backoff_seconds
        )
        self.respect_robots_txt = (
            cfg.respect_robots_txt if respect_robots_txt is None else respect_robots_txt
        )
        self.store_raw = cfg.store_raw_payloads if store_raw is None else store_raw
        self.raw_dir = paths.resolve(raw_dir or cfg.raw_dir)

        self._limiter = RateLimiter(
            default_rate_limit_seconds
            if default_rate_limit_seconds is not None
            else cfg.default_rate_limit_seconds
        )
        self._robots = RobotsCache(user_agent=self.user_agent)
        self._client: httpx.AsyncClient | None = None

    # --- lifecycle --------------------------------------------------------

    async def __aenter__(self) -> "HttpFetcher":
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def open(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=True,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "application/rss+xml, application/xml, text/xml, "
                    "application/json, text/html;q=0.9, */*;q=0.8",
                    "Accept-Language": "en-IN,en;q=0.9",
                },
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("HttpFetcher used before open(); use 'async with'")
        return self._client

    def set_host_limit(self, url: str, seconds: float) -> None:
        self._limiter.set_host_limit(urlparse(url).netloc, seconds)

    # --- fetching ---------------------------------------------------------

    async def get(
        self,
        url: str,
        *,
        source_name: str = "http",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        rate_limit_seconds: float | None = None,
        store_raw: bool | None = None,
        raw_suffix: str = "bin",
    ) -> HttpResponse:
        """GET a URL politely.

        Raises :class:`SourceUnavailable` when robots.txt disallows the path,
        when the response asks for authentication, or when the payload looks
        like an anti-bot or paywall interstitial. The system does not attempt
        to get around any of those.
        """
        await self.open()

        if self.respect_robots_txt:
            allowed, reason = await self._robots.allowed(url, self.client)
            if not allowed:
                raise SourceUnavailable(source_name, reason or "disallowed by robots.txt")
            crawl_delay = self._robots.crawl_delay(url)
            if crawl_delay and (rate_limit_seconds is None or crawl_delay > rate_limit_seconds):
                rate_limit_seconds = crawl_delay

        last_error: str | None = None
        for attempt in range(self.max_retries + 1):
            await self._limiter.wait(url, minimum=rate_limit_seconds)
            try:
                response = await self.client.get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (attempt + 1))
                    continue
                raise SourceUnavailable(source_name, last_error) from exc

            if response.status_code in _BLOCKED_STATUSES:
                raise SourceUnavailable(
                    source_name,
                    f"HTTP {response.status_code}: source requires authentication or "
                    "blocks automated access; not bypassing it",
                )

            if response.status_code == 429:
                if attempt < self.max_retries:
                    retry_after = _retry_after_seconds(response) or (
                        self.retry_backoff_seconds * (attempt + 2)
                    )
                    logger.info(
                        "%s rate-limited us (429); backing off %.1fs", source_name, retry_after
                    )
                    await asyncio.sleep(retry_after)
                    continue
                raise SourceUnavailable(source_name, "HTTP 429: rate limited")

            if response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (attempt + 1))
                    continue

            text = _safe_text(response)
            blocker = _detect_block_marker(text, response)
            if blocker:
                raise SourceUnavailable(
                    source_name,
                    f"response looks like a {blocker} interstitial; treating the source "
                    "as unavailable rather than working around it",
                )

            result = HttpResponse(
                url=str(response.url),
                status_code=response.status_code,
                text=text,
                content=response.content,
                headers={k.lower(): v for k, v in response.headers.items()},
            )

            should_store = self.store_raw if store_raw is None else store_raw
            if should_store and result.ok:
                result.raw_path = self._store_raw(source_name, result, raw_suffix)
            return result

        raise SourceUnavailable(source_name, last_error or "request failed")

    # --- raw payload storage ---------------------------------------------

    def _store_raw(self, source_name: str, response: HttpResponse, suffix: str) -> str | None:
        """Persist the payload under ``data/raw/<source>/<date>/``."""
        try:
            stamp = response.fetched_at
            folder = self.raw_dir / _slug(source_name) / stamp.strftime("%Y-%m-%d")
            folder.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(response.content).hexdigest()[:16]
            target = folder / f"{stamp.strftime('%H%M%S')}_{digest}.{suffix}"
            target.write_bytes(response.content)
            return str(target.relative_to(paths.PROJECT_ROOT))
        except OSError as exc:
            logger.warning("could not store raw payload for %s: %s", source_name, exc)
            return None

    def cleanup_raw(self, retention_days: int) -> int:
        """Delete raw payload folders older than ``retention_days``.

        Returns the number of files removed. ``retention_days <= 0`` keeps
        everything.
        """
        if retention_days <= 0 or not self.raw_dir.exists():
            return 0
        from datetime import date, timedelta

        cutoff = date.today() - timedelta(days=retention_days)
        removed = 0
        for source_dir in self.raw_dir.iterdir():
            if not source_dir.is_dir():
                continue
            for day_dir in source_dir.iterdir():
                if not day_dir.is_dir():
                    continue
                try:
                    day = date.fromisoformat(day_dir.name)
                except ValueError:
                    continue
                if day >= cutoff:
                    continue
                for file in day_dir.iterdir():
                    try:
                        file.unlink()
                        removed += 1
                    except OSError:
                        pass
                try:
                    day_dir.rmdir()
                except OSError:
                    pass
        if removed:
            logger.info("removed %d raw payload files older than %s", removed, cutoff)
        return removed


def _safe_text(response: httpx.Response) -> str:
    try:
        return response.text
    except (UnicodeDecodeError, LookupError):  # pragma: no cover - odd encodings
        return response.content.decode("utf-8", errors="replace")


def _detect_block_marker(text: str, response: httpx.Response) -> str | None:
    """Spot a CAPTCHA / anti-bot / paywall interstitial.

    Only checked on small HTML responses: a real feed is not HTML, and a long
    article legitimately mentioning "cloudflare" should not be discarded.
    """
    content_type = response.headers.get("content-type", "").lower()
    if "html" not in content_type:
        return None
    if len(text) > 40_000:
        return None
    lowered = text[:20_000].lower()
    for marker in _BLOCK_MARKERS:
        if marker in lowered:
            if marker in {"captcha", "recaptcha"}:
                return "CAPTCHA"
            if marker in {"subscribe to read", "subscriber-only"}:
                return "paywall"
            return "anti-bot"
    return None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _slug(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in text)[:64]


__all__ = ["HttpResponse", "HttpFetcher", "RobotsCache", "RateLimiter"]
