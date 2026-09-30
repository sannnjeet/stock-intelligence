"""Historical analytics over stored events and their reactions (Phase 9).

Everything here is a description of what followed events that are already in
the database. Three rules run through it:

* **An observation is a stock-session, not an event.** Several events on the
  same stock and session share one price reaction; counting each would
  inflate the sample and credit every one of them - a routine filing
  included - with the whole move. Listing sessions (measured from an issue
  price) and compliance paperwork are set aside, and counted as set aside.
* **Every statistic states its sample**, and none is shown below
  ``history.min_sample`` (see :mod:`backend.history.stats`).
* **"After", never "because".** A return that followed an event is reported as
  following it. Nothing here claims the event caused it.

The spec's five research questions (section 11) are answered by
:meth:`HistoryAnalytics.questions`, each with the data it rests on.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable

from backend.database.base import Database
from backend.history.reactions import (
    HORIZONS,
    MARKET_SERIES,
    MAX_HORIZON,
    MEASURED_STATUSES,
    STATUS_TEXT,
)
from backend.history.stats import SampleRule, describe, share, spearman
from backend.models.enums import Sentiment, TimingRelation, TriggerType
from backend.ranking.importance import event_type_display
from backend.utils.timeutils import format_precision, from_db, to_ist

#: The horizons a caller may ask for: the reaction session, then 1-10 later.
ALLOWED_HORIZONS: tuple[int, ...] = (0, *HORIZONS)

#: Sessions after a stock was added to Hot Stocks at which it is measured.
WATCHLIST_HORIZONS: tuple[int, ...] = (1, 5, 20)

_OBSERVATION_SQL = """
    SELECT r.*, e.canonical_headline AS headline, s.nse_symbol, s.isin,
           s.company_name, COALESCE(sec.display_name, sec.sector) AS sector
    FROM event_reactions r
    JOIN events e ON e.id = r.event_id
    LEFT JOIN securities s ON s.id = r.security_id
    LEFT JOIN sectors sec ON sec.id = r.sector_id
"""


def _check_horizon(horizon: int) -> int:
    if horizon not in ALLOWED_HORIZONS:
        raise ValueError(f"horizon must be one of {ALLOWED_HORIZONS}")
    return horizon


def ret_column(horizon: int, *, excess: bool = False, basis: str = "ref_close") -> str:
    """The stored column for a horizon, basis and measure."""
    _check_horizon(horizon)
    if basis == "open":
        return "intraday_d0" if horizon == 0 else f"open_ret_d{horizon}"
    return f"{'excess_' if excess else ''}ret_d{horizon}"


def _priority(row: dict[str, Any]) -> tuple:
    """Which of several same-session events represents the session.

    The same order the calculator uses for ``cluster_lead``: substantive over
    paperwork, typed over untyped, more important, then earlier.
    """
    return (
        row.get("procedural") or 0,
        row.get("event_type") is None,
        -(row.get("importance_score") or 0.0),
        row.get("event_at") or "",
        row.get("event_id") or 0,
    )


def dedupe(rows: Iterable[dict[str, Any]], *, per_type: bool = False) -> list[dict[str, Any]]:
    """One row per stock-session (or per stock-session-type)."""
    chosen: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        key = (row["security_id"], row["reaction_date"])
        if per_type:
            key = (*key, row.get("event_type"))
        current = chosen.get(key)
        if current is None or _priority(row) < _priority(current):
            chosen[key] = row
    return list(chosen.values())


def observation_view(row: dict[str, Any]) -> dict[str, Any]:
    """The fields the History tab shows for one measured reaction."""
    at = from_db(row.get("event_at"))
    return {
        "event_id": row["event_id"],
        "headline": row.get("headline"),
        "event_at": row.get("event_at"),
        "event_at_display": format_precision(at, row.get("event_at_precision") or "unknown"),
        "event_type": row.get("event_type"),
        "event_type_display": event_type_display(row.get("event_type")),
        "confirmation_status": row.get("confirmation_status"),
        "sentiment": row.get("sentiment"),
        "importance_score": row.get("importance_score"),
        "security_id": row.get("security_id"),
        "nse_symbol": row.get("nse_symbol"),
        "isin": row.get("isin"),
        "company_name": row.get("company_name"),
        "sector": row.get("sector"),
        "was_watched": bool(row.get("was_watched")),
        "event_timing": row.get("event_timing"),
        "timing_ambiguous": bool(row.get("timing_ambiguous")),
        "reaction_date": row.get("reaction_date"),
        "ref_date": row.get("ref_date"),
        "ref_close": row.get("ref_close"),
        "gap_pct": row.get("gap_pct"),
        "ret_d0": row.get("ret_d0"),
        "intraday_d0": row.get("intraday_d0"),
        "market_ret_d0": row.get("market_ret_d0"),
        "excess_ret_d0": row.get("excess_ret_d0"),
        **{f"ret_d{h}": row.get(f"ret_d{h}") for h in HORIZONS},
        **{f"excess_ret_d{h}": row.get(f"excess_ret_d{h}") for h in HORIZONS},
        "volume_ratio_d0": row.get("volume_ratio_d0"),
        "pre_ret": row.get("pre_ret"),
        "pre_volume_ratio": row.get("pre_volume_ratio"),
        "peak_ret_d10": row.get("peak_ret_d10"),
        "peak_session_d10": row.get("peak_session_d10"),
        "sessions_available": row.get("sessions_available"),
        "cluster_size": row.get("cluster_size"),
        "listing_session": bool(row.get("listing_session")),
        "procedural": bool(row.get("procedural")),
        "reaction_status": row.get("status"),
        "reaction_status_reason": row.get("status_reason"),
    }


class HistoryAnalytics:
    """Read-only questions over ``event_reactions`` and friends."""

    def __init__(self, db: Database, settings, calendar=None) -> None:
        self.db = db
        self.settings = settings
        #: Needed only to place a watchlist addition against a session close.
        self.calendar = calendar
        self.rule = SampleRule.from_settings(settings)
        self.config = settings.history

    # ------------------------------------------------------------- loading

    def observations(
        self,
        *,
        where: str = "",
        params: list[Any] | None = None,
        include_confounders: bool = False,
    ) -> list[dict[str, Any]]:
        """Measured reactions, before de-duplication.

        Listing sessions and compliance paperwork are excluded unless asked
        for: neither is a reaction to news.
        """
        clauses = [f"r.status IN ({','.join('?' for _ in MEASURED_STATUSES)})"]
        values: list[Any] = list(MEASURED_STATUSES)
        if not include_confounders:
            clauses += ["r.listing_session = 0", "r.procedural = 0"]
        if where:
            clauses.append(f"({where})")
            values += params or []
        return [
            dict(row)
            for row in self.db.query(
                f"{_OBSERVATION_SQL} WHERE {' AND '.join(clauses)}", values
            )
        ]

    # ------------------------------------------------------------ coverage

    def coverage(self) -> dict[str, Any]:
        """How much history there is - shown above every statistic."""
        by_status = {
            row["status"]: row["n"]
            for row in self.db.query(
                "SELECT status, COUNT(*) AS n FROM event_reactions GROUP BY status"
            )
        }
        sessions = self.db.query_one(
            "SELECT COUNT(DISTINCT trading_date) AS n, MIN(trading_date) AS first, "
            "MAX(trading_date) AS last FROM daily_quotes"
        ) or {}
        excluded = self.db.query_one(
            f"""
            SELECT SUM(listing_session) AS listing, SUM(procedural) AS procedural
            FROM event_reactions
            WHERE status IN ({','.join('?' for _ in MEASURED_STATUSES)})
            """,
            list(MEASURED_STATUSES),
        ) or {}
        observations = dedupe(self.observations())
        confounded = sum(1 for row in observations if (row.get("cluster_size") or 1) > 1)
        last_computed = self.db.scalar("SELECT MAX(computed_at) FROM event_reactions")

        return {
            "events_considered": sum(by_status.values()),
            "by_status": [
                {"status": status, "count": count, "meaning": STATUS_TEXT.get(status, "")}
                for status, count in sorted(by_status.items(), key=lambda kv: -kv[1])
            ],
            "measured_events": sum(by_status.get(s, 0) for s in MEASURED_STATUSES),
            "observations": len(observations),
            "confounded_observations": confounded,
            "excluded_listing_sessions": int(excluded.get("listing") or 0),
            "excluded_procedural": int(excluded.get("procedural") or 0),
            "price_sessions_stored": int(sessions.get("n") or 0),
            "first_session": sessions.get("first"),
            "last_session": sessions.get("last"),
            "last_computed_at": last_computed,
            "rules": {
                "min_sample": self.rule.min_sample,
                "small_sample": self.rule.small_sample,
                "unusual_volume_ratio": self.config.unusual_volume_ratio,
                "major_move_pct": self.config.major_move_pct,
                "pre_move_pct": self.config.pre_move_pct,
                "pre_move_volume_ratio": self.config.pre_move_volume_ratio,
                "market_proxy": (
                    "median daily return of stored NSE "
                    f"{'/'.join(MARKET_SERIES)}-series stocks, chained over the same sessions"
                ),
            },
            "note": (
                "An observation is one stock on one reaction session. Several events "
                "sharing a session count once; listing sessions and compliance "
                "filings are set aside. Every figure is calculated from stored data "
                "only."
            ),
        }

    # -------------------------------------------------------------- search

    def search(
        self,
        *,
        text: str | None = None,
        symbol: str | None = None,
        event_type: str | None = None,
        confirmation_status: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        measured_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Previous events, with their reactions where measured.

        Every event is searchable, linked or not; an event with no reaction
        row comes back with its reaction fields empty and a reason.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if text:
            clauses.append("e.canonical_headline LIKE ?")
            params.append(f"%{text.strip()}%")
        if symbol:
            clauses.append("(UPPER(s.nse_symbol) = ? OR s.isin = ? OR s.bse_code = ?)")
            params += [symbol.strip().upper(), symbol.strip().upper(), symbol.strip()]
        if event_type:
            clauses.append("e.event_type = ?")
            params.append(event_type)
        if confirmation_status:
            clauses.append("e.confirmation_status = ?")
            params.append(confirmation_status.upper())
        if date_from:
            clauses.append("substr(COALESCE(e.event_at, e.first_seen_at), 1, 10) >= ?")
            params.append(date_from.isoformat())
        if date_to:
            clauses.append("substr(COALESCE(e.event_at, e.first_seen_at), 1, 10) <= ?")
            params.append(date_to.isoformat())
        if measured_only:
            clauses.append(f"r.status IN ({','.join('?' for _ in MEASURED_STATUSES)})")
            params += list(MEASURED_STATUSES)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        # The reaction row repeats several event columns (type, sentiment,
        # time...). They are NULL when no reaction exists, so the event's own
        # values are selected under their own names and applied last.
        rows = self.db.query(
            f"""
            SELECT r.*,
                   e.id AS ev_id, e.canonical_headline AS ev_headline,
                   COALESCE(e.event_at, e.first_seen_at) AS ev_at,
                   e.event_at_precision AS ev_precision, e.event_type AS ev_type,
                   e.confirmation_status AS ev_status, e.sentiment AS ev_sentiment,
                   e.importance_score AS ev_importance,
                   e.primary_security_id AS ev_security,
                   s.nse_symbol, s.isin, s.company_name,
                   COALESCE(sec.display_name, sec.sector) AS sector
            FROM events e
            LEFT JOIN securities s ON s.id = e.primary_security_id
            LEFT JOIN sectors sec ON sec.id = s.sector_id
            LEFT JOIN event_reactions r ON r.event_id = e.id
            {where}
            ORDER BY COALESCE(e.event_at, e.first_seen_at) DESC
            LIMIT ?
            """,
            params,
        )
        out = []
        for raw in rows:
            row = dict(raw)
            # What the event *is* comes from the event as it stands now; what
            # followed comes from the reaction row.
            row.update(
                event_id=raw["ev_id"],
                headline=raw["ev_headline"],
                event_at=raw["ev_at"],
                event_at_precision=raw["ev_precision"],
                event_type=raw["ev_type"],
                confirmation_status=raw["ev_status"],
                sentiment=raw["ev_sentiment"],
                importance_score=raw["ev_importance"],
                security_id=raw["ev_security"],
            )
            view = observation_view(row)
            if raw.get("status") is None:
                view["reaction_status"] = "not_computed" if raw["ev_security"] else "no_security"
                view["reaction_status_reason"] = (
                    "reactions have not been computed for this event yet"
                    if raw["ev_security"]
                    else "no single security was identified for this event"
                )
            out.append(view)
        return out

    # --------------------------------------------------------- by event type

    def by_event_type(self, *, horizon: int = 0) -> dict[str, Any]:
        """How stocks moved after each kind of event (spec Q1 and Q3)."""
        _check_horizon(horizon)
        rows = dedupe(
            self.observations(where="r.event_type IS NOT NULL"), per_type=True
        )
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(row["event_type"], []).append(row)

        threshold = self.config.unusual_volume_ratio
        result = []
        for event_type, members in groups.items():
            result.append(
                {
                    "event_type": event_type,
                    "event_type_display": event_type_display(event_type),
                    "observations": len(members),
                    "confounded": sum(1 for m in members if (m.get("cluster_size") or 1) > 1),
                    "return": describe((m.get(ret_column(horizon)) for m in members), self.rule),
                    "excess_return": describe(
                        (m.get(ret_column(horizon, excess=True)) for m in members), self.rule
                    ),
                    "gap": describe((m.get("gap_pct") for m in members), self.rule),
                    "volume_ratio": describe((m.get("volume_ratio_d0") for m in members), self.rule),
                    "unusual_volume": share(
                        (
                            None if m.get("volume_ratio_d0") is None
                            else m["volume_ratio_d0"] >= threshold
                            for m in members
                        ),
                        self.rule,
                    ),
                }
            )
        result.sort(key=lambda g: (-g["observations"], g["event_type"]))
        return {
            "horizon": horizon,
            "horizon_label": "reaction session" if horizon == 0 else f"{horizon} session(s) later",
            "groups": result,
            "rule": (
                "One observation per stock, reaction session and event type. Returns "
                "are measured from the last close before the event; excess return "
                "subtracts the market proxy over the same sessions."
            ),
        }

    # ------------------------------------------------------ similar events

    def event_detail(self, event_id: int, *, horizon: int = 0) -> dict[str, Any] | None:
        row = self.db.query_one(
            f"{_OBSERVATION_SQL} WHERE r.event_id = ?", [event_id]
        )
        event = self.db.query_one(
            """
            SELECT e.id, e.canonical_headline, e.event_at, e.event_at_precision,
                   e.event_type, e.confirmation_status, e.sentiment, e.importance_score,
                   e.primary_security_id, s.nse_symbol, s.isin, s.company_name
            FROM events e LEFT JOIN securities s ON s.id = e.primary_security_id
            WHERE e.id = ?
            """,
            [event_id],
        )
        if event is None:
            return None
        return {
            "event": {
                "id": event["id"],
                "headline": event["canonical_headline"],
                "event_at_display": format_precision(
                    from_db(event["event_at"]), event["event_at_precision"] or "unknown"
                ),
                "event_type": event["event_type"],
                "event_type_display": event_type_display(event["event_type"]),
                "confirmation_status": event["confirmation_status"],
                "sentiment": event["sentiment"],
                "nse_symbol": event["nse_symbol"],
                "isin": event["isin"],
                "company_name": event["company_name"],
            },
            "reaction": observation_view(dict(row)) if row else None,
            "similar": self.similar(event_id, horizon=horizon),
        }

    def similar(self, event_id: int, *, horizon: int = 0) -> dict[str, Any]:
        """What followed earlier events like this one.

        Similar means the same event type and, where the event has a
        direction, the same sentiment. Only events *before* this one count:
        "what happened historically" must not peek at what came after.
        Three tiers, narrowest first: this stock, this sector, any stock.
        """
        _check_horizon(horizon)
        base = self.db.query_one(
            """
            SELECT e.id, e.event_type, e.sentiment,
                   COALESCE(e.event_at, e.first_seen_at) AS at,
                   e.primary_security_id,
                   COALESCE(e.sector_id, s.sector_id) AS sector_id
            FROM events e LEFT JOIN securities s ON s.id = e.primary_security_id
            WHERE e.id = ?
            """,
            [event_id],
        )
        if base is None or not base["event_type"]:
            return {
                "available": False,
                "reason": "the event has no event type, so there is nothing to match it against",
                "tiers": [],
            }

        where = "r.event_type = ? AND r.event_at < ? AND r.event_id != ?"
        params: list[Any] = [base["event_type"], base["at"], event_id]
        sentiment_rule = "any sentiment"
        if base["sentiment"] in (Sentiment.POSITIVE.value, Sentiment.NEGATIVE.value):
            where += " AND r.sentiment = ?"
            params.append(base["sentiment"])
            sentiment_rule = f"{base['sentiment'].lower()} sentiment"
        candidates = dedupe(self.observations(where=where, params=params))

        tiers = []
        for name, keep in (
            ("same stock", lambda r: r["security_id"] == base["primary_security_id"]),
            ("same sector", lambda r: base["sector_id"] is not None and r["sector_id"] == base["sector_id"]),
            ("any stock", lambda r: True),
        ):
            members = [r for r in candidates if keep(r)]
            members.sort(key=lambda r: r.get("event_at") or "", reverse=True)
            tiers.append(
                {
                    "tier": name,
                    "observations": len(members),
                    "return": describe((m.get(ret_column(horizon)) for m in members), self.rule),
                    "excess_return": describe(
                        (m.get(ret_column(horizon, excess=True)) for m in members), self.rule
                    ),
                    "examples": [observation_view(m) for m in members[:15]],
                }
            )
        return {
            "available": True,
            "horizon": horizon,
            "rule": (
                f"same event type ({event_type_display(base['event_type'])}), "
                f"{sentiment_rule}, before this event; one observation per stock-session"
            ),
            "tiers": tiers,
        }

    # ------------------------------------------------------------- a stock

    def stock(self, security_id: int, *, horizon: int = 0) -> dict[str, Any] | None:
        """How one stock moved after its own events (spec Q2)."""
        security = self.db.query_one(
            """
            SELECT s.id, s.nse_symbol, s.isin, s.company_name,
                   COALESCE(sec.display_name, sec.sector) AS sector
            FROM securities s LEFT JOIN sectors sec ON sec.id = s.sector_id
            WHERE s.id = ?
            """,
            [security_id],
        )
        if security is None:
            return None
        rows = self.observations(where="r.security_id = ?", params=[security_id])
        typed = dedupe([r for r in rows if r.get("event_type")], per_type=True)
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in typed:
            groups.setdefault(row["event_type"], []).append(row)

        return {
            "security": dict(security),
            "horizon": horizon,
            "observations": len(dedupe(rows)),
            "by_event_type": [
                {
                    "event_type": event_type,
                    "event_type_display": event_type_display(event_type),
                    "observations": len(members),
                    "excess_return": describe(
                        (m.get(ret_column(horizon, excess=True)) for m in members), self.rule
                    ),
                }
                for event_type, members in sorted(groups.items(), key=lambda kv: -len(kv[1]))
            ],
            "events": self.search(
                symbol=security["nse_symbol"] or security["isin"], limit=200
            ) if (security["nse_symbol"] or security["isin"]) else [],
        }

    # ---------------------------------------------------- the five questions

    def questions(self) -> list[dict[str, Any]]:
        """Spec section 11's five research questions, answered from stored data."""
        return [
            self._q_similar_announcements(),
            self._q_stock_reactions(),
            self._q_unusual_volume(),
            self._q_movement_before_news(),
            self._q_move_duration(),
        ]

    def _q_similar_announcements(self) -> dict[str, Any]:
        table = self.by_event_type(horizon=0)
        usable = [g for g in table["groups"] if g["excess_return"]["sufficient"]]
        # The headline claim comes only from groups that are not small
        # samples: the largest of many small-sample medians is mostly noise.
        solid = [g for g in usable if g["excess_return"]["n"] >= self.rule.small_sample]
        if solid:
            top = max(solid, key=lambda g: abs(g["excess_return"]["median"]))
            answer = (
                f"{len(usable)} event type(s) have enough observations to summarise, "
                f"{len(solid)} of them at least {self.rule.small_sample}. Among those, the "
                f"largest typical reaction-session move beyond the market followed "
                f"'{top['event_type_display']}' events: median "
                f"{top['excess_return']['median']:+.2f}% over {top['observations']} "
                "stock-sessions. See the event-type table for all of them."
            )
        elif usable:
            answer = (
                f"{len(usable)} event type(s) have enough observations to summarise, but "
                f"none yet has {self.rule.small_sample}, so no single type is singled "
                "out. See the event-type table, where each carries its sample warning."
            )
        else:
            answer = (
                "No event type has enough observations yet "
                f"(at least {self.rule.min_sample} are needed)."
            )
        return {
            "id": "similar_announcements",
            "question": "What happened historically after similar announcements?",
            "answer": answer,
            "basis": table["rule"],
            "data": [
                {
                    "event_type_display": g["event_type_display"],
                    "observations": g["observations"],
                    "median_excess": g["excess_return"].get("median"),
                    "share_positive": g["excess_return"].get("share_positive"),
                }
                for g in usable
            ],
        }

    def _q_stock_reactions(self) -> dict[str, Any]:
        rows = dedupe(
            [r for r in self.observations(where="r.event_type IS NOT NULL")], per_type=True
        )
        counts: dict[tuple[int, str], int] = {}
        for row in rows:
            key = (row["security_id"], row["event_type"])
            counts[key] = counts.get(key, 0) + 1
        enough = sorted(
            {security for (security, _), n in counts.items() if n >= self.rule.min_sample}
        )
        return {
            "id": "stock_reactions",
            "question": "How did a stock react to similar events?",
            "answer": (
                f"{len(enough)} stock(s) have at least {self.rule.min_sample} observations "
                "of one event type. Open a stock from the search results to see its own "
                "history."
                if enough
                else (
                    f"No stock yet has {self.rule.min_sample} observations of a single "
                    "event type. A stock's own events can still be listed, without "
                    "statistics."
                )
            ),
            "basis": "per stock, per event type; one observation per stock-session",
            "data": {"stocks_with_enough_history": len(enough)},
        }

    def _q_unusual_volume(self) -> dict[str, Any]:
        table = self.by_event_type(horizon=0)
        threshold = self.config.unusual_volume_ratio
        usable = [g for g in table["groups"] if g["unusual_volume"]["sufficient"]]
        usable.sort(key=lambda g: -g["unusual_volume"]["share"])
        solid = [g for g in usable if g["unusual_volume"]["n"] >= self.rule.small_sample]
        if solid:
            top = solid[0]
            answer = (
                f"'{top['event_type_display']}' events were most often followed by "
                f"unusual volume (at least {threshold:g}x the stock's 20-session "
                f"average): {top['unusual_volume']['share']:.0%} of "
                f"{top['unusual_volume']['n']} stock-sessions (types with at least "
                f"{self.rule.small_sample} observations)."
            )
        elif usable:
            answer = (
                f"{len(usable)} event type(s) have a volume figure, but none yet has "
                f"{self.rule.small_sample} observations, so no single type is singled out."
            )
        else:
            answer = (
                "No event type has enough observations with a volume baseline yet. "
                "A baseline needs at least 5 prior stored sessions for the stock."
            )
        return {
            "id": "unusual_volume",
            "question": "Which news types produced unusual volume?",
            "answer": answer,
            "basis": (
                f"reaction-session volume at least {threshold:g}x the stock's own average "
                "over the 20 stored sessions before it"
            ),
            "data": [
                {
                    "event_type_display": g["event_type_display"],
                    "observations": g["unusual_volume"]["n"],
                    "share_unusual": g["unusual_volume"]["share"],
                    "median_volume_ratio": g["volume_ratio"].get("median"),
                }
                for g in usable
            ],
        }

    def _q_movement_before_news(self) -> dict[str, Any]:
        cfg = self.config
        rows = [
            r for r in dedupe(self.observations(where="r.timing_ambiguous = 0"))
            if r.get("excess_ret_d0") is not None
            and abs(r["excess_ret_d0"]) >= cfg.major_move_pct
        ]

        def moved_first(row: dict[str, Any]) -> bool | None:
            pre, vol = row.get("pre_ret"), row.get("pre_volume_ratio")
            if pre is None and vol is None:
                return None
            same_direction = (
                pre is not None
                and abs(pre) >= cfg.pre_move_pct
                and (pre > 0) == (row["excess_ret_d0"] > 0)
            )
            heavy = vol is not None and vol >= cfg.pre_move_volume_ratio
            return same_direction or heavy

        daily = share((moved_first(r) for r in rows), self.rule)

        relations = {
            row["timing_relation"]: row["n"]
            for row in self.db.query(
                "SELECT timing_relation, COUNT(*) AS n FROM investigations "
                "WHERE status = 'complete' AND timing_relation IS NOT NULL "
                "GROUP BY timing_relation"
            )
        }
        intraday_n = sum(relations.values())
        intraday = share(
            (
                [True] * relations.get(TimingRelation.MOVEMENT_BEFORE_NEWS.value, 0)
                + [False] * (intraday_n - relations.get(TimingRelation.MOVEMENT_BEFORE_NEWS.value, 0))
            ),
            self.rule,
        )

        parts = []
        if daily["sufficient"]:
            if daily["warning"]:
                parts.append(f"({daily['warning']})")
            parts.append(
                f"Of {daily['n']} major moves after news (at least {cfg.major_move_pct:g}% "
                f"beyond the market), {daily['share']:.0%} were preceded by a session that "
                f"had already moved at least {cfg.pre_move_pct:g}% the same way or traded "
                f"at least {cfg.pre_move_volume_ratio:g}x normal volume."
            )
        else:
            parts.append(
                f"Too few major moves after news to say from daily data ({daily['n']}; "
                f"{self.rule.min_sample} needed)."
            )
        if intraday["sufficient"]:
            parts.append(
                f"Intraday, {intraday['share']:.0%} of {intraday['n']} completed "
                "investigations found the movement began before the news."
            )
        else:
            parts.append(
                f"Intraday timing comes from investigations; {intraday_n} have a timing "
                "result, too few to summarise. Intraday detection needs a live feed."
            )
        return {
            "id": "movement_before_news",
            "question": "How often did movement begin before news?",
            "answer": " ".join(parts),
            "basis": (
                "daily: the session before the reaction session, for moves whose event "
                "time is unambiguous; intraday: completed investigations' timing result"
            ),
            "data": {"daily": daily, "intraday": intraday, "intraday_relations": relations},
        }

    def _q_move_duration(self) -> dict[str, Any]:
        cfg = self.config
        alerts = self.db.query(
            "SELECT start_time, trigger_time FROM movement_alerts WHERE trigger_type = ?",
            [TriggerType.PRICE_WINDOW.value],
        )
        minutes = []
        for alert in alerts:
            start, trigger = from_db(alert["start_time"]), from_db(alert["trigger_time"])
            if start and trigger and trigger >= start:
                minutes.append((trigger - start).total_seconds() / 60.0)
        intraday = describe(minutes, self.rule)

        full = [
            r for r in dedupe(self.observations(where="r.sessions_available >= ?", params=[MAX_HORIZON]))
            if r.get("peak_ret_d10") is not None and abs(r["peak_ret_d10"]) >= cfg.major_move_pct
        ]
        sessions = describe((r.get("peak_session_d10") for r in full), self.rule)

        parts = []
        if intraday["sufficient"]:
            parts.append(
                f"Intraday: {intraday['n']} price-window alerts took a median of "
                f"{intraday['median']:.0f} minutes from the start of the move to the trigger."
            )
        else:
            parts.append(
                f"Intraday: {intraday['n']} price-window alert(s), too few to summarise. "
                "These need a live feed; end-of-day data cannot time a move within a day."
            )
        if sessions["sufficient"]:
            if sessions["warning"]:
                parts.append(f"(Daily: {sessions['warning']}.)")
            parts.append(
                f"Daily: of {sessions['n']} moves that reached at least "
                f"{cfg.major_move_pct:g}% within {MAX_HORIZON} sessions, the largest "
                f"cumulative move came a median of {sessions['median']:.0f} session(s) "
                "after the reaction session (0 = on the reaction session itself)."
            )
        else:
            parts.append(
                f"Daily: {sessions['n']} major move(s) with a full {MAX_HORIZON}-session "
                "window stored, too few to summarise."
            )
        return {
            "id": "move_duration",
            "question": "How long did major moves take to develop?",
            "answer": " ".join(parts),
            "basis": (
                "intraday: movement alerts' start-to-trigger time; daily: the session of "
                f"the largest cumulative move within {MAX_HORIZON} sessions"
            ),
            "data": {"intraday_minutes": intraday, "daily_peak_session": sessions},
        }

    # ------------------------------------------------ is the ranking useful?

    def calibration(self, *, horizon: int = 0) -> dict[str, Any]:
        """Did higher-ranked events go with larger moves?

        A check on this system's own importance score, not on any stock: if
        the score ranks events the market then barely moved on above ones it
        moved hard on, that is worth knowing. Rank correlation, plus the same
        comparison in five equal-sized buckets.
        """
        _check_horizon(horizon)
        column = ret_column(horizon, excess=True)
        rows = [
            r for r in dedupe(self.observations())
            if r.get("importance_score") is not None and r.get(column) is not None
        ]
        rows.sort(key=lambda r: r["importance_score"])
        n = len(rows)
        rho = spearman(
            [r["importance_score"] for r in rows], [abs(r[column]) for r in rows]
        ) if n >= self.rule.min_sample else None

        buckets = []
        if n >= self.rule.min_sample * 5:
            size = n / 5
            for b in range(5):
                members = rows[round(b * size) : round((b + 1) * size)]
                buckets.append(
                    {
                        "bucket": b + 1,
                        "importance_from": members[0]["importance_score"],
                        "importance_to": members[-1]["importance_score"],
                        "abs_excess": describe((abs(m[column]) for m in members), self.rule),
                        "unusual_volume": share(
                            (
                                None if m.get("volume_ratio_d0") is None
                                else m["volume_ratio_d0"] >= self.config.unusual_volume_ratio
                                for m in members
                            ),
                            self.rule,
                        ),
                    }
                )

        if rho is None and n < self.rule.min_sample:
            reading = (
                f"Too few scored observations to compare ({n}; "
                f"{self.rule.min_sample} needed)."
            )
        elif rho is None:
            reading = (
                f"All {n} observations have the same importance score or the same "
                "move, so there is no ranking to compare."
            )
        else:
            strength = (
                "no meaningful" if abs(rho) < 0.1
                else "a weak" if abs(rho) < 0.3
                else "a moderate" if abs(rho) < 0.5
                else "a strong"
            )
            direction = "" if abs(rho) < 0.1 else (" positive" if rho > 0 else " negative")
            reading = (
                f"Across {n} stock-sessions, the importance score and the size of the "
                f"move beyond the market that followed show {strength}{direction} rank "
                f"relationship (Spearman {rho:+.2f})."
            )

        sentiments = []
        for label in (Sentiment.POSITIVE, Sentiment.NEGATIVE, Sentiment.NEUTRAL):
            members = [r for r in rows if r.get("sentiment") == label.value]
            agree = None
            if label is not Sentiment.NEUTRAL:
                # Did the move beyond the market go the way the label reads?
                agree = share(
                    (
                        (m[column] > 0) == (label is Sentiment.POSITIVE)
                        for m in members
                        if m[column] != 0
                    ),
                    self.rule,
                )
            sentiments.append(
                {
                    "sentiment": label.value,
                    "excess_return": describe((m[column] for m in members), self.rule),
                    "direction_agreed": agree,
                }
            )

        return {
            "horizon": horizon,
            "observations": n,
            "spearman": rho,
            "reading": reading,
            "buckets": buckets,
            "sentiment": sentiments,
            "note": (
                "Measures whether the ranking and the sentiment label lined up with what "
                "followed. It says nothing about whether any event caused a move."
            ),
        }

    # ------------------------------------------------- watched stocks after

    def watchlist_after_added(self, *, user_id: int | None = None) -> dict[str, Any]:
        """How each Hot Stocks entry moved after it was added.

        Spec section 17 keeps removed entries for exactly this. Measured from
        the last close before the stock was added, chained through NSE's
        adjusted ``prev_close``, and against the same market proxy.
        ``user_id`` keeps it to one account's list.
        """
        mine = " WHERE w.user_id = ?" if user_id is not None else ""
        entries = self.db.query(
            f"""
            SELECT w.id, w.security_id, w.added_at, w.removed_at, w.pinned,
                   s.nse_symbol, s.company_name
            FROM watchlist w JOIN securities s ON s.id = w.security_id{mine}
            ORDER BY w.added_at DESC
            """,
            [user_id] if user_id is not None else [],
        )
        dates = [
            date.fromisoformat(r["trading_date"])
            for r in self.db.query(
                "SELECT DISTINCT trading_date FROM daily_quotes ORDER BY trading_date"
            )
        ]
        market = self._market_by_day()

        out = []
        for entry in entries:
            added = from_db(entry["added_at"])
            view: dict[str, Any] = {
                "security_id": entry["security_id"],
                "nse_symbol": entry["nse_symbol"],
                "company_name": entry["company_name"],
                "added_at": entry["added_at"],
                "removed_at": entry["removed_at"],
                "active": entry["removed_at"] is None,
            }
            quotes = {
                date.fromisoformat(r["trading_date"]): r
                for r in self.db.query(
                    "SELECT trading_date, prev_close, close FROM daily_quotes "
                    "WHERE security_id = ?",
                    [entry["security_id"]],
                )
            }
            # The first stored session that closed after the stock was added:
            # added before a session's close, that session is the first one
            # it was watched through.
            start = None
            if added is not None:
                for i, day in enumerate(dates):
                    if day < to_ist(added).date():
                        continue
                    close_at = self._close_at(day)
                    if close_at is not None and close_at > added:
                        start = i
                        break
            if start is None:
                view["status"] = "awaiting_price_data"
                view["reason"] = "no session has closed since the stock was added"
                out.append(view)
                continue

            path, mkt = [1.0], [1.0]
            for step in range(max(WATCHLIST_HORIZONS)):
                position = start + step
                if position >= len(dates):
                    break
                day = dates[position]
                quote = quotes.get(day)
                if quote is None or not quote["prev_close"] or not quote["close"]:
                    break
                path.append(path[-1] * quote["close"] / quote["prev_close"])
                mkt.append(mkt[-1] * (1.0 + market.get(day, 0.0)) if day in market else float("nan"))
            view["sessions_available"] = len(path) - 1
            for h in WATCHLIST_HORIZONS:
                if h < len(path):
                    view[f"ret_s{h}"] = (path[h] - 1.0) * 100.0
                    if mkt[h] == mkt[h]:  # not NaN
                        view[f"excess_s{h}"] = (path[h] - mkt[h]) * 100.0
            view["status"] = "complete" if len(path) - 1 >= max(WATCHLIST_HORIZONS) else "partial"
            view["reason"] = f"{len(path) - 1} session(s) since added are stored"
            out.append(view)

        return {
            "horizons": list(WATCHLIST_HORIZONS),
            "entries": out,
            "note": (
                "Return from the last close before each stock was added, and beyond the "
                "market proxy. Removed entries are kept and included."
            ),
        }

    def _close_at(self, day: date) -> datetime | None:
        """When ``day``'s session closed, from the NSE calendar."""
        if self.calendar is None:
            return None
        try:
            return self.calendar.session(day).close_at
        except Exception:  # CalendarError for an uncovered year
            return None

    def _market_by_day(self) -> dict[date, float]:
        import statistics

        placeholders = ",".join("?" for _ in MARKET_SERIES)
        by_day: dict[date, list[float]] = {}
        for row in self.db.query(
            f"""
            SELECT d.trading_date, d.close, d.prev_close
            FROM daily_quotes d JOIN securities s ON s.id = d.security_id
            WHERE s.series IN ({placeholders}) AND d.close > 0 AND d.prev_close > 0
            """,
            list(MARKET_SERIES),
        ):
            by_day.setdefault(date.fromisoformat(row["trading_date"]), []).append(
                row["close"] / row["prev_close"] - 1.0
            )
        return {day: statistics.median(v) for day, v in by_day.items() if v}


__all__ = [
    "ALLOWED_HORIZONS",
    "HistoryAnalytics",
    "WATCHLIST_HORIZONS",
    "dedupe",
    "observation_view",
    "ret_column",
]
