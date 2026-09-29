"""Load NSE's end-of-day file into ``daily_quotes``.

This is what gives the movement scanner a baseline to judge against: the
previous close every percentage is measured from, and the 20-day average
volume a "3x normal volume" trigger needs. Both are facts NSE publishes; the
alternative would be inventing them.

Two things it is careful about:

* **A symbol with no security is counted, not created.** The security master
  is built from NSE's own equity lists, so a bhavcopy symbol that does not
  resolve is a real mismatch worth reporting rather than a reason to invent a
  security row.
* **A volume baseline is only written when there are enough days for one.**
  Fewer than five and the baseline stays null, so the scanner reports the
  volume factor unavailable instead of judging "3x normal" from two days.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from backend.database.base import Database
from backend.database.repositories.market import (
    MIN_BASELINE_DAYS,
    VOLUME_BASELINE_DAYS,
    DailyQuoteRepository,
)
from backend.database.repositories.securities import SecurityRepository
from backend.market_data.providers.bhavcopy import NseBhavcopyProvider
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class DailyLoadReport:
    """What one end-of-day load did."""

    trading_date: date | None = None
    rows_in_file: int = 0
    stored: int = 0
    unresolved_symbols: int = 0
    baselines_written: int = 0
    baselines_too_few_days: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.stored > 0

    def summary(self) -> str:
        if self.trading_date is None:
            return (
                "no end-of-day file published yet - NSE posts it after about "
                "18:30 IST on a trading day"
            )
        parts = [
            f"{self.trading_date}: {self.stored} securities stored "
            f"from {self.rows_in_file} rows",
        ]
        if self.unresolved_symbols:
            parts.append(
                f"{self.unresolved_symbols} symbols not in the security master"
            )
        parts.append(f"{self.baselines_written} volume baselines")
        if self.baselines_too_few_days:
            parts.append(
                f"{self.baselines_too_few_days} with fewer than "
                f"{MIN_BASELINE_DAYS} days of history, so no baseline yet"
            )
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trading_date": self.trading_date.isoformat() if self.trading_date else None,
            "ok": self.ok,
            "rows_in_file": self.rows_in_file,
            "stored": self.stored,
            "unresolved_symbols": self.unresolved_symbols,
            "baselines_written": self.baselines_written,
            "baselines_too_few_days": self.baselines_too_few_days,
            "errors": self.errors,
        }


class DailyStatsLoader:
    """Turns the published end-of-day file into stored daily quotes."""

    def __init__(self, db: Database, *, provider: NseBhavcopyProvider | None = None) -> None:
        self.db = db
        self.provider = provider or NseBhavcopyProvider()
        self.quotes = DailyQuoteRepository(db)
        self.securities = SecurityRepository(db)

    async def load(
        self, day: date | None = None, *, refresh_baselines: bool = True
    ) -> DailyLoadReport:
        """Load one day. Defaults to the most recent published day."""
        report = DailyLoadReport()

        if day is None:
            day, rows = await self.provider.latest_day()
        else:
            rows = await self.provider.load_day(day)

        if not rows or day is None:
            report.errors.append("no end-of-day data available for this date")
            logger.info("daily stats: %s", report.summary())
            return report

        report.trading_date = day
        report.rows_in_file = len(rows)

        # One lookup pass rather than per-symbol queries.
        by_symbol = {
            (row["nse_symbol"] or "").upper(): int(row["id"])
            for row in self.db.query(
                "SELECT id, nse_symbol FROM securities WHERE nse_symbol IS NOT NULL"
            )
        }

        for symbol, record in rows.items():
            security_id = by_symbol.get(symbol)
            if security_id is None:
                # Counted, never invented: the master comes from NSE's own
                # equity lists, so a mismatch is worth knowing about.
                report.unresolved_symbols += 1
                continue
            try:
                self.quotes.store(
                    security_id=security_id,
                    trading_date=day,
                    prev_close=record.prev_close,
                    open=record.open,
                    high=record.high,
                    low=record.low,
                    close=record.close,
                    volume=record.volume,
                    delivery_pct=record.delivery_pct,
                    provider=self.provider.name,
                )
                report.stored += 1
            except Exception as exc:
                report.errors.append(f"{symbol}: {type(exc).__name__}: {exc}")

        if refresh_baselines:
            result = self.quotes.refresh_volume_baselines(
                day, days=VOLUME_BASELINE_DAYS
            )
            report.baselines_written = result["updated"]
            report.baselines_too_few_days = result["too_few_days"]

        logger.info("daily stats: %s", report.summary())
        return report

    async def backfill(self, days: int = VOLUME_BASELINE_DAYS) -> list[DailyLoadReport]:
        """Load the trailing ``days`` of published files.

        Needed once, because a volume baseline cannot exist until there is
        history to average. Weekends and holidays simply have no file, which
        is not an error.
        """
        from datetime import timedelta

        from backend.utils.timeutils import IST, now_utc

        today = now_utc().astimezone(IST).date()
        reports: list[DailyLoadReport] = []
        loaded = 0
        offset = 0
        # Walk back over calendar days until `days` files have loaded, with a
        # bound so a long holiday stretch cannot loop forever.
        while loaded < days and offset < days * 3:
            day = today - timedelta(days=offset)
            offset += 1
            if day.weekday() >= 5:
                continue
            report = await self.load(day, refresh_baselines=False)
            reports.append(report)
            if report.ok:
                loaded += 1

        # Baselines are computed once at the end, when the history exists.
        for report in reports:
            if report.ok and report.trading_date:
                result = self.quotes.refresh_volume_baselines(report.trading_date)
                report.baselines_written = result["updated"]
                report.baselines_too_few_days = result["too_few_days"]

        return reports


__all__ = ["DailyStatsLoader", "DailyLoadReport"]
