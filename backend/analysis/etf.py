"""The ETFs tab: every NSE-listed ETF's price against its NAV, how closely it follows its
index, how easily it trades and how it has done - one at a time (the analysis) or all
together (the screener), with premium / discount alerts on Telegram.

Sources: NSE's ETF list with ISINs (Dhan's public instrument list), daily candles (Dhan
or Upstox, the price history store), live quotes (Upstox's feed, Dhan, Upstox), each ETF's
daily NAV (AMFI's public file - :mod:`backend.market_data.amfi_nav`) and the indices'
stored candles and live quotes. Never the account.

* **Premium / discount** - (price - NAV) / NAV. *At the close*: a day's close against that
  day's NAV - exact. *Live*: today's price against an estimate of today's NAV - the last
  NAV moved by today's move of what the ETF follows (NIFTY 50, SENSEX, BANK NIFTY, FIN
  NIFTY, MIDCAP SELECT; MCX gold / silver futures for gold and silver ETFs); any other
  ETF against its last NAV as it is, saying so (today's market move is not in it).
* **Tracking** - against its index's stored daily candles over the last year: the
  difference between the ETF's return (its NAV's where 60+ days are kept, else its
  price's) and the index's - a price index: the ETF also earns the dividends, so a little
  above it is normal - and the tracking error (the yearly spread of their daily differences).
* **Liquidity** - average daily volume and traded value (Rs crore), today's against it,
  and the bid-ask spread from the live order book when the quote carries one.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta
from typing import Any

from backend.market_data.equity_history import equity_key
from backend.market_data.history_store import HistoryStore, ist_day
from backend.utils.timeutils import IST

CRORE = 1e7
PERIODS = (("1W", 5), ("1M", 21), ("3M", 63), ("6M", 126), ("1Y", 252), ("3Y", 756), ("5Y", 1260))

#: What an ETF is, from its names - the first that matches.
KINDS: tuple[tuple[str, str], ...] = (
    ("Gold", r"\bgold"),
    ("Silver", r"\bsilver"),
    ("Liquid", r"liquid|money market|overnight|\b1d\b|1 day rate"),
    ("Debt", r"bharat bond|gilt|g-?sec|\bsdl\b|bond|treasury|t-?bill|ibx|debt|\bust\b|\bgs\b"),
    ("International", r"nasdaq|s&p|sp500|hang ?seng|hngsng|nyse|fang|\bus\b|global|internat|china|japan|taiwan|msci|"
                      r"developed|emerging|mon100|monq50|\bnq\b"),
    ("Nifty 50 / Sensex", r"__index:(nifty|sensex)__"),
    ("Bank & financial", r"bank|financ|fin serv|fin svc|capital market|cap\.? markets|insurance|\bins\.|nbfc"),
    ("IT & tech", r"\bit\b|technology|\btech|digital|internet|itbees|itetf"),
    ("Factor / strategy", r"momentum|\bmom\b|quality|value|low ?vol|alpha|equal ?weight|eq weight|dividend|\bdo\b|"
                          r"growth|factor|\bv20\b|nv20|enhanced|shariah|top ?1[05]|top ?20"),
    ("Sector & theme", r"pharma|health|hospital|auto|fmcg|consum|energy|infra|metal|realty|commodit|cpse|\bpse\b|psu|"
                       r"manufactur|mfg|defen|tourism|mobility|\boil|power|media|housing|bharat 22|mnc|services|rail|"
                       r"\bev\b|esg|chemical|cement|textile|logistic|capex|ipo|sector"),
    ("Mid & small cap", r"mid ?cap|small ?cap|micro ?cap|mid ?150|midsmall|mid ?select|smallcap|sml"),
    ("Broad market", r"next ?50|next ?30|junior|nifty ?100\b|nifty ?200|nifty ?500|total market|large ?mid|largemid|"
                     r"sensex next|\bbse ?100\b|bse ?500|multicap|flexi"),
)
KIND_NAMES = tuple(name for name, _ in KINDS) + ("Other",)

#: What an ETF follows that has a live price here: (key, what it is, its names' pattern, unless).
FOLLOWED: tuple[tuple[str, str, str, str | None], ...] = (
    ("GOLD", "MCX gold futures", r"\bgold", None),
    ("SILVER", "MCX silver futures", r"\bsilver", None),
    ("MIDCPNIFTY", "NIFTY MIDCAP SELECT", r"midcap select|mid select|midselect", None),
    ("FINNIFTY", "NIFTY FIN SERVICE", r"financial serv|fin serv|fin svc|finnifty", r"ex[- ]?bank|25 ?/ ?50"),
    ("BANKNIFTY", "NIFTY BANK", r"nifty bank|bank ?bees|bank nifty|banknifty|\bbank etf",
     r"psu|private|pvt|ex[- ]?bank|mid|small"),
    ("SENSEX", "SENSEX", r"sensex", r"next|mid|small|\b50\b|100|200|500"),
    ("NIFTY", "NIFTY 50", r"nifty ?50\b|niftybees|nifty bees",
     r"next|equal|eq weight|\bdo\b|divopp|value|shariah|arbitrage|g-?sec|gsec|top|enhanced|esg|qual|\bmom|vol|alpha|"
     r"dividend"),
)


def _text(symbol: str, *names: str | None) -> str:
    return " ".join([symbol, *(n for n in names if n)]).lower()


def follows(symbol: str, *names: str | None) -> tuple[str, str] | None:
    """What the ETF follows that has a live price here: (key, name) - or None."""
    text, named = _text(symbol, *names), _text("", *names)
    for key, label, pattern, unless in FOLLOWED:
        if re.search(pattern, text) and not (unless and re.search(unless, named)):
            return key, label
    return None


def kind(symbol: str, *names: str | None) -> str:
    """Gold, Liquid, Nifty 50 / Sensex, Bank & financial, ... - from the ETF's names."""
    text = _text(symbol, *names)
    followed = follows(symbol, *names)
    if followed and followed[0] in ("NIFTY", "SENSEX"):
        text += f" __index:{followed[0].lower()}__"
    for name, pattern in KINDS:
        if re.search(pattern, text):
            return name
    return "Other"


def universe(listed: Any) -> list[dict[str, Any]]:
    """Every NSE ETF: symbol, name, Dhan id and ISIN."""
    isin_of = {security_id: isin for isin, security_id in listed.by_isin.items()}
    out = []
    for symbol in listed.etfs:
        security_id = listed.by_symbol.get(symbol)
        out.append({"symbol": symbol, "name": listed.names.get(symbol, symbol), "id": security_id,
                    "isin": isin_of.get(security_id)})
    return out


# --------------------------------------------------------------------------- #
# prices
# --------------------------------------------------------------------------- #

def _n(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number


def _r(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


def bars(store: HistoryStore, symbol: str, *, days: int | None = None, today: date | None = None) -> list[dict[str, Any]]:
    """The ETF's daily candles, oldest first, one a day - the last ``days`` calendar days, or all."""
    end = int(datetime.combine((today or date.today()) + timedelta(days=2), datetime.min.time(), tzinfo=IST).timestamp())
    start = 0 if days is None else end - (days + 2) * 86400
    by_day: dict[str, Any] = {}
    for row in store.candles(equity_key(symbol), "1d", start, end):
        if row["close"] is not None:
            by_day[ist_day(row["ts"])] = row
    return [{"date": day, "open": _n(by_day[day]["open"]), "high": _n(by_day[day]["high"]), "low": _n(by_day[day]["low"]),
             "close": float(by_day[day]["close"]), "volume": _n(by_day[day]["volume"]) or 0.0} for day in sorted(by_day)]


def stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Returns, 52-week range, trend, volatility and trading from daily candles."""
    if not rows:
        return {"available": False}
    closes = [b["close"] for b in rows]
    last = rows[-1]
    price = closes[-1]
    out: dict[str, Any] = {"available": True, "as_of": last["date"], "close": _r(price), "sessions": len(rows)}
    out["returns_pct"] = {label: _r((price / closes[-1 - k] - 1) * 100) if len(closes) > k and closes[-1 - k] else None
                          for label, k in PERIODS}
    year = rows[-252:]
    high = max((b["high"] or b["close"]) for b in year)
    low = min((b["low"] or b["close"]) for b in year)
    out.update({"high_52w": _r(high), "low_52w": _r(low), "from_high_pct": _r((price / high - 1) * 100) if high else None,
                "from_low_pct": _r((price / low - 1) * 100) if low else None})
    for n in (50, 200):
        if len(closes) >= n:
            avg = sum(closes[-n:]) / n
            out[f"sma{n}"], out[f"vs_sma{n}_pct"] = _r(avg), _r((price / avg - 1) * 100)
    moves = [b / a - 1 for a, b in zip(closes[-253:], closes[-252:]) if a]
    if len(moves) > 20:
        mean = sum(moves) / len(moves)
        out["volatility_1y_pct"] = _r(math.sqrt(sum((m - mean) ** 2 for m in moves) / (len(moves) - 1)) * math.sqrt(252) * 100)
    recent = rows[-20:]
    out["volume_20d"] = int(sum(b["volume"] for b in recent) / len(recent))
    out["value_20d_cr"] = _r(sum(b["volume"] * b["close"] for b in recent) / len(recent) / CRORE, 3)
    out["value_1y_cr"] = _r(sum(b["volume"] * b["close"] for b in year) / len(year) / CRORE, 3)
    out["traded_days_20d"] = sum(1 for b in recent if b["volume"])
    picked = [out["returns_pct"][k] for k in ("3M", "6M", "1Y") if out["returns_pct"][k] is not None]
    out["momentum_pct"] = _r(sum(picked) / len(picked)) if picked else None
    return out


def chart(rows: list[dict[str, Any]], *, years: int = 5) -> dict[str, list[dict[str, Any]]]:
    """The chart's points (close, 50- and 200-day averages): the last year and the last ``years``."""
    closes = [b["close"] for b in rows]
    points = []
    for i, bar in enumerate(rows):
        point = {"date": bar["date"], "close": bar["close"]}
        for n in (50, 200):
            point[f"sma{n}"] = _r(sum(closes[i + 1 - n:i + 1]) / n) if i + 1 >= n else None
        points.append(point)
    return {"1Y": points[-252:], "5Y": points[-252 * years:]}


# --------------------------------------------------------------------------- #
# NAV
# --------------------------------------------------------------------------- #

def premium_pct(price: float | None, nav: float | None) -> float | None:
    return _r((price / nav - 1) * 100, 3) if price and nav else None


def estimate(nav_row: dict[str, Any] | None, followed: tuple[str, str] | None, moves: dict[str, float], *,
             today: str, previous_day: str | None, started: bool) -> dict[str, Any] | None:
    """Today's NAV, estimated: {nav, basis, estimated}. The last NAV moved by today's move of
    what the ETF follows when that NAV is the previous trading day's and the market has opened;
    the NAV as it is otherwise (today's own, or with today's move not in it, said so)."""
    if not nav_row:
        return None
    nav, day = float(nav_row["nav"]), str(nav_row["nav_date"])
    if day >= today or not started:
        return {"nav": nav, "basis": f"NAV of {day}", "estimated": False, "nav_date": day}
    if followed and previous_day and day >= previous_day and moves.get(followed[0]) is not None:
        move = moves[followed[0]]
        return {"nav": round(nav * (1 + move / 100), 4), "estimated": True, "nav_date": day,
                "basis": f"NAV of {day} moved by {followed[1]}'s {move:+.2f}% today"}
    stale = "" if previous_day and day >= previous_day else " (an older NAV - AMFI's file may be late)"
    return {"nav": nav, "estimated": False, "nav_date": day,
            "basis": f"NAV of {day} as it is - today's market move is not in it{stale}"}


def premium_history(rows: list[dict[str, Any]], navs: list[tuple[str, float]]) -> list[dict[str, Any]]:
    """Each day with both a close and a NAV: the premium (+) or discount (-) at the close."""
    close_on = {b["date"]: b["close"] for b in rows}
    return [{"date": day, "close": close_on[day], "nav": nav, "premium_pct": premium_pct(close_on[day], nav)}
            for day, nav in navs if day in close_on]


def premium_summary(history: list[dict[str, Any]]) -> dict[str, Any] | None:
    values = [h["premium_pct"] for h in history if h["premium_pct"] is not None]
    if not values:
        return None
    ordered = sorted(values)
    recent = values[-20:]
    return {"days": len(values), "last": values[-1], "average": _r(sum(values) / len(values), 3),
            "median": ordered[len(ordered) // 2], "highest": max(values), "lowest": min(values),
            "average_20d": _r(sum(recent) / len(recent), 3),
            "days_above_0_5pct": sum(1 for v in values if v > 0.5), "days_below_minus_0_5pct": sum(1 for v in values if v < -0.5)}


# --------------------------------------------------------------------------- #
# tracking and liquidity
# --------------------------------------------------------------------------- #

def tracking(mine: dict[str, float], index: dict[str, float], *, basis: str, days: int = 252) -> dict[str, Any] | None:
    """The ETF (``mine``: day -> NAV or close) against its index (day -> close) over the last
    ``days`` days both have: the difference in return and the tracking error, in % a year."""
    common = sorted(set(mine) & set(index))[-(days + 1):]
    if len(common) < 40:
        return None
    a = [mine[d] for d in common]
    b = [index[d] for d in common]
    diffs = [(a[i] / a[i - 1] - 1) - (b[i] / b[i - 1] - 1) for i in range(1, len(common)) if a[i - 1] and b[i - 1]]
    mean = sum(diffs) / len(diffs)
    error = math.sqrt(sum((x - mean) ** 2 for x in diffs) / (len(diffs) - 1)) * math.sqrt(252) * 100
    years = max((date.fromisoformat(common[-1]) - date.fromisoformat(common[0])).days / 365.25, 1e-9)
    mine_ret, index_ret = (a[-1] / a[0] - 1) * 100, (b[-1] / b[0] - 1) * 100
    return {"basis": basis, "from": common[0], "to": common[-1], "days": len(common),
            "etf_return_pct": _r(mine_ret), "index_return_pct": _r(index_ret),
            "difference_pct": _r(mine_ret - index_ret), "difference_a_year_pct": _r((mine_ret - index_ret) / years),
            "tracking_error_pct": _r(error, 3)}


def spread(quote: dict[str, Any] | None) -> dict[str, Any] | None:
    """The best bid and offer from a live quote's order book, and their spread in % of the middle."""
    depth = (quote or {}).get("depth") or {}
    buys = [d for d in depth.get("buy") or [] if _n(d.get("price"))]
    sells = [d for d in depth.get("sell") or [] if _n(d.get("price"))]
    if not buys or not sells:
        return None
    bid, ask = _n(buys[0]["price"]), _n(sells[0]["price"])
    mid = (bid + ask) / 2
    return {"bid": bid, "ask": ask, "bid_qty": buys[0].get("quantity"), "ask_qty": sells[0].get("quantity"),
            "spread_pct": _r((ask - bid) / mid * 100, 3) if mid else None}


# --------------------------------------------------------------------------- #
# the screener
# --------------------------------------------------------------------------- #

def row(etf: dict[str, Any], figures: dict[str, Any], nav_row: dict[str, Any] | None, quote: dict[str, Any] | None,
        estimated: dict[str, Any] | None, close_premium: float | None) -> dict[str, Any]:
    """One ETF's screener line."""
    last = (quote or {}).get("last") or figures.get("close")
    returns = figures.get("returns_pct") or {}
    return {
        "symbol": etf["symbol"], "name": etf["name"], "kind": etf["kind"], "follows": etf.get("follows"),
        "price": _r(last), "change_pct": (quote or {}).get("change_pct"), "live": bool(quote and quote.get("last")),
        "nav": _r(float(nav_row["nav"]), 4) if nav_row else None, "nav_date": nav_row["nav_date"] if nav_row else None,
        "premium_close_pct": close_premium,
        "premium_live_pct": premium_pct(last, estimated["nav"]) if estimated and (quote or {}).get("last") else None,
        "premium_estimated": bool(estimated and estimated.get("estimated")),
        **{f"r_{k}": returns.get(k) for k in ("1M", "3M", "6M", "1Y")},
        "momentum_pct": figures.get("momentum_pct"), "from_high_pct": figures.get("from_high_pct"),
        "value_20d_cr": figures.get("value_20d_cr"), "volume_20d": figures.get("volume_20d"),
        "volume_today": (quote or {}).get("volume"), "as_of": figures.get("as_of"), "has_prices": figures.get("available", False),
    }


# --------------------------------------------------------------------------- #
# the AI's report
# --------------------------------------------------------------------------- #

REPORT_SYSTEM = """You are a seasoned Indian ETF analyst writing for one private investor's own dashboard. They want \
a blunt, specific view of one exchange-traded fund - whether to buy it here, against its NAV, its index and the other \
ETFs of its kind - not a balanced, diplomatic answer.

You are given a JSON brief: the ETF (what it is and follows), its price and NAV (the premium or discount at recent \
closes and an estimate now), how closely it tracked its index over a year (a price index: the ETF also earns the \
dividends, so a return a little above it is normal), its liquidity (traded value, volume, the bid-ask spread), returns, \
the chart's figures, and the other ETFs of the same kind with their premium, returns and liquidity.

Judge: 1. PREMIUM / DISCOUNT - is it cheap or rich against its NAV now and against its own usual; is the gap a chance or \
a warning (thin trading, a closed creation window, a gold or international ETF's usual premium). 2. TRACKING - tight, \
acceptable or poor; what it costs the holder. 3. LIQUIDITY - can a holder get in and out near the NAV; what size is \
safe. 4. TREND - the chart's phase, support and resistance in rupees. 5. ALTERNATIVES - a better ETF of the same kind in \
the brief, if any, and why (liquidity, premium, tracking). 6. RISKS - the 2 or 3 that matter. 7. VERDICT - Accumulate, \
Hold or Avoid; conviction out of 10; one line.

Rules: use only the brief; never invent a number, an expense ratio or a holding; quote the numbers you rely on; say \
plainly what the brief lacks (in data_gaps) and judge with what there is. No filler, no disclaimers - the page has one."""


def _view(names: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": {"view": {"type": "string", "enum": names}, "summary": {"type": "string"},
                                              "points": {"type": "array", "items": {"type": "string"}}},
            "required": ["view", "summary", "points"], "additionalProperties": False}


REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "premium": _view(["cheap", "fair", "rich", "unclear"]),
        "tracking": _view(["tight", "acceptable", "poor", "unclear"]),
        "liquidity": _view(["liquid", "adequate", "thin", "unclear"]),
        "trend": {"type": "object", "properties": {
            "view": {"type": "string", "enum": ["up", "sideways", "down", "unclear"]}, "summary": {"type": "string"},
            "support": {"type": "array", "items": {"type": "number"}},
            "resistance": {"type": "array", "items": {"type": "number"}}},
            "required": ["view", "summary", "support", "resistance"], "additionalProperties": False},
        "alternatives": {"type": "array", "items": {"type": "object", "properties": {
            "symbol": {"type": "string"}, "why": {"type": "string"}}, "required": ["symbol", "why"],
            "additionalProperties": False}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "verdict": {"type": "object", "properties": {
            "call": {"type": "string", "enum": ["Accumulate", "Hold", "Avoid"]}, "conviction": {"type": "integer"},
            "one_line": {"type": "string"}}, "required": ["call", "conviction", "one_line"], "additionalProperties": False},
        "data_gaps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["premium", "tracking", "liquidity", "trend", "alternatives", "risks", "verdict", "data_gaps"],
    "additionalProperties": False,
}


def _texts(items: Any, most: int, length: int = 500) -> list[str]:
    return [str(x)[:length] for x in (items or []) if str(x).strip()][:most]


def normalise(data: dict[str, Any], known: set[str]) -> dict[str, Any]:
    """The AI's ETF report, checked and trimmed to what the page draws; alternatives only ETFs that exist."""
    def part(name: str, views: tuple[str, ...]) -> dict[str, Any]:
        got = data.get(name) or {}
        view = str(got.get("view", "unclear")).lower()
        return {"view": view if view in views else "unclear", "summary": str(got.get("summary", ""))[:1500],
                "points": _texts(got.get("points"), 6)}

    trend = data.get("trend") or {}
    levels = lambda xs: sorted({round(v, 2) for v in (_n(x) for x in (xs or [])) if v and v > 0})[:4]  # noqa: E731
    verdict = data.get("verdict") or {}
    call = str(verdict.get("call", "")).strip().capitalize()
    try:
        conviction = max(1, min(10, int(round(float(verdict.get("conviction", 0))))))
    except (TypeError, ValueError):
        conviction = None
    view = str(trend.get("view", "unclear")).lower()
    return {
        "premium": part("premium", ("cheap", "fair", "rich")), "tracking": part("tracking", ("tight", "acceptable", "poor")),
        "liquidity": part("liquidity", ("liquid", "adequate", "thin")),
        "trend": {"view": view if view in ("up", "sideways", "down") else "unclear",
                  "summary": str(trend.get("summary", ""))[:1500], "support": levels(trend.get("support")),
                  "resistance": levels(trend.get("resistance"))},
        "alternatives": [{"symbol": str(a.get("symbol", "")).upper(), "why": str(a.get("why", ""))[:400]}
                         for a in (data.get("alternatives") or [])[:3]
                         if isinstance(a, dict) and str(a.get("symbol", "")).upper() in known],
        "risks": _texts(data.get("risks"), 4),
        "verdict": {"call": call if call in ("Accumulate", "Hold", "Avoid") else "Hold", "conviction": conviction,
                    "one_line": str(verdict.get("one_line", ""))[:300]},
        "data_gaps": _texts(data.get("data_gaps"), 8, 300),
    }


__all__ = ["KIND_NAMES", "REPORT_SCHEMA", "REPORT_SYSTEM", "bars", "chart", "estimate", "follows", "kind", "normalise",
           "premium_history", "premium_pct", "premium_summary", "row", "spread", "stats", "tracking", "universe"]
