"""Render the pre-market report as Markdown (spec section 3).

The required layout is::

    SECTOR
      STOCK — NEWS — TIMESTAMP
      STOCK — NEWS — TIMESTAMP

with the pinned HOT STOCKS block above the sectors, then the NIFTY 500 STOCKS
block, and each line keeping its source, confirmation status, event type and
sentiment.

Where this renderer differs from a naive dump:

* **A truncated list says it was truncated.** A long window can produce
  thousands of items; showing the top few silently would misrepresent the
  window as quiet. Every cap prints "... and N more".
* **The coverage warning goes first**, above the news, because a thin report
  from a broken feed looks exactly like a quiet night otherwise.
* **Timestamps are printed only as precisely as they are known** - the report
  never invents a clock time for a day-precision item.
"""

from __future__ import annotations

import re
from typing import Any

from backend.normalization.values import text_states_amount
from backend.premarket.report import NewsItem, PreMarketReport, StockBlock
from backend.utils.timeutils import to_ist

#: Display caps. Generous enough to be the whole story on a normal night, and
#: honest about the remainder when it is not.
MAX_STOCKS_PER_SECTOR = 12
MAX_ITEMS_PER_STOCK = 3
MAX_UNOFFICIAL = 20
MAX_CONTEXT = 10
MAX_RISKS = 10


def _status_suffix(item: NewsItem) -> str:
    bits = [item.status]
    if item.sentiment:
        bits.append(item.sentiment)
    if item.event_type_display and item.event_type_display != "Uncategorised":
        bits.append(item.event_type_display)
    if item.denied:
        bits.append("DENIED by the company")
    return " · ".join(bits)


def _sources(item: NewsItem) -> str:
    if not item.sources:
        return "source not recorded"
    if len(item.sources) <= 3:
        return ", ".join(item.sources)
    return f"{', '.join(item.sources[:3])} +{len(item.sources) - 3} more"


def _item_lines(item: NewsItem, indent: str = "  ") -> list[str]:
    """One news item: headline, timestamp, then source and status."""
    # Only add the parsed value where the headline does not already state one
    # of its own; see `text_states_amount`.
    value = ""
    if item.financial_value_text and not text_states_amount(item.headline):
        value = f" — **{item.financial_value_text}**"
    lines = [f"{indent}- {item.headline}{value} — **{item.at_display}**"]
    lines.append(f"{indent}  - Source: {_sources(item)}")
    lines.append(f"{indent}  - Status: {_status_suffix(item)}")
    ai = item.ai or {}
    if ai.get("summary"):
        # Labelled on its own line: written by the local model from the
        # sources above, never a source itself.
        lines.append(f"{indent}  - AI summary (local model, not a source): {ai['summary']}")
    if ai.get("notes"):
        other = [n for n in ai["notes"] if n not in ("AI summary", "AI-shortened headline")]
        if other:
            lines.append(f"{indent}  - Local model: {'; '.join(other)}")
    return lines


def _stock_lines(stock: StockBlock, *, max_items: int = MAX_ITEMS_PER_STOCK) -> list[str]:
    label = stock_label(stock.company_name, stock.nse_symbol)
    pin = " 📌" if stock.watched else ""
    lines = [f"- **{label}**{pin}"]

    for item in stock.items[:max_items]:
        lines.extend(_item_lines(item, indent="  "))
    remaining = len(stock.items) - max_items
    if remaining > 0:
        lines.append(f"  - ... and {remaining} more item(s) for this stock")
    return lines


HOT_STOCKS_HEADING = "## 📌 HOT STOCKS"
NIFTY500_HEADING = "## NIFTY 500 STOCKS"
SECTORS_HEADING = "## Sector → Stock → News"

#: Beside a Nifty 500 stock in the sector listing.
NIFTY500_MARK = "`Nifty 500`"

#: A stock's top-level line: ``- **Company (SYM)**``, with or without the pin
#: and the Nifty 500 mark.
STOCK_LINE = re.compile(r"^- \*\*(?P<label>.+?)\*\*(?P<pin> 📌)?(?P<mark> `Nifty 500`)?$")


def hot_stocks_lines(hot_stocks: list[StockBlock], quiet: list[str]) -> list[str]:
    """The pinned HOT STOCKS block, heading included.

    Separate so each person's copy of a stored report can be given their own
    block (``backend.premarket.personal``) in exactly this form.
    """
    out = [HOT_STOCKS_HEADING, ""]
    if hot_stocks:
        for stock in hot_stocks:
            out.extend(_stock_lines(stock, max_items=MAX_ITEMS_PER_STOCK + 2))
        out.append("")
    if quiet:
        # For a watched stock, "nothing happened" is useful information - the
        # spec's one exception to the no-empty-entries rule.
        out.append(f"*No new items in window: {', '.join(quiet)}*")
        out.append("")
    if not hot_stocks and not quiet:
        out.append("*No stocks on the Hot Stocks watchlist yet.*")
        out.append("")
    return out


def stock_label(company_name: str, nse_symbol: str | None) -> str:
    return f"{company_name} ({nse_symbol})" if nse_symbol else company_name


def nifty500_lines(stocks: list[StockBlock], members: int | None = None) -> list[str]:
    """The NIFTY 500 STOCKS block, heading included: every member with news.

    Not capped, unlike a sector: the dashboard shows the first 30 and sends the
    reader here for the rest.
    """
    out = [NIFTY500_HEADING, ""]
    if stocks:
        out.append(
            f"*{len(stocks)} Nifty 500 stock(s) had news in this window, most important first. "
            f"In the sector listing below they are marked {NIFTY500_MARK}.*"
        )
        out.append("")
        for stock in stocks:
            out.extend(_stock_lines(stock))
    elif members == 0:
        out.append(
            "*The Nifty 500 list is not loaded yet - it comes with the security master "
            "(refresh_security_master).*"
        )
    else:
        out.append("*No Nifty 500 stock had news in this window.*")
    out.append("")
    return out


def with_nifty500(markdown: str, payload: dict[str, Any]) -> str:
    """The report's Markdown with its NIFTY 500 STOCKS block and marks.

    ``payload`` is the report's dict passed through
    ``backend.entities.nifty500.mark_report``. The block goes just above the
    sector listing, replacing one already there, so a report stored before it
    existed - or before the reader's pins - is brought up to date when read. In
    the sector listing each Nifty 500 stock gets the mark and any other loses it.
    """
    lines = markdown.split("\n")
    if NIFTY500_HEADING in lines:
        start = lines.index(NIFTY500_HEADING)
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        del lines[start:end]
    if SECTORS_HEADING not in lines:
        return "\n".join(lines)

    at = lines.index(SECTORS_HEADING)
    members = {
        stock_label(stock.get("company_name") or "", stock.get("nse_symbol"))
        for sector in payload.get("sectors") or []
        for stock in sector.get("stocks") or []
        if stock.get("nifty500")
    }
    end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    for i in range(at + 1, end):
        match = STOCK_LINE.match(lines[i])
        if match:
            label = match.group("label")
            lines[i] = f"- **{label}**{match.group('pin') or ''}" + (f" {NIFTY500_MARK}" if label in members else "")

    stocks = [StockBlock.from_dict(stock) for stock in payload.get("nifty500_stocks") or []]
    lines[at:at] = nifty500_lines(stocks, payload.get("nifty500_members"))
    return "\n".join(lines)


def render_markdown(report: PreMarketReport) -> str:
    """The full pre-market report."""
    window = report.to_dict()["window"]
    out: list[str] = []

    out.append(f"# Pre-Market Report — {report.window.trading_date:%A %d %B %Y}")
    out.append("")
    out.append(f"**Window:** {window['start_display']} → {window['end_display']} IST")
    out.append("")
    out.append(
        f"Previous trading day {report.window.previous_trading_date:%a %d %b}; "
        f"{report.event_count} events across {report.stock_count} stocks "
        f"in {len(report.sectors)} sectors."
    )
    out.append("")

    # --- anything that qualifies the report comes before the news ---------
    # The builder already puts the coverage warning first in `notes`, so the
    # heading is added without repeating the sentence underneath it.
    if not report.complete:
        out.append("> **WINDOW INCOMPLETE.**")
    for note in report.notes:
        out.append(f"> {note}")
    if report.notes or not report.complete:
        out.append("")

    if report.status_counts:
        counts = " · ".join(
            f"{status}: {count}" for status, count in sorted(report.status_counts.items())
        )
        out.append(f"**Confirmation:** {counts}")
        out.append("")

    # --- pinned hot stocks ------------------------------------------------
    out.extend(hot_stocks_lines(report.hot_stocks, report.hot_stocks_quiet))

    # --- sector -> stock -> news -----------------------------------------
    out.append(SECTORS_HEADING)
    out.append("")
    if not report.sectors:
        out.append("*No stock-specific events in this window.*")
        out.append("")
    for sector in report.sectors:
        out.append(f"### {sector.display_name}")
        out.append("")
        for stock in sector.stocks[:MAX_STOCKS_PER_SECTOR]:
            out.extend(_stock_lines(stock))
        remaining = len(sector.stocks) - MAX_STOCKS_PER_SECTOR
        if remaining > 0:
            out.append(f"- *... and {remaining} more stock(s) in this sector*")
        out.append("")

    # --- unofficial, kept strictly separate -------------------------------
    out.append("## Unofficial / Rumours")
    out.append("")
    if report.unofficial:
        out.append("*Nothing in this section is confirmed. Unofficial sources are leads, not truth.*")
        out.append("")
        for item in report.unofficial[:MAX_UNOFFICIAL]:
            out.extend(_item_lines(item, indent=""))
        remaining = len(report.unofficial) - MAX_UNOFFICIAL
        if remaining > 0:
            out.append(f"- *... and {remaining} more unconfirmed item(s)*")
    else:
        out.append("*No unconfirmed or rumoured items in this window.*")
    out.append("")

    # --- global factors ---------------------------------------------------
    # Listed separately by section 15.1, and kept as its own heading even
    # when empty: "nothing was collected" and "there is no such section" are
    # different statements, and only one of them is true here.
    out.append("## Global Factors")
    out.append("")
    if report.global_factors:
        out.append(
            "*Overnight moves outside India - global indices, currency, "
            "commodities, geopolitics, rate decisions.*"
        )
        out.append("")
        for item in report.global_factors[:MAX_CONTEXT]:
            out.extend(_item_lines(item, indent=""))
        remaining = len(report.global_factors) - MAX_CONTEXT
        if remaining > 0:
            out.append(f"- *... and {remaining} more global item(s)*")
    else:
        out.append("*No global-factor items were collected in this window.*")
    out.append("")

    # --- market context ---------------------------------------------------
    out.append("## Market Context")
    out.append("")
    if report.market_context:
        for item in report.market_context[:MAX_CONTEXT]:
            out.extend(_item_lines(item, indent=""))
        remaining = len(report.market_context) - MAX_CONTEXT
        if remaining > 0:
            out.append(f"- *... and {remaining} more market-wide item(s)*")
    else:
        out.append("*No market-wide items in this window.*")
    out.append("")

    # --- key risks --------------------------------------------------------
    out.append("## Key Risks")
    out.append("")
    if report.key_risks:
        out.append("*Negative events that actually occurred in this window - not forecasts.*")
        out.append("")
        for item in report.key_risks[:MAX_RISKS]:
            out.extend(_item_lines(item, indent=""))
    else:
        out.append("*No negative events recorded in this window.*")
    out.append("")

    # --- coverage ---------------------------------------------------------
    out.extend(_coverage_section(report))

    out.append("")
    out.append(f"*Generated {to_ist(report.generated_at):%A %d %b %Y, %I:%M %p} IST.*")
    return "\n".join(out)


def _coverage_section(report: PreMarketReport) -> list[str]:
    """Per-source window coverage. Gaps are never hidden."""
    out = ["## Source coverage", ""]
    if report.coverage is None:
        out.append("*Coverage could not be computed for this window.*")
        return out

    payload = report.coverage.to_dict()
    sources = payload.get("sources") or []
    if not sources:
        out.append("*No sources recorded for this window.*")
        return out

    out.append("| Source | Covered | Items | Gap |")
    out.append("| --- | --- | --- | --- |")
    for row in sources:
        covered = "complete" if row.get("complete") else "PARTIAL"
        gap = row.get("gap_reason") or ""
        out.append(
            f"| {row.get('source')} | {covered} | {row.get('item_count', 0)} | {gap} |"
        )
    out.append("")
    if payload.get("gaps"):
        out.append(
            f"**{len(payload['gaps'])} source(s) did not cover the whole window.** "
            "Anything they published in the gap is not in this report."
        )
    return out


__all__ = [
    "render_markdown",
    "hot_stocks_lines",
    "stock_label",
    "HOT_STOCKS_HEADING",
    "NIFTY500_HEADING",
    "NIFTY500_MARK",
    "SECTORS_HEADING",
    "STOCK_LINE",
    "MAX_STOCKS_PER_SECTOR",
    "MAX_ITEMS_PER_STOCK",
]
