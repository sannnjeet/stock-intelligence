"""One person's copy of a stored Pre-Market report.

The report is built once, at 08:25, for everybody: it covers every stock any
account watches, so a watched stock's small items are kept whoever is
reading. What differs per person is only whose stocks are *theirs* - the
pinned HOT STOCKS block and the pin marks. Those are worked out here, when a
report is read, from the report's own sector listing and the reader's own
list. Nobody's copy shows another person's Hot Stocks.
"""

from __future__ import annotations

from typing import Any, Iterable

from backend.premarket.report import StockBlock
from backend.rendering.markdown import (
    HOT_STOCKS_HEADING,
    SECTORS_HEADING,
    STOCK_LINE,
    hot_stocks_lines,
    stock_label,
)

#: Lists of single items that carry a ``watched`` mark.
_ITEM_LISTS = ("unofficial", "market_context", "global_factors", "key_risks")


def _mine(security_id: Any, watched_ids: set[int]) -> bool:
    try:
        return security_id is not None and int(security_id) in watched_ids
    except (TypeError, ValueError):
        return False


def personalise(
    payload: dict[str, Any], watched_ids: set[int], watched_rows: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """The reader's Hot Stocks block and pin marks on a stored report.

    ``watched_ids`` and ``watched_rows`` are the reader's own active list.
    Changes ``payload`` in place and returns it.
    """
    merged: dict[int, dict[str, Any]] = {}
    for sector in payload.get("sectors") or []:
        for stock in sector.get("stocks") or []:
            mine = _mine(stock.get("security_id"), watched_ids)
            stock["watched"] = mine
            for item in stock.get("items") or []:
                item["watched"] = mine
            if not mine:
                continue
            held = merged.get(int(stock["security_id"]))
            if held is None:
                # A stock in two sector groups is shown once, with everything.
                merged[int(stock["security_id"])] = {**stock, "items": list(stock.get("items") or [])}
            else:
                held["items"].extend(stock.get("items") or [])

    for stock in merged.values():
        stock["items"].sort(key=lambda item: -(item.get("importance") or 0))
        stock["top_importance"] = max(
            (item.get("importance") or 0 for item in stock["items"]), default=0
        )

    for key in _ITEM_LISTS:
        for item in payload.get(key) or []:
            item["watched"] = _mine(item.get("security_id"), watched_ids)

    quiet = {
        row.get("nse_symbol") or row.get("company_name")
        for row in watched_rows
        if int(row["security_id"]) not in merged
    }
    payload["hot_stocks"] = sorted(
        merged.values(),
        key=lambda s: (-(s.get("top_importance") or 0), s.get("company_name") or ""),
    )
    payload["hot_stocks_quiet"] = sorted(label for label in quiet if label)
    return payload


def personalise_markdown(markdown: str, payload: dict[str, Any]) -> str:
    """A stored report's Markdown with the reader's own HOT STOCKS block.

    ``payload`` is the report already passed through :func:`personalise`.
    The block is re-rendered with the same code that wrote the report, and
    the pin on each stock in the sector listing follows the reader's list.
    """
    lines = markdown.split("\n")
    try:
        start = lines.index(HOT_STOCKS_HEADING)
        end = lines.index(SECTORS_HEADING, start)
    except ValueError:
        return markdown
    # The block ends at the next heading: the NIFTY 500 STOCKS block, where a
    # report has one, sits between it and the sectors and is kept.
    end = next((i for i in range(start + 1, end) if lines[i].startswith("## ")), end)

    block = hot_stocks_lines(
        [StockBlock.from_dict(stock) for stock in payload.get("hot_stocks") or []],
        list(payload.get("hot_stocks_quiet") or []),
    )
    mine = {
        stock_label(stock.get("company_name") or "", stock.get("nse_symbol"))
        for sector in payload.get("sectors") or []
        for stock in sector.get("stocks") or []
        if stock.get("watched")
    }
    rest = []
    for line in lines[end:]:
        match = STOCK_LINE.match(line)
        if match:
            label = match.group("label")
            # The Nifty 500 mark stays as it was.
            line = f"- **{label}**" + (" 📌" if label in mine else "") + (match.group("mark") or "")
        rest.append(line)
    return "\n".join(lines[:start] + block + rest)


__all__ = ["personalise", "personalise_markdown"]
