"""Decides what to alert on, and records every decision.

Two rules from the spec shape this:

* **A watched stock always alerts.** "Any new filing, news item, status change
  ... or movement alert for a watched stock triggers a notification,
  regardless of importance score." So the importance threshold and quiet hours
  are both bypassed for a watchlist stock. Nothing else bypasses them.
* **Nothing is silently dropped.** A suppressed notification is written to
  ``alerts_sent`` with status ``suppressed`` and the reason, so "why did I not
  get an alert" has an answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from backend.alerts.channels import AlertChannel, Notification, build_channels
from backend.database.base import Database
from backend.database.repositories.base import BaseRepository
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import IST, now_utc, to_db

logger = get_logger(__name__)


@dataclass(slots=True)
class DispatchResult:
    """What happened to one notification."""

    notification: Notification
    sent: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    suppressed_reason: str | None = None

    @property
    def delivered(self) -> bool:
        return bool(self.sent)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.notification.title,
            "alert_type": self.notification.alert_type,
            "sent": self.sent,
            "failed": self.failed,
            "skipped": self.skipped,
            "suppressed_reason": self.suppressed_reason,
        }


class AlertRepository(BaseRepository):
    """The ``alerts_sent`` table: every decision, including the negatives."""

    table = "alerts_sent"

    def record(
        self,
        notification: Notification,
        *,
        channel: str,
        status: str,
        error: str | None = None,
        at: datetime | None = None,
    ) -> int:
        return self.insert(
            {
                "alert_type": notification.alert_type,
                "security_id": notification.security_id,
                "event_id": notification.event_id,
                "movement_alert_id": notification.movement_alert_id,
                "channel": channel,
                "sent_at": to_db(at or now_utc()),
                "dedupe_key": notification.dedupe_key,
                "title": notification.title,
                "body": notification.body,
                "status": status,
                "error": error,
            }
        )

    def last_sent_at(self, dedupe_key: str) -> datetime | None:
        from backend.utils.timeutils import from_db

        row = self.db.query_one(
            "SELECT sent_at FROM alerts_sent WHERE dedupe_key = ? AND status = 'sent' "
            "ORDER BY sent_at DESC LIMIT 1",
            [dedupe_key],
        )
        return from_db(row["sent_at"]) if row else None

    def recent(self, limit: int = 100) -> list[Any]:
        return self.db.query(
            """
            SELECT a.*, s.nse_symbol, s.company_name
            FROM alerts_sent a
            LEFT JOIN securities s ON s.id = a.security_id
            ORDER BY a.sent_at DESC LIMIT ?
            """,
            [limit],
        )

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status = 'suppressed' THEN 1 ELSE 0 END) AS suppressed,
                   SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped
            FROM alerts_sent
            """
        )
        return {key: int(value or 0) for key, value in (row or {}).items()}


class AlertDispatcher:
    """Applies the alerting rules and delivers through every live channel."""

    def __init__(
        self,
        db: Database,
        settings,
        *,
        channels: list[AlertChannel] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.channels = channels if channels is not None else build_channels(settings)
        self.alerts = AlertRepository(db)

    # --- rules --------------------------------------------------------------

    def should_send(
        self,
        notification: Notification,
        *,
        importance: float | None = None,
        on_watchlist: bool = False,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]:
        """Decide, and give the reason when the answer is no."""
        config = self.settings.alerts
        if not config.enabled:
            return False, "alerts are disabled in config"

        # A watched stock bypasses both the threshold and quiet hours: the spec
        # requires every item for a watched stock to reach the user.
        if on_watchlist:
            return True, None

        if importance is not None and importance < float(config.min_importance or 0):
            return False, (
                f"importance {importance:.0f} is below the alert threshold of "
                f"{config.min_importance:g} and the stock is not on the watchlist"
            )

        if self._in_quiet_hours(now=now):
            return False, "inside configured quiet hours"

        if notification.dedupe_key:
            cooldown = int(getattr(config, "cooldown_minutes", 0) or 0)
            if cooldown > 0:
                last = self.alerts.last_sent_at(notification.dedupe_key)
                moment = now or now_utc()
                if last and (moment - last) < timedelta(minutes=cooldown):
                    return False, f"same alert sent less than {cooldown} min ago"
        return True, None

    def _in_quiet_hours(self, *, now: datetime | None = None) -> bool:
        quiet = getattr(self.settings.alerts, "quiet_hours", None)
        if not quiet or not getattr(quiet, "enabled", False):
            return False
        start = _as_time(getattr(quiet, "start", None))
        end = _as_time(getattr(quiet, "end", None))
        if start is None or end is None:
            return False
        current = (now or now_utc()).astimezone(IST).time()
        if start <= end:
            return start <= current <= end
        # Spans midnight.
        return current >= start or current <= end

    # --- delivery -----------------------------------------------------------

    async def send(
        self,
        notification: Notification,
        *,
        importance: float | None = None,
        on_watchlist: bool = False,
        now: datetime | None = None,
    ) -> DispatchResult:
        result = DispatchResult(notification=notification)

        allowed, reason = self.should_send(
            notification, importance=importance, on_watchlist=on_watchlist, now=now
        )
        if not allowed:
            # Recorded, not dropped: "why did I not get an alert" has an answer.
            result.suppressed_reason = reason
            self.alerts.record(
                notification, channel="-", status="suppressed", error=reason, at=now
            )
            return result

        for channel in self.channels:
            try:
                outcome = await channel.send(notification)
            except Exception as exc:
                outcome_status, error = "failed", f"{type(exc).__name__}: {exc}"
                logger.exception("alert channel %s raised: %s", channel.name, exc)
            else:
                outcome_status, error = outcome.status, outcome.error

            self.alerts.record(
                notification,
                channel=channel.name,
                status=outcome_status,
                error=error,
                at=now,
            )
            if outcome_status == "sent":
                result.sent.append(channel.name)
            elif outcome_status == "failed":
                result.failed.append(channel.name)
            else:
                result.skipped.append(channel.name)

        return result

    def channel_status(self) -> list[dict[str, Any]]:
        """For the dashboard: which channels can actually deliver."""
        return [
            {
                "name": channel.name,
                "configured": channel.is_configured(),
                "unavailable_reason": channel.unavailable_reason(),
            }
            for channel in self.channels
        ]


def _as_time(value: Any) -> time | None:
    if value is None:
        return None
    if isinstance(value, time):
        return value
    text = str(value).strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


__all__ = ["AlertDispatcher", "AlertRepository", "DispatchResult"]
