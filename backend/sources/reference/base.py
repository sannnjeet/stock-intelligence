"""Shared base for reference-data (security master) sources.

A reference source answers "which securities exist, and what are they called",
so its output is a list of records rather than a list of articles. It still
goes through the same :class:`HttpFetcher` - robots.txt, per-host rate limits
and CAPTCHA/paywall detection apply exactly as they do to a news feed - and it
still records a fetch in ``source_fetch_log`` so the source-status panel can
show when the master was last refreshed and whether it worked.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import Any

from backend.sources.http import HttpFetcher, HttpResponse
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class ReferenceSyncResult:
    """What one reference fetch produced.

    ``ok`` is false only on a *fetch or parse* failure. A file that parsed but
    contained fewer rows than expected is still ok, and says so through
    ``rows`` - the caller decides whether that is a problem, because an empty
    file and an unreachable file are different situations.
    """

    source: str
    ok: bool = False
    http_status: int | None = None
    rows: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "ok": self.ok,
            "http_status": self.http_status,
            "rows": self.rows,
            "errors": self.errors,
        }


class ReferenceSource:
    """Base class for a published reference file."""

    #: Set by each subclass.
    name = "reference"
    default_url = ""
    #: Columns that must be present, or the file is not what we think it is.
    required_columns: tuple[str, ...] = ()

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.name = str(self.config.get("name") or self.name)
        self.url = self.config.get("url") or self.default_url
        self.rate_limit_seconds = self.config.get("rate_limit_seconds")
        self.fetcher: HttpFetcher | None = self.config.get("fetcher")

    async def fetch(self) -> HttpResponse:
        fetcher = self.fetcher
        owns = fetcher is None
        if fetcher is None:
            fetcher = HttpFetcher()
        try:
            return await fetcher.get(
                self.url,
                source_name=self.name,
                rate_limit_seconds=self.rate_limit_seconds,
                raw_suffix="csv",
            )
        finally:
            if owns:
                await fetcher.close()

    def parse_csv(self, response: HttpResponse) -> list[dict[str, str]]:
        """Read the CSV, after checking it is actually a CSV.

        NSE serves an HTML page when it declines a request. Parsing that as
        CSV yields a handful of nonsense rows rather than an error, which
        would quietly corrupt the security master - so it is rejected here.
        """
        text = (response.text or "").strip()
        if not text:
            raise ValueError("empty response body")
        if text.lstrip().lower().startswith(("<!doctype html", "<html", "<?xml")):
            raise ValueError(
                "expected a CSV file but the server returned a web page; "
                "the file is not being served to a plain request right now"
            )

        rows = list(csv.DictReader(io.StringIO(text)))
        if not rows:
            raise ValueError("CSV contained a header but no rows")

        # NSE is inconsistent about its own headers: the main-board file uses
        # " ISIN NUMBER" with padding spaces, the SME file uses "ISIN_NUMBER"
        # with underscores. Both are normalised to the spaced upper-case form
        # so one set of column names works for every file.
        cleaned = [
            {
                (key or "").strip().upper().replace("_", " "): (value or "").strip()
                for key, value in row.items()
                if key
            }
            for row in rows
        ]
        missing = [
            column for column in self.required_columns if column not in cleaned[0]
        ]
        if missing:
            raise ValueError(
                f"file is missing expected column(s) {missing}; "
                f"got {sorted(cleaned[0])[:8]}"
            )
        return cleaned

    async def load(self) -> tuple[list[dict[str, str]], ReferenceSyncResult]:
        """Fetch and parse, returning rows plus a result that never raises."""
        result = ReferenceSyncResult(source=self.name)
        try:
            response = await self.fetch()
        except Exception as exc:
            result.errors.append(f"{type(exc).__name__}: {exc}")
            logger.warning("reference fetch failed for %s: %s", self.name, exc)
            return [], result

        result.http_status = response.status_code
        try:
            rows = self.parse_csv(response)
        except Exception as exc:
            result.errors.append(f"{type(exc).__name__}: {exc}")
            logger.warning("reference parse failed for %s: %s", self.name, exc)
            return [], result

        result.ok = True
        result.rows = len(rows)
        return rows, result


__all__ = ["ReferenceSource", "ReferenceSyncResult"]
