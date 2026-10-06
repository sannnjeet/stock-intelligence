"""Generate, render, store and file the pre-market report.

One entry point used by the scheduled job, the CLI and the API, so all three
produce exactly the same artefacts. Writing the files is best-effort: a
read-only reports directory must not lose the report, which is already safe
in the database by then.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.config import paths
from backend.config.settings import Settings
from backend.database.base import Database
from backend.database.repositories.reports import PreMarketReportRepository
from backend.premarket.report import PreMarketReport, PreMarketReportBuilder
from backend.rendering import daybook as daybook_text
from backend.rendering.daybook import render_daybook
from backend.entities import nifty500
from backend.rendering.markdown import render_markdown, with_nifty500
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import to_ist

logger = get_logger(__name__)


@dataclass(slots=True)
class GeneratedReport:
    """The report plus everything produced from it."""

    report: PreMarketReport
    markdown: str
    daybook: str
    report_id: int | None = None
    files: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"{self.report.event_count} events",
            f"{self.report.stock_count} stocks",
            f"{len(self.report.sectors)} sectors",
        ]
        if self.report.hot_stocks or self.report.hot_stocks_quiet:
            parts.append(
                f"{len(self.report.hot_stocks)} watched with news, "
                f"{len(self.report.hot_stocks_quiet)} quiet"
            )
        if not self.report.complete:
            gaps = len(self.report.coverage.gaps) if self.report.coverage else 0
            parts.append(f"WINDOW INCOMPLETE ({gaps} source gaps)")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "files": self.files,
            "summary": self.summary(),
            **self.report.to_dict(),
        }


class PreMarketService:
    """Builds the report and persists it."""

    def __init__(self, db: Database, settings: Settings, *, registry=None) -> None:
        self.db = db
        self.settings = settings
        self.registry = registry
        self.reports = PreMarketReportRepository(db)

    def generate(
        self,
        trading_date: Any = None,
        *,
        calendar=None,
        store: bool = True,
        write_files: bool = True,
        now: datetime | None = None,
    ) -> GeneratedReport:
        builder = PreMarketReportBuilder(self.db, self.settings, registry=self.registry)
        report = builder.build(trading_date, calendar=calendar, now=now)

        daybook_config = self.settings.reports.daybook
        # The Nifty 500 block and marks are added as they are when a stored
        # report is read.
        marked = nifty500.mark_report(report.to_dict(), nifty500.members(self.db))
        markdown = with_nifty500(render_markdown(report), marked)
        daybook = daybook_text.with_nifty500(
            render_daybook(
                report,
                include_rumours=daybook_config.include_rumours,
                tag_non_confirmed=daybook_config.tag_non_confirmed,
                target_min=daybook_config.target_min_stocks,
                target_max=daybook_config.target_max_stocks,
            ),
            marked,
        )

        generated = GeneratedReport(report=report, markdown=markdown, daybook=daybook)

        if store:
            generated.report_id = self.reports.store(
                trading_date=report.window.trading_date,
                window_start=report.window.start,
                window_end=report.window.end,
                generated_at=report.generated_at,
                report_json=report.to_dict(),
                report_markdown=markdown,
                daybook_text=daybook,
                coverage_json=(
                    report.coverage.to_dict() if report.coverage else None
                ),
                event_count=report.event_count,
                stock_count=report.stock_count,
                sector_count=len(report.sectors),
                complete=report.complete,
            )

        if write_files:
            generated.files = self._write_files(report, markdown, daybook)

        logger.info("pre-market report: %s", generated.summary())
        return generated

    # --- files --------------------------------------------------------------

    def _write_files(
        self, report: PreMarketReport, markdown: str, daybook: str
    ) -> list[str]:
        """Write the report next to the database, for offline reading."""
        config = self.settings.reports
        directory = Path(config.output_dir)
        if not directory.is_absolute():
            directory = paths.PROJECT_ROOT / directory

        stamp = to_ist(report.generated_at).strftime("%H%M")
        base = f"{report.window.trading_date:%Y-%m-%d}_{stamp}"
        written: list[str] = []

        wanted: list[tuple[str, str]] = [(f"{base}_daybook.txt", daybook)]
        if config.save_markdown:
            wanted.append((f"{base}_premarket.md", markdown))

        try:
            directory.mkdir(parents=True, exist_ok=True)
            for name, content in wanted:
                path = directory / name
                path.write_text(content, encoding="utf-8", newline="\n")
                written.append(str(path))
        except OSError as exc:
            # The report is already stored in the database, so a file-system
            # problem costs convenience, not the report.
            logger.warning(
                "could not write report files to %s (the report is stored in "
                "the database regardless): %s",
                directory, exc,
            )
        return written


__all__ = ["PreMarketService", "GeneratedReport"]
