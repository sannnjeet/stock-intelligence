"""Descriptive statistics that refuse to overstate a small sample.

Spec section 11: "Never fabricate historical statistics. Calculate them only
from stored data." A mean of three reactions *is* calculated from stored data,
and it is still a coincidence dressed as a finding. So every summary here
carries its sample size, and:

* below ``min_sample`` it returns the count and nothing else;
* below ``small_sample`` it returns the figures with a warning attached.

Both thresholds come from ``config.history``, so the rule is visible and the
user can tighten it.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True, slots=True)
class SampleRule:
    min_sample: int = 5
    small_sample: int = 20

    @classmethod
    def from_settings(cls, settings) -> "SampleRule":
        history = settings.history
        return cls(min_sample=history.min_sample, small_sample=history.small_sample)


def _percentile(sorted_values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile of an already sorted list."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * fraction
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return sorted_values[low]
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (position - low)


def describe(values: Iterable[float | None], rule: SampleRule) -> dict[str, Any]:
    """Summary of a set of returns (or any numbers), with its sample stated.

    ``None`` values are dropped and counted, never treated as zero: a
    horizon that has not happened yet is not a flat return.
    """
    raw = list(values)
    clean = sorted(float(v) for v in raw if v is not None)
    n = len(clean)
    out: dict[str, Any] = {
        "n": n,
        "missing": len(raw) - n,
        "sufficient": n >= rule.min_sample,
        "warning": None,
    }
    if n < rule.min_sample:
        out["warning"] = (
            f"only {n} observation(s); at least {rule.min_sample} are needed "
            "before any statistic is shown"
        )
        return out
    if n < rule.small_sample:
        out["warning"] = (
            f"small sample ({n}); treat these figures as indicative only"
        )

    out.update(
        mean=statistics.fmean(clean),
        median=statistics.median(clean),
        stdev=statistics.stdev(clean) if n > 1 else 0.0,
        p25=_percentile(clean, 0.25),
        p75=_percentile(clean, 0.75),
        min=clean[0],
        max=clean[-1],
        share_positive=sum(1 for v in clean if v > 0) / n,
        share_negative=sum(1 for v in clean if v < 0) / n,
    )
    return out


def share(flags: Iterable[bool | None], rule: SampleRule) -> dict[str, Any]:
    """How often something was true, with the same sample rule applied."""
    clean = [bool(f) for f in flags if f is not None]
    n = len(clean)
    out: dict[str, Any] = {"n": n, "sufficient": n >= rule.min_sample, "warning": None}
    if n < rule.min_sample:
        out["warning"] = (
            f"only {n} observation(s); at least {rule.min_sample} are needed"
        )
        return out
    if n < rule.small_sample:
        out["warning"] = f"small sample ({n}); indicative only"
    out["count"] = sum(clean)
    out["share"] = out["count"] / n
    return out


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman rank correlation, with average ranks for ties.

    Used to ask whether a higher importance score went with a larger
    reaction - a question about the ranking's usefulness, not about cause.
    """
    if len(xs) != len(ys) or len(xs) < 3:
        return None

    def ranks(values: list[float]) -> list[float]:
        order = sorted(range(len(values)), key=lambda i: values[i])
        result = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            average = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                result[order[k]] = average
            i = j + 1
        return result

    rx, ry = ranks(xs), ranks(ys)
    mean_x, mean_y = statistics.fmean(rx), statistics.fmean(ry)
    cov = sum((a - mean_x) * (b - mean_y) for a, b in zip(rx, ry))
    var_x = sum((a - mean_x) ** 2 for a in rx)
    var_y = sum((b - mean_y) ** 2 for b in ry)
    if var_x == 0 or var_y == 0:
        return None
    return cov / math.sqrt(var_x * var_y)


__all__ = ["SampleRule", "describe", "share", "spearman"]
