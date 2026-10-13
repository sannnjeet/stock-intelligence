"""The Stock Analysis tab's analyst report: a seasoned analyst's blunt verdict on one stock.

The brief (the owner's own): tear the company apart on fundamentals,
management, valuation, the chart and the risks, and end with Buy, Hold or
Avoid, a conviction out of 10, the price at which it gets interesting and
one line - no diplomatic answer. Written by Gemini (Claude first when switched
on; :mod:`backend.ai.llm`) in one request - or, with more free AIs' keys set, by
a team of them, each taking a part (:mod:`backend.analysis.research_team`).

What it reads - public market data, worked out here so the model is given
numbers, not asked to invent them:

* **Fundamentals** - BharatStock's yearly and quarterly statements, ratios
  and shareholding (companies' filings, licensed), and from them: revenue and
  profit growth, margin trajectory, cash from operations against reported
  profit, free cash flow, debt and net debt, ROE year by year, receivable
  days, other income's share of profit, equity dilution, promoter stake
  changes - with screens that flag the usual warning signs.
* **Valuation** - P/E and EV/EBITDA now and at each year end (the price then
  over that year's EPS / EBITDA), their averages, and sector peers' ratios.
* **The chart** - the stock's daily candles (years of them, Dhan / Upstox):
  averages and their slope, RSI, 52-week range, returns, volume on up days
  against down days, on-balance volume, delivery %, support and resistance
  from swing highs and lows, and two years of weekly candles.
* **Today, live** - the live quote (Upstox's feed / Dhan / Upstox) and today's
  1-minute prices (Upstox): VWAP, the day's high and low and when, the last
  hour's move, volume against a normal day, 15-minute candles; today's candle
  so far is added to the daily ones the chart is worked out from.
* **Filings** (90 days), **news** (30 days), **brokers' calls** (6 months)
  and **corporate actions** the system collected.
* **Documents the person attaches** - the annual report, MD&A, concall
  transcripts (PDF or text). They are the only source for management's tone:
  without them the report says so instead of guessing.

Not read: Screener, NSE's website or any other site whose terms forbid it;
promoter pledges unless the shareholding data has them. Never the account.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta
from typing import Any

from backend.analysis import stock as stock_module
from backend.market_data.equity_history import equity_key
from backend.market_data.history_store import HistoryStore, ist_day
from backend.utils.timeutils import now_utc, to_db

CRORE = 1e7

SYSTEM = """You are a seasoned Indian equity research analyst with 20 years of experience across fundamental analysis, \
technical analysis and behavioural finance. You are writing for one private investor's own dashboard. They asked you to \
tear this company apart and give them the truth, even if it is uncomfortable - not a balanced, diplomatic answer.

You are given a JSON brief built from the company's statutory filings (yearly and quarterly statements, ratios, \
shareholding), its daily price history with indicators worked out from it, sector peers' ratios, recent filings, news \
and brokers' calls - and possibly documents (annual report, MD&A, concall transcripts). Amounts are in Rs crore unless \
named otherwise; percentages are percent.

Judge it on:
1. FUNDAMENTALS - is the business genuinely healthy or only good on the surface? Revenue quality, margin trajectory, \
cash from operations against reported profit, debt structure, ROE sustainability. Flag accounting red flags (the brief's \
"screens" are hints worked out from the numbers - check them, do not just repeat them).
2. MANAGEMENT DNA - read the transcripts and MD&A between the lines: confident or defensive, overpromising and \
underdelivering, tone against last year. A promoter pledge or a falling promoter stake is a red flag - call it out.
3. VALUATION REALITY - is the market pricing in perfection? Current P/E and EV/EBITDA against the stock's own history \
and its peers. Say whether the investor is paying a premium for growth that may never come.
4. TECHNICAL STRUCTURE - where it is in its cycle (accumulation, markup, distribution or markdown), key support and \
resistance, and whether volume confirms the price or diverges from it. live_today, when given, is today's live price \
and intraday action (VWAP, the day's high and low, 15-minute candles) - use it.
5. RISK FACTORS - the 3 things that could destroy the thesis: one sector, one company-specific, one macro.
6. FINAL VERDICT - Buy, Hold or Avoid; conviction out of 10; the price at which it becomes interesting if not now; one \
line that sums the stock up.

Rules:
- Use only the brief and the documents. Never invent a number, an event, a quote or a peer figure. Quote the numbers \
you rely on.
- What the brief lacks (no transcripts, no pledge data, no peer ratios, too little history), say plainly in data_gaps \
and in the section it affects, and judge with what there is - without transcripts or MD&A, management can only be read \
from the filings and numbers, so say so and mark its tone unclear unless the evidence is strong.
- Be direct and specific. No filler, no "on the one hand" hedging, no disclaimers - the page carries its own.
- Support and resistance are prices in rupees taken from the brief's levels and candles.
- "interesting_at" is a price in rupees (null only if no price would make it interesting)."""

_SECTION = {
    "type": "object",
    "properties": {
        "rating": {"type": "string"},
        "summary": {"type": "string"},
        "points": {"type": "array", "items": {"type": "string"}},
        "red_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["rating", "summary", "points", "red_flags"],
    "additionalProperties": False,
}


def _section(ratings: list[str]) -> dict[str, Any]:
    return {**_SECTION, "properties": {**_SECTION["properties"], "rating": {"type": "string", "enum": ratings}}}


SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "fundamentals": _section(["healthy", "mixed", "weak", "unclear"]),
        "management": _section(["confident", "measured", "defensive", "unclear"]),
        "valuation": _section(["cheap", "fair", "expensive", "unclear"]),
        "technical": {
            "type": "object",
            "properties": {
                "phase": {"type": "string", "enum": ["accumulation", "markup", "distribution", "markdown", "unclear"]},
                "summary": {"type": "string"},
                "points": {"type": "array", "items": {"type": "string"}},
                "support": {"type": "array", "items": {"type": "number"}},
                "resistance": {"type": "array", "items": {"type": "number"}},
                "volume": {"type": "string", "enum": ["confirming", "diverging", "unclear"]},
            },
            "required": ["phase", "summary", "points", "support", "resistance", "volume"],
            "additionalProperties": False,
        },
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"kind": {"type": "string", "enum": ["sector", "company", "macro"]},
                               "risk": {"type": "string"}},
                "required": ["kind", "risk"],
                "additionalProperties": False,
            },
        },
        "verdict": {
            "type": "object",
            "properties": {
                "call": {"type": "string", "enum": ["Buy", "Hold", "Avoid"]},
                "conviction": {"type": "integer"},
                "interesting_at": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "interesting_why": {"type": "string"},
                "one_line": {"type": "string"},
            },
            "required": ["call", "conviction", "interesting_at", "interesting_why", "one_line"],
            "additionalProperties": False,
        },
        "data_gaps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["fundamentals", "management", "valuation", "technical", "risks", "verdict", "data_gaps"],
    "additionalProperties": False,
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _n(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number


def _r(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


def _cr(value: Any) -> float | None:
    number = _n(value)
    return None if number is None else round(number / CRORE, 2)


def _pct(part: float | None, whole: float | None) -> float | None:
    return None if part is None or not whole else round(part / whole * 100, 2)


def _growth(now: float | None, then: float | None, years: float = 1) -> float | None:
    if now is None or then is None or then <= 0 or now <= 0 or years <= 0:
        return None
    return round(((now / then) ** (1 / years) - 1) * 100, 2)


def fiscal_end(row: dict[str, Any]) -> date | None:
    """When a statement period ended: its own end date when given, else 31 March of its fiscal
    year (Indian companies' year), or the quarter's last day."""
    for key in ("period_end_date", "period_end", "end_date", "as_on_date", "date"):
        if row.get(key):
            try:
                return date.fromisoformat(str(row[key])[:10])
            except ValueError:
                pass
    text = str(row.get("fiscal_year") or "")
    years = [int(y) for y in re.findall(r"(?<!\d)(\d{4})(?!\d)", text)]
    two = re.search(r"(\d{4})\s*[-/]\s*(\d{2})(?!\d)", text)
    if two:
        year = int(two.group(1)[:2] + two.group(2))
    elif years:
        year = max(years)
    else:
        short = re.search(r"FY\s*(\d{2})(?!\d)", text, re.I)
        if not short:
            return None
        year = 2000 + int(short.group(1))
    quarter = str(row.get("quarter") or "").upper()
    ends = {"Q1": date(year - 1, 6, 30), "Q2": date(year - 1, 9, 30), "Q3": date(year - 1, 12, 31), "Q4": date(year, 3, 31)}
    return ends.get(quarter, date(year, 3, 31))


# --------------------------------------------------------------------------- #
# prices and the chart
# --------------------------------------------------------------------------- #

def candles(store: HistoryStore, symbol: str) -> list[dict[str, Any]]:
    """The stock's daily candles, oldest first, one a day."""
    by_day: dict[str, Any] = {}
    for row in store.candles(equity_key(symbol), "1d", 0, 2**31):
        if row["close"] is not None:
            by_day[ist_day(row["ts"])] = row
    return [{"date": day, "open": _n(by_day[day]["open"]), "high": _n(by_day[day]["high"]), "low": _n(by_day[day]["low"]),
             "close": float(by_day[day]["close"]), "volume": _n(by_day[day]["volume"]) or 0.0} for day in sorted(by_day)]


def _sma(values: list[float], n: int, end: int | None = None) -> float | None:
    end = len(values) if end is None else end
    return sum(values[end - n:end]) / n if end >= n else None


def _rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) <= n:
        return None
    gains = [max(b - a, 0.0) for a, b in zip(closes, closes[1:])]
    losses = [max(a - b, 0.0) for a, b in zip(closes, closes[1:])]
    up, down = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        up, down = (up * (n - 1) + g) / n, (down * (n - 1) + l) / n
    return 100.0 if down == 0 else round(100 - 100 / (1 + up / down), 1)


def swing_levels(bars: list[dict[str, Any]], price: float, *, width: int = 5, merge_pct: float = 1.5) -> dict[str, list[dict]]:
    """Support and resistance from swing lows and highs of the last year (a bar lower / higher than
    ``width`` bars either side), close ones merged; each with how often it was touched."""
    points: list[tuple[float, str]] = []
    for i in range(width, len(bars) - width):
        window = bars[i - width:i + width + 1]
        low, high = bars[i]["low"], bars[i]["high"]
        if low is not None and all(low <= (b["low"] if b["low"] is not None else low) for b in window):
            points.append((low, "low"))
        if high is not None and all(high >= (b["high"] if b["high"] is not None else high) for b in window):
            points.append((high, "high"))
    levels: list[dict[str, Any]] = []
    for level, _ in sorted(points):
        if levels and level <= levels[-1]["price"] * (1 + merge_pct / 100):
            last = levels[-1]
            last["price"] = (last["price"] * last["touches"] + level) / (last["touches"] + 1)
            last["touches"] += 1
        else:
            levels.append({"price": level, "touches": 1})
    for level in levels:
        level["price"] = round(level["price"], 2)
    support = sorted((lv for lv in levels if lv["price"] < price), key=lambda lv: -lv["price"])[:4]
    resistance = sorted((lv for lv in levels if lv["price"] >= price), key=lambda lv: lv["price"])[:4]
    return {"support": support, "resistance": resistance}


def weekly(bars: list[dict[str, Any]], weeks: int = 104) -> list[list[Any]]:
    """Weekly candles [week starting, open, high, low, close, volume], the last ``weeks``."""
    out: dict[str, list[Any]] = {}
    for bar in bars:
        day = date.fromisoformat(bar["date"])
        monday = (day - timedelta(days=day.weekday())).isoformat()
        week = out.get(monday)
        if week is None:
            out[monday] = [monday, bar["open"] or bar["close"], bar["high"] or bar["close"], bar["low"] or bar["close"],
                           bar["close"], bar["volume"]]
        else:
            week[2] = max(week[2], bar["high"] or bar["close"])
            week[3] = min(week[3], bar["low"] or bar["close"])
            week[4] = bar["close"]
            week[5] += bar["volume"]
    rows = [out[k] for k in sorted(out)][-weeks:]
    return [[w[0], *(round(v, 2) for v in w[1:5]), int(w[5])] for w in rows]


def technicals(bars: list[dict[str, Any]], delivery: list[float] | None = None) -> dict[str, Any]:
    """The chart, worked out: what the model reads to place the stock in its cycle."""
    if len(bars) < 30:
        return {"available": False, "sessions": len(bars)}
    closes = [b["close"] for b in bars]
    vols = [b["volume"] for b in bars]
    price = closes[-1]
    out: dict[str, Any] = {"available": True, "sessions": len(bars), "first": bars[0]["date"], "as_of": bars[-1]["date"],
                           "close": round(price, 2)}
    for n in (20, 50, 200):
        avg = _sma(closes, n)
        before = _sma(closes, n, len(closes) - 20)
        out[f"sma{n}"] = _r(avg)
        out[f"vs_sma{n}_pct"] = _r((price / avg - 1) * 100) if avg else None
        out[f"sma{n}_slope_20d_pct"] = _r((avg / before - 1) * 100) if avg and before else None
    out["rsi14"] = _rsi(closes)
    year = bars[-252:]
    high = max(b["high"] or b["close"] for b in year)
    low = min(b["low"] or b["close"] for b in year)
    out.update({"high_52w": round(high, 2), "low_52w": round(low, 2), "from_high_pct": _r((price / high - 1) * 100),
                "from_low_pct": _r((price / low - 1) * 100)})
    out["returns_pct"] = {label: _r((price / closes[-1 - k] - 1) * 100) if len(closes) > k else None
                          for label, k in (("1M", 21), ("3M", 63), ("6M", 126), ("1Y", 252), ("3Y", 756), ("5Y", 1260))}
    recent = bars[-50:]
    up = sum(b["volume"] for prev, b in zip(bars[-51:-1], recent) if b["close"] > prev["close"])
    down = sum(b["volume"] for prev, b in zip(bars[-51:-1], recent) if b["close"] < prev["close"])
    out["volume"] = {
        "avg_20d": int(sum(vols[-20:]) / 20), "avg_50d": int(sum(vols[-50:]) / len(vols[-50:])),
        "avg_1y": int(sum(vols[-252:]) / len(vols[-252:])),
        "up_day_vs_down_day_volume_50d": _r(up / down) if down else None,
    }
    obv, series = 0.0, []
    for prev, bar in zip(bars, bars[1:]):
        obv += bar["volume"] if bar["close"] > prev["close"] else -bar["volume"] if bar["close"] < prev["close"] else 0
        series.append(obv)
    if len(series) > 50:
        out["obv_change_50d_vs_avg_volume"] = _r((series[-1] - series[-51]) / (out["volume"]["avg_50d"] or 1), 1)
    if delivery:
        out["delivery_pct"] = {"avg_20d": _r(sum(delivery[-20:]) / len(delivery[-20:])),
                               "avg_60d": _r(sum(delivery[-60:]) / len(delivery[-60:]))}
    out["levels"] = swing_levels(year, price)
    out["weekly_candles_2y"] = weekly(bars)
    out["daily_candles_60d"] = [[b["date"], _r(b["open"]), _r(b["high"]), _r(b["low"]), round(b["close"], 2), int(b["volume"])]
                                for b in bars[-60:]]
    if bars[-1].get("live"):
        out["last_candle_is_today_so_far"] = True
    return out


# --------------------------------------------------------------------------- #
# today, live
# --------------------------------------------------------------------------- #

def with_today(bars: list[dict[str, Any]], quote: dict[str, Any] | None, day: date) -> list[dict[str, Any]]:
    """The daily candles with today's so far (from the live quote) added - on a trading day once
    the market has opened, when the stored ones end before today."""
    if not quote or quote.get("last") is None or (bars and bars[-1]["date"] >= day.isoformat()):
        return bars
    last = float(quote["last"])
    return [*bars, {"date": day.isoformat(), "open": _n(quote.get("open")) or last, "high": _n(quote.get("high")) or last,
                    "low": _n(quote.get("low")) or last, "close": last, "volume": _n(quote.get("volume")) or 0.0,
                    "live": True}]


def intraday(series: dict[str, list[Any]] | None, *, avg_volume: float | None = None) -> dict[str, Any] | None:
    """Today's 1-minute prices, summed up: VWAP, the day's high and low and when, the last
    30 / 60 minutes' move, volume against an average day, and 15-minute candles."""
    from backend.utils.timeutils import IST

    series = series or {}
    columns = [series.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    rows = []
    for i, ts in enumerate(series.get("timestamp") or []):
        values = [_n(col[i]) if i < len(col) else None for col in columns]
        if values[3] is not None:
            o, h, lo, c, v = values
            rows.append((datetime.fromtimestamp(ts, IST), o or c, h or c, lo or c, c, v or 0.0))
    if not rows:
        return None
    volume = sum(r[5] for r in rows)
    vwap = sum((r[2] + r[3] + r[4]) / 3 * r[5] for r in rows) / volume if volume else None
    high = max(rows, key=lambda r: r[2])
    low = min(rows, key=lambda r: r[3])
    last = rows[-1]

    def move(minutes: int) -> float | None:
        before = [r for r in rows if r[0] <= last[0] - timedelta(minutes=minutes)]
        return _r((last[4] / before[-1][4] - 1) * 100) if before and before[-1][4] else None

    slots: dict[str, list[Any]] = {}
    for at, o, h, lo, c, v in rows:
        slot = at.replace(minute=at.minute - at.minute % 15, second=0).strftime("%H:%M")
        bar = slots.get(slot)
        if bar is None:
            slots[slot] = [slot, o, h, lo, c, v]
        else:
            bar[2], bar[3], bar[4], bar[5] = max(bar[2], h), min(bar[3], lo), c, bar[5] + v
    return {
        "minutes": len(rows), "from": rows[0][0].strftime("%H:%M"), "to": last[0].strftime("%H:%M"),
        "open": _r(rows[0][1]), "high": _r(high[2]), "high_at": high[0].strftime("%H:%M"), "low": _r(low[3]),
        "low_at": low[0].strftime("%H:%M"), "last": _r(last[4]), "vwap": _r(vwap),
        "vs_vwap_pct": _r((last[4] / vwap - 1) * 100) if vwap else None,
        "change_last_30m_pct": move(30), "change_last_60m_pct": move(60), "volume": int(volume),
        "volume_vs_average_day_pct": _r(volume / avg_volume * 100, 0) if avg_volume else None,
        "intraday_15m": [[s[0], *(_r(x) for x in s[1:5]), int(s[5])] for s in slots.values()],
    }


def live_today(quote: dict[str, Any] | None, minutes: dict[str, Any] | None, *, at: datetime, market_open: bool,
               avg_volume: float | None) -> dict[str, Any] | None:
    """The brief's ``live_today``: the live quote, and the day's minutes when there are some."""
    if not quote or quote.get("last") is None:
        return None
    volume = _n(quote.get("volume"))
    return {
        "at": at.strftime("%Y-%m-%d %H:%M IST"), "market": "open" if market_open else "closed",
        "source": quote.get("source"),
        **{k: _r(_n(quote.get(k))) for k in ("last", "prev_close", "open", "high", "low", "change", "change_pct")},
        "volume": int(volume) if volume is not None else None,
        "volume_vs_avg_20d_pct": _r(volume / avg_volume * 100, 0) if volume and avg_volume else None,
        **({"today": {k: v for k, v in minutes.items() if k != "intraday_15m"},
            "intraday_15m": minutes["intraday_15m"]} if minutes else {}),
    }


# --------------------------------------------------------------------------- #
# fundamentals
# --------------------------------------------------------------------------- #

#: The statement lines the brief carries (BharatStock's names), in Rs crore.
ANNUAL_LINES = ("revenue", "other_income", "total_expenses", "operating_profit", "ebitda", "finance_costs",
                "depreciation_and_amortisation", "profit_before_tax", "tax_expense", "net_profit", "total_assets",
                "property_plant_equipment", "inventories", "trade_receivables_current", "cash_and_cash_equivalents",
                "total_equity", "paid_up_equity_capital", "borrowings_non_current", "borrowings_current",
                "trade_payables_current", "cash_flow_operating", "cash_flow_investing", "cash_flow_financing", "capex",
                "interest_earned", "net_interest_income", "deposits", "advances")
PER_SHARE = ("eps",)
RATIO_LINES = ("gross_npa_pct", "net_npa_pct")


def _statement(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Statement periods oldest first, amounts in crore, with their end dates."""
    out = []
    for row in rows or []:
        end = fiscal_end(row)
        entry = {"period": f"{row.get('quarter') + ' ' if row.get('quarter') else ''}{row.get('fiscal_year') or ''}".strip(),
                 "ended": end.isoformat() if end else None}
        for line in ANNUAL_LINES:
            if row.get(line) is not None:
                entry[line] = _cr(row[line])
        for line in (*PER_SHARE, *RATIO_LINES):
            if row.get(line) is not None:
                entry[line] = _r(_n(row[line]))
        out.append(entry)
    return sorted(out, key=lambda e: e["ended"] or "")


def _debt(row: dict[str, Any]) -> float | None:
    parts = [row.get("borrowings_non_current"), row.get("borrowings_current")]
    return round(sum(p for p in parts if p is not None), 2) if any(p is not None for p in parts) else None


def _ebitda(row: dict[str, Any]) -> float | None:
    if row.get("ebitda") is not None:
        return row["ebitda"]
    if row.get("operating_profit") is not None and row.get("depreciation_and_amortisation") is not None:
        return row["operating_profit"] + row["depreciation_and_amortisation"]
    return row.get("operating_profit")


def fundamentals_digest(annual: list[dict[str, Any]], quarterly: list[dict[str, Any]],
                        shareholding: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Year by year: growth, margins, cash against profit, debt, ROE - and screens for the usual warning signs."""
    years = []
    for i, row in enumerate(annual):
        prev = annual[i - 1] if i else None
        revenue, profit = row.get("revenue"), row.get("net_profit")
        cfo, capex = row.get("cash_flow_operating"), row.get("capex")
        equity, prev_equity = row.get("total_equity"), (prev or {}).get("total_equity")
        avg_equity = (equity + prev_equity) / 2 if equity and prev_equity else equity
        debt = _debt(row)
        pbt, finance = row.get("profit_before_tax"), row.get("finance_costs")
        years.append({
            "period": row["period"],
            "revenue_growth_pct": _growth(revenue, (prev or {}).get("revenue")),
            "operating_margin_pct": _pct(row.get("operating_profit"), revenue),
            "net_margin_pct": _pct(profit, revenue),
            "cfo_to_profit": _r(cfo / profit) if cfo is not None and profit else None,
            "free_cash_flow": _r(cfo - abs(capex)) if cfo is not None and capex is not None else None,
            "debt": debt,
            "net_debt": _r(debt - (row.get("cash_and_cash_equivalents") or 0)) if debt is not None else None,
            "debt_to_equity": _r(debt / equity) if debt is not None and equity else None,
            "roe_pct": _pct(profit, avg_equity),
            "interest_cover": _r((pbt + finance) / finance) if pbt is not None and finance else None,
            "other_income_share_of_pbt_pct": _pct(row.get("other_income"), pbt) if pbt and pbt > 0 else None,
            "receivable_days": _r(row["trade_receivables_current"] / revenue * 365, 0)
            if row.get("trade_receivables_current") is not None and revenue else None,
            "tax_rate_pct": _pct(row.get("tax_expense"), pbt) if pbt and pbt > 0 else None,
        })
    out: dict[str, Any] = {"years": years}
    if len(annual) >= 2:
        last, n = annual[-1], len(annual) - 1
        for label, span in (("3y", 3), ("5y", 5)):
            if n >= span:
                base = annual[-1 - span]
                out[f"revenue_cagr_{label}_pct"] = _growth(last.get("revenue"), base.get("revenue"), span)
                out[f"profit_cagr_{label}_pct"] = _growth(last.get("net_profit"), base.get("net_profit"), span)
        recent = annual[-3:]
        cfo = [r.get("cash_flow_operating") for r in recent]
        profit = [r.get("net_profit") for r in recent]
        if all(v is not None for v in cfo + profit) and sum(profit) > 0:
            out["cfo_to_profit_3y"] = _r(sum(cfo) / sum(profit))
    if len(quarterly) >= 5:
        latest, year_ago = quarterly[-1], quarterly[-5]
        out["latest_quarter"] = {
            "period": latest["period"],
            "revenue_yoy_pct": _growth(latest.get("revenue"), year_ago.get("revenue")),
            "profit_yoy_pct": _growth(latest.get("net_profit"), year_ago.get("net_profit")),
            "operating_margin_pct": _pct(latest.get("operating_profit"), latest.get("revenue")),
            "operating_margin_year_ago_pct": _pct(year_ago.get("operating_profit"), year_ago.get("revenue")),
        }
    out["screens"] = screens(annual, years, shareholding)
    return out


def screens(annual: list[dict[str, Any]], years: list[dict[str, Any]], shareholding: list[dict[str, Any]] | None) -> list[str]:
    """Warning signs worked out from the numbers - hints for the model to check, not conclusions."""
    flags: list[str] = []
    recent = years[-3:]
    ratios = [y["cfo_to_profit"] for y in recent if y["cfo_to_profit"] is not None]
    if len(ratios) >= 2 and sum(ratios) / len(ratios) < 0.7:
        flags.append(f"cash from operations averaged {sum(ratios) / len(ratios):.2f}x reported profit over the last "
                     f"{len(ratios)} years (below 0.7x: profits not turning into cash)")
    days = [y["receivable_days"] for y in years[-4:] if y["receivable_days"] is not None]
    if len(days) >= 3 and days[-1] > days[0] * 1.3:
        flags.append(f"receivable days rose from {days[0]:.0f} to {days[-1]:.0f}")
    other = [y["other_income_share_of_pbt_pct"] for y in recent if y["other_income_share_of_pbt_pct"] is not None]
    if other and other[-1] > 25:
        flags.append(f"other income was {other[-1]:.0f}% of profit before tax in the last year")
    debts = [y["debt"] for y in years[-4:] if y["debt"] is not None]
    revenues = [r.get("revenue") for r in annual[-4:] if r.get("revenue") is not None]
    if len(debts) >= 3 and len(revenues) >= 3 and debts[0] and revenues[0] and debts[-1] / debts[0] > 1.5 * (revenues[-1] / revenues[0]):
        flags.append(f"debt grew from {debts[0]:,.0f} to {debts[-1]:,.0f} crore, much faster than revenue")
    capital = [r.get("paid_up_equity_capital") for r in annual[-4:] if r.get("paid_up_equity_capital") is not None]
    if len(capital) >= 2 and capital[0] and capital[-1] > capital[0] * 1.05:
        flags.append(f"paid-up equity capital rose {(capital[-1] / capital[0] - 1) * 100:.0f}% in "
                     f"{len(capital) - 1} years (new shares: dilution, unless a bonus or split)")
    margins = [y["operating_margin_pct"] for y in years[-4:] if y["operating_margin_pct"] is not None]
    if len(margins) >= 3 and margins[-1] < margins[0] - 3:
        flags.append(f"operating margin fell from {margins[0]:.1f}% to {margins[-1]:.1f}%")
    roes = [y["roe_pct"] for y in years[-4:] if y["roe_pct"] is not None]
    if len(roes) >= 3 and roes[-1] < roes[0] - 4:
        flags.append(f"ROE fell from {roes[0]:.1f}% to {roes[-1]:.1f}%")
    holding = sorted(shareholding or [], key=lambda r: str(r.get("as_on_date") or ""))
    promoter = [_n(r.get("promoter_pct")) for r in holding if _n(r.get("promoter_pct")) is not None]
    if len(promoter) >= 2 and promoter[-1] < promoter[max(0, len(promoter) - 5)] - 1:
        flags.append(f"promoter holding fell from {promoter[max(0, len(promoter) - 5)]:.2f}% to {promoter[-1]:.2f}% "
                     "over the last year")
    pledged = [(k, _n(v)) for r in holding[-1:] for k, v in r.items() if "pledg" in k.lower() and _n(v)]
    for key, value in pledged:
        flags.append(f"promoter pledge: {key} = {value}")
    return flags


def valuation(annual: list[dict[str, Any]], bars: list[dict[str, Any]], metrics: dict[str, Any]) -> dict[str, Any]:
    """P/E and EV/EBITDA now and at each year end, from the price then and that year's EPS / EBITDA.
    Shares are taken as today's (market cap over price) - a split or new issue since moves the old ones."""
    price = bars[-1]["close"] if bars else _n(metrics.get("current_price"))
    market_cap = _n(metrics.get("market_cap"))      # Rs crore
    shares_cr = market_cap / price if market_cap and price else None
    by_day = {b["date"]: b["close"] for b in bars}
    days = sorted(by_day)

    def close_on(day: date) -> float | None:
        text = day.isoformat()
        before = [d for d in days if d <= text][-1:] if days else []
        return by_day[before[0]] if before and (day - date.fromisoformat(before[0])).days <= 10 else None

    history = []
    for row in annual:
        if not row.get("ended"):
            continue
        then = close_on(date.fromisoformat(row["ended"]))
        eps, ebitda = row.get("eps"), _ebitda(row)
        debt = _debt(row)
        entry = {"period": row["period"], "price": _r(then), "eps": eps,
                 "pe": _r(then / eps, 1) if then and eps and eps > 0 else None}
        if then and shares_cr and ebitda and ebitda > 0:
            ev = then * shares_cr + (debt or 0) - (row.get("cash_and_cash_equivalents") or 0)
            entry["ev_ebitda"] = _r(ev / ebitda, 1)
        history.append(entry)
    pes = [h["pe"] for h in history if h.get("pe")]
    evs = [h["ev_ebitda"] for h in history if h.get("ev_ebitda")]
    now: dict[str, Any] = {"price": _r(price), "market_cap_cr": _r(market_cap, 0), "pe": _r(_n(metrics.get("pe_ratio")), 1),
                           "pb": _r(_n(metrics.get("pb_ratio")), 2), "dividend_yield_pct": _r(_n(metrics.get("dividend_yield")))}
    if annual and market_cap:
        last = annual[-1]
        ebitda = _ebitda(last)
        if ebitda and ebitda > 0:
            ev = market_cap + (_debt(last) or 0) - (last.get("cash_and_cash_equivalents") or 0)
            now["ev_ebitda_on_last_year"] = _r(ev / ebitda, 1)
    return {"now": now, "year_ends": history,
            "pe_median_of_year_ends": _r(sorted(pes)[len(pes) // 2], 1) if pes else None,
            "ev_ebitda_median_of_year_ends": _r(sorted(evs)[len(evs) // 2], 1) if evs else None}


PEER_METRICS = ("market_cap", "pe_ratio", "pb_ratio", "roe", "roce", "debt_to_equity", "net_margin",
                "revenue_growth_yoy", "profit_growth_yoy", "dividend_yield")


def peer_candidates(db: Any, security_id: int, limit: int = 8) -> list[str]:
    """Listed stocks of the same sector, the largest and most followed first."""
    rows = db.query(
        """
        SELECT s.nse_symbol FROM securities s
        WHERE s.sector_id = (SELECT sector_id FROM securities WHERE id = ?) AND s.sector_id IS NOT NULL
          AND s.id != ? AND s.nse_symbol IS NOT NULL AND COALESCE(s.listed, 1) = 1 AND COALESCE(s.active, 1) = 1
        ORDER BY COALESCE(s.market_cap, 0) DESC, s.in_fno DESC,
                 CASE WHEN s.index_membership_json LIKE '%NIFTY500%' THEN 0 ELSE 1 END, s.nse_symbol
        LIMIT ?
        """,
        [security_id, security_id, limit],
    )
    return [str(r["nse_symbol"]).upper() for r in rows]


def peer_row(symbol: str, detail: Any) -> dict[str, Any] | None:
    metrics = (detail or {}).get("metrics") if isinstance(detail, dict) else None
    if not metrics:
        return None
    return {"symbol": symbol, **{k: _r(_n(metrics.get(k)), 2) for k in PEER_METRICS if metrics.get(k) is not None}}


# --------------------------------------------------------------------------- #
# the brief
# --------------------------------------------------------------------------- #

def brief(analysis: dict[str, Any], *, bars: list[dict[str, Any]], delivery: list[float],
          fundamentals: dict[str, Any] | None, peers: list[dict[str, Any]], filings: list[dict[str, Any]],
          news: list[dict[str, Any]], documents: list[str], live: dict[str, Any] | None = None) -> dict[str, Any]:
    """Everything the model reads, as one JSON object."""
    f = fundamentals or {}
    metrics = ((f.get("detail") or {}).get("metrics") or {}) if isinstance(f.get("detail"), dict) else {}
    annual, quarterly = _statement(f.get("annual")), _statement(f.get("quarterly"))
    holding = sorted(f.get("shareholding") or [], key=lambda r: str(r.get("as_on_date") or ""))
    return {
        "company": {k: analysis["stock"].get(k) for k in ("symbol", "name", "sector", "isin", "in_fno",
                                                           "market_cap_band", "face_value")},
        "as_of": analysis.get("as_of"),
        "live_today": live or "no live price (no Dhan / Upstox token, or none answered)",
        "ratios_now": {k: v for k, v in metrics.items() if not isinstance(v, (dict, list))},
        "annual_statements": annual[-10:],
        "quarterly_statements": quarterly[-8:],
        "fundamentals_worked_out": fundamentals_digest(annual, quarterly, holding) if annual else None,
        "shareholding_by_quarter": [{k: v for k, v in r.items() if v is not None} for r in holding[-8:]],
        "valuation": valuation(annual, bars, metrics),
        "peers": peers,
        "chart": technicals(bars, delivery),
        "price_summary": {k: (analysis.get("price") or {}).get(k) for k in ("as_of", "close", "change_pct", "trend",
                                                                           "volatility_1y_pct", "max_fall_1y_pct")},
        "filings_90d": [{"at": (x.get("at") or "")[:10], "subject": x.get("subject"), "category": x.get("category")}
                        for x in filings[:40]],
        "news_30d": [{k: n.get(k) for k in ("at", "headline", "status", "sentiment", "type", "value")} for n in news[:40]],
        "brokers_calls_6m": [{k: c.get(k) for k in ("called_at", "broker", "rating", "action", "target")}
                             for c in analysis.get("broker_calls", [])[:12]],
        "corporate_actions_1y": [{k: a.get(k) for k in ("action_type", "purpose", "ex_date", "amount_per_share", "ratio")}
                                 for a in analysis.get("corporate_actions", [])[:12]],
        "dividend_yield_pct": analysis.get("dividend_yield_pct"),
        "documents_attached": documents or "none - no annual report, MD&A or concall transcript was given",
        "missing": [name for name, present in (("BharatStock fundamentals (no key, or no data)", bool(annual)),
                                               ("daily price history", len(bars) >= 30),
                                               ("sector peers' ratios", bool(peers))) if not present]
                   + (f.get("problems") or []),
    }


def gather(db: Any, store: HistoryStore, symbol: str, *, now: datetime) -> dict[str, Any]:
    """The stored parts of the brief (prices, filings, news) - read in a worker thread."""
    analysis = stock_module.analyse(db, store, symbol, now=now)
    found = stock_module.find(db, symbol)
    key = analysis["stock"]["symbol"]
    bars = candles(store, key)
    if len(bars) < 30:
        bars = [{"date": r["trading_date"], "open": _n(r["open"]), "high": _n(r["high"]), "low": _n(r["low"]),
                 "close": float(r["close"]), "volume": _n(r["volume"]) or 0.0}
                for r in db.query("SELECT trading_date, open, high, low, close, volume FROM daily_quotes "
                                  "WHERE security_id = ? AND close IS NOT NULL ORDER BY trading_date", [found["id"]])]
    delivery = [float(r["delivery_pct"]) for r in db.query(
        "SELECT delivery_pct FROM daily_quotes WHERE security_id = ? AND delivery_pct IS NOT NULL "
        "ORDER BY trading_date DESC LIMIT 60", [found["id"]])][::-1]
    return {
        "analysis": analysis, "security_id": int(found["id"]), "bars": bars, "delivery": delivery,
        "filings": stock_module.filings(db, found["id"], now - timedelta(days=90)),
        "news": stock_module.news(db, found["id"], now - timedelta(days=30)),
        "peers": peer_candidates(db, int(found["id"])),
    }


# --------------------------------------------------------------------------- #
# the answer
# --------------------------------------------------------------------------- #

def _texts(items: Any, most: int, length: int = 600) -> list[str]:
    return [str(x)[:length] for x in (items or []) if str(x).strip()][:most]


def normalise(data: dict[str, Any]) -> dict[str, Any]:
    """The model's report, checked and trimmed to what the page draws."""
    def section(name: str, ratings: tuple[str, ...]) -> dict[str, Any]:
        part = data.get(name) or {}
        rating = str(part.get("rating", "unclear")).lower()
        return {"rating": rating if rating in ratings else "unclear", "summary": str(part.get("summary", ""))[:2000],
                "points": _texts(part.get("points"), 8), "red_flags": _texts(part.get("red_flags"), 8)}

    tech = data.get("technical") or {}
    phase = str(tech.get("phase", "unclear")).lower()
    volume = str(tech.get("volume", "unclear")).lower()
    verdict = data.get("verdict") or {}
    call = str(verdict.get("call", "")).strip().capitalize()
    try:
        conviction = max(1, min(10, int(round(float(verdict.get("conviction", 0))))))
    except (TypeError, ValueError):
        conviction = None
    levels = lambda xs: sorted({round(v, 2) for v in (_n(x) for x in (xs or [])) if v and v > 0})[:5]  # noqa: E731
    risks = []
    for item in (data.get("risks") or [])[:5]:
        if isinstance(item, dict) and str(item.get("risk", "")).strip():
            kind = str(item.get("kind", "company")).lower()
            risks.append({"kind": kind if kind in ("sector", "company", "macro") else "company",
                          "risk": str(item["risk"])[:600]})
    return {
        "fundamentals": section("fundamentals", ("healthy", "mixed", "weak", "unclear")),
        "management": section("management", ("confident", "measured", "defensive", "unclear")),
        "valuation": section("valuation", ("cheap", "fair", "expensive", "unclear")),
        "technical": {"phase": phase if phase in ("accumulation", "markup", "distribution", "markdown") else "unclear",
                      "summary": str(tech.get("summary", ""))[:2000], "points": _texts(tech.get("points"), 8),
                      "support": levels(tech.get("support")), "resistance": levels(tech.get("resistance")),
                      "volume": volume if volume in ("confirming", "diverging") else "unclear"},
        "risks": risks,
        "verdict": {"call": call if call in ("Buy", "Hold", "Avoid") else "Hold", "conviction": conviction,
                    "interesting_at": _r(_n(verdict.get("interesting_at"))),
                    "interesting_why": str(verdict.get("interesting_why", ""))[:600],
                    "one_line": str(verdict.get("one_line", ""))[:300]},
        "data_gaps": _texts(data.get("data_gaps"), 10, 300),
    }


def fingerprint(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]


def keep(db: Any, *, symbol: str, user_id: int | None, by: str, model: str, report: dict[str, Any],
         documents: list[dict[str, Any]], usage: dict[str, Any], cost_usd: float | None, note: str | None,
         brief_print: str) -> int:
    return db.insert("stock_research", {
        "symbol": symbol, "created_at": to_db(now_utc()), "user_id": user_id, "by_ai": by, "model": model,
        "report_json": json.dumps(report), "documents_json": json.dumps(documents),
        "usage_json": json.dumps({**usage, "cost_usd": cost_usd, "note": note}), "brief_fingerprint": brief_print,
    })


def latest(db: Any, symbol: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM stock_research WHERE symbol = ? ORDER BY id DESC LIMIT 1", [symbol.upper()])
    return view(row) if row else None


def view(row: Any) -> dict[str, Any]:
    usage = json.loads(row["usage_json"] or "{}")
    return {"id": row["id"], "symbol": row["symbol"], "created_at": row["created_at"], "by": row["by_ai"],
            "model": row["model"], "report": json.loads(row["report_json"]),
            "documents": json.loads(row["documents_json"] or "[]"), "cost_usd": usage.pop("cost_usd", None),
            "note": usage.pop("note", None), "usage": usage}


def reports_today(db: Any, *, now: datetime) -> int:
    since = datetime.combine(now.date(), datetime.min.time(), tzinfo=now.tzinfo)
    return int(db.scalar("SELECT COUNT(*) FROM stock_research WHERE created_at >= ?", [to_db(since)]) or 0)


__all__ = ["SCHEMA", "SYSTEM", "brief", "candles", "fiscal_end", "fundamentals_digest", "gather", "intraday", "keep",
           "latest", "live_today", "normalise", "peer_candidates", "peer_row", "reports_today", "screens", "swing_levels",
           "technicals", "valuation", "view", "weekly", "with_today"]
