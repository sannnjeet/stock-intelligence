"""The security master: securities, sectors, aliases and symbol history.

**ISIN is the canonical key** (spec section 13). It is what links an NSE
symbol to a BSE scrip code to a company name, and it is what survives a
rename: `INE002A01018` is Reliance whatever the symbol is called this year.

Three rules the rest of the system depends on:

* A security is matched on ISIN first. Only when no ISIN is known does the
  symbol act as identity, and such a row is upgraded in place the moment an
  ISIN turns up for it.
* Every identifying change - a new symbol, a new name, a new ISIN - is written
  to ``symbol_history`` before the row is updated, so a historical record
  still resolves after a rename, merger or demerger.
* An alias is stored with *how* it was learnt (``alias_type``) and a
  confidence. A name scraped from a headline is not the same kind of evidence
  as a name published in the exchange's own equity list, and the resolver
  needs to be able to tell them apart.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from backend.database.base import Row
from backend.database.repositories.base import BaseRepository
from backend.normalization.text import normalize_for_matching, primary_company_name
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc, to_db

logger = get_logger(__name__)

#: Legal-form suffixes stripped when building a matching key. "Reliance
#: Industries Limited" and "Reliance Industries Ltd" are the same company.
#
# "India" is NOT in this list and must not be: it is part of the company's
# name, not its legal form. Treating "India Limited" as a suffix turned
# "Bata India Limited" into "bata" while "Bata India Ltd" stayed "bata india",
# so the two spellings of one company stopped matching and 3,600 BSE filings
# failed to resolve to their NSE-listed security.
_SUFFIXES = (
    "limited", "ltd", "private limited", "pvt ltd", "pvt limited",
    "corporation", "corp", "company", "co", "incorporated", "inc",
    "plc", "llp",
)

#: Identifying columns. A change to any of these is a historical event, not an
#: ordinary field update.
IDENTITY_COLUMNS = ("isin", "nse_symbol", "bse_code", "company_name")


def alias_key(text: str | None) -> str:
    """The form two names are compared on.

    Lowercased, punctuation dropped, and the legal-form suffix removed. Kept
    deliberately simple: anything cleverer starts merging companies that
    merely look alike, and the spec would rather leave a security unresolved
    than attach news to the wrong one.
    """
    normalised = normalize_for_matching(text)
    if not normalised:
        return ""
    words = normalised.split()
    # Strip a trailing legal form, longest first ("private limited" before "limited").
    for suffix in sorted(_SUFFIXES, key=len, reverse=True):
        parts = suffix.split()
        if len(words) > len(parts) and words[-len(parts):] == parts:
            words = words[: -len(parts)]
            break
    return " ".join(words).strip()


class SectorRepository(BaseRepository):
    """NSE's industry classification, plus the user's own weighting."""

    table = "sectors"

    def get_or_create(
        self,
        *,
        sector: str,
        macro_sector: str | None = None,
        industry: str | None = None,
        basic_industry: str | None = None,
        display_name: str | None = None,
        importance: float = 1.0,
    ) -> int:
        existing = self.find_one(
            "sector = ? AND COALESCE(industry, '') = ? AND COALESCE(basic_industry, '') = ?",
            [sector, industry or "", basic_industry or ""],
        )
        if existing is not None:
            return int(existing["id"])
        return self.insert(
            {
                "macro_sector": macro_sector,
                "sector": sector,
                "industry": industry,
                "basic_industry": basic_industry,
                "display_name": display_name or sector,
                "importance": importance,
                "created_at": self.ts(),
            }
        )

    def set_importance(self, sector: str, importance: float) -> int:
        return self.db.execute(
            "UPDATE sectors SET importance = ? WHERE sector = ?", [importance, sector]
        )

    def by_name(self, sector: str) -> Row | None:
        return self.find_one("sector = ?", [sector])

    def with_counts(self) -> list[Row]:
        """Sectors and how many securities each holds."""
        return self.db.query(
            """
            SELECT s.*, COUNT(sec.id) AS security_count
            FROM sectors s
            LEFT JOIN securities sec ON sec.sector_id = s.id
            GROUP BY s.id
            ORDER BY s.importance DESC, s.sector
            """
        )


class SymbolHistoryRepository(BaseRepository):
    """Append-only record of identity changes."""

    table = "symbol_history"

    def record(
        self,
        *,
        security_id: int,
        change_type: str,
        isin: str | None = None,
        nse_symbol: str | None = None,
        bse_code: str | None = None,
        company_name: str | None = None,
        valid_from: datetime | None = None,
        note: str | None = None,
        source_id: int | None = None,
    ) -> int:
        """Write what the security *was*, from when it was that.

        Called before the change is applied, so the row describes the old
        identity and ``valid_to`` on the previous row is closed off.
        """
        now = now_utc()
        self.db.execute(
            """
            UPDATE symbol_history SET valid_to = ?
            WHERE security_id = ? AND valid_to IS NULL
            """,
            [to_db(valid_from or now), security_id],
        )
        return self.insert(
            {
                "security_id": security_id,
                "isin": isin,
                "nse_symbol": nse_symbol,
                "bse_code": bse_code,
                "company_name": company_name,
                "valid_from": to_db(valid_from or now),
                "valid_to": None,
                "change_type": change_type,
                "note": note,
                "source_id": source_id,
                "recorded_at": self.ts(),
            }
        )

    def for_security(self, security_id: int) -> list[Row]:
        return self.find(
            "security_id = ?", [security_id], order_by="valid_from DESC, id DESC"
        )

    def find_by_former_symbol(self, symbol: str) -> list[Row]:
        """Securities that used to trade under ``symbol``.

        This is what makes a historical article still resolve after a rename.
        """
        return self.find("UPPER(nse_symbol) = ?", [symbol.strip().upper()])


#: A superseded ISIN of the same security, as an exchange filing still
#: states it: same issuer and security type, an earlier serial, the same
#: symbol and name. An alias rather than a symbol_history row because the
#: dates it was valid are not known, and history rows are dated.
ALIAS_FORMER_ISIN = "former_isin"


class SecurityAliasRepository(BaseRepository):
    """Every name, symbol and code a security is known by."""

    table = "security_aliases"

    def add(
        self,
        *,
        security_id: int,
        alias: str | None,
        alias_type: str,
        source: str | None = None,
        confidence: float = 1.0,
    ) -> int | None:
        """Store one alias. Returns ``None`` when there is nothing to store."""
        text = (alias or "").strip()
        if not text:
            return None
        normalized = (
            alias_key(text)
            if alias_type in {"name", "former_name", "manual"}
            else text.upper()
        )
        if not normalized:
            return None
        return self.db.upsert(
            self.table,
            {
                "security_id": security_id,
                "alias": text,
                "normalized": normalized,
                "alias_type": alias_type,
                "source": source,
                "confidence": confidence,
                "created_at": self.ts(),
            },
            conflict_columns=["normalized", "alias_type", "security_id"],
            update_columns=["alias", "source", "confidence"],
        )

    def matches(self, normalized: str, *, alias_types: Sequence[str] | None = None) -> list[Row]:
        clauses = ["a.normalized = ?"]
        params: list[Any] = [normalized]
        if alias_types:
            holes = ", ".join("?" for _ in alias_types)
            clauses.append(f"a.alias_type IN ({holes})")
            params.extend(alias_types)
        return self.db.query(
            f"""
            SELECT a.*, s.isin, s.nse_symbol, s.bse_code, s.company_name, s.active
            FROM security_aliases a
            JOIN securities s ON s.id = a.security_id
            WHERE {' AND '.join(clauses)}
            ORDER BY a.confidence DESC, s.active DESC
            """,
            params,
        )


class SecurityRepository(BaseRepository):
    """The ``securities`` table, keyed on ISIN."""

    table = "securities"

    def __init__(self, db) -> None:
        super().__init__(db)
        self.aliases = SecurityAliasRepository(db)
        self.history = SymbolHistoryRepository(db)

    # --- lookups ----------------------------------------------------------

    def by_isin(self, isin: str | None) -> Row | None:
        if not isin:
            return None
        return self.find_one("UPPER(isin) = ?", [isin.strip().upper()])

    def by_symbol(self, symbol: str | None) -> Row | None:
        if not symbol:
            return None
        return self.find_one(
            "UPPER(nse_symbol) = ? AND active = 1", [symbol.strip().upper()]
        )

    def by_bse_code(self, code: str | None) -> Row | None:
        if not code:
            return None
        return self.find_one("bse_code = ?", [str(code).strip()])

    def by_name(self, name: str | None) -> list[Row]:
        """Exact matches on the normalised company name."""
        key = alias_key(name)
        if not key:
            return []
        rows = self.aliases.matches(key, alias_types=["name", "former_name", "manual"])
        seen: set[int] = set()
        out: list[Row] = []
        for row in rows:
            security_id = int(row["security_id"])
            if security_id in seen:
                continue
            seen.add(security_id)
            found = self.get(security_id)
            if found is not None:
                out.append(found)
        return out

    def search(self, text: str, *, limit: int = 20) -> list[Row]:
        """Partial match on name or symbol, for the watchlist add box."""
        needle = f"%{(text or '').strip().lower()}%"
        if len(needle) <= 3:
            return []
        return self.db.query(
            """
            SELECT * FROM securities
            WHERE active = 1
              AND (LOWER(company_name) LIKE ? OR LOWER(nse_symbol) LIKE ?
                   OR LOWER(COALESCE(bse_code, '')) LIKE ?)
            ORDER BY
              CASE WHEN LOWER(nse_symbol) = ? THEN 0 ELSE 1 END,
              LENGTH(company_name)
            LIMIT ?
            """,
            [needle, needle, needle, (text or "").strip().lower(), limit],
        )

    # --- writes -----------------------------------------------------------

    def upsert_from_exchange(
        self,
        *,
        isin: str | None,
        nse_symbol: str | None,
        company_name: str,
        series: str | None = None,
        face_value: float | None = None,
        bse_code: str | None = None,
        sector_id: int | None = None,
        in_fno: bool | None = None,
        indices: Sequence[str] | None = None,
        source_id: int | None = None,
    ) -> tuple[int, bool, list[str]]:
        """Insert or update one security from a published exchange file.

        Returns ``(security_id, created, changes)`` where ``changes`` names the
        identifying fields that moved, each of which is written to
        ``symbol_history`` first.
        """
        existing = self.by_isin(isin)
        if existing is None and not isin:
            existing = self.by_symbol(nse_symbol)
        if existing is None and isin:
            # A row created from a symbol before any ISIN was known: adopt it
            # rather than creating a second row for the same company.
            candidate = self.by_symbol(nse_symbol)
            if candidate is not None and not candidate["isin"]:
                existing = candidate

        now = self.ts()
        values: dict[str, Any] = {
            "isin": (isin or "").strip().upper() or None,
            "nse_symbol": (nse_symbol or "").strip().upper() or None,
            "company_name": company_name.strip(),
            "series": series,
            "face_value": face_value,
            "updated_at": now,
        }
        if bse_code:
            values["bse_code"] = str(bse_code).strip()
        if sector_id is not None:
            values["sector_id"] = sector_id
        if in_fno is not None:
            values["in_fno"] = self.from_bool(in_fno)
        if indices is not None:
            values["index_membership_json"] = self.dump_json(sorted(set(indices)))

        if existing is None:
            values["listed"] = 1
            values["active"] = 1
            values["created_at"] = now
            security_id = self.insert(values)
            self._record_aliases(security_id, values, source="exchange")
            return security_id, True, []

        security_id = int(existing["id"])
        changes = [
            column
            for column in IDENTITY_COLUMNS
            if column in values
            and values[column]
            and str(values[column]) != str(existing[column] or "")
        ]
        if changes:
            # Preserve what it was before overwriting it.
            self.history.record(
                security_id=security_id,
                change_type=_change_type(changes),
                isin=existing["isin"],
                nse_symbol=existing["nse_symbol"],
                bse_code=existing["bse_code"],
                company_name=existing["company_name"],
                note=f"changed: {', '.join(changes)}",
                source_id=source_id,
            )
            # The former name and symbol stay resolvable.
            self.aliases.add(
                security_id=security_id,
                alias=existing["company_name"],
                alias_type="former_name",
                source="symbol_history",
                confidence=0.9,
            )
            if existing["nse_symbol"]:
                self.aliases.add(
                    security_id=security_id,
                    alias=existing["nse_symbol"],
                    alias_type="ticker_variant",
                    source="symbol_history",
                    confidence=0.9,
                )

        # Never blank a known value with an unknown one.
        values = {k: v for k, v in values.items() if v is not None}
        self.update_by_id(security_id, values)
        self._record_aliases(security_id, values, source="exchange")
        return security_id, False, changes

    def _record_aliases(self, security_id: int, values: dict[str, Any], *, source: str) -> None:
        for column, alias_type in (
            ("company_name", "name"),
            ("nse_symbol", "nse_symbol"),
            ("bse_code", "bse_code"),
            ("isin", "isin"),
        ):
            if values.get(column):
                self.aliases.add(
                    security_id=security_id,
                    alias=str(values[column]),
                    alias_type=alias_type,
                    source=source,
                    confidence=1.0,
                )

    def set_bse_code(self, security_id: int, bse_code: str, *, source: str) -> None:
        """Attach a BSE scrip code learnt from a filing."""
        self.update_by_id(security_id, {"bse_code": str(bse_code).strip(), "updated_at": self.ts()})
        self.aliases.add(
            security_id=security_id, alias=str(bse_code), alias_type="bse_code", source=source
        )

    def set_sector(self, security_id: int, sector_id: int | None) -> None:
        self.update_by_id(security_id, {"sector_id": sector_id, "updated_at": self.ts()})

    # --- reporting --------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN isin IS NOT NULL THEN 1 ELSE 0 END) AS with_isin,
                   SUM(CASE WHEN bse_code IS NOT NULL THEN 1 ELSE 0 END) AS with_bse_code,
                   SUM(CASE WHEN sector_id IS NOT NULL THEN 1 ELSE 0 END) AS with_sector,
                   SUM(CASE WHEN in_fno = 1 THEN 1 ELSE 0 END) AS in_fno,
                   SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END) AS active
            FROM securities
            """
        )
        stats = {key: int(value or 0) for key, value in (row or {}).items()}
        stats["without_sector"] = stats.get("total", 0) - stats.get("with_sector", 0)
        return stats


def _change_type(changes: Sequence[str]) -> str:
    """Name the kind of identity change, for ``symbol_history.change_type``."""
    if "isin" in changes:
        return "isin_change"
    if "nse_symbol" in changes:
        return "symbol_change"
    if "company_name" in changes:
        return "rename"
    return "rename"


__all__ = [
    "SecurityRepository",
    "SectorRepository",
    "SecurityAliasRepository",
    "SymbolHistoryRepository",
    "alias_key",
    "IDENTITY_COLUMNS",
]
