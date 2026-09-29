"""Attach what has been collected to the securities it is about.

Runs after collection. Four jobs, in this order because each feeds the next:

1. **Learn BSE scrip codes from BSE filings.** BSE's scrip master is not
   downloadable without a browser session, so the codes arrive in the titles
   of its announcements ("Nalin Lease Finance Ltd (531212)"). Resolving the
   company name against the NSE-seeded master and attaching the code is what
   finally makes the spec's own example work - "Reliance Industries",
   "RELIANCE" and "500325" all landing on one security.
2. **Link official filings**, which state their own identity, so this is
   lookup rather than inference.
3. **Link corporate actions**, filling the ``security_id`` Phase 3 had to
   leave null.
4. **Link events**, from the articles behind them. An event whose subject
   cannot be identified is left unlinked and counted - the spec would rather
   show "not identified" than attach news to the wrong company.

Nothing here guesses. Every link comes from a :class:`Resolution` that
produced exactly one candidate; an ambiguous one is counted and skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from backend.database.base import Database, DatabaseError
from backend.database.repositories.base import BaseRepository
from backend.database.repositories.securities import (
    ALIAS_FORMER_ISIN,
    SecurityRepository,
    alias_key,
)
from backend.entities import isin as isin_rules
from backend.entities.resolver import EntityResolver
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Adoption decisions already logged by this process. The step runs after
#: every collection; the same skipped ISIN is explained once, not every run.
_EXPLAINED: set[tuple[str, str]] = set()


@dataclass(slots=True)
class LinkReport:
    """What one linking pass attached, and what it could not."""

    securities_from_filings: int = 0
    #: Superseded ISINs recorded against the security they belong to.
    former_isins_recorded: int = 0
    #: Stated ISINs not adopted, each with its reason (see adoption_skips).
    adoptions_skipped: int = 0
    adoption_skips: list[str] = field(default_factory=list)
    bse_codes_learnt: int = 0
    announcements_linked: int = 0
    announcements_unresolved: int = 0
    actions_linked: int = 0
    actions_unresolved: int = 0
    events_linked: int = 0
    events_ambiguous: int = 0
    events_unresolved: int = 0
    #: Events left deliberately unattached because they are market-wide -
    #: exchange notices, which are about the market rather than one company.
    events_market_wide: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts: list[str] = []
        if self.securities_from_filings:
            parts.append(
                f"{self.securities_from_filings} securities recorded from filings "
                "that the equity lists do not cover"
            )
        if self.former_isins_recorded:
            parts.append(
                f"{self.former_isins_recorded} superseded ISINs recorded against "
                "their current security"
            )
        if self.adoptions_skipped:
            parts.append(
                f"{self.adoptions_skipped} stated ISINs not adopted (reasons logged)"
            )
        if self.bse_codes_learnt:
            parts.append(f"{self.bse_codes_learnt} BSE codes learnt from filings")
        parts.append(
            f"{self.announcements_linked} filings linked"
            + (f" ({self.announcements_unresolved} unresolved)" if self.announcements_unresolved else "")
        )
        parts.append(
            f"{self.actions_linked} corporate actions linked"
            + (f" ({self.actions_unresolved} unresolved)" if self.actions_unresolved else "")
        )
        if self.events_market_wide:
            parts.append(
                f"{self.events_market_wide} exchange notices left market-wide"
            )
        parts.append(
            f"{self.events_linked} events linked"
            + (
                f" ({self.events_ambiguous} ambiguous, {self.events_unresolved} not identified)"
                if (self.events_ambiguous or self.events_unresolved)
                else ""
            )
        )
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "securities_from_filings": self.securities_from_filings,
            "former_isins_recorded": self.former_isins_recorded,
            "adoptions_skipped": self.adoptions_skipped,
            "adoption_skips": self.adoption_skips,
            "bse_codes_learnt": self.bse_codes_learnt,
            "announcements_linked": self.announcements_linked,
            "announcements_unresolved": self.announcements_unresolved,
            "actions_linked": self.actions_linked,
            "actions_unresolved": self.actions_unresolved,
            "events_linked": self.events_linked,
            "events_ambiguous": self.events_ambiguous,
            "events_unresolved": self.events_unresolved,
            "events_market_wide": self.events_market_wide,
            "errors": self.errors,
        }


class EntityLinker:
    """Connects articles, filings, actions and events to securities."""

    def __init__(self, db: Database, *, resolver: EntityResolver | None = None) -> None:
        self.db = db
        self.resolver = resolver or EntityResolver(db)
        self.securities = SecurityRepository(db)

    def run(self, *, limit: int | None = None) -> LinkReport:
        """Link everything not yet linked."""
        report = LinkReport()
        for step in (
            self._adopt_filed_securities,
            self._learn_bse_codes,
            self._link_announcements,
            self._link_corporate_actions,
            self._link_events,
        ):
            try:
                step(report, limit)
            except Exception as exc:
                report.errors.append(f"{step.__name__}: {type(exc).__name__}: {exc}")
                logger.exception("entity linking step %s failed: %s", step.__name__, exc)
        logger.info("entity linking: %s", report.summary())
        return report

    # --- 0. securities the equity lists do not cover -----------------------

    def _adopt_filed_securities(self, report: LinkReport, limit: int | None) -> None:
        """Act on filings that state an ISIN the security master lacks.

        A company that has been delisted or suspended still files with the
        exchange, and NSE's announcement API states its ISIN, symbol and name
        outright - it is simply no longer in ``EQUITY_L.csv``. Recording it is
        not inventing a security: every field comes from the exchange. It is
        marked ``listed = 0`` so nothing mistakes it for a currently listed
        stock, and the filing then resolves like any other.

        Not every unknown ISIN is such a company. NSE's feed also states a
        listed company's *superseded* ISIN (from before a split or
        face-value change), a bond ISIN, or a placeholder. Each is decided on
        its own evidence by :meth:`_adopt_one`, and a failure on one is
        recorded and skipped - it never stops the rest.
        """
        rows = self.db.query(
            f"""
            SELECT UPPER(TRIM(json_extract(raw_metadata_json, '$.isin'))) AS isin,
                   UPPER(TRIM(json_extract(raw_metadata_json, '$.symbol'))) AS symbol,
                   TRIM(json_extract(raw_metadata_json, '$.company_name')) AS company_name,
                   MAX(security_id IS NULL) AS has_unlinked,
                   COUNT(*) AS filings
            FROM announcements
            WHERE json_extract(raw_metadata_json, '$.isin') IS NOT NULL
              AND json_extract(raw_metadata_json, '$.company_name') IS NOT NULL
              AND UPPER(TRIM(json_extract(raw_metadata_json, '$.isin')))
                  NOT IN (SELECT isin FROM securities WHERE isin IS NOT NULL)
              AND UPPER(TRIM(json_extract(raw_metadata_json, '$.isin')))
                  NOT IN (SELECT normalized FROM security_aliases
                          WHERE alias_type = '{ALIAS_FORMER_ISIN}')
            GROUP BY 1, 2, 3
            """
        )
        created = 0
        for row in rows:
            isin = isin_rules.normalise(row["isin"])
            try:
                outcome, reason = self._adopt_one(
                    isin,
                    (row["symbol"] or "").strip().upper() or None,
                    (row["company_name"] or "").strip(),
                    has_unlinked=bool(row["has_unlinked"]),
                )
            except DatabaseError as exc:
                # One bad row is that row's problem, not the step's.
                outcome, reason = "skipped", f"database refused it: {exc}"

            if outcome == "created":
                created += 1
            elif outcome == "former_isin":
                report.former_isins_recorded += 1
            elif outcome == "skipped":
                report.adoptions_skipped += 1
                text = f"{isin} ({row['symbol'] or 'no symbol'}, {row['filings']} filing(s)): {reason}"
                if len(report.adoption_skips) < 50:
                    report.adoption_skips.append(text)
                self._explain(isin, outcome, f"not adopting {text}")
            if outcome == "former_isin":
                self._explain(isin, outcome, reason)

        report.securities_from_filings = created
        if created or report.former_isins_recorded:
            self.resolver.clear_cache()

    def _adopt_one(
        self, isin: str, symbol: str | None, name: str, *, has_unlinked: bool
    ) -> tuple[str, str]:
        """Decide one stated ISIN. Returns ``(outcome, reason)``.

        ``outcome`` is ``created``, ``former_isin``, ``skipped`` or ``nothing``
        (every filing stating it is already linked, and it is not evidence of
        anything to record).
        """
        # Filings that are already linked need no new security; they are only
        # read for a superseded ISIN worth recording.
        def skip(reason: str) -> tuple[str, str]:
            return ("skipped", reason) if has_unlinked else ("nothing", reason)

        if not name:
            return skip("the filing states no company name")
        if not isin_rules.is_valid(isin):
            return skip("not a valid ISIN (format or check digit)")
        kind = isin_rules.security_type(isin)
        if kind is not None and kind != isin_rules.EQUITY_SHARES:
            return skip(
                f"an ISIN for {isin_rules.describe_type(kind)}, not equity shares; "
                "a listed security is not created from it"
            )

        # Whoever holds the stated symbol, listed or not: the UNIQUE
        # constraint on nse_symbol does not care about status.
        holder = (
            self.db.query_one(
                "SELECT * FROM securities WHERE UPPER(nse_symbol) = ?", [symbol]
            )
            if symbol
            else None
        )
        if holder is not None:
            held = holder["isin"] or ""
            superseded = (
                isin_rules.same_issue_family(isin, held)
                and (isin_rules.serial(isin) or 0) < (isin_rules.serial(held) or 0)
                and alias_key(name) == alias_key(holder["company_name"] or "")
            )
            if superseded:
                self.securities.aliases.add(
                    security_id=int(holder["id"]),
                    alias=isin,
                    alias_type=ALIAS_FORMER_ISIN,
                    source="nse_announcements",
                )
                return (
                    "former_isin",
                    f"NSE states {isin} for {symbol}; the security master has {held}. "
                    "Same issuer and security type, earlier serial, same name: a "
                    f"superseded ISIN of {holder['company_name']}, recorded against it",
                )
            if isin_rules.same_issue_family(isin, held):
                why = (
                    "a later serial than the master's - the master may be out of date, "
                    "which the daily security-master refresh corrects"
                    if (isin_rules.serial(isin) or 0) > (isin_rules.serial(held) or 0)
                    else "a different company name"
                )
            else:
                why = "a different issuer code"
            return skip(
                f"symbol {symbol} already belongs to {holder['company_name']} ({held}); "
                f"the stated ISIN has {why}. Two companies are never merged and a "
                "second security is not created under a taken symbol"
            )

        if not has_unlinked:
            return "nothing", "every filing stating it is already linked"

        security_id, was_created, _ = self.securities.upsert_from_exchange(
            isin=isin,
            nse_symbol=symbol,
            company_name=name,
        )
        if was_created:
            # Not on the current equity list, so not currently listed.
            self.securities.update_by_id(
                int(security_id),
                {"listed": 0, "updated_at": self.securities.ts()},
            )
            # No symbol_history row: nothing changed identity here, the
            # security was simply recorded for the first time, and
            # change_type has no value that honestly describes that.
            return "created", "recorded from the identity the filing states"
        return "nothing", "already recorded"

    @staticmethod
    def _explain(isin: str, outcome: str, message: str) -> None:
        """Log a decision once per process: the step runs after every collection."""
        key = (isin, outcome)
        if key in _EXPLAINED:
            logger.debug("entity linking: %s", message)
            return
        _EXPLAINED.add(key)
        logger.info("entity linking: %s", message)

    # --- 1. BSE codes ------------------------------------------------------

    def _learn_bse_codes(self, report: LinkReport, limit: int | None) -> None:
        """Attach BSE scrip codes taken from BSE filing titles.

        Only an unambiguous company-name match is used. A code is never
        attached to a security that already has a *different* one - that would
        mean two companies resolved to the same row, which is a signal to
        investigate rather than something to overwrite.
        """
        rows = self.db.query(
            """
            SELECT DISTINCT
                   json_extract(raw_metadata_json, '$.bse_code')     AS bse_code,
                   json_extract(raw_metadata_json, '$.company_name') AS company_name
            FROM announcements
            WHERE exchange = 'BSE'
              AND json_extract(raw_metadata_json, '$.bse_code') IS NOT NULL
              AND json_extract(raw_metadata_json, '$.company_name') IS NOT NULL
            """
        )
        for row in rows:
            code = str(row["bse_code"]).strip()
            name = str(row["company_name"]).strip()
            if not code or not name:
                continue
            if self.securities.by_bse_code(code) is not None:
                continue

            resolution = self.resolver.resolve(name)
            if not resolution.resolved:
                continue

            security_id = resolution.security_id
            existing = self.securities.get(int(security_id))
            if existing is None:
                continue
            if existing["bse_code"] and str(existing["bse_code"]).strip() != code:
                logger.debug(
                    "not overwriting BSE code %s on %s with %s",
                    existing["bse_code"], existing["company_name"], code,
                )
                continue

            self.securities.set_bse_code(int(security_id), code, source="bse_announcements")
            report.bse_codes_learnt += 1

        if report.bse_codes_learnt:
            # Those codes are now resolvable, and cached misses are stale.
            self.resolver.clear_cache()

    # --- 2. official filings ----------------------------------------------

    def _link_announcements(self, report: LinkReport, limit: int | None) -> None:
        sql = """
            SELECT id, raw_metadata_json
            FROM announcements
            WHERE security_id IS NULL
            ORDER BY id DESC
        """
        params: list[Any] = []
        if limit:
            sql += " LIMIT ?"
            params.append(limit)

        for row in self.db.query(sql, params):
            metadata = BaseRepository.load_json(row["raw_metadata_json"], {}) or {}
            if not isinstance(metadata, dict):
                report.announcements_unresolved += 1
                continue
            resolution = self.resolver.resolve_announcement(metadata)
            if not resolution.resolved:
                report.announcements_unresolved += 1
                continue
            self.db.execute(
                "UPDATE announcements SET security_id = ? WHERE id = ?",
                [resolution.security_id, row["id"]],
            )
            report.announcements_linked += 1

    # --- 3. corporate actions ----------------------------------------------

    def _link_corporate_actions(self, report: LinkReport, limit: int | None) -> None:
        sql = """
            SELECT id, isin, symbol, company_name
            FROM corporate_actions
            WHERE security_id IS NULL
            ORDER BY id DESC
        """
        params: list[Any] = []
        if limit:
            sql += " LIMIT ?"
            params.append(limit)

        for row in self.db.query(sql, params):
            resolution = self.resolver.resolve_announcement(
                {
                    "isin": row["isin"],
                    "symbol": row["symbol"],
                    "company_name": row["company_name"],
                }
            )
            if not resolution.resolved:
                report.actions_unresolved += 1
                continue
            self.db.execute(
                "UPDATE corporate_actions SET security_id = ? WHERE id = ?",
                [resolution.security_id, row["id"]],
            )
            report.actions_linked += 1

    # --- 4. events ----------------------------------------------------------

    def _link_events(self, report: LinkReport, limit: int | None) -> None:
        """Give each event its subject security.

        An official filing behind the event settles it outright, because the
        filing states its own identity. Otherwise the event's headline is
        read, and a headline naming two companies resolves to neither.
        """
        sql = """
            SELECT id, canonical_headline, canonical_summary
            FROM events
            WHERE primary_security_id IS NULL
            ORDER BY id DESC
        """
        params: list[Any] = []
        if limit:
            sql += " LIMIT ?"
            params.append(limit)

        for row in self.db.query(sql, params):
            event_id = int(row["id"])
            security_id = self._security_from_filing(event_id)
            relation_confidence = 1.0

            if security_id is None and self._is_exchange_notice(event_id):
                # The exchange speaking about the market, not about itself.
                # Resolving from the headline attributed every BSE notice to
                # BSE Limited, because the leading word is the exchange's name.
                report.events_market_wide += 1
                continue

            # An official filing states whose it is. If it states a company the
            # master does not have - a BSE-only listing, an ETF unit - the item
            # is that company's, not that of whichever name appears in the body.
            if security_id is None and self._states_unknown_company(event_id):
                report.events_unresolved += 1
                continue

            if security_id is None:
                resolution = self.resolver.resolve_from_text(
                    row["canonical_headline"], summary=row["canonical_summary"]
                )
                if resolution.resolved:
                    security_id = resolution.security_id
                    relation_confidence = resolution.candidates[0].confidence
                elif resolution.ambiguous:
                    # Both candidates are recorded as *related*, and the event
                    # keeps no primary security. That is the honest shape: the
                    # news concerns both companies and named neither as its
                    # subject.
                    for candidate in resolution.candidates:
                        self._add_event_security(
                            event_id, candidate.security_id, "related", candidate.confidence
                        )
                    report.events_ambiguous += 1
                    continue
                else:
                    report.events_unresolved += 1
                    continue

            self.db.execute(
                "UPDATE events SET primary_security_id = ? WHERE id = ?",
                [security_id, event_id],
            )
            self._add_event_security(event_id, int(security_id), "primary", relation_confidence)
            report.events_linked += 1

    def _states_unknown_company(self, event_id: int) -> bool:
        """Does a filing behind this event name a company we do not have?

        Only decisive when *every* filing that states a company states an
        unknown one. A filing naming a company we do know would already have
        resolved through ``_security_from_filing``.
        """
        rows = self.db.query(
            """
            SELECT DISTINCT json_extract(a.raw_metadata_json, '$.company_name') AS name
            FROM article_events ae
            JOIN announcements a ON a.article_id = ae.article_id
            WHERE ae.event_id = ?
              AND json_extract(a.raw_metadata_json, '$.company_name') IS NOT NULL
            """,
            [event_id],
        )
        stated = [str(row["name"]).strip() for row in rows if row["name"]]
        if not stated:
            return False
        return all(not self.resolver.resolve(name).resolved for name in stated)

    def _is_exchange_notice(self, event_id: int) -> bool:
        """Is this event backed *only* by exchange notices?

        "Only" matters: a company filing that happens to arrive alongside a
        notice is still about that company, and must keep its security.
        """
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN a.category = 'Exchange notice' THEN 1 ELSE 0 END)
                       AS notices
            FROM article_events ae
            JOIN announcements a ON a.article_id = ae.article_id
            WHERE ae.event_id = ?
            """,
            [event_id],
        )
        if row is None or not row["total"]:
            return False
        return int(row["total"]) == int(row["notices"] or 0)

    def _security_from_filing(self, event_id: int) -> int | None:
        """The security an official filing behind this event names."""
        row = self.db.query_one(
            """
            SELECT a.security_id
            FROM announcements a
            JOIN articles art ON art.id = a.article_id
            JOIN article_events ae ON ae.article_id = art.id
            WHERE ae.event_id = ? AND a.security_id IS NOT NULL
            ORDER BY a.id
            LIMIT 1
            """,
            [event_id],
        )
        return int(row["security_id"]) if row else None

    def _add_event_security(
        self, event_id: int, security_id: int, relation: str, confidence: float
    ) -> None:
        self.db.upsert(
            "event_securities",
            {
                "event_id": event_id,
                "security_id": security_id,
                "relation": relation,
                "confidence": round(float(confidence), 3),
            },
            conflict_columns=["event_id", "security_id"],
            update_columns=["relation", "confidence"],
        )


__all__ = ["EntityLinker", "LinkReport"]
