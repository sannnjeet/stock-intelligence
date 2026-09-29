"""Notifications (spec section 16).

Every channel is free and opt-in; none is mandatory. A watched stock always
alerts, whatever its importance score - and a suppressed alert is recorded
with its reason rather than dropped.
"""

from backend.alerts.channels import (
    AlertChannel,
    ConsoleChannel,
    DeliveryResult,
    DesktopChannel,
    EmailChannel,
    Notification,
    TelegramChannel,
    build_channels,
)
from backend.alerts.dispatcher import AlertDispatcher, AlertRepository, DispatchResult

__all__ = [
    "Notification",
    "DeliveryResult",
    "AlertChannel",
    "ConsoleChannel",
    "DesktopChannel",
    "TelegramChannel",
    "EmailChannel",
    "build_channels",
    "AlertDispatcher",
    "AlertRepository",
    "DispatchResult",
]
