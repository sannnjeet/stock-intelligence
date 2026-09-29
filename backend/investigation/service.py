"""Run an investigation, store it, and render it the way the spec shows it.

The text renderer exists because the spec gives a worked example of the output
(section 8) and the wording is part of the requirement, not decoration. Keeping
it here means the API, the dashboard and any alert update all read from one
renderer rather than each inventing their own phrasing.
"""

from __future__ import annotations

from typing import Any

from backend.database.base import Database
from backend.database.repositories.investigations import InvestigationRepository
from backend.investigation.engine import SOURCE_GROUPS, Investigation, InvestigationEngine
from backend.investigation.timing import describe_delta
from backend.models.enums import ConfirmationStatus
from backend.movement_scanner.alerts import MovementAlertRepository
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import to_ist

logger = get_logger(__name__)


class InvestigationService:
    """Investigate, persist, and link back to the alert that started it."""

    def __init__(self, db: Database, *, engine: InvestigationEngine | None = None) -> None:
        self.db = db
        self.engine = engine or InvestigationEngine(db)
        self.repo = InvestigationRepository(db)
        self.alerts = MovementAlertRepository(db)

    def investigate_alert(
        self, alert_id: int, *, store: bool = True, reuse: bool = True
    ) -> Investigation | None:
        """Investigate a movement alert.

        ``reuse`` returns the stored investigation when one already exists for
        this alert, so re-opening the page does not re-run the search.
        """
        if reuse:
            existing = self.repo.for_alert(alert_id)
            if existing is not None:
                loaded = self.load(int(existing["id"]))
                if loaded is not None:
                    return loaded

        investigation = self.engine.investigate_alert(alert_id)
        if investigation is None:
            return None

        if store:
            investigation_id = self.repo.store(investigation)
            # The alert points at its investigation, so the movers list can
            # link straight to it.
            self.alerts.link_investigation(alert_id, investigation_id)
        logger.info(
            "investigation for alert %s: %s", alert_id, investigation.summary()
        )
        return investigation

    def investigate_security(
        self, security_id: int, *, store: bool = True, **kwargs: Any
    ) -> Investigation:
        """Investigate a security directly, without a movement alert.

        Used by the dashboard's "why is this moving?" action on a stock that
        has not triggered a rule.
        """
        investigation = self.engine.investigate(security_id=security_id, **kwargs)
        if store:
            self.repo.store(investigation)
        return investigation

    def load(self, investigation_id: int) -> Investigation | None:
        """Rebuild a stored investigation from its saved payload."""
        row = self.repo.with_security(investigation_id)
        if row is None:
            return None
        payload = self.repo.load_json(row["findings_json"], None)
        if not isinstance(payload, dict):
            return None
        return _StoredInvestigation(payload, investigation_id=investigation_id)


class _StoredInvestigation:
    """A stored investigation, presenting the same surface as a fresh one.

    Only what the API and the renderer read is exposed. It is deliberately not
    a full :class:`Investigation`: reconstructing one would invite code that
    mutates a stored record as though it were live.
    """

    def __init__(self, payload: dict[str, Any], *, investigation_id: int) -> None:
        self._payload = dict(payload)
        self._payload["investigation_id"] = investigation_id
        self.investigation_id = investigation_id

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)

    def __getattr__(self, name: str) -> Any:
        if name in self._payload:
            return self._payload[name]
        raise AttributeError(name)


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #

def render_investigation(payload: dict[str, Any]) -> str:
    """The spec's own layout (section 8), as plain text.

    Every line describes evidence. Nothing here says a piece of news caused a
    move; where the timing rules that out, it says so.
    """
    movement = payload.get("movement") or {}
    counts = payload.get("counts") or {}
    timeline = payload.get("timeline") or {}

    name = payload.get("symbol") or payload.get("company_name") or "this stock"
    out = [f"WHY IS {str(name).upper()} MOVING?", ""]

    change = movement.get("change_pct")
    out.append("Price:")
    out.append(f"{change:+.2f}%" if change is not None else "change not known")
    out.append("")

    start = timeline.get("movement_start_display")
    trigger = timeline.get("movement_trigger_display")
    out.append("Window:")
    if start and trigger:
        out.append(f"{start} -> {trigger} IST")
    elif start:
        out.append(f"from {start} IST")
    else:
        out.append("movement window not known")
    out.append("")

    ratio = movement.get("volume_ratio")
    out.append("Volume:")
    if ratio is not None:
        out.append(f"{ratio:.1f}x normal")
    else:
        # Named rather than left blank: an absent baseline is not "normal".
        out.append("no volume baseline available, so this cannot be judged")
    out.append("")

    out.append("News:")
    if counts.get("total"):
        for label, key in (
            ("confirmed announcement", "confirmed"),
            ("reported article", "reported"),
            ("unconfirmed public lead", "unconfirmed"),
            ("rumour", "rumour"),
        ):
            number = int(counts.get(key) or 0)
            if number:
                plural = "s" if number != 1 else ""
                out.append(f"{number} {label}{plural}")
    else:
        out.append("nothing found in the collected sources")
    out.append("")

    findings = payload.get("findings") or []
    if findings:
        out.append("Evidence, closest in time first:")
        ordered = sorted(
            findings,
            key=lambda f: abs(f.get("delta_seconds") or 10**9),
        )
        for finding in ordered[:10]:
            status = finding.get("status")
            tag = "" if status == ConfirmationStatus.CONFIRMED.value else f" [{status}]"
            out.append(f"- {finding.get('headline')}{tag}")
            out.append(
                f"    {finding.get('timing_text')} · "
                f"{', '.join(finding.get('sources') or []) or 'source not recorded'}"
            )
        out.append("")

    sources = payload.get("sources_checked") or {}
    if sources:
        out.append("Sources checked:")
        for group in SOURCE_GROUPS:
            found = int(sources.get(group) or 0)
            out.append(f"- {group}: {found} found" if found else f"- {group}: nothing found")
        out.append("")

    unavailable = payload.get("unavailable") or []
    if unavailable:
        out.append("Could not be checked:")
        for item in unavailable:
            out.append(f"- {item}")
        out.append("")

    out.append("Status:")
    out.append(payload.get("conclusion") or "no conclusion recorded")

    peers = payload.get("peer_movers") or []
    if peers:
        out.append("")
        out.append(f"Others in the same sector moving: {', '.join(peers[:10])}")

    out.append("")
    out.append(
        "This is an evidence summary, not a causal claim. Timing shows what "
        "happened first; it does not establish why."
    )
    return "\n".join(out)


__all__ = ["InvestigationService", "render_investigation"]
