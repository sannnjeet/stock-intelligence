"""Notification channels (spec section 16).

Every channel is free and opt-in. Nothing here requires a paid service, and a
channel that is not configured says so rather than failing quietly.

``console`` and ``desktop`` work with no setup at all. ``telegram`` and
``email`` need credentials the user obtains themselves and puts in ``.env`` -
for email that means an app-specific password from their mail provider, never
their account password.

A channel that fails is recorded as failed and the others still run: losing a
Telegram message must not lose the desktop notification too.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any

from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class Notification:
    """One thing worth telling the user about."""

    title: str
    body: str
    #: movement | news | status_change | corporate_action | investigation_update
    alert_type: str = "movement"
    security_id: int | None = None
    event_id: int | None = None
    movement_alert_id: int | None = None
    #: Deterministic key used for cooldown/dedupe suppression.
    dedupe_key: str | None = None
    urgent: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    def as_text(self) -> str:
        return f"{self.title}\n{self.body}" if self.body else self.title


@dataclass(slots=True)
class DeliveryResult:
    """What one channel did with one notification."""

    channel: str
    status: str  # sent | failed | skipped
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"channel": self.channel, "status": self.status, "error": self.error}


class AlertChannel(abc.ABC):
    """A way of reaching the user."""

    name = "unnamed"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}

    @abc.abstractmethod
    def is_configured(self) -> bool:
        """Can this channel actually deliver right now?"""

    def unavailable_reason(self) -> str | None:
        """Why it cannot, in words the dashboard can show."""
        return None if self.is_configured() else f"{self.name} is not configured"

    @abc.abstractmethod
    async def send(self, notification: Notification) -> DeliveryResult: ...


class ConsoleChannel(AlertChannel):
    """Writes to the log. Always available, which makes it the safety net."""

    name = "console"

    def is_configured(self) -> bool:
        return True

    async def send(self, notification: Notification) -> DeliveryResult:
        prefix = "ALERT" if notification.urgent else "alert"
        logger.info("%s | %s | %s", prefix, notification.title, notification.body)
        return DeliveryResult(channel=self.name, status="sent")


class DesktopChannel(AlertChannel):
    """Native desktop notification, if a notifier library is installed.

    Optional by design: the dependency is not required to run the system, so
    when it is absent the channel reports itself unconfigured and says what to
    install rather than raising on every alert.
    """

    name = "desktop"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self._notifier = self._load()

    @staticmethod
    def _load() -> Any:
        try:
            from plyer import notification  # type: ignore

            return notification
        except Exception:
            return None

    def is_configured(self) -> bool:
        return self._notifier is not None

    def unavailable_reason(self) -> str | None:
        if self.is_configured():
            return None
        return (
            "desktop notifications need the optional 'plyer' package "
            "(pip install plyer); console alerts still work without it"
        )

    async def send(self, notification: Notification) -> DeliveryResult:
        if self._notifier is None:
            return DeliveryResult(
                channel=self.name, status="skipped", error=self.unavailable_reason()
            )
        try:
            self._notifier.notify(
                title=notification.title[:64],
                message=notification.body[:256],
                app_name="Stock Intelligence",
                timeout=10,
            )
            return DeliveryResult(channel=self.name, status="sent")
        except Exception as exc:
            return DeliveryResult(
                channel=self.name, status="failed", error=f"{type(exc).__name__}: {exc}"
            )


class TelegramChannel(AlertChannel):
    """Telegram bot message. Free; needs a bot token and a chat id."""

    name = "telegram"
    API = "https://api.telegram.org"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.bot_token = self.config.get("bot_token")
        self.chat_id = self.config.get("chat_id")

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def unavailable_reason(self) -> str | None:
        if self.is_configured():
            return None
        return (
            "set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env (create a bot "
            "with @BotFather, message it, then read your chat id)"
        )

    async def send(self, notification: Notification) -> DeliveryResult:
        if not self.is_configured():
            return DeliveryResult(
                channel=self.name, status="skipped", error=self.unavailable_reason()
            )
        try:
            import httpx

            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(
                    f"{self.API}/bot{self.bot_token}/sendMessage",
                    json={
                        "chat_id": self.chat_id,
                        "text": notification.as_text()[:4000],
                        "disable_web_page_preview": True,
                    },
                )
            if response.status_code >= 400:
                # The token is the user's; a rejection is theirs to fix.
                return DeliveryResult(
                    channel=self.name,
                    status="failed",
                    error=f"telegram returned HTTP {response.status_code}",
                )
            return DeliveryResult(channel=self.name, status="sent")
        except Exception as exc:
            return DeliveryResult(
                channel=self.name, status="failed", error=f"{type(exc).__name__}: {exc}"
            )


class EmailChannel(AlertChannel):
    """SMTP email. Needs an app-specific password, never an account password."""

    name = "email"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.host = self.config.get("host")
        self.port = int(self.config.get("port") or 587)
        self.user = self.config.get("user")
        self.password = self.config.get("password")
        self.to = self.config.get("to")

    def is_configured(self) -> bool:
        return bool(self.host and self.user and self.password and self.to)

    def unavailable_reason(self) -> str | None:
        if self.is_configured():
            return None
        return (
            "set SMTP_HOST, SMTP_USER, SMTP_PASSWORD and SMTP_TO in .env. Use an "
            "app-specific password from your mail provider, never your account "
            "password"
        )

    async def send(self, notification: Notification) -> DeliveryResult:
        if not self.is_configured():
            return DeliveryResult(
                channel=self.name, status="skipped", error=self.unavailable_reason()
            )
        import asyncio

        def deliver() -> None:
            import smtplib
            from email.message import EmailMessage

            message = EmailMessage()
            message["Subject"] = notification.title[:200]
            message["From"] = str(self.user)
            message["To"] = str(self.to)
            message.set_content(notification.as_text())

            with smtplib.SMTP(str(self.host), self.port, timeout=20) as server:
                server.starttls()
                server.login(str(self.user), str(self.password))
                server.send_message(message)

        try:
            # SMTP is blocking, so it runs off the event loop.
            await asyncio.to_thread(deliver)
            return DeliveryResult(channel=self.name, status="sent")
        except Exception as exc:
            return DeliveryResult(
                channel=self.name, status="failed", error=f"{type(exc).__name__}: {exc}"
            )


def build_channels(settings) -> list[AlertChannel]:
    """Channels the config has switched on, in delivery order."""
    config = settings.alerts.channels
    secrets = settings.secrets
    built: list[AlertChannel] = []

    if getattr(config.console, "enabled", True):
        built.append(ConsoleChannel())
    if getattr(config.desktop, "enabled", True):
        built.append(DesktopChannel())
    if getattr(config.telegram, "enabled", False):
        built.append(
            TelegramChannel(
                {
                    "bot_token": secrets.telegram_bot_token,
                    "chat_id": secrets.telegram_chat_id,
                }
            )
        )
    if getattr(config.email, "enabled", False):
        built.append(
            EmailChannel(
                {
                    "host": secrets.smtp_host,
                    "port": secrets.smtp_port,
                    "user": secrets.smtp_user,
                    "password": secrets.smtp_password,
                    "to": secrets.smtp_to,
                }
            )
        )
    return built


__all__ = [
    "Notification",
    "DeliveryResult",
    "AlertChannel",
    "ConsoleChannel",
    "DesktopChannel",
    "TelegramChannel",
    "EmailChannel",
    "build_channels",
]
