"""Deterministic importance ranking (spec section 14).

Every factor is computed from stored facts - no model, no randomness, and the
same event always scores the same. The weights live in ``config.yaml`` so the
user can retune them without touching code.

Two things this module is careful about:

**An unavailable factor is excluded, not scored zero.** "Abnormal price/volume
reaction" needs live market data, which is Phase 6. Scoring it 0 would quietly
push every event down as though it had been checked and found unremarkable.
Instead the factor is dropped from both the earned total and the possible
total, so the score means "out of what is knowable now", and
:attr:`Score.unavailable_factors` names what was skipped. The same applies to
company size, which needs a market cap NSE does not publish for download.

**Watchlist membership is not a factor.** The spec is explicit: "Watchlist
membership affects display priority and alerting only; it must not change the
stored importance score." The pre-market report pins watched stocks by
sorting, never by inflating their score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.database.base import Row
from backend.models.enums import ConfirmationStatus, EventType
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import from_db, now_utc

logger = get_logger(__name__)

#: Event types that move a stock most, and how much of the ``event_type``
#: weight each earns. Derived from the spec's own category lists: an order win
#: or an acquisition is material; a trading-window closure is procedural.
EVENT_TYPE_WEIGHT: dict[str, float] = {
    # Corporate actions that change the share count or the company itself
    "merger_acquisition": 1.0, "acquisition": 1.0, "merger": 1.0,
    "demerger": 0.95, "buyback": 0.9, "stake_purchase": 0.8, "stake_sale": 0.8,
    "bonus_issue": 0.8, "stock_split": 0.75, "qip": 0.75, "fund_raising": 0.75,
    "rights_issue": 0.7, "preferential_issue": 0.7, "special_dividend": 0.7,
    "promoter_activity": 0.7, "joint_venture": 0.7, "dividend": 0.45,
    "ipo": 0.85,
    # Business events
    "big_order": 0.95, "major_contract": 0.95, "government_order": 0.9,
    "export_order": 0.85, "order_loss": 0.95, "new_plant": 0.7,
    "capex": 0.7, "new_project": 0.65, "expansion": 0.65,
    "strategic_investment": 0.65, "partnership": 0.6, "mou": 0.55,
    "new_product": 0.55, "major_customer": 0.6, "production_change": 0.6,
    # Results and guidance
    "results": 0.9, "guidance": 0.85,
    # Regulatory and legal
    "insolvency_nclt": 0.95, "regulatory_decision": 0.8, "court_legal": 0.75,
    "tax_notice": 0.75, "credit_rating_change": 0.75, "regulatory_approval": 0.8,
    "sebi": 0.6, "rbi": 0.6, "government_policy": 0.6, "industry_regulation": 0.55,
    "tax_change": 0.6,
    # Governance
    "management_change": 0.55, "board_meeting": 0.35,
    # Clarifications matter because of what they resolve
    "clarification_reply": 0.6, "clarification_request": 0.5,
    # Market-wide
    "macro": 0.4, "interest_rates": 0.6, "inflation": 0.5, "currency": 0.4,
    "commodities": 0.4, "global_markets": 0.35, "geopolitical": 0.4,
    "economic_indicator": 0.4, "sector_news": 0.4,
    "nse_announcement": 0.3, "bse_announcement": 0.3, "other": 0.2,
}

#: Confirmation status -> share of the ``official_confirmation`` weight.
STATUS_WEIGHT: dict[str, float] = {
    ConfirmationStatus.CONFIRMED.value: 1.0,
    ConfirmationStatus.REPORTED.value: 0.55,
    ConfirmationStatus.UNCONFIRMED.value: 0.25,
    ConfirmationStatus.RUMOUR.value: 0.1,
    # A denied report is not unimportant - it is information - but it must not
    # rank alongside a confirmed event.
    ConfirmationStatus.DENIED.value: 0.2,
}

#: Index membership as the company-size signal. NSE does not publish market
#: cap in any downloadable file, but it does publish index constituents, and
#: index membership is a published fact rather than an estimate.
INDEX_WEIGHT: dict[str, float] = {
    "NIFTY50": 1.0,
    "NIFTYNEXT50": 0.85,
    "NIFTY500": 0.6,
    "NIFTYMIDSMALLCAP400": 0.45,
    "NIFTYSMALLCAP250": 0.35,
    "NIFTYMICROCAP250": 0.25,
    "NIFTYTOTALMARKET": 0.3,
}

#: Rupee value at which the financial-value factor is fully earned: Rs 1,000
#: crore. Below that it scales linearly, above it saturates - the difference
#: between a Rs 2,000 crore and a Rs 5,000 crore order is not worth twice the
#: ranking weight.
FULL_VALUE_RUPEES = 1_000 * 10_000_000.0

#: Recency is scored across the pre-market window's own length rather than a
#: fixed span, so an item at the start of a long weekend window is not
#: penalised for being three days old when that is simply the window.
DEFAULT_RECENCY_HOURS = 18.0


@dataclass(slots=True)
class Score:
    """One event's importance, with every factor's contribution kept.

    ``factors`` is what makes this auditable: the dashboard can show why an
    item ranked where it did, and a user retuning the weights can see which
    factor moved.
    """

    value: float = 0.0
    earned: float = 0.0
    possible: float = 0.0
    factors: dict[str, float] = field(default_factory=dict)
    unavailable_factors: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when every configured factor could actually be computed."""
        return not self.unavailable_factors

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.value, 2),
            "earned": round(self.earned, 2),
            "possible": round(self.possible, 2),
            "complete": self.complete,
            "factors": {k: round(v, 2) for k, v in self.factors.items()},
            "unavailable_factors": self.unavailable_factors,
        }


class ImportanceScorer:
    """Scores an event deterministically from what is stored about it."""

    def __init__(self, weights: Any, *, window_hours: float | None = None) -> None:
        # Accepts the pydantic config object or a plain dict, so tests can
        # pass weights directly.
        self.weights = (
            dict(weights) if isinstance(weights, dict) else dict(weights.__dict__)
        )
        self.window_hours = window_hours or DEFAULT_RECENCY_HOURS

    @classmethod
    def from_settings(cls, settings, *, window_hours: float | None = None) -> "ImportanceScorer":
        weights = settings.ranking.weights
        return cls(
            weights.model_dump() if hasattr(weights, "model_dump") else weights,
            window_hours=window_hours,
        )

    # --- scoring ----------------------------------------------------------

    def score(
        self,
        event: Row | dict[str, Any],
        *,
        sector_importance: float | None = None,
        indices: list[str] | None = None,
        now: datetime | None = None,
        has_market_data: bool = False,
    ) -> Score:
        """Score one event.

        ``indices`` and ``sector_importance`` come from the event's security;
        when the entity layer could not identify one, those factors are simply
        unavailable rather than assumed average.
        """
        row = dict(event)
        result = Score()

        def award(name: str, share: float) -> None:
            weight = float(self.weights.get(name, 0) or 0)
            if weight <= 0:
                return
            result.possible += weight
            earned = weight * max(0.0, min(1.0, share))
            result.earned += earned
            result.factors[name] = earned

        def skip(name: str, reason: str) -> None:
            if float(self.weights.get(name, 0) or 0) > 0:
                result.unavailable_factors.append(f"{name} ({reason})")

        # 1. Official confirmation.
        award("official_confirmation", STATUS_WEIGHT.get(row.get("confirmation_status"), 0.25))

        # 2. Independent sources. Two independent reports are much stronger
        #    than one; beyond four the extra corroboration adds little.
        independent = int(
            row.get("independent_source_count") or row.get("source_count") or 0
        )
        award("independent_sources", min(independent, 4) / 4.0)

        # 3. Financial value. Only rupee amounts count: an unconverted foreign
        #    amount has no rupee value without an FX rate this system refuses
        #    to invent, so it scores as "no stated value" rather than zero
        #    importance.
        value = row.get("financial_value")
        if value:
            award("financial_value", min(float(value) / FULL_VALUE_RUPEES, 1.0))
        else:
            award("financial_value", 0.0)

        # 4. Market relevance: is this about an identified listed security at
        #    all, as opposed to general commentary?
        award("market_relevance", 1.0 if row.get("primary_security_id") else 0.2)

        # 5. Company size, via published index membership.
        if indices:
            best = max((INDEX_WEIGHT.get(name, 0.2) for name in indices), default=0.2)
            award("company_size", best)
        elif row.get("primary_security_id"):
            # Listed but in no index we track: genuinely small, not unknown.
            award("company_size", 0.15)
        else:
            skip("company_size", "no security identified")

        # 6. Sector importance, as weighted in config/sectors.yaml.
        if sector_importance is not None:
            # 1.0 is neutral; the file's range is roughly 0.7-1.3.
            award("sector_importance", min(float(sector_importance) / 1.3, 1.0))
        else:
            skip("sector_importance", "NSE publishes no sector for this security")

        # 7. National relevance: a government or regulatory counterparty makes
        #    an event matter beyond the single company.
        award("national_relevance", self._national_relevance(row))

        # 8. Event type.
        award("event_type", EVENT_TYPE_WEIGHT.get(row.get("event_type") or "", 0.3))

        # 9. Recency within the window.
        award("recency", self._recency(row, now=now))

        # 10. Materiality: a concrete, quantified event is more material than
        #     a procedural notice. Judged on stated value and event type only.
        award("materiality", self._materiality(row))

        # 11. Abnormal price/volume reaction - Phase 6.
        if has_market_data:
            award("abnormal_reaction", float(row.get("abnormal_reaction") or 0.0))
        else:
            skip("abnormal_reaction", "live market data arrives in Phase 6")

        result.value = (
            100.0 * result.earned / result.possible if result.possible else 0.0
        )
        return result

    # --- individual factors ------------------------------------------------

    def _national_relevance(self, row: dict[str, Any]) -> float:
        event_type = row.get("event_type") or ""
        if event_type in {
            "government_order", "government_policy", "tax_change",
            "interest_rates", "inflation", "regulatory_decision",
            "industry_regulation", "sebi", "rbi", "macro", "economic_indicator",
        }:
            return 1.0
        text = f"{row.get('canonical_headline') or ''} {row.get('canonical_summary') or ''}".lower()
        markers = (
            "ministry", "government", "cabinet", "parliament", "railway",
            "defence", "defense", "psu", "sebi", "rbi", "gst", "budget",
        )
        return 0.6 if any(marker in text for marker in markers) else 0.0

    def _recency(self, row: dict[str, Any], *, now: datetime | None) -> float:
        moment = from_db(row.get("event_at")) or from_db(row.get("first_seen_at"))
        if moment is None:
            # An undated item is not "old"; its time is simply unknown, and
            # it should not be ranked as though it were stale.
            return 0.5
        reference = now or now_utc()
        age_hours = (reference - moment).total_seconds() / 3600.0
        if age_hours <= 0:
            return 1.0
        return max(0.0, 1.0 - (age_hours / self.window_hours))

    def _materiality(self, row: dict[str, Any]) -> float:
        score = 0.0
        if row.get("financial_value"):
            score += 0.5
        elif row.get("financial_value_text"):
            # A stated amount we could not convert to rupees still shows the
            # event was quantified.
            score += 0.25
        event_type = row.get("event_type") or ""
        if EVENT_TYPE_WEIGHT.get(event_type, 0.0) >= 0.7:
            score += 0.5
        elif EVENT_TYPE_WEIGHT.get(event_type, 0.0) >= 0.5:
            score += 0.25
        return min(score, 1.0)


def event_type_display(event_type: str | None) -> str:
    """``big_order`` -> ``Big order``, for report text."""
    if not event_type:
        return "Uncategorised"
    parsed = EventType.parse(event_type)
    value = parsed.value if parsed else event_type
    return value.replace("_", " ").capitalize()


__all__ = [
    "ImportanceScorer",
    "Score",
    "EVENT_TYPE_WEIGHT",
    "STATUS_WEIGHT",
    "INDEX_WEIGHT",
    "FULL_VALUE_RUPEES",
    "event_type_display",
]
