"""Event-study backtests over stored reactions (Phase 9).

A backtest here answers one question: *across past events matching a rule,
what did the stock do next?* It is a description of the past, not a trading
strategy, and the result says so every time - see :data:`STANDING_CAVEATS`.

Two bases, because they answer different questions:

* ``ref_close`` - from the last close before the event. The whole reaction,
  including the overnight gap. Nobody acting on the news could have had it:
  the gap happens before the first trade.
* ``open`` - from the reaction session's open. What acting at the first
  opportunity would have seen. No market-adjusted figure is given on this
  basis, because the market proxy is measured close to close and the two
  would not cover the same span.

Nothing here recommends acting on anything.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from backend.history.analytics import (
    ALLOWED_HORIZONS,
    HistoryAnalytics,
    dedupe,
    observation_view,
    ret_column,
)
from backend.history.stats import describe
from backend.ranking.importance import event_type_display

BASES = ("ref_close", "open")
TIMINGS = ("pre_open", "during_session", "after_close", "non_trading_day", "time_unknown")

#: Attached to every result. A backtest that omits these reads as a promise.
STANDING_CAVEATS: tuple[str, ...] = (
    "A description of what followed past events, not a forecast and not a recommendation.",
    "No brokerage, taxes, slippage or impact cost are included.",
    "Returns follow events; they do not show that an event caused the move.",
    "Each stock-session counts once, however many matching events it had.",
    "Confirmation status is the event's current status, which may have changed since.",
)


@dataclass(slots=True)
class BacktestRule:
    """Which past events to include, and how to measure what followed."""

    event_types: list[str] = field(default_factory=list)
    confirmation_statuses: list[str] = field(default_factory=list)
    sentiments: list[str] = field(default_factory=list)
    timings: list[str] = field(default_factory=list)
    min_importance: float | None = None
    watched_only: bool = False
    #: Leave out stock-sessions that had other events too.
    exclude_confounded: bool = False
    date_from: date | None = None
    date_to: date | None = None
    horizon: int = 1
    basis: str = "ref_close"

    def validate(self) -> None:
        if self.horizon not in ALLOWED_HORIZONS:
            raise ValueError(f"horizon must be one of {ALLOWED_HORIZONS}")
        if self.basis not in BASES:
            raise ValueError(f"basis must be one of {BASES}")
        unknown = set(self.timings) - set(TIMINGS)
        if unknown:
            raise ValueError(f"unknown timing(s): {sorted(unknown)}; allowed {TIMINGS}")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from is after date_to")

    def describe(self) -> str:
        parts = [
            ", ".join(event_type_display(t) for t in self.event_types) or "any event type"
        ]
        if self.confirmation_statuses:
            parts.append("status " + "/".join(self.confirmation_statuses))
        if self.sentiments:
            parts.append("sentiment " + "/".join(self.sentiments))
        if self.timings:
            parts.append("timing " + "/".join(t.replace("_", " ") for t in self.timings))
        if self.min_importance is not None:
            parts.append(f"importance >= {self.min_importance:g}")
        if self.watched_only:
            parts.append("watched stocks only")
        if self.exclude_confounded:
            parts.append("unconfounded stock-sessions only")
        if self.date_from or self.date_to:
            parts.append(f"{self.date_from or '...'} to {self.date_to or '...'}")
        horizon = "the reaction session" if self.horizon == 0 else f"{self.horizon} session(s) later"
        basis = "the last close before the event" if self.basis == "ref_close" else "the reaction session's open"
        return f"{'; '.join(parts)}. Measured at {horizon}, from {basis}."


def run_backtest(analytics: HistoryAnalytics, rule: BacktestRule) -> dict[str, Any]:
    """Apply ``rule`` to the stored reactions and summarise what followed."""
    rule.validate()

    clauses: list[str] = []
    params: list[Any] = []

    def any_of(column: str, values: list[str]) -> None:
        if values:
            clauses.append(f"{column} IN ({','.join('?' for _ in values)})")
            params.extend(values)

    any_of("r.event_type", rule.event_types)
    any_of("r.confirmation_status", [s.upper() for s in rule.confirmation_statuses])
    any_of("r.sentiment", [s.capitalize() for s in rule.sentiments])
    any_of("r.event_timing", rule.timings)
    if rule.min_importance is not None:
        clauses.append("r.importance_score >= ?")
        params.append(rule.min_importance)
    if rule.watched_only:
        clauses.append("r.was_watched = 1")
    if rule.date_from:
        clauses.append("r.reaction_date >= ?")
        params.append(rule.date_from.isoformat())
    if rule.date_to:
        clauses.append("r.reaction_date <= ?")
        params.append(rule.date_to.isoformat())

    matched = analytics.observations(where=" AND ".join(clauses), params=params)
    rows = dedupe(matched)
    confounded = [r for r in rows if (r.get("cluster_size") or 1) > 1]
    if rule.exclude_confounded:
        rows = [r for r in rows if (r.get("cluster_size") or 1) <= 1]

    column = ret_column(rule.horizon, basis=rule.basis)
    measured = [r for r in rows if r.get(column) is not None]
    excess = None
    if rule.basis == "ref_close":
        excess = describe(
            (r.get(ret_column(rule.horizon, excess=True)) for r in measured), analytics.rule
        )

    # The average path across horizons, so a reaction that fades by day 5
    # looks different from one that builds.
    path = []
    for horizon in ALLOWED_HORIZONS:
        col = ret_column(horizon, basis=rule.basis)
        values = [r.get(col) for r in rows if r.get(col) is not None]
        entry: dict[str, Any] = {"horizon": horizon, "n": len(values)}
        if len(values) >= analytics.rule.min_sample:
            entry["mean"] = sum(values) / len(values)
            if rule.basis == "ref_close":
                xs = [
                    r.get(ret_column(horizon, excess=True))
                    for r in rows
                    if r.get(ret_column(horizon, excess=True)) is not None
                ]
                entry["mean_excess"] = sum(xs) / len(xs) if len(xs) >= analytics.rule.min_sample else None
        path.append(entry)

    by_timing = []
    for timing in TIMINGS:
        members = [r for r in measured if r.get("event_timing") == timing]
        if members:
            by_timing.append(
                {
                    "timing": timing,
                    "return": describe((m.get(column) for m in members), analytics.rule),
                }
            )

    caveats = list(STANDING_CAVEATS)
    if rule.basis == "ref_close":
        caveats.append(
            "Measured from the last close before the event, so the overnight gap is "
            "included - a gap nobody acting on the news could have captured. Use the "
            "'open' basis for that."
        )
    else:
        caveats.append(
            "Measured from the reaction session's open. No market-adjusted figure is "
            "given on this basis: the market proxy runs close to close."
        )
    during = sum(1 for r in measured if r.get("event_timing") == "during_session")
    if during:
        caveats.append(
            f"{during} observation(s) are events published during market hours: their "
            "reaction-session return includes trading from before the news."
        )
    pending = sum(1 for r in rows if r.get(column) is None)
    if pending:
        caveats.append(
            f"{pending} matching stock-session(s) have no value at this horizon yet "
            "(the sessions have not happened, or the stock has no row) and are left out, "
            "not counted as zero."
        )

    measured.sort(key=lambda r: r.get("reaction_date") or "", reverse=True)
    return {
        "rule": asdict(rule) | {
            "date_from": rule.date_from.isoformat() if rule.date_from else None,
            "date_to": rule.date_to.isoformat() if rule.date_to else None,
        },
        "rule_text": rule.describe(),
        "events_matched": len(matched),
        "observations": len(rows),
        "confounded_observations": len(confounded),
        "measured_at_horizon": len(measured),
        "return": describe((r.get(column) for r in measured), analytics.rule),
        "excess_return": excess,
        "path": path,
        "by_timing": by_timing,
        "caveats": caveats,
        "examples": [observation_view(r) for r in measured[:200]],
        "horizons": list(ALLOWED_HORIZONS),
    }


__all__ = ["BASES", "BacktestRule", "STANDING_CAVEATS", "TIMINGS", "run_backtest"]
