"""Live stock movement scanner (spec section 7).

The headline trigger is stated exactly: *detect a stock that starts moving and
reaches approximately +7% within 1-2 hours on that trading day*. Around it sit
the configurable acceleration windows (+3% in 30 min, +5% in 60, +7% in 120),
abnormal volume, volatility expansion, and circuit triggers.

Design decisions that matter more than the arithmetic:

**The reference point is configurable and always recorded three ways.**
Default ``rolling_low`` - the lowest traded price inside the trailing window -
is what "starts moving" means. But every alert also records the change from the
previous close and from the day's open, because a stock that gapped up 5% and
drifted to +7% is a different event from one that climbed 7% off an intraday
low, and an alert that cannot tell them apart is not much use.

**A threshold above the stock's own price band is skipped, not waited on.**
A stock in a 5% band cannot legally reach +7%. Waiting for it would mean never
alerting on a stock that is pinned at its upper circuit - which is exactly the
interesting case - so the circuit itself becomes the trigger instead.

**A factor that cannot be computed is reported unavailable.** With no volume
baseline there is no "3x normal volume"; the scanner says the factor was
unavailable rather than scoring it as normal. With no live feed there is no
intraday series at all, and the scan reports that plainly instead of returning
zero alerts as though the market were quiet.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from backend.market_data.base import Quote
from backend.models.enums import MovementDirection, ReferenceType, TriggerType
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc, to_ist

logger = get_logger(__name__)


@dataclass(slots=True)
class PricePoint:
    """One observation in a security's trailing series."""

    ts: datetime
    price: float
    volume: int | None = None


@dataclass(slots=True)
class Series:
    """The trailing price series for one security, plus its day's context."""

    security_id: int
    symbol: str
    points: list[PricePoint] = field(default_factory=list)
    prev_close: float | None = None
    day_open: float | None = None
    day_volume: int | None = None
    avg_volume: float | None = None
    price_band_pct: float | None = None
    upper_circuit: float | None = None
    lower_circuit: float | None = None
    on_watchlist: bool = False

    def add(self, point: PricePoint, *, keep_minutes: int = 240) -> None:
        self.points.append(point)
        cutoff = point.ts - timedelta(minutes=keep_minutes)
        self.points = [p for p in self.points if p.ts >= cutoff]

    @property
    def last(self) -> PricePoint | None:
        return self.points[-1] if self.points else None

    def within(self, minutes: int, *, now: datetime | None = None) -> list[PricePoint]:
        if not self.points:
            return []
        end = now or self.points[-1].ts
        cutoff = end - timedelta(minutes=minutes)
        return [p for p in self.points if p.ts >= cutoff]


@dataclass(slots=True)
class Trigger:
    """One movement trigger that fired."""

    security_id: int
    symbol: str
    trigger_type: str
    direction: str
    reference_type: str
    window_minutes: int | None
    threshold_pct: float | None
    start_time: datetime
    trigger_time: datetime
    price_start: float | None
    price_trigger: float | None
    change_pct: float | None
    change_from_prev_close_pct: float | None = None
    change_from_open_pct: float | None = None
    volume: int | None = None
    volume_ratio: float | None = None
    price_band_pct: float | None = None
    distance_to_circuit_pct: float | None = None
    on_watchlist: bool = False
    #: Factors that could not be computed, named so nothing looks checked
    #: when it was not.
    unavailable: list[str] = field(default_factory=list)

    def dedupe_key(self) -> str:
        """Identity used for the cooldown, so one move is not re-alerted."""
        window = self.window_minutes if self.window_minutes is not None else "-"
        if self.trigger_type == TriggerType.DAY_MOVE.value:
            # Each step is its own alert: 7% after 5% is news, not a repeat.
            window = f"{self.threshold_pct:g}%"
        return f"{self.security_id}:{self.trigger_type}:{self.direction}:{window}"

    def describe(self) -> str:
        if self.trigger_type == TriggerType.PRICE_WINDOW.value:
            arrow = "+" if self.direction == MovementDirection.UP.value else ""
            return (
                f"{self.symbol} {arrow}{self.change_pct:.1f}% in "
                f"{self.window_minutes} min from {self.reference_type}"
            )
        if self.trigger_type == TriggerType.DAY_MOVE.value:
            return f"{self.symbol} {self.change_pct:+.1f}% today (past {self.threshold_pct:g}% from the previous close)"
        if self.trigger_type == TriggerType.VOLUME_ANOMALY.value:
            return f"{self.symbol} volume {self.volume_ratio:.1f}x normal"
        if self.trigger_type == TriggerType.VOLATILITY_EXPANSION.value:
            return f"{self.symbol} volatility {self.change_pct:.1f}x baseline"
        if self.trigger_type == TriggerType.UPPER_CIRCUIT.value:
            return f"{self.symbol} at upper circuit"
        if self.trigger_type == TriggerType.LOWER_CIRCUIT.value:
            return f"{self.symbol} at lower circuit"
        if self.trigger_type == TriggerType.NEAR_CIRCUIT.value:
            return (
                f"{self.symbol} within {self.distance_to_circuit_pct:.2f}% "
                "of its circuit limit"
            )
        return f"{self.symbol} {self.trigger_type}"

    def to_dict(self) -> dict[str, Any]:
        from backend.utils.timeutils import to_db

        return {
            "security_id": self.security_id,
            "symbol": self.symbol,
            "trigger_type": self.trigger_type,
            "direction": self.direction,
            "reference_type": self.reference_type,
            "window_minutes": self.window_minutes,
            "threshold_pct": self.threshold_pct,
            "start_time": to_db(self.start_time),
            "trigger_time": to_db(self.trigger_time),
            "price_start": self.price_start,
            "price_trigger": self.price_trigger,
            "change_pct": self.change_pct,
            "change_from_prev_close_pct": self.change_from_prev_close_pct,
            "change_from_open_pct": self.change_from_open_pct,
            "volume": self.volume,
            "volume_ratio": self.volume_ratio,
            "price_band_pct": self.price_band_pct,
            "distance_to_circuit_pct": self.distance_to_circuit_pct,
            "on_watchlist": self.on_watchlist,
            "unavailable": self.unavailable,
            "description": self.describe(),
        }


@dataclass(slots=True)
class ScanResult:
    """What one scan tick found, and what it could not look at."""

    triggers: list[Trigger] = field(default_factory=list)
    securities_scanned: int = 0
    securities_without_series: int = 0
    #: Price-window triggers folded into a stronger one for the same move.
    overlapping_windows_collapsed: int = 0
    thresholds_skipped_for_band: int = 0
    volume_factor_unavailable: int = 0
    suppressed_by_cooldown: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggers": [t.to_dict() for t in self.triggers],
            "trigger_count": len(self.triggers),
            "securities_scanned": self.securities_scanned,
            "securities_without_series": self.securities_without_series,
            "overlapping_windows_collapsed": self.overlapping_windows_collapsed,
            "thresholds_skipped_for_band": self.thresholds_skipped_for_band,
            "volume_factor_unavailable": self.volume_factor_unavailable,
            "suppressed_by_cooldown": self.suppressed_by_cooldown,
            "notes": self.notes,
        }


class MovementScanner:
    """Evaluates the configured triggers against trailing price series."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.direction = str(getattr(config, "direction", "up"))
        self.reference = str(getattr(config, "reference", "rolling_low"))
        self.cooldown_minutes = int(getattr(config, "cooldown_minutes", 30) or 0)
        self.day_steps = sorted(float(s) for s in (getattr(config, "day_move_steps", None) or []) if float(s) > 0)
        #: dedupe key -> when it last fired.
        self._last_fired: dict[str, datetime] = {}
        #: (security id, IST day, direction) -> the highest day-move step already alerted.
        self._day_fired: dict[tuple[int, str, str], float] = {}

    @classmethod
    def from_settings(cls, settings) -> "MovementScanner":
        return cls(settings.movement_alerts)

    # --- the scan -----------------------------------------------------------

    def scan(
        self, series_by_id: dict[int, Series], *, now: datetime | None = None
    ) -> ScanResult:
        moment = now or now_utc()
        result = ScanResult()

        for series in series_by_id.values():
            result.securities_scanned += 1
            if not series.points:
                result.securities_without_series += 1
                continue

            for trigger in self._evaluate(series, now=moment, result=result):
                if self._suppressed(trigger, now=moment):
                    result.suppressed_by_cooldown += 1
                    continue
                self._last_fired[trigger.dedupe_key()] = moment
                result.triggers.append(trigger)

        # Highest move first, but watched stocks lead: membership changes
        # display priority and alerting only, never a stored score.
        result.triggers.sort(
            key=lambda t: (not t.on_watchlist, -abs(t.change_pct or 0.0))
        )
        return result

    def _evaluate(
        self, series: Series, *, now: datetime, result: ScanResult
    ) -> list[Trigger]:
        triggers: list[Trigger] = []
        windows = self._price_windows(series, now=now, result=result)
        kept = self._strongest_window(windows)
        result.overlapping_windows_collapsed += len(windows) - len(kept)
        triggers.extend(kept)
        triggers.extend(self._day_moves(series, now=now))
        triggers.extend(self._circuits(series, now=now))

        volume = self._volume_anomaly(series, now=now)
        if volume is not None:
            triggers.append(volume)
        elif self._volume_enabled and series.avg_volume is None:
            result.volume_factor_unavailable += 1

        volatility = self._volatility(series, now=now)
        if volatility is not None:
            triggers.append(volatility)
        return triggers

    # --- price windows ------------------------------------------------------

    def _price_windows(
        self, series: Series, *, now: datetime, result: ScanResult
    ) -> list[Trigger]:
        last = series.last
        if last is None:
            return []

        out: list[Trigger] = []
        for window in getattr(self.config, "windows", []) or []:
            minutes = int(getattr(window, "minutes", 0) or 0)
            threshold = float(getattr(window, "price_change_pct", 0) or 0)
            if minutes <= 0 or threshold <= 0:
                continue

            # A threshold the stock's band forbids is skipped, not waited on.
            if self._skip_for_band(series, threshold):
                result.thresholds_skipped_for_band += 1
                continue

            points = series.within(minutes, now=now)
            if len(points) < 2:
                continue

            for direction in self._directions():
                reference = self._reference_point(series, points, direction)
                if reference is None or not reference.price:
                    continue
                change = (last.price - reference.price) / reference.price * 100
                hit = change >= threshold if direction == MovementDirection.UP.value else change <= -threshold
                if not hit:
                    continue

                out.append(
                    self._build(
                        series,
                        trigger_type=TriggerType.PRICE_WINDOW.value,
                        direction=direction,
                        window_minutes=minutes,
                        threshold_pct=threshold,
                        start_time=reference.ts,
                        trigger_time=last.ts,
                        price_start=reference.price,
                        price_trigger=last.price,
                        change_pct=change,
                        now=now,
                    )
                )
        return out

    @staticmethod
    def _strongest_window(triggers: list[Trigger]) -> list[Trigger]:
        """One price-window trigger per direction: the most demanding one.

        A stock up 7% from its previous close satisfies the 30, 60 and 120
        minute windows simultaneously. They describe one move, so the highest
        threshold met wins, and the shortest window breaks a tie - reaching
        +7% in 30 minutes is more remarkable than in 120.
        """
        best: dict[str, Trigger] = {}
        for trigger in triggers:
            held = best.get(trigger.direction)
            if held is None:
                best[trigger.direction] = trigger
                continue
            candidate_rank = (
                trigger.threshold_pct or 0.0,
                -(trigger.window_minutes or 0),
            )
            held_rank = (held.threshold_pct or 0.0, -(held.window_minutes or 0))
            if candidate_rank > held_rank:
                best[trigger.direction] = trigger
        return list(best.values())

    def _reference_point(
        self, series: Series, points: list[PricePoint], direction: str
    ) -> PricePoint | None:
        """Where the move is measured from.

        ``rolling_low`` for an upward move, ``rolling_high`` for a fall - both
        mean "since it started moving". ``day_open`` and ``prev_close`` are
        fixed points and are synthesised at the window's start time so the
        alert still records when the move began.
        """
        if self.reference == ReferenceType.DAY_OPEN.value and series.day_open:
            return PricePoint(ts=points[0].ts, price=series.day_open)
        if self.reference == ReferenceType.PREV_CLOSE.value and series.prev_close:
            return PricePoint(ts=points[0].ts, price=series.prev_close)

        if direction == MovementDirection.UP.value:
            return min(points, key=lambda p: p.price)
        return max(points, key=lambda p: p.price)

    # --- the day's move -------------------------------------------------------

    def _day_moves(self, series: Series, *, now: datetime) -> list[Trigger]:
        """The move from the previous close past the next step (5%, 7%, 10% ...): once a step a day.

        Catches a stock that keeps going after its first alert, or climbs too slowly for any
        window. The move is dated from the day's lowest stored price (highest, for a fall)."""
        last = series.last
        if last is None or not series.prev_close or not self.day_steps:
            return []
        change = (last.price - series.prev_close) / series.prev_close * 100
        day = to_ist(now).date().isoformat()
        out: list[Trigger] = []
        for direction in self._directions():
            moved = change if direction == MovementDirection.UP.value else -change
            crossed = [s for s in self.day_steps if moved >= s and not self._skip_for_band(series, s)]
            if not crossed:
                continue
            step = max(crossed)
            key = (series.security_id, day, direction)
            if self._day_fired.get(key, 0.0) >= step:
                continue
            self._day_fired[key] = step
            today = [p for p in series.points if to_ist(p.ts).date().isoformat() == day] or series.points
            start = (min if direction == MovementDirection.UP.value else max)(today, key=lambda p: p.price)
            trigger = self._build(
                series, trigger_type=TriggerType.DAY_MOVE.value, direction=direction, window_minutes=None,
                threshold_pct=step, start_time=start.ts, trigger_time=last.ts, price_start=series.prev_close,
                price_trigger=last.price, change_pct=change, now=now,
            )
            trigger.reference_type = ReferenceType.PREV_CLOSE.value
            out.append(trigger)
        return out

    def remember_day_moves(self, fired: list[tuple[int, str, str, float]]) -> None:
        """The day-move steps already alerted (security id, IST day, direction, step) - after a restart."""
        for security_id, day, direction, step in fired:
            key = (int(security_id), str(day), str(direction))
            self._day_fired[key] = max(self._day_fired.get(key, 0.0), float(step))

    def _directions(self) -> list[str]:
        if self.direction == MovementDirection.BOTH.value:
            return [MovementDirection.UP.value, MovementDirection.DOWN.value]
        return [self.direction]

    # --- bands and circuits -------------------------------------------------

    @property
    def _bands_config(self) -> Any:
        return getattr(self.config, "price_bands", None)

    def _skip_for_band(self, series: Series, threshold: float) -> bool:
        """Is this threshold larger than the stock can legally move?"""
        bands = self._bands_config
        if not bands or not getattr(bands, "enabled", False):
            return False
        if not getattr(bands, "skip_thresholds_above_band", True):
            return False
        band = series.price_band_pct
        # No fixed band (typically an F&O name) uses the normal thresholds.
        if band is None or band <= 0:
            return False
        return threshold > band

    def _circuits(self, series: Series, *, now: datetime) -> list[Trigger]:
        bands = self._bands_config
        if not bands or not getattr(bands, "enabled", False):
            return []
        last = series.last
        if last is None:
            return []

        out: list[Trigger] = []
        near = float(getattr(bands, "near_circuit_distance_pct", 0.5) or 0.5)
        directions = set(self._directions())

        if series.upper_circuit and MovementDirection.UP.value in directions:
            distance = (series.upper_circuit - last.price) / series.upper_circuit * 100
            if distance <= 0:
                out.append(self._circuit_trigger(
                    series, TriggerType.UPPER_CIRCUIT.value,
                    MovementDirection.UP.value, 0.0, now,
                ))
            elif distance <= near:
                out.append(self._circuit_trigger(
                    series, TriggerType.NEAR_CIRCUIT.value,
                    MovementDirection.UP.value, distance, now,
                ))

        if series.lower_circuit and MovementDirection.DOWN.value in directions:
            distance = (last.price - series.lower_circuit) / series.lower_circuit * 100
            if distance <= 0:
                out.append(self._circuit_trigger(
                    series, TriggerType.LOWER_CIRCUIT.value,
                    MovementDirection.DOWN.value, 0.0, now,
                ))
            elif distance <= near:
                out.append(self._circuit_trigger(
                    series, TriggerType.NEAR_CIRCUIT.value,
                    MovementDirection.DOWN.value, distance, now,
                ))
        return out

    def _circuit_trigger(
        self, series: Series, trigger_type: str, direction: str,
        distance: float, now: datetime,
    ) -> Trigger:
        last = series.last
        first = series.points[0]
        trigger = self._build(
            series,
            trigger_type=trigger_type,
            direction=direction,
            window_minutes=None,
            threshold_pct=None,
            start_time=first.ts,
            trigger_time=last.ts,
            price_start=first.price,
            price_trigger=last.price,
            change_pct=(
                (last.price - first.price) / first.price * 100 if first.price else None
            ),
            now=now,
        )
        trigger.distance_to_circuit_pct = distance
        return trigger

    # --- volume and volatility ---------------------------------------------

    @property
    def _volume_enabled(self) -> bool:
        config = getattr(self.config, "volume_multiplier", None)
        return bool(config and getattr(config, "enabled", False))

    def _volume_anomaly(self, series: Series, *, now: datetime) -> Trigger | None:
        config = getattr(self.config, "volume_multiplier", None)
        if not config or not getattr(config, "enabled", False):
            return None
        # Without a baseline there is no "normal" to be a multiple of. The
        # caller counts this as an unavailable factor.
        if not series.avg_volume or not series.day_volume:
            return None

        ratio = series.day_volume / series.avg_volume
        threshold = float(getattr(config, "threshold", 3.0) or 3.0)
        if ratio < threshold:
            return None

        last = series.last
        first = series.points[0]
        trigger = self._build(
            series,
            trigger_type=TriggerType.VOLUME_ANOMALY.value,
            direction=(
                MovementDirection.UP.value
                if last and first.price and last.price >= first.price
                else MovementDirection.DOWN.value
            ),
            window_minutes=None,
            threshold_pct=threshold,
            start_time=first.ts,
            trigger_time=last.ts if last else now,
            price_start=first.price,
            price_trigger=last.price if last else None,
            change_pct=(
                (last.price - first.price) / first.price * 100
                if last and first.price else None
            ),
            now=now,
        )
        trigger.volume_ratio = ratio
        return trigger

    def _volatility(self, series: Series, *, now: datetime) -> Trigger | None:
        config = getattr(self.config, "volatility_expansion", None)
        if not config or not getattr(config, "enabled", False):
            return None
        points = series.points
        # Enough observations for a current window and a baseline to compare.
        if len(points) < 20:
            return None

        returns = [
            (points[i].price - points[i - 1].price) / points[i - 1].price
            for i in range(1, len(points))
            if points[i - 1].price
        ]
        if len(returns) < 12:
            return None

        recent = returns[-6:]
        baseline = returns[:-6]
        if len(baseline) < 6:
            return None

        try:
            recent_vol = statistics.stdev(recent)
            baseline_vol = statistics.stdev(baseline)
        except statistics.StatisticsError:
            return None
        if baseline_vol <= 0:
            return None

        ratio = recent_vol / baseline_vol
        threshold = float(getattr(config, "threshold", 2.5) or 2.5)
        if ratio < threshold:
            return None
        # Only with a real move behind it: a quiet stock's few trades after a still
        # stretch make a large ratio out of almost nothing.
        min_move = float(getattr(config, "min_move_pct", 1.0) or 0.0)
        begun = points[-7].price
        if min_move and (not begun or abs(points[-1].price - begun) / begun * 100 < min_move):
            return None

        last = points[-1]
        trigger = self._build(
            series,
            trigger_type=TriggerType.VOLATILITY_EXPANSION.value,
            direction=(
                MovementDirection.UP.value
                if last.price >= points[0].price
                else MovementDirection.DOWN.value
            ),
            window_minutes=None,
            threshold_pct=threshold,
            start_time=points[0].ts,
            trigger_time=last.ts,
            price_start=points[0].price,
            price_trigger=last.price,
            change_pct=ratio,
            now=now,
        )
        return trigger

    # --- shared -------------------------------------------------------------

    def _build(
        self,
        series: Series,
        *,
        trigger_type: str,
        direction: str,
        window_minutes: int | None,
        threshold_pct: float | None,
        start_time: datetime,
        trigger_time: datetime,
        price_start: float | None,
        price_trigger: float | None,
        change_pct: float | None,
        now: datetime,
    ) -> Trigger:
        unavailable: list[str] = []
        if series.prev_close is None:
            unavailable.append("change from previous close (no prev_close known)")
        if series.day_open is None:
            unavailable.append("change from open (no day open known)")
        if series.avg_volume is None:
            unavailable.append(
                "volume ratio (fewer than the minimum days of volume history)"
            )
        if series.price_band_pct is None:
            unavailable.append("price band (not published by the provider)")

        return Trigger(
            security_id=series.security_id,
            symbol=series.symbol,
            trigger_type=trigger_type,
            direction=direction,
            reference_type=self.reference,
            window_minutes=window_minutes,
            threshold_pct=threshold_pct,
            start_time=start_time,
            trigger_time=trigger_time,
            price_start=price_start,
            price_trigger=price_trigger,
            change_pct=change_pct,
            # Recorded on every alert, so a gap-up is distinguishable from a
            # climb off an intraday low.
            change_from_prev_close_pct=_pct(price_trigger, series.prev_close),
            change_from_open_pct=_pct(price_trigger, series.day_open),
            volume=series.day_volume,
            volume_ratio=(
                series.day_volume / series.avg_volume
                if series.avg_volume and series.day_volume
                else None
            ),
            price_band_pct=series.price_band_pct,
            on_watchlist=series.on_watchlist,
            unavailable=unavailable,
        )

    def _suppressed(self, trigger: Trigger, *, now: datetime) -> bool:
        if self.cooldown_minutes <= 0:
            return False
        fired = self._last_fired.get(trigger.dedupe_key())
        if fired is None:
            return False
        return (now - fired) < timedelta(minutes=self.cooldown_minutes)

    def reset_cooldowns(self) -> None:
        self._last_fired.clear()


def _pct(price: float | None, reference: float | None) -> float | None:
    if price is None or not reference:
        return None
    return (price - reference) / reference * 100


def series_from_quote(
    quote: Quote,
    *,
    security_id: int,
    avg_volume: float | None = None,
    price_band_pct: float | None = None,
    on_watchlist: bool = False,
    existing: Series | None = None,
) -> Series:
    """Fold a quote into a security's trailing series."""
    series = existing or Series(security_id=security_id, symbol=quote.symbol)
    series.prev_close = quote.prev_close if quote.prev_close is not None else series.prev_close
    series.day_open = quote.open if quote.open is not None else series.day_open
    series.day_volume = quote.volume if quote.volume is not None else series.day_volume
    if avg_volume is not None:
        series.avg_volume = avg_volume
    if price_band_pct is not None:
        series.price_band_pct = price_band_pct
    if quote.upper_circuit is not None:
        series.upper_circuit = quote.upper_circuit
    if quote.lower_circuit is not None:
        series.lower_circuit = quote.lower_circuit
    series.on_watchlist = on_watchlist or series.on_watchlist

    if quote.last_price is not None:
        series.add(PricePoint(ts=quote.as_of, price=quote.last_price, volume=quote.volume))
    return series


__all__ = [
    "MovementScanner",
    "Series",
    "PricePoint",
    "Trigger",
    "ScanResult",
    "series_from_quote",
]
