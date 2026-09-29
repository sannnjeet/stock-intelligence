"""Stored market data: daily quotes, intraday bars and ticks.

Every row records its ``provider`` and whether it was ``delayed``, so nothing
read back later can be mistaken for live data it never was. That is the whole
reason those two columns exist on all three tables.

``daily_quotes`` is the one the movement scanner leans on. It holds the
previous close, the day's range, traded volume and a 20-day average volume -
the baseline a "3x normal volume" trigger needs. Without it, a volume anomaly
cannot be judged at all, and the scanner says so rather than guessing.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.utils.timeutils import to_db

#: Trailing days used for the average-volume baseline.
VOLUME_BASELINE_DAYS = 20

#: A baseline computed from too few days is not a baseline. Below this the
#: volume factor is reported unavailable rather than computed from noise.
MIN_BASELINE_DAYS = 5


def _as_day(value: date | str) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


class DailyQuoteRepository(BaseRepository):
    """The ``daily_quotes`` table: one row per security per trading day."""

    table = "daily_quotes"

    def store(
        self,
        *,
        security_id: int,
        trading_date: date | str,
        prev_close: float | None = None,
        open: float | None = None,
        high: float | None = None,
        low: float | None = None,
        close: float | None = None,
        volume: int | None = None,
        avg_volume_20d: float | None = None,
        price_band_pct: float | None = None,
        upper_circuit: float | None = None,
        lower_circuit: float | None = None,
        delivery_pct: float | None = None,
        provider: str | None = None,
    ) -> int:
        return self.db.upsert(
            self.table,
            {
                "security_id": security_id,
                "trading_date": _as_day(trading_date),
                "prev_close": prev_close,
                "open": open,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
                "avg_volume_20d": avg_volume_20d,
                "price_band_pct": price_band_pct,
                "upper_circuit": upper_circuit,
                "lower_circuit": lower_circuit,
                "delivery_pct": delivery_pct,
                "provider": provider,
                "created_at": self.ts(),
            },
            conflict_columns=["security_id", "trading_date"],
            update_columns=[
                "prev_close", "open", "high", "low", "close", "volume",
                "avg_volume_20d", "price_band_pct", "upper_circuit",
                "lower_circuit", "delivery_pct", "provider",
            ],
            # A later load that omits a field must not erase it: the broker
            # knows the circuit limits, the end-of-day file does not.
            preserve_columns=[
                "avg_volume_20d", "price_band_pct", "upper_circuit",
                "lower_circuit", "delivery_pct",
            ],
        )

    def store_many(self, rows: Sequence[dict[str, Any]]) -> int:
        count = 0
        for row in rows:
            self.store(**row)
            count += 1
        return count

    def for_day(self, security_id: int, trading_date: date | str) -> Row | None:
        return self.find_one(
            "security_id = ? AND trading_date = ?",
            [security_id, _as_day(trading_date)],
        )

    def latest(self, security_id: int) -> Row | None:
        return self.db.query_one(
            "SELECT * FROM daily_quotes WHERE security_id = ? "
            "ORDER BY trading_date DESC LIMIT 1",
            [security_id],
        )

    def history(self, security_id: int, *, days: int = VOLUME_BASELINE_DAYS) -> list[Row]:
        return self.db.query(
            "SELECT * FROM daily_quotes WHERE security_id = ? "
            "ORDER BY trading_date DESC LIMIT ?",
            [security_id, days],
        )

    def on_day(self, trading_date: date | str, *, limit: int | None = None) -> list[Row]:
        sql = """
            SELECT d.*, s.nse_symbol, s.bse_code, s.company_name, s.in_fno,
                   sec.sector AS sector_name, sec.display_name AS sector_display
            FROM daily_quotes d
            JOIN securities s ON s.id = d.security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            WHERE d.trading_date = ?
            ORDER BY d.volume DESC
        """
        params: list[Any] = [_as_day(trading_date)]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return self.db.query(sql, params)

    def latest_trading_date(self) -> str | None:
        return self.db.scalar("SELECT MAX(trading_date) FROM daily_quotes")

    # --- baselines ----------------------------------------------------------

    def average_volume(
        self, security_id: int, *, days: int = VOLUME_BASELINE_DAYS, before: date | str | None = None
    ) -> tuple[float | None, int]:
        """Mean daily volume over the trailing ``days``, and how many were used.

        Returns ``(None, n)`` when fewer than :data:`MIN_BASELINE_DAYS` are
        available: a "3x normal volume" judgement made from two days is not a
        judgement, and the caller reports the factor unavailable instead.
        """
        clauses = ["security_id = ?", "volume IS NOT NULL", "volume > 0"]
        params: list[Any] = [security_id]
        if before is not None:
            clauses.append("trading_date < ?")
            params.append(_as_day(before))
        params.append(days)

        rows = self.db.query(
            f"SELECT volume FROM daily_quotes WHERE {' AND '.join(clauses)} "
            "ORDER BY trading_date DESC LIMIT ?",
            params,
        )
        volumes = [int(row["volume"]) for row in rows]
        if len(volumes) < MIN_BASELINE_DAYS:
            return None, len(volumes)
        return sum(volumes) / len(volumes), len(volumes)

    def realised_volatility(
        self, security_id: int, *, days: int = VOLUME_BASELINE_DAYS
    ) -> tuple[float | None, int]:
        """Standard deviation of daily close-to-close returns, as a percent.

        Returns ``(None, n)`` when there are fewer than
        :data:`MIN_BASELINE_DAYS` usable returns, on the same principle as
        :meth:`average_volume`: a volatility figure computed from two days
        would look like a measurement without being one, so the caller
        reports it unavailable instead.

        This is the most that end-of-day bars support. It is *not* an
        intraday volatility, and callers label it for what it is.
        """
        rows = self.db.query(
            "SELECT close FROM daily_quotes WHERE security_id = ? "
            "AND close IS NOT NULL AND close > 0 "
            "ORDER BY trading_date DESC LIMIT ?",
            [security_id, days + 1],
        )
        closes = [float(row["close"]) for row in rows]
        returns = [
            (closes[i] - closes[i + 1]) / closes[i + 1] * 100.0
            for i in range(len(closes) - 1)
        ]
        if len(returns) < MIN_BASELINE_DAYS:
            return None, len(returns)
        mean = sum(returns) / len(returns)
        variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
        return variance ** 0.5, len(returns)

    def refresh_volume_baselines(
        self, trading_date: date | str, *, days: int = VOLUME_BASELINE_DAYS
    ) -> dict[str, int]:
        """Recompute ``avg_volume_20d`` for every row on ``trading_date``."""
        day = _as_day(trading_date)
        rows = self.db.query(
            "SELECT id, security_id FROM daily_quotes WHERE trading_date = ?", [day]
        )
        updated = 0
        too_few = 0
        for row in rows:
            average, used = self.average_volume(
                int(row["security_id"]), days=days, before=day
            )
            if average is None:
                too_few += 1
                continue
            self.update_by_id(int(row["id"]), {"avg_volume_20d": average})
            updated += 1
        return {"rows": len(rows), "updated": updated, "too_few_days": too_few}

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(DISTINCT security_id) AS securities,
                   COUNT(DISTINCT trading_date) AS trading_dates,
                   SUM(CASE WHEN avg_volume_20d IS NOT NULL THEN 1 ELSE 0 END)
                       AS with_volume_baseline,
                   SUM(CASE WHEN price_band_pct IS NOT NULL THEN 1 ELSE 0 END)
                       AS with_price_band
            FROM daily_quotes
            """
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


class MarketBarRepository(BaseRepository):
    """The ``market_bars`` table: intraday and daily OHLCV."""

    table = "market_bars"

    def store(
        self,
        *,
        security_id: int,
        ts: datetime,
        interval_seconds: int,
        open: float | None = None,
        high: float | None = None,
        low: float | None = None,
        close: float | None = None,
        volume: int | None = None,
        vwap: float | None = None,
        provider: str = "unknown",
        delayed: bool = False,
    ) -> int:
        return self.db.upsert(
            self.table,
            {
                "security_id": security_id,
                "ts": to_db(ts),
                "interval_seconds": interval_seconds,
                "open": open,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
                "vwap": vwap,
                "provider": provider,
                "delayed": self.from_bool(delayed),
            },
            conflict_columns=["security_id", "ts", "interval_seconds"],
            update_columns=[
                "open", "high", "low", "close", "volume", "vwap",
                "provider", "delayed",
            ],
        )

    def in_window(
        self,
        security_id: int,
        start: datetime,
        end: datetime,
        *,
        interval_seconds: int = 60,
    ) -> list[Row]:
        return self.db.query(
            """
            SELECT * FROM market_bars
            WHERE security_id = ? AND interval_seconds = ?
              AND ts >= ? AND ts <= ?
            ORDER BY ts
            """,
            [security_id, interval_seconds, to_db(start), to_db(end)],
        )

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(DISTINCT security_id) AS securities,
                   SUM(CASE WHEN delayed = 1 THEN 1 ELSE 0 END) AS delayed
            FROM market_bars
            """
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


class MarketTickRepository(BaseRepository):
    """The ``market_ticks`` table.

    Ticks are large and off by default (``market_data.store_ticks``); the
    scanner works from them in memory and persists bars instead.
    """

    table = "market_ticks"

    def store(
        self,
        *,
        security_id: int,
        ts: datetime,
        last_price: float | None,
        volume: int | None = None,
        bid: float | None = None,
        ask: float | None = None,
        provider: str = "unknown",
        delayed: bool = False,
    ) -> int:
        return self.insert(
            {
                "security_id": security_id,
                "ts": to_db(ts),
                "last_price": last_price,
                "volume": volume,
                "bid": bid,
                "ask": ask,
                "provider": provider,
                "delayed": self.from_bool(delayed),
            }
        )

    def since(self, security_id: int, start: datetime) -> list[Row]:
        return self.db.query(
            "SELECT * FROM market_ticks WHERE security_id = ? AND ts >= ? ORDER BY ts",
            [security_id, to_db(start)],
        )

    def prune_before(self, cutoff: datetime) -> int:
        return self.db.execute(
            "DELETE FROM market_ticks WHERE ts < ?", [to_db(cutoff)]
        )


__all__ = [
    "DailyQuoteRepository",
    "MarketBarRepository",
    "MarketTickRepository",
    "VOLUME_BASELINE_DAYS",
    "MIN_BASELINE_DAYS",
]
