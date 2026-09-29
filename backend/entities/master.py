"""Build and refresh the security master from NSE's published files.

What this does and, more importantly, what it refuses to do:

* It seeds ``securities`` from ``EQUITY_L.csv``, which states an ISIN for all
  2,585 listed equities. ISIN is the canonical key.
* It applies the NSE industry classification from the index constituent files.
  **Those cover 755 of the 2,585 securities.** The other 1,830 have no sector
  published anywhere NSE serves without a session, so they are left unset and
  counted, not assigned a plausible-looking one. The sync result says how many.
* It marks F&O underlyings from ``fo_mktlots.csv``.
* It applies the user's own sector weighting and any manual assignments from
  ``config/sectors.yaml``, which is the editable file the spec asks for.
* BSE scrip codes are **not** seeded, because BSE's scrip master needs a
  browser session. They are learnt from BSE filings instead, which state the
  code in their title, and attached to the security the filing resolves to.

A refresh never deletes. A security that vanishes from the equity list is
marked inactive, because historical articles still point at it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from backend.config import paths
from backend.config.settings import load_yaml
from backend.database.base import Database
from backend.database.repositories.securities import (
    SectorRepository,
    SecurityRepository,
)
from backend.database.repositories.sources import FetchLogRepository, SourceRepository
from backend.models.enums import BackfillCapability, SourceTier
from backend.sources.http import HttpFetcher
from backend.sources.reference import (
    INDEX_FILES,
    NseEquityList,
    NseFnoList,
    NseIndexList,
    NseSmeEquityList,
)
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc

logger = get_logger(__name__)


@dataclass(slots=True)
class MasterSyncReport:
    """What one security-master refresh did."""

    started_at: Any = field(default_factory=now_utc)
    finished_at: Any = None
    securities_seen: int = 0
    created: int = 0
    updated: int = 0
    identity_changes: int = 0
    deactivated: int = 0
    with_sector: int = 0
    without_sector: int = 0
    in_fno: int = 0
    sme_securities: int = 0
    sectors: int = 0
    manual_sector_assignments: int = 0
    failed_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """The equity list is the one file that must work.

        An index file failing costs sector coverage, which is reported; the
        equity list failing means there is no master at all.
        """
        return self.securities_seen > 0

    def summary(self) -> str:
        parts = [
            f"{self.securities_seen} securities",
            f"{self.created} new",
            f"{self.updated} updated",
        ]
        if self.identity_changes:
            parts.append(f"{self.identity_changes} identity changes recorded")
        if self.deactivated:
            parts.append(f"{self.deactivated} no longer listed")
        parts.append(f"{self.with_sector} with a published sector")
        if self.without_sector:
            parts.append(
                f"{self.without_sector} with none (NSE publishes an industry "
                "only for index constituents)"
            )
        if self.sme_securities:
            parts.append(f"{self.sme_securities} from the SME board")
        if self.in_fno:
            parts.append(f"{self.in_fno} in F&O")
        if self.failed_files:
            parts.append(f"{len(self.failed_files)} reference files unavailable")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        from backend.utils.timeutils import to_db

        return {
            "started_at": to_db(self.started_at),
            "finished_at": to_db(self.finished_at) if self.finished_at else None,
            "ok": self.ok,
            "securities_seen": self.securities_seen,
            "created": self.created,
            "updated": self.updated,
            "identity_changes": self.identity_changes,
            "deactivated": self.deactivated,
            "with_sector": self.with_sector,
            "without_sector": self.without_sector,
            "in_fno": self.in_fno,
            "sme_securities": self.sme_securities,
            "sectors": self.sectors,
            "manual_sector_assignments": self.manual_sector_assignments,
            "failed_files": self.failed_files,
            "errors": self.errors,
        }


class SecurityMaster:
    """Seeds and refreshes ``securities`` from the exchange's own files."""

    def __init__(self, db: Database, *, sectors_file: str | None = None) -> None:
        self.db = db
        self.securities = SecurityRepository(db)
        self.sectors = SectorRepository(db)
        self.sources_repo = SourceRepository(db)
        self.fetch_log = FetchLogRepository(db)
        self.sectors_file = sectors_file or str(paths.CONFIG_DIR / "sectors.yaml")

    # --- sync -------------------------------------------------------------

    async def sync(self, *, fetcher: HttpFetcher | None = None) -> MasterSyncReport:
        """Refresh the master. Safe to run repeatedly."""
        report = MasterSyncReport()
        owns = fetcher is None
        client = fetcher or HttpFetcher()
        try:
            await self._sync_with(client, report)
        finally:
            if owns:
                await client.close()
        report.finished_at = now_utc()
        logger.info("security master: %s", report.summary())
        return report

    async def _sync_with(self, fetcher: HttpFetcher, report: MasterSyncReport) -> None:
        overrides = self._load_sector_config()

        # 1. Industry and index membership, so a security can be created with
        #    its sector already attached rather than updated twice.
        industry_for, indices_for = await self._load_indices(fetcher, report)

        # 2. F&O underlyings.
        fno_symbols = await self._load_fno(fetcher, report)
        report.in_fno = len(fno_symbols)

        # 3. The equity lists themselves: the main board, then NSE Emerge.
        #    SME companies file announcements through the same feeds, so
        #    without the second file their filings resolve to nothing.
        records = []
        main_board = NseEquityList({"fetcher": fetcher})
        main_records, ok = await self._load_equities(main_board, report)
        if not ok:
            logger.error(
                "security master not refreshed: the NSE equity list could not be read"
            )
            return
        records.extend(main_records)

        sme = NseSmeEquityList({"fetcher": fetcher})
        sme_records, sme_ok = await self._load_equities(sme, report)
        if sme_ok:
            # The main board wins any overlap: a company listed on both keeps
            # its main-board identity.
            known = {record.identity() for record in records}
            records.extend(r for r in sme_records if r.identity() not in known)
        report.sme_securities = len(sme_records) if sme_ok else 0

        source_id = self._register(main_board.name, main_board.url)
        sector_ids = self._ensure_sectors(industry_for.values(), overrides)
        report.sectors = len(sector_ids)

        seen_isins: set[str] = set()
        for record in records:
            key = record.identity()
            if not key:
                continue
            if record.isin:
                seen_isins.add(record.isin)

            industry = industry_for.get(key) or industry_for.get(record.nse_symbol or "")
            manual = overrides["assignments"].get(record.nse_symbol or "") or overrides[
                "assignments"
            ].get(record.isin or "")
            if manual:
                industry = manual
                report.manual_sector_assignments += 1

            security_id, created, changes = self.securities.upsert_from_exchange(
                isin=record.isin,
                nse_symbol=record.nse_symbol,
                company_name=record.company_name,
                series=record.series,
                face_value=record.face_value,
                sector_id=sector_ids.get(industry) if industry else None,
                in_fno=(record.nse_symbol or "") in fno_symbols,
                indices=indices_for.get(key) or indices_for.get(record.nse_symbol or ""),
                source_id=source_id,
            )
            report.securities_seen += 1
            report.created += int(created)
            report.updated += int(not created)
            report.identity_changes += int(bool(changes))
            if industry:
                report.with_sector += 1
            else:
                report.without_sector += 1

        report.deactivated = self._deactivate_missing(seen_isins)

    async def _load_equities(
        self, source: NseEquityList, report: MasterSyncReport
    ) -> tuple[list[Any], bool]:
        """Fetch one equity list, logging the fetch either way."""
        source_id = self._register(source.name, source.url)
        log_id = self.fetch_log.start(source_id)
        rows, result = await source.load()
        if not result.ok:
            report.failed_files.append(source.name)
            report.errors.extend(result.errors)
            self.fetch_log.finish(
                log_id,
                parse_ok=False,
                http_status=result.http_status,
                error="; ".join(result.errors) or None,
            )
            logger.warning(
                "%s unavailable: %s", source.name,
                "; ".join(result.errors) or "unknown reason",
            )
            return [], False

        records = source.records(rows)
        self.fetch_log.finish(
            log_id,
            parse_ok=True,
            http_status=result.http_status,
            item_count=len(records),
        )
        return records, True

    # --- reference files ---------------------------------------------------

    async def _load_indices(
        self, fetcher: HttpFetcher, report: MasterSyncReport
    ) -> tuple[dict[str, str], dict[str, list[str]]]:
        """Industry per security, and which indices it belongs to.

        Files are read widest-first, so the broadest one establishes the
        industry and the narrower ones only add membership. A file that
        cannot be read costs coverage and is named in the report.
        """
        industry_for: dict[str, str] = {}
        indices_for: dict[str, list[str]] = {}

        for filename, index_name in INDEX_FILES:
            source = NseIndexList.for_file(filename, index_name, fetcher=fetcher)
            source_id = self._register(source.name, source.url)
            log_id = self.fetch_log.start(source_id)
            rows, result = await source.load()
            if not result.ok:
                report.failed_files.append(source.name)
                self.fetch_log.finish(
                    log_id,
                    parse_ok=False,
                    http_status=result.http_status,
                    error="; ".join(result.errors) or None,
                )
                logger.warning(
                    "index file %s unavailable, so its constituents keep whatever "
                    "sector they already had: %s",
                    filename, "; ".join(result.errors) or "unknown reason",
                )
                continue

            records = source.records(rows)
            self.fetch_log.finish(
                log_id,
                parse_ok=True,
                http_status=result.http_status,
                item_count=len(records),
            )
            for record in records:
                for key in filter(None, (record.isin, record.nse_symbol)):
                    if record.industry:
                        industry_for.setdefault(key, record.industry)
                    membership = indices_for.setdefault(key, [])
                    for name in record.indices:
                        if name not in membership:
                            membership.append(name)

        return industry_for, indices_for

    async def _load_fno(self, fetcher: HttpFetcher, report: MasterSyncReport) -> set[str]:
        source = NseFnoList({"fetcher": fetcher})
        source_id = self._register(source.name, source.url)
        log_id = self.fetch_log.start(source_id)
        rows, result = await source.load()
        if not result.ok:
            report.failed_files.append(source.name)
            self.fetch_log.finish(
                log_id,
                parse_ok=False,
                http_status=result.http_status,
                error="; ".join(result.errors) or None,
            )
            logger.warning(
                "F&O list unavailable, so in_fno keeps its previous value: %s",
                "; ".join(result.errors) or "unknown reason",
            )
            return set()
        symbols = source.symbols(rows)
        self.fetch_log.finish(
            log_id,
            parse_ok=True,
            http_status=result.http_status,
            item_count=len(symbols),
        )
        return symbols

    # --- sectors -----------------------------------------------------------

    def _load_sector_config(self) -> dict[str, Any]:
        """Read ``config/sectors.yaml``: weights and manual assignments."""
        try:
            raw = load_yaml(self.sectors_file) or {}
        except Exception as exc:
            logger.warning(
                "could not read %s, so sector weights stay at their defaults: %s",
                self.sectors_file, exc,
            )
            return {"importance": {}, "assignments": {}, "display_names": {}}

        importance = {
            str(key): float(value)
            for key, value in (raw.get("importance") or {}).items()
        }
        assignments = {
            str(key).strip().upper(): str(value).strip()
            for key, value in (raw.get("assignments") or {}).items()
            if value
        }
        display_names = {
            str(key): str(value) for key, value in (raw.get("display_names") or {}).items()
        }
        return {
            "importance": importance,
            "assignments": assignments,
            "display_names": display_names,
        }

    def _ensure_sectors(
        self, industries: Any, overrides: dict[str, Any]
    ) -> dict[str, int]:
        """Create a row per NSE industry and apply the user's weighting."""
        names = sorted({name for name in industries if name})
        names.extend(
            name for name in overrides["assignments"].values() if name not in names
        )
        sector_ids: dict[str, int] = {}
        for name in sorted(set(names)):
            sector_ids[name] = self.sectors.get_or_create(
                # NSE's published files carry only its top classification
                # level. The deeper levels stay empty rather than being
                # invented, and the user can fill them in.
                macro_sector=name,
                sector=name,
                display_name=overrides["display_names"].get(name, name),
                importance=float(overrides["importance"].get(name, 1.0)),
            )
            if name in overrides["importance"]:
                self.sectors.set_importance(name, float(overrides["importance"][name]))
        return sector_ids

    # --- housekeeping ------------------------------------------------------

    def _deactivate_missing(self, seen_isins: set[str]) -> int:
        """Mark securities that have left the equity list as inactive.

        Never deleted: historical articles, filings and events still point at
        them, and "this company was delisted" is itself information.
        """
        if not seen_isins:
            return 0
        rows = self.db.query(
            "SELECT id, isin, nse_symbol FROM securities WHERE active = 1 AND isin IS NOT NULL"
        )
        stale = [row for row in rows if (row["isin"] or "").upper() not in seen_isins]
        for row in stale:
            self.securities.update_by_id(
                int(row["id"]), {"active": 0, "listed": 0, "updated_at": self.securities.ts()}
            )
            self.securities.history.record(
                security_id=int(row["id"]),
                change_type="delisting",
                isin=row["isin"],
                nse_symbol=row["nse_symbol"],
                note="no longer present in the NSE equity list",
            )
        if stale:
            logger.info("%d securities are no longer in the equity list", len(stale))
        return len(stale)

    def _register(self, name: str, url: str | None) -> int:
        """Register a reference file as a source so its fetches are logged."""
        existing = self.sources_repo.id_for(name)
        if existing is not None:
            return existing
        return self.sources_repo.register(
            name=name,
            adapter=name,
            source_group="reference",
            tier=SourceTier.OFFICIAL_EXCHANGE,
            backfill_capability=BackfillCapability.NONE,
            url=url,
            verified=True,
        )


__all__ = ["SecurityMaster", "MasterSyncReport"]
