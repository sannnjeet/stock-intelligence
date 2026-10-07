"""The live movement scanner (spec section 7).

The headline trigger is stated exactly in the spec, so it is tested exactly:
*a stock that starts moving and reaches approximately +7% within 1-2 hours*.
Around it, the cases that matter are the ones where a naive implementation
would be wrong or dishonest:

* a stock in a 5% band cannot reach +7%, so that threshold must be **skipped**
  and the circuit must become the trigger instead;
* a gap-up that drifted to +7% must be distinguishable from a climb off an
  intraday low;
* a volume anomaly needs a baseline, and without one the factor is reported
  unavailable rather than judged;
* one move must not produce three alerts just because it satisfies three
  windows.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from backend.models.enums import MovementDirection, ReferenceType, TriggerType
from backend.movement_scanner.scanner import (
    MovementScanner,
    PricePoint,
    Series,
    series_from_quote,
)
from backend.market_data.base import Quote
from backend.utils.timeutils import IST

START = datetime(2026, 9, 25, 10, 0, tzinfo=IST)


@pytest.fixture
def config(settings):
    # The day's-move steps are tested on their own (test_day_moves_*): off here, so each
    # test sees only the trigger it is about.
    found = deepcopy(settings.movement_alerts)
    found.day_move_steps = []
    return found


@pytest.fixture
def scanner(config):
    return MovementScanner(config)


def ramp(
    *,
    security_id: int = 1,
    symbol: str = "TESTCO",
    from_price: float,
    to_price: float,
    minutes: int,
    steps: int = 24,
    **kwargs,
) -> Series:
    """A steady move over ``minutes`` - the "starts moving" shape."""
    series = Series(
        security_id=security_id,
        symbol=symbol,
        prev_close=kwargs.pop("prev_close", from_price),
        day_open=kwargs.pop("day_open", from_price),
        **kwargs,
    )
    for index in range(steps + 1):
        series.add(
            PricePoint(
                ts=START + timedelta(minutes=minutes * index / steps),
                price=from_price + (to_price - from_price) * index / steps,
            ),
            keep_minutes=600,
        )
    return series


# --------------------------------------------------------------------------- #
# the spec's own trigger
# --------------------------------------------------------------------------- #

def test_the_headline_trigger_seven_percent_in_two_hours(scanner):
    """+7% within 1-2 hours, measured from the rolling low."""
    series = ramp(from_price=100.0, to_price=107.5, minutes=110)
    result = scanner.scan({1: series}, now=series.points[-1].ts)

    assert len(result.triggers) == 1
    trigger = result.triggers[0]
    assert trigger.trigger_type == TriggerType.PRICE_WINDOW.value
    assert trigger.direction == MovementDirection.UP.value
    assert trigger.window_minutes == 120
    assert trigger.threshold_pct == 7.0
    assert trigger.change_pct == pytest.approx(7.5, abs=0.01)
    assert trigger.reference_type == ReferenceType.ROLLING_LOW.value


def test_a_flat_stock_does_not_trigger(scanner):
    series = ramp(from_price=100.0, to_price=100.4, minutes=110)
    assert scanner.scan({1: series}, now=series.points[-1].ts).triggers == []


def test_a_move_too_slow_for_the_window_does_not_trigger(scanner):
    """+7% over a whole day is not +7% in two hours."""
    series = ramp(from_price=100.0, to_price=107.0, minutes=330)
    result = scanner.scan({1: series}, now=series.points[-1].ts)
    assert result.triggers == []


def test_every_alert_records_all_three_change_measures(scanner):
    """So a gap-up is never mistaken for a climb off an intraday low."""
    series = ramp(from_price=100.0, to_price=108.0, minutes=110, prev_close=99.0, day_open=100.0)
    trigger = scanner.scan({1: series}, now=series.points[-1].ts).triggers[0]

    assert trigger.change_pct == pytest.approx(8.0, abs=0.01)
    assert trigger.change_from_prev_close_pct == pytest.approx(9.09, abs=0.01)
    assert trigger.change_from_open_pct == pytest.approx(8.0, abs=0.01)


def test_a_gap_up_that_drifts_does_not_look_like_a_climb(config):
    """The two are told apart by their recorded measures.

    On the default ``rolling_low`` reference the drifting gap-up does not
    trigger at all - it did not start moving intraday - and on ``prev_close``
    it does, with a small change-from-open that shows what happened.
    """
    gap = Series(security_id=3, symbol="GAPCO", prev_close=100.0, day_open=105.0)
    for index in range(25):
        gap.add(
            PricePoint(ts=START + timedelta(minutes=4 * index), price=105.0 + 2.0 * index / 24),
            keep_minutes=600,
        )

    on_low = MovementScanner(config).scan({3: gap}, now=gap.points[-1].ts)
    assert on_low.triggers == []

    config.reference = ReferenceType.PREV_CLOSE.value
    on_close = MovementScanner(config).scan({3: gap}, now=gap.points[-1].ts)
    assert on_close.triggers
    trigger = on_close.triggers[0]
    assert trigger.change_from_prev_close_pct == pytest.approx(7.0, abs=0.01)
    # The give-away: almost all of it was the gap, not intraday movement.
    assert trigger.change_from_open_pct == pytest.approx(1.9, abs=0.05)


# --------------------------------------------------------------------------- #
# price bands and circuits
# --------------------------------------------------------------------------- #

def test_a_threshold_above_the_band_is_skipped_not_waited_on(scanner):
    """A stock in a 5% band cannot legally reach +7%."""
    series = ramp(
        from_price=100.0, to_price=104.0, minutes=110,
        price_band_pct=5.0,
    )
    result = scanner.scan({1: series}, now=series.points[-1].ts)

    # The 7% window is impossible for this stock and is skipped.
    assert result.thresholds_skipped_for_band >= 1
    assert all(
        (trigger.threshold_pct or 0) <= 5.0
        for trigger in result.triggers
        if trigger.trigger_type == TriggerType.PRICE_WINDOW.value
    )


def test_hitting_the_upper_circuit_is_its_own_trigger(scanner):
    series = ramp(
        from_price=100.0, to_price=105.0, minutes=110,
        price_band_pct=5.0, upper_circuit=105.0,
    )
    result = scanner.scan({1: series}, now=series.points[-1].ts)
    types = {trigger.trigger_type for trigger in result.triggers}
    assert TriggerType.UPPER_CIRCUIT.value in types


def test_approaching_the_circuit_is_a_trigger(scanner):
    """Within the configured distance counts, before it is actually hit."""
    series = ramp(
        from_price=100.0, to_price=104.8, minutes=110,
        price_band_pct=5.0, upper_circuit=105.0,
    )
    result = scanner.scan({1: series}, now=series.points[-1].ts)
    near = [t for t in result.triggers if t.trigger_type == TriggerType.NEAR_CIRCUIT.value]
    assert near
    assert near[0].distance_to_circuit_pct is not None
    assert near[0].distance_to_circuit_pct <= 0.5


def test_a_stock_with_no_fixed_band_uses_the_normal_thresholds(scanner):
    """Typically an F&O name: no band, so nothing is skipped."""
    series = ramp(from_price=100.0, to_price=108.0, minutes=110, price_band_pct=None)
    result = scanner.scan({1: series}, now=series.points[-1].ts)
    assert result.thresholds_skipped_for_band == 0
    assert result.triggers


# --------------------------------------------------------------------------- #
# downside
# --------------------------------------------------------------------------- #

def test_a_sharp_fall_triggers_when_direction_allows_it(config):
    config.direction = MovementDirection.BOTH.value
    series = ramp(from_price=100.0, to_price=92.0, minutes=110)
    result = MovementScanner(config).scan({1: series}, now=series.points[-1].ts)

    assert result.triggers
    trigger = result.triggers[0]
    assert trigger.direction == MovementDirection.DOWN.value
    assert trigger.change_pct == pytest.approx(-8.0, abs=0.01)


def test_a_fall_is_ignored_when_direction_is_up_only(scanner):
    series = ramp(from_price=100.0, to_price=92.0, minutes=110)
    assert scanner.scan({1: series}, now=series.points[-1].ts).triggers == []


def test_the_lower_circuit_triggers_on_the_downside(config):
    config.direction = MovementDirection.BOTH.value
    series = ramp(
        from_price=100.0, to_price=95.0, minutes=110,
        price_band_pct=5.0, lower_circuit=95.0,
    )
    result = MovementScanner(config).scan({1: series}, now=series.points[-1].ts)
    types = {trigger.trigger_type for trigger in result.triggers}
    assert TriggerType.LOWER_CIRCUIT.value in types


# --------------------------------------------------------------------------- #
# volume and volatility
# --------------------------------------------------------------------------- #

def test_abnormal_volume_triggers_against_its_baseline(scanner):
    series = ramp(from_price=100.0, to_price=101.0, minutes=60)
    series.day_volume = 5_000_000
    series.avg_volume = 1_000_000

    result = scanner.scan({1: series}, now=series.points[-1].ts)
    volume = [t for t in result.triggers if t.trigger_type == TriggerType.VOLUME_ANOMALY.value]
    assert volume
    assert volume[0].volume_ratio == pytest.approx(5.0)


def test_without_a_baseline_the_volume_factor_is_unavailable_not_normal(scanner):
    """Judging "3x normal" with no normal to compare against is not possible."""
    series = ramp(from_price=100.0, to_price=101.0, minutes=60)
    series.day_volume = 5_000_000
    series.avg_volume = None

    result = scanner.scan({1: series}, now=series.points[-1].ts)
    assert result.volume_factor_unavailable == 1
    assert not [
        t for t in result.triggers if t.trigger_type == TriggerType.VOLUME_ANOMALY.value
    ]


def test_an_alert_names_the_factors_it_could_not_compute(scanner):
    series = ramp(from_price=100.0, to_price=108.0, minutes=110)
    series.prev_close = None
    series.avg_volume = None

    trigger = scanner.scan({1: series}, now=series.points[-1].ts).triggers[0]
    joined = " ".join(trigger.unavailable)
    assert "previous close" in joined
    assert "volume ratio" in joined


def test_normal_volume_does_not_trigger(scanner):
    series = ramp(from_price=100.0, to_price=101.0, minutes=60)
    series.day_volume = 1_200_000
    series.avg_volume = 1_000_000
    result = scanner.scan({1: series}, now=series.points[-1].ts)
    assert not [
        t for t in result.triggers if t.trigger_type == TriggerType.VOLUME_ANOMALY.value
    ]


# --------------------------------------------------------------------------- #
# noise control
# --------------------------------------------------------------------------- #

def test_one_move_produces_one_alert_not_three(config):
    """A 7% move satisfies the 30, 60 and 120 minute windows at once."""
    config.reference = ReferenceType.PREV_CLOSE.value
    series = ramp(from_price=100.0, to_price=107.0, minutes=110)
    result = MovementScanner(config).scan({1: series}, now=series.points[-1].ts)

    windows = [t for t in result.triggers if t.trigger_type == TriggerType.PRICE_WINDOW.value]
    assert len(windows) == 1
    # The most demanding threshold survives.
    assert windows[0].threshold_pct == 7.0
    assert result.overlapping_windows_collapsed == 2


def test_the_cooldown_suppresses_an_immediate_repeat(scanner):
    series = ramp(from_price=100.0, to_price=108.0, minutes=110)
    first = scanner.scan({1: series}, now=series.points[-1].ts)
    assert len(first.triggers) == 1

    again = scanner.scan({1: series}, now=series.points[-1].ts + timedelta(minutes=5))
    assert again.triggers == []
    assert again.suppressed_by_cooldown == 1


def test_the_cooldown_expires(scanner):
    """The same stock moving again later is a new alert."""
    first = ramp(from_price=100.0, to_price=108.0, minutes=110)
    scanner.scan({1: first}, now=first.points[-1].ts)

    # The move continues, 40 minutes on - past the 30 minute cooldown.
    later = ramp(from_price=100.0, to_price=108.0, minutes=110)
    later.points = [
        PricePoint(ts=point.ts + timedelta(minutes=40), price=point.price)
        for point in later.points
    ]
    result = scanner.scan({1: later}, now=later.points[-1].ts)
    assert len(result.triggers) == 1


def test_watched_stocks_are_ordered_first(scanner):
    """Membership changes display priority and alerting only."""
    big = ramp(security_id=1, symbol="BIGMOVE", from_price=100.0, to_price=115.0, minutes=110)
    watched = ramp(
        security_id=2, symbol="WATCHED", from_price=100.0, to_price=108.0, minutes=110,
        on_watchlist=True,
    )
    result = scanner.scan({1: big, 2: watched}, now=big.points[-1].ts)

    assert len(result.triggers) == 2
    # The smaller move leads because it is watched.
    assert result.triggers[0].symbol == "WATCHED"


def test_a_security_with_no_price_series_is_counted_not_skipped_silently(scanner):
    empty = Series(security_id=9, symbol="NOPRICE")
    result = scanner.scan({9: empty}, now=START)
    assert result.securities_scanned == 1
    assert result.securities_without_series == 1


# --------------------------------------------------------------------------- #
# folding quotes into a series
# --------------------------------------------------------------------------- #

def test_a_quote_builds_and_extends_a_series():
    first = Quote(
        symbol="ABC", last_price=100.0, as_of=START, provider="test",
        prev_close=99.0, open=99.5, volume=1000,
    )
    series = series_from_quote(
        first, security_id=5, avg_volume=500.0, price_band_pct=10.0, on_watchlist=True
    )
    assert series.prev_close == 99.0
    assert series.avg_volume == 500.0
    assert series.price_band_pct == 10.0
    assert series.on_watchlist
    assert len(series.points) == 1

    second = Quote(
        symbol="ABC", last_price=104.0, as_of=START + timedelta(minutes=10),
        provider="test", volume=3000,
    )
    series = series_from_quote(second, security_id=5, existing=series)
    assert len(series.points) == 2
    # A later quote that omits prev_close must not erase it.
    assert series.prev_close == 99.0
    assert series.day_volume == 3000


def test_the_series_drops_points_outside_its_window():
    series = Series(security_id=1, symbol="ABC")
    for minutes in range(0, 400, 10):
        series.add(
            PricePoint(ts=START + timedelta(minutes=minutes), price=100.0),
            keep_minutes=120,
        )
    span = series.points[-1].ts - series.points[0].ts
    assert span <= timedelta(minutes=120)
