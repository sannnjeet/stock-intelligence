"""India Daybook – Stocks in News (spec section 3, second format).

The spec is unusually precise here, so each rule is implemented literally:

* heading ``India Daybook – Stocks in News``;
* one line per stock, ``Company Name: Brief news in 1-2 lines. (Sentiment)``;
* include the order/transaction value when available;
* sort Positive first, then Neutral, then Negative;
* stock-specific news for NSE/BSE-listed companies only - no market
  commentary, opinions or index analysis;
* end with a **Daybook Summary** counting Positive, Neutral and Negative
  stocks;
* include every qualifying stock (aim for 25-50 when available) and **never
  pad with stale or weak items**;
* a line that is not CONFIRMED carries its status, e.g. ``(Positive)
  [REPORTED]``; RUMOUR items are excluded by default.

A stock in NSE's Nifty 500 ends its line with ``[Nifty 500]`` and the summary
counts them (:func:`with_nifty500`), added after rendering so the spec's line
format is untouched and a stored Daybook is marked when it is read.

The "never pad" rule is the one with teeth. When the window genuinely holds
fewer than the target, the Daybook prints what there is and says so, rather
than reaching outside the window or dropping the threshold to make a number.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.models.enums import ConfirmationStatus, Sentiment
from backend.normalization.text import clean_summary
from backend.normalization.values import text_states_amount
from backend.premarket.report import PreMarketReport, StockBlock
from backend.utils.timeutils import to_ist

HEADING = "India Daybook – Stocks in News"
SUMMARY_HEADING = "Daybook Summary"

#: At the end of a Nifty 500 stock's line, and its count in the summary.
NIFTY500_TAG = " [Nifty 500]"
NIFTY500_SUMMARY = "Nifty 500: "

#: Positive, then Neutral, then Negative - the spec's order.
SENTIMENT_ORDER = {
    Sentiment.POSITIVE.value: 0,
    Sentiment.NEUTRAL.value: 1,
    Sentiment.NEGATIVE.value: 2,
}

#: Statuses excluded from the Daybook. RUMOUR by default (configurable);
#: DENIED never belongs in a "stocks in news" list as though it happened.
ALWAYS_EXCLUDED = frozenset({ConfirmationStatus.DENIED.value})


@dataclass(slots=True)
class DaybookLine:
    """One stock's line, before it is rendered."""

    company_name: str
    symbol: str | None
    text: str
    sentiment: str
    status: str
    importance: float

    @property
    def needs_status_tag(self) -> bool:
        return self.status != ConfirmationStatus.CONFIRMED.value

    def render(self, *, tag_non_confirmed: bool = True) -> str:
        line = f"{self.company_name}: {self.text} ({self.sentiment})"
        if tag_non_confirmed and self.needs_status_tag:
            line += f" [{self.status}]"
        return line

    def to_dict(self) -> dict[str, Any]:
        return {
            "company_name": self.company_name,
            "symbol": self.symbol,
            "text": self.text,
            "sentiment": self.sentiment,
            "status": self.status,
            "importance": round(self.importance, 1),
        }


def build_lines(
    report: PreMarketReport,
    *,
    include_rumours: bool = False,
    max_stocks: int | None = None,
) -> list[DaybookLine]:
    """One line per qualifying stock, sorted Positive -> Neutral -> Negative."""
    excluded = set(ALWAYS_EXCLUDED)
    if not include_rumours:
        excluded.add(ConfirmationStatus.RUMOUR.value)
        excluded.add(ConfirmationStatus.UNCONFIRMED.value)

    lines: dict[int | str, DaybookLine] = {}

    for sector in report.sectors:
        for stock in sector.stocks:
            # "Stock-specific news for NSE/BSE-listed companies only": an
            # event whose subject the entity layer could not identify is not
            # a listed company as far as this system knows, so it is left out
            # rather than printed under a name lifted from a headline.
            if stock.security_id is None:
                continue

            best = _best_item(stock, excluded)
            if best is None:
                continue

            key = stock.security_id
            candidate = DaybookLine(
                company_name=stock.company_name,
                symbol=stock.nse_symbol,
                text=_brief(best),
                sentiment=best.sentiment or Sentiment.NEUTRAL.value,
                status=best.status,
                importance=best.importance,
            )
            held = lines.get(key)
            if held is None or candidate.importance > held.importance:
                lines[key] = candidate

    # With rumours included, they have to be drawn from `unofficial`: the
    # report routes them out of `sectors` before this runs, so reading only
    # the sectors made `include_rumours` impossible to satisfy.
    if include_rumours:
        for item in report.unofficial:
            if item.security_id is None or item.denied:
                continue
            candidate = DaybookLine(
                company_name=item.company_name or "",
                symbol=item.nse_symbol,
                text=_brief(item),
                sentiment=item.sentiment or Sentiment.NEUTRAL.value,
                status=item.status,
                importance=item.importance,
            )
            if not candidate.company_name:
                continue
            held = lines.get(item.security_id)
            if held is None or candidate.importance > held.importance:
                lines[item.security_id] = candidate

    # Selection and ordering are deliberately separate steps.
    #
    # The spec asks for Positive first, then Neutral, then Negative - but that
    # is a DISPLAY order. Applying the cap after sorting by sentiment produced
    # a 50-line Daybook of 50 positives and nothing else, which misrepresents
    # the window badly: a reader would conclude nothing bad happened. So the
    # cap picks the most important stocks whatever their sentiment, and the
    # sentiment ordering is applied to what survives.
    chosen = sorted(lines.values(), key=lambda line: -line.importance)
    if max_stocks is not None:
        chosen = chosen[:max_stocks]

    return sorted(
        chosen,
        key=lambda line: (
            SENTIMENT_ORDER.get(line.sentiment, 1),
            -line.importance,
            line.company_name,
        ),
    )


def _best_item(stock: StockBlock, excluded: set[str]):
    """The one event that best represents this stock in the window."""
    eligible = [
        item for item in stock.items
        if item.status not in excluded and not item.denied
    ]
    if not eligible:
        return None
    return max(eligible, key=lambda item: item.importance)


def _brief(item) -> str:
    """One or two lines of news, with the transaction value when stated."""
    # Run through the display cleaner rather than using the stored text
    # directly: rows collected before a cleaning fix still render correctly,
    # and the stored original is untouched either way.
    text = clean_summary(item.summary or item.headline or "", max_length=400)

    # An exchange-style headline repeats the company before a colon; the
    # Daybook line already names the company, so the repetition is dropped.
    if ":" in text[:80]:
        head, _, tail = text.partition(":")
        if len(head) < 60 and tail.strip():
            text = tail.strip()

    text = " ".join(text.split())
    if len(text) > 240:
        text = text[:237].rstrip() + "..."

    # The parsed value is only appended when the text states no amount of its
    # own. A long article often mentions several figures - Kalpataru's order
    # note gives both a Rs 2,025 crore order and a Rs 13,219 crore order book
    # - and appending the parsed one beside a different stated one reads as a
    # correction of the publisher. Where the text already quantifies itself,
    # the publisher's own figure stands.
    value = item.financial_value_text
    if value and not text_states_amount(text):
        text = f"{text} ({value})"
    if text and not text.endswith((".", "!", "?")):
        text += "."
    return text


def render_daybook(
    report: PreMarketReport,
    *,
    include_rumours: bool = False,
    tag_non_confirmed: bool = True,
    target_min: int = 25,
    target_max: int = 50,
) -> str:
    """The Daybook as plain text."""
    lines = build_lines(report, include_rumours=include_rumours, max_stocks=target_max)

    out: list[str] = [HEADING, "=" * len(HEADING), ""]
    window = report.to_dict()["window"]
    out.append(f"{window['start_display']} → {window['end_display']} IST")
    out.append("")

    if not report.complete:
        out.append(
            "NOTE: window coverage is incomplete - some sources did not cover "
            "the whole window, so qualifying stocks may be missing."
        )
        out.append("")

    if not lines:
        out.append("No qualifying stock-specific news in this window.")
        out.append("")
    else:
        for line in lines:
            out.append(line.render(tag_non_confirmed=tag_non_confirmed))
        out.append("")

    counts = {
        Sentiment.POSITIVE.value: 0,
        Sentiment.NEUTRAL.value: 0,
        Sentiment.NEGATIVE.value: 0,
    }
    for line in lines:
        counts[line.sentiment] = counts.get(line.sentiment, 0) + 1

    out.append(SUMMARY_HEADING)
    out.append("-" * len(SUMMARY_HEADING))
    out.append(f"Positive: {counts[Sentiment.POSITIVE.value]}")
    out.append(f"Neutral : {counts[Sentiment.NEUTRAL.value]}")
    out.append(f"Negative: {counts[Sentiment.NEGATIVE.value]}")
    out.append(f"Total   : {len(lines)}")

    # "Never pad with stale or weak items": when the window holds fewer than
    # the target, that is stated rather than made up.
    if 0 < len(lines) < target_min:
        out.append("")
        out.append(
            f"Only {len(lines)} qualifying stock(s) in this window, below the "
            f"target of {target_min}. Not padded with stale or weaker items."
        )

    out.append("")
    out.append(f"Generated {to_ist(report.generated_at):%A %d %b %Y, %I:%M %p} IST.")
    return "\n".join(out)


def with_nifty500(daybook: str, payload: dict[str, Any]) -> str:
    """The Daybook with each Nifty 500 stock's line tagged and counted.

    ``payload`` is the report's dict passed through
    ``backend.entities.nifty500.mark_report``. A stock line is
    ``Company: news. (Sentiment)``; the company is matched exactly against the
    report's Nifty 500 stocks (its sectors, and its rumours when the Daybook
    includes them). Tags and the count already there are replaced, so applying
    this twice changes nothing.
    """
    names = {
        stock.get("company_name")
        for sector in payload.get("sectors") or []
        for stock in sector.get("stocks") or []
        if stock.get("nifty500") and stock.get("security_id") is not None
    } | {item.get("company_name") for item in payload.get("unofficial") or [] if item.get("nifty500")}
    names.discard(None)
    names.discard("")

    lines = [line for line in daybook.split("\n") if not line.startswith(NIFTY500_SUMMARY)]
    try:
        summary = lines.index(SUMMARY_HEADING)
    except ValueError:
        return daybook
    marked = 0
    for i in range(summary):
        line = lines[i].removesuffix(NIFTY500_TAG)
        name, colon, _ = line.partition(": ")
        if colon and name in names:
            line += NIFTY500_TAG
            marked += 1
        lines[i] = line
    total = next((i for i in range(summary, len(lines)) if lines[i].startswith("Total")), None)
    if total is not None:
        lines.insert(total + 1, f"{NIFTY500_SUMMARY}{marked}")
    return "\n".join(lines)


__all__ = [
    "render_daybook", "build_lines", "with_nifty500", "DaybookLine", "HEADING", "SENTIMENT_ORDER",
    "NIFTY500_TAG",
]
