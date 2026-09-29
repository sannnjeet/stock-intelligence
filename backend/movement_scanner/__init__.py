"""Live stock movement scanner (spec section 7).

The headline trigger: a stock that starts moving and reaches approximately
+7% within 1-2 hours on that trading day. Around it sit configurable
acceleration windows, abnormal volume, volatility expansion and circuit
triggers, with every alert recording the change from the reference point, the
previous close and the day's open so a gap-up is never mistaken for a climb.
"""

from backend.movement_scanner.alerts import MovementAlertRepository
from backend.movement_scanner.runner import ScanRunner, ScanTickReport
from backend.movement_scanner.scanner import (
    MovementScanner,
    PricePoint,
    ScanResult,
    Series,
    Trigger,
    series_from_quote,
)

__all__ = [
    "MovementScanner",
    "ScanRunner",
    "ScanTickReport",
    "Series",
    "PricePoint",
    "Trigger",
    "ScanResult",
    "MovementAlertRepository",
    "series_from_quote",
]
