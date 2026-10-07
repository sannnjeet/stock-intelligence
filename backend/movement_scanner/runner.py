"""Runs one movement-scan tick: quote, evaluate, store, alert.

The universe comes from ``movement_alerts.universe`` - named index lists plus
F&O, resolved through the security master - and **every watchlist stock is
always included**, whatever the configured cap or the provider's streaming
limit. Symbols that fall outside the cap are reported as not covered rather
than quietly dropped, because "which stocks are and aren't covered" is
something the spec asks the dashboard to show.

The scan holds its price series in memory between ticks. That is deliberate:
ticks are large, ``market_data.store_ticks`` is off by default, and the trailing
window only needs the last few hours.

**Without a live feed this does not pretend to scan.** The end-of-day provider
has one price per day, so no intraday window can be evaluated from it; the tick
reports that plainly and produces no alerts, rather than returning zero
triggers as though the market were quiet.
"""

from __future__ import annotations

import asyncio

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.alerts.channels import Notification
from backend.alerts.dispatcher import AlertDispatcher
from backend.database.base import Database
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.market import (
    DailyQuoteRepository,
    MarketBarRepository,
    MarketTickRepository,
)
from backend.database.repositories.watchlist import WatchlistRepository
from backend.entities import nifty500
from backend.market_data.manager import MarketDataManager
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.movement_scanner.scanner import MovementScanner, Series, series_from_quote
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc

logger = get_logger(__name__)


@dataclass(slots=True)
class ScanTickReport:
    """What one tick did."""

    ran_at: datetime = field(default_factory=now_utc)
    market_open: bool = False
    provider: str | None = None
    delayed: bool = True
    has_live_prices: bool = False
    universe_size: int = 0
    quoted: int = 0
    not_covered: list[str] = field(default_factory=list)
    triggers: int = 0
    alerts_stored: int = 0
    investigations_started: int = 0
    alerts_sent: int = 0
    alerts_suppressed: int = 0
    #: Triggers found in delayed data. Stored, but never notified as live
    #: movement, because that is not what they are.
    alerts_not_notified_delayed: int = 0
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.market_open:
            return "market closed - no scan"
        if not self.quoted:
            return (
                "NO LIVE PRICES - intraday movement cannot be detected without a "
                "live feed; configure a broker token (see README)"
            )
        parts = [f"{self.quoted} of {self.universe_size} symbols quoted"]
        if self.delayed:
            # Said first, because it changes what every other number means.
            parts.insert(
                0,
                f"DELAYED data from {self.provider} - no intraday movement "
                "detection, and nothing notified as a live move",
            )
        if self.not_covered:
            parts.append(f"{len(self.not_covered)} not covered")
        parts.append(f"{self.triggers} triggers")
        if self.alerts_sent:
            parts.append(f"{self.alerts_sent} alerts sent")
        if self.alerts_suppressed:
            parts.append(f"{self.alerts_suppressed} suppressed")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        from backend.utils.timeutils import to_db

        return {
            "ran_at": to_db(self.ran_at),
            "market_open": self.market_open,
            "provider": self.provider,
            "delayed": self.delayed,
            "has_live_prices": self.has_live_prices,
            "universe_size": self.universe_size,
            "quoted": self.quoted,
            "not_covered": self.not_covered[:50],
            "not_covered_count": len(self.not_covered),
            "triggers": self.triggers,
            "alerts_stored": self.alerts_stored,
            "investigations_started": self.investigations_started,
            "alerts_sent": self.alerts_sent,
            "alerts_suppressed": self.alerts_suppressed,
            "alerts_not_notified_delayed": self.alerts_not_notified_delayed,
            "summary": self.summary(),
            "notes": self.notes,
            "errors": self.errors,
        }


class ScanRunner:
    """One object per process, holding the trailing series between ticks."""

    def __init__(
        self,
        db: Database,
        settings,
        *,
        calendar=None,
        manager: MarketDataManager | None = None,
        dispatcher: AlertDispatcher | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.calendar = calendar
        self.manager = manager or MarketDataManager(settings)
        self.dispatcher = dispatcher or AlertDispatcher(db, settings)
        self.scanner = MovementScanner.from_settings(settings)
        self.daily = DailyQuoteRepository(db)
        self.bars = MarketBarRepository(db)
        self.ticks = MarketTickRepository(db)
        self.watchlist = WatchlistRepository(db)
        self.alerts = MovementAlertRepository(db)
        #: security_id -> trailing series, kept across ticks.
        self._series: dict[int, Series] = {}
        #: The scanned stocks in the Nifty 500, set each tick.
        self._nifty500: set[int] = set()

    # --- universe -----------------------------------------------------------

    def universe(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Securities to scan, plus the watchlist symbols that must be in it.

        Returns ``(rows, watchlist_symbols)``. Watchlist rows are always
        present even when they fall outside the configured index lists.
        """
        config = self.settings.movement_alerts.universe
        include = [str(name).upper() for name in (config.include or [])]
        exclude = {str(name).upper() for name in (config.exclude or [])}

        clauses = ["s.active = 1", "s.nse_symbol IS NOT NULL"]
        params: list[Any] = []
        index_names = [name for name in include if name != "FNO"]
        wants_fno = "FNO" in include

        conditions: list[str] = []
        for name in index_names:
            # index_membership_json is a JSON array of index names.
            conditions.append("s.index_membership_json LIKE ?")
            params.append(f'%"{name}"%')
        if wants_fno:
            conditions.append("s.in_fno = 1")
        if conditions:
            clauses.append(f"({' OR '.join(conditions)})")

        rows = self.db.query(
            f"""
            SELECT s.id, s.nse_symbol, s.company_name, s.price_band_pct,
                   s.in_fno, s.index_membership_json
            FROM securities s
            WHERE {' AND '.join(clauses)}
            ORDER BY s.nse_symbol
            """,
            params,
        )

        watched_ids = self.watchlist.watched_security_ids()
        by_id = {int(row["id"]): dict(row) for row in rows}

        # Always include every watchlist stock, whatever the universe says.
        if watched_ids:
            missing = [i for i in watched_ids if i not in by_id]
            if missing:
                holes = ", ".join("?" for _ in missing)
                for row in self.db.query(
                    f"""
                    SELECT s.id, s.nse_symbol, s.company_name, s.price_band_pct,
                           s.in_fno, s.index_membership_json
                    FROM securities s WHERE s.id IN ({holes})
                      AND s.nse_symbol IS NOT NULL
                    """,
                    [int(i) for i in missing],
                ):
                    by_id[int(row["id"])] = dict(row)

        selected = [
            row for row in by_id.values()
            if (row["nse_symbol"] or "").upper() not in exclude
            or int(row["id"]) in watched_ids
        ]
        for row in selected:
            row["on_watchlist"] = int(row["id"]) in watched_ids

        watchlist_symbols = [
            (row["nse_symbol"] or "").upper() for row in selected if row["on_watchlist"]
        ]

        cap = int(getattr(self.settings.movement_alerts.universe, "max_symbols", 0) or 0)
        if cap > 0 and len(selected) > cap:
            # Watched stocks are kept; others are trimmed and reported.
            watched = [r for r in selected if r["on_watchlist"]]
            others = [r for r in selected if not r["on_watchlist"]]
            selected = watched + others[: max(0, cap - len(watched))]

        return selected, watchlist_symbols

    # --- the tick -----------------------------------------------------------

    async def tick(self, *, now: datetime | None = None, force: bool = False) -> ScanTickReport:
        moment = now or now_utc()
        report = ScanTickReport(ran_at=moment)

        open_now = self._market_open(moment)
        report.market_open = open_now or force
        if not report.market_open:
            return report

        report.has_live_prices = self.manager.has_live_prices
        if not report.has_live_prices and not force:
            # The honest outcome: with one price per day there is no intraday
            # series to evaluate, so this is "cannot scan", not "nothing found".
            status = self.manager.status()
            report.provider = status["active_provider"]
            report.delayed = bool(status["delayed"])
            report.notes.append(status["summary"])
            if status["action_required"]:
                report.notes.append(status["action_required"])
            return report

        rows, watchlist_symbols = self.universe()
        report.universe_size = len(rows)
        # Which of them are in the Nifty 500, for the alert's title.
        self._nifty500 = {
            int(row["id"]) for row in rows if nifty500.in_index(row.get("index_membership_json"))
        }
        symbols = [(row["nse_symbol"] or "").upper() for row in rows]

        quotes = await self.manager.get_quotes(symbols, must_include=watchlist_symbols)
        report.provider = quotes.provider
        report.delayed = quotes.delayed
        report.quoted = len(quotes.quotes)
        report.not_covered = sorted(set(quotes.missing) | set(quotes.trimmed))
        report.errors.extend(quotes.errors)

        if not quotes.quotes:
            report.notes.append("no quotes returned, so nothing could be evaluated")
            return report

        by_symbol = {(row["nse_symbol"] or "").upper(): row for row in rows}
        baselines = await asyncio.to_thread(self._baselines, [int(row["id"]) for row in rows])
        for symbol, quote in quotes.quotes.items():
            row = by_symbol.get(symbol)
            if row is None:
                continue
            security_id = int(row["id"])
            baseline = baselines.get(security_id)

            self._series[security_id] = series_from_quote(
                quote,
                security_id=security_id,
                avg_volume=(baseline or {}).get("avg_volume_20d") if baseline else None,
                price_band_pct=(
                    row["price_band_pct"]
                    if row["price_band_pct"] is not None
                    else ((baseline or {}).get("price_band_pct") if baseline else None)
                ),
                on_watchlist=bool(row.get("on_watchlist")),
                existing=self._series.get(security_id),
            )
            # Fall back to the stored previous close when the quote omits it:
            # the end-of-day file knows it even when a live tick does not.
            series = self._series[security_id]
            if series.prev_close is None and baseline:
                series.prev_close = baseline["close"] or baseline["prev_close"]

            if self.settings.market_data.store_ticks and quote.last_price is not None:
                self.ticks.store(
                    security_id=security_id,
                    ts=quote.as_of,
                    last_price=quote.last_price,
                    volume=quote.volume,
                    provider=quote.provider,
                    delayed=quote.delayed,
                )

        self._remember_day_moves(moment)
        result = self.scanner.scan(self._series, now=moment)
        report.triggers = len(result.triggers)
        report.notes.extend(result.notes)
        if result.thresholds_skipped_for_band:
            report.notes.append(
                f"{result.thresholds_skipped_for_band} threshold(s) skipped because "
                "they exceed the stock's own price band"
            )
        if result.volume_factor_unavailable:
            report.notes.append(
                f"{result.volume_factor_unavailable} stock(s) had no volume baseline, "
                "so the volume factor could not be judged"
            )
        if quotes.delayed and result.triggers:
            report.notes.append(
                f"{len(result.triggers)} trigger(s) came from {quotes.provider}, which "
                "is end-of-day data. They are stored as observations but not "
                "notified: with one price per day there is no intraday series, so "
                "these are not live moves."
            )

        for trigger in result.triggers:
            try:
                alert_id = self.alerts.store(trigger)
                report.alerts_stored += 1
            except Exception as exc:
                report.errors.append(f"storing alert for {trigger.symbol}: {exc}")
                continue

            # A trigger found in delayed data is a real observation but not a
            # live move, so it is stored and not announced as one.
            if quotes.delayed:
                report.alerts_not_notified_delayed += 1
                continue

            # Spec section 8: investigate automatically. Done before the
            # notification so the alert can carry what was found.
            # In a worker thread: the dashboard answers everyone meanwhile (a burst of
            # alerts - the open, a wide move - would otherwise hold it up).
            investigation = await asyncio.to_thread(self._investigate, alert_id)
            if investigation is not None:
                report.investigations_started += 1

            outcome = await self.dispatcher.send(
                self._notification(trigger, alert_id, investigation),
                # A movement alert has no importance score of its own; the
                # magnitude of the move is the signal, so the threshold does
                # not apply and the watchlist rule still does.
                importance=None,
                on_watchlist=trigger.on_watchlist,
                now=moment,
            )
            if outcome.delivered:
                report.alerts_sent += 1
                self.alerts.mark_notified(alert_id, at=moment)
            if outcome.suppressed_reason:
                report.alerts_suppressed += 1

        return report

    def _baselines(self, security_ids: list[int]) -> dict[int, Any]:
        """Each stock's latest end-of-day row - read once per new end-of-day file in one query,
        not one query per stock every tick."""
        day = self.daily.latest_trading_date()
        if day != getattr(self, "_baseline_day", None):
            self._baseline_day, self._baseline_rows = day, {}
        rows: dict[int, Any] = self._baseline_rows
        missing = [sid for sid in security_ids if sid not in rows]
        for start in range(0, len(missing), 500):
            part = missing[start:start + 500]
            holes = ", ".join("?" for _ in part)
            for row in self.db.query(
                f"""
                SELECT d.* FROM daily_quotes d
                JOIN (SELECT security_id, MAX(trading_date) AS day FROM daily_quotes
                      WHERE security_id IN ({holes}) GROUP BY security_id) latest
                  ON latest.security_id = d.security_id AND latest.day = d.trading_date
                """,
                part,
            ):
                rows[int(row["security_id"])] = row
            for sid in part:
                rows.setdefault(sid, None)
        return rows

    def _remember_day_moves(self, moment: datetime) -> None:
        """Once a day: the day-move steps already alerted today (stored), so a restart does
        not alert them again."""
        from backend.utils.timeutils import to_db, to_ist

        day = to_ist(moment).date()
        if getattr(self, "_day_moves_loaded", None) == day:
            return
        self._day_moves_loaded = day
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=to_ist(moment).tzinfo)
        rows = self.db.query(
            "SELECT security_id, direction, MAX(threshold_pct) AS step FROM movement_alerts "
            "WHERE trigger_type = 'day_move' AND trigger_time >= ? GROUP BY security_id, direction",
            [to_db(midnight)],
        )
        self.scanner.remember_day_moves(
            [(row["security_id"], day.isoformat(), row["direction"], row["step"] or 0) for row in rows])

    def _investigate(self, alert_id: int):
        """Investigate the movement behind an alert.

        Never fatal: a failed investigation costs the explanation, not the
        alert - the user still needs to know the stock moved.
        """
        from backend.investigation import InvestigationService

        try:
            return InvestigationService(self.db).investigate_alert(alert_id)
        except Exception as exc:
            logger.exception("investigation for alert %s failed: %s", alert_id, exc)
            return None

    def _notification(self, trigger, alert_id: int, investigation=None) -> Notification:
        lines = [trigger.describe()]
        if trigger.change_from_prev_close_pct is not None:
            lines.append(f"vs previous close: {trigger.change_from_prev_close_pct:+.2f}%")
        if trigger.change_from_open_pct is not None:
            lines.append(f"vs day open: {trigger.change_from_open_pct:+.2f}%")
        if trigger.volume_ratio is not None:
            lines.append(f"volume: {trigger.volume_ratio:.1f}x normal")
        if trigger.unavailable:
            lines.append("not available: " + "; ".join(trigger.unavailable))
        if investigation is not None:
            # The evidence-based conclusion, never a causal claim.
            lines.append(investigation.conclusion)

        prefix = "HOT STOCK" if trigger.on_watchlist else "MOVEMENT"
        tag = " [Nifty 500]" if trigger.security_id in self._nifty500 else ""
        return Notification(
            title=f"{prefix}: {trigger.describe()}{tag}",
            body="\n".join(lines[1:]),
            alert_type="movement",
            security_id=trigger.security_id,
            movement_alert_id=alert_id,
            dedupe_key=trigger.dedupe_key(),
            urgent=trigger.on_watchlist,
            detail=trigger.to_dict(),
        )

    def _market_open(self, moment: datetime) -> bool:
        if self.calendar is None:
            return False
        try:
            return bool(self.calendar.is_market_open_at(moment))
        except Exception as exc:
            logger.warning("could not determine market hours: %s", exc)
            return False


__all__ = ["ScanRunner", "ScanTickReport"]
