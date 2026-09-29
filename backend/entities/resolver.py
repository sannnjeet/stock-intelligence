"""Resolve a piece of text to exactly one security, or say it cannot.

The resolver returns a :class:`Resolution`, never a bare id, because "I found
one", "I found four" and "I found none" are three different answers and the
caller has to handle them differently. The spec is explicit (section 17):
*"If the input is ambiguous, show the matching candidates and let the user
choose; never silently guess."*

Evidence is ranked by how identifying it is:

``isin``
    Unique by construction. One match, always trusted.
``bse_code``
    A six-digit scrip code is unique on BSE.
``nse_symbol``
    Unique among active securities.
``name``
    An exact match on the normalised company name, suffix removed, so
    "Reliance Industries Limited" and "Reliance Industries Ltd" agree.
``former_isin``
    A superseded ISIN of the same security (same issuer and security type,
    earlier serial), which NSE's announcement feed still states for some
    companies after a split or face-value change.
``alias``
    A former name or ticker variant recorded in ``security_aliases``. Lower
    confidence, because a name a company used to have may now belong to a
    different listed entity after a demerger.

A *partial* name match never resolves on its own. "Kalpataru" matching both
"Kalpataru Projects International" and "Kalpataru Limited" is ambiguity, and
the answer is both candidates, not the longer one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from backend.database.base import Database, Row
from backend.database.repositories.securities import (
    ALIAS_FORMER_ISIN,
    SecurityRepository,
    SymbolHistoryRepository,
    alias_key,
)
from backend.normalization.text import candidate_company_names, primary_company_name
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

MATCH_ISIN = "isin"
MATCH_BSE_CODE = "bse_code"
MATCH_SYMBOL = "nse_symbol"
MATCH_NAME = "name"
MATCH_ALIAS = "alias"
MATCH_FORMER = "former_identity"
MATCH_FORMER_ISIN = "former_isin"

#: How much each kind of evidence is trusted. Used to rank candidates and to
#: decide whether a single match is strong enough to stand on its own.
EVIDENCE_CONFIDENCE: dict[str, float] = {
    MATCH_ISIN: 1.0,
    MATCH_BSE_CODE: 0.98,
    # Below a current ISIN: recorded from the exchange's own statements, but
    # an alias rather than the master's key.
    MATCH_FORMER_ISIN: 0.97,
    MATCH_SYMBOL: 0.95,
    MATCH_NAME: 0.9,
    MATCH_FORMER: 0.75,
    MATCH_ALIAS: 0.7,
}

#: An ISIN is twelve characters: two-letter country code, nine alphanumerics,
#: one check digit. Indian equities start with INE/INF.
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
#: A BSE scrip code is six digits.
_BSE_CODE_RE = re.compile(r"^\d{6}$")
#: NSE symbols are upper-case alphanumerics, usually with no spaces.
_SYMBOL_RE = re.compile(r"^[A-Z0-9&\-]{2,20}$")


@dataclass(slots=True)
class SecurityCandidate:
    """One possible security, with why it was considered."""

    security_id: int
    isin: str | None
    nse_symbol: str | None
    bse_code: str | None
    company_name: str
    matched_on: str
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "security_id": self.security_id,
            "isin": self.isin,
            "nse_symbol": self.nse_symbol,
            "bse_code": self.bse_code,
            "company_name": self.company_name,
            "matched_on": self.matched_on,
            "confidence": round(self.confidence, 3),
        }


@dataclass(slots=True)
class Resolution:
    """The outcome of one resolution attempt.

    ``resolved`` is true only when exactly one candidate survived. Two
    candidates is *not* a resolution, however much better the first one looks.
    """

    query: str
    candidates: list[SecurityCandidate] = field(default_factory=list)
    reason: str | None = None

    @property
    def resolved(self) -> bool:
        return len(self.candidates) == 1

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1

    @property
    def security_id(self) -> int | None:
        """The id, only when there is exactly one candidate."""
        return self.candidates[0].security_id if self.resolved else None

    @property
    def isin(self) -> str | None:
        return self.candidates[0].isin if self.resolved else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "resolved": self.resolved,
            "ambiguous": self.ambiguous,
            "security_id": self.security_id,
            "isin": self.isin,
            "reason": self.reason,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


class EntityResolver:
    """Text to security, with the ambiguity preserved."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.securities = SecurityRepository(db)
        self.history = SymbolHistoryRepository(db)
        #: Resolutions are read far more often than the master changes, and a
        #: collection run resolves the same names thousands of times.
        self._cache: dict[str, Resolution] = {}

    def clear_cache(self) -> None:
        self._cache.clear()

    # --- the single entry point -------------------------------------------

    def resolve(self, text: str | None, *, use_cache: bool = True) -> Resolution:
        """Resolve one identifier or company name."""
        query = (text or "").strip()
        if not query:
            return Resolution(query="", reason="nothing to resolve")

        if use_cache and query in self._cache:
            return self._cache[query]

        resolution = self._resolve_uncached(query)
        if use_cache:
            self._cache[query] = resolution
        return resolution

    def _resolve_uncached(self, query: str) -> Resolution:
        upper = query.upper()

        # 1. An explicit identifier. Each of these is unique by construction,
        #    so a hit is the answer and a miss is worth saying out loud.
        if _ISIN_RE.match(upper):
            row = self.securities.by_isin(upper)
            if row is not None:
                return Resolution(query, [_candidate(row, MATCH_ISIN)])
            # A superseded ISIN recorded against its current security.
            former = self.securities.aliases.matches(
                upper, alias_types=[ALIAS_FORMER_ISIN]
            )
            if len({int(r["security_id"]) for r in former}) == 1:
                return Resolution(query, [_candidate(former[0], MATCH_FORMER_ISIN)])
            return Resolution(
                query, reason="looks like an ISIN but is not in the security master"
            )

        if _BSE_CODE_RE.match(upper):
            row = self.securities.by_bse_code(upper)
            if row is not None:
                return Resolution(query, [_candidate(row, MATCH_BSE_CODE)])
            return Resolution(
                query,
                reason=(
                    "looks like a BSE scrip code but is not in the security "
                    "master; BSE's scrip list is not downloadable without a "
                    "browser session, so codes are only learnt from filings"
                ),
            )

        # 2. An NSE symbol, including one the security used to trade under.
        if " " not in query and _SYMBOL_RE.match(upper):
            row = self.securities.by_symbol(upper)
            if row is not None:
                return Resolution(query, [_candidate(row, MATCH_SYMBOL)])
            former = self._by_former_symbol(upper)
            if former:
                return Resolution(query, former)

        # 3. A company name.
        return self._resolve_name(query)

    # --- name resolution ---------------------------------------------------

    def _resolve_name(self, query: str) -> Resolution:
        key = alias_key(query)
        if not key:
            return Resolution(query, reason="no usable company name in the text")

        rows = self.securities.aliases.matches(key)
        candidates = _dedupe(
            [
                _candidate(
                    row,
                    MATCH_NAME if row["alias_type"] == "name" else MATCH_ALIAS,
                    confidence_scale=float(row["confidence"] or 1.0),
                )
                for row in rows
            ]
        )
        if candidates:
            active = [c for c in candidates if _is_active(rows, c.security_id)]
            # A delisted namesake should not make a live company ambiguous.
            chosen = active or candidates
            return Resolution(
                query,
                chosen,
                reason=None if len(chosen) == 1 else "more than one security matches this name",
            )

        return Resolution(
            query, reason="no security in the master matches this name exactly"
        )

    def _by_former_symbol(self, symbol: str) -> list[SecurityCandidate]:
        """Securities that used to trade under this symbol."""
        found: list[SecurityCandidate] = []
        for entry in self.history.find_by_former_symbol(symbol):
            row = self.securities.get(int(entry["security_id"]))
            if row is not None:
                found.append(_candidate(row, MATCH_FORMER))
        return _dedupe(found)

    # --- resolving from free text -----------------------------------------

    def resolve_from_text(
        self, headline: str | None, *, summary: str | None = None
    ) -> Resolution:
        """Find the security a headline is *about*.

        Tries the leading company phrase first, because market headlines lead
        with their subject. Falls back to every capitalised phrase in the
        text, and if more than one of those resolves to a *different* security
        the result is ambiguous - a headline naming both a buyer and a seller
        has not identified one subject.
        """
        subject = primary_company_name(headline)
        if subject:
            resolution = self.resolve(subject)
            if resolution.resolved:
                return resolution
            if resolution.ambiguous:
                return resolution
        # An exchange filing names its subject before the colon: "Company Ltd:
        # what they filed". Where that phrase carries a legal form it is the
        # subject outright, and if it is not in the master the item belongs to
        # no company this system knows - not to some other company mentioned
        # inside it. Scanning on is how every BSE-only filing was attributed to
        # BSE Limited, whose name appears in the body of all of them.
        stated = _subject_before_colon(headline)
        if stated and not self.resolve(stated).resolved:
            return Resolution(
                headline or "",
                reason=(
                    f"this item states its subject as {stated!r}, which is not in "
                    "the security master; it is not attributed to any other "
                    "company mentioned in the text"
                ),
            )

        found: dict[int, SecurityCandidate] = {}
        for name in candidate_company_names(headline) | candidate_company_names(summary):
            resolution = self.resolve(name)
            if resolution.resolved:
                candidate = resolution.candidates[0]
                found.setdefault(candidate.security_id, candidate)

        if len(found) == 1:
            return Resolution(headline or "", list(found.values()))
        if len(found) > 1:
            return Resolution(
                headline or "",
                sorted(found.values(), key=lambda c: -c.confidence),
                reason="the text names more than one security; subject not identified",
            )
        return Resolution(headline or "", reason="no security named in the text")

    def resolve_announcement(self, metadata: dict[str, Any] | None) -> Resolution:
        """Resolve an official filing, which states its own identity.

        An exchange filing carries the ISIN, symbol or scrip code directly, so
        this never has to read prose. Tried strongest-evidence first.
        """
        payload = metadata or {}
        for field_name in ("isin", "symbol", "bse_code"):
            value = payload.get(field_name)
            if not value:
                continue
            resolution = self.resolve(str(value))
            if resolution.resolved:
                return resolution

        company = payload.get("company_name")
        if company:
            return self.resolve(str(company))
        return Resolution("", reason="the filing states no security identity")


#: Legal forms that mark a phrase as a company name rather than a common noun.
_LEGAL_FORMS = (
    "ltd", "ltd.", "limited", "plc", "llp", "inc", "inc.", "incorporated",
    "corp", "corp.", "corporation", "company", "pvt", "private",
)


def _looks_like_company_name(text: str) -> bool:
    """Does this phrase carry a legal form, marking it as a company?

    Used to tell "ADC India Communications Ltd" - a company that happens not to
    be in the master - from "Board", which is not a company name at all and
    where a later mention may genuinely be the subject.
    """
    words = (text or "").strip().lower().rstrip(".").split()
    return bool(words) and words[-1] in _LEGAL_FORMS


def _subject_before_colon(headline: str | None) -> str | None:
    """The company an exchange-style headline names before its colon.

    ``"ADC India Communications Ltd: has informed BSE ..."`` -> the company.
    Returns ``None`` when there is no colon, when the phrase is too long to be
    a name, or when it carries no legal form - in which case the leading text
    is prose rather than a stated subject.
    """
    text = (headline or "").strip()
    if ":" not in text:
        return None
    head = text.split(":", 1)[0].strip()
    if not head or len(head) > 90 or len(head.split()) > 8:
        return None
    return head if _looks_like_company_name(head) else None


def _candidate(
    row: Row, matched_on: str, *, confidence_scale: float = 1.0
) -> SecurityCandidate:
    base = EVIDENCE_CONFIDENCE.get(matched_on, 0.5)
    return SecurityCandidate(
        security_id=int(row["security_id"] if "security_id" in row.keys() else row["id"]),
        isin=row["isin"],
        nse_symbol=row["nse_symbol"],
        bse_code=row["bse_code"],
        company_name=row["company_name"],
        matched_on=matched_on,
        confidence=base * confidence_scale,
    )


def _dedupe(candidates: list[SecurityCandidate]) -> list[SecurityCandidate]:
    """One entry per security, keeping the strongest evidence for it."""
    best: dict[int, SecurityCandidate] = {}
    for candidate in candidates:
        held = best.get(candidate.security_id)
        if held is None or candidate.confidence > held.confidence:
            best[candidate.security_id] = candidate
    return sorted(best.values(), key=lambda c: (-c.confidence, c.company_name))


def _is_active(rows: list[Row], security_id: int) -> bool:
    for row in rows:
        if int(row["security_id"]) == security_id:
            return bool(row["active"])
    return True


__all__ = [
    "EntityResolver",
    "Resolution",
    "SecurityCandidate",
    "EVIDENCE_CONFIDENCE",
    "MATCH_ISIN",
    "MATCH_SYMBOL",
    "MATCH_BSE_CODE",
    "MATCH_NAME",
    "MATCH_ALIAS",
    "MATCH_FORMER",
]
