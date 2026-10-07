"""Index analysis from the stored daily candles (``market_history.db``).

What each figure is:

* **Returns** - close-to-close over 1, 5, 21, 63 and 252 sessions (1D, 1W,
  1M, 3M, 1Y) and since the last close of the previous year (YTD).
* **Trend** - the close against its 50- and 200-session simple averages:
  "up" when close > SMA50 > SMA200, "down" when close < SMA50 < SMA200,
  otherwise "mixed". A description of the chart, not a signal.
* **RSI(14)** - Wilder's relative strength index of the closes.
* **Realised volatility** - the annualised standard deviation of the last 20
  daily log returns, comparable with INDIA VIX (which is the market's
  expectation for the next 30 days).
* **VIX regime** - for every session since VIX data starts: VIX's band that
  day and NIFTY's return over the next 5 and 21 sessions; and how often the
  21-session move stayed inside the one-standard-deviation range VIX implied
  (VIX x sqrt(21/252)).
* **Seasonality** - average daily return by weekday and monthly return by
  calendar month; **gaps** - opens at least 0.5% away from the previous
  close in the last five years, and how often the day traded back to it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from statistics import mean, median
from typing import Any

from backend.market_data.history_store import HistoryStore, ist_day

INDICES = ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX")
NAMES = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "SENSEX": "SENSEX", "INDIAVIX": "INDIA VIX"}
PERIODS = (("1D", 1), ("1W", 5), ("1M", 21), ("3M", 63), ("1Y", 252))
CHART_PERIODS = {"6M": 126, "1Y": 252, "3Y": 756, "5Y": 1260, "ALL": None}
VIX_BANDS = (
    (None, 12.0, "below 12"),
    (12.0, 15.0, "12 to 15"),
    (15.0, 20.0, "15 to 20"),
    (20.0, 25.0, "20 to 25"),
    (25.0, None, "25 and above"),
)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
GAP_PCT = 0.5
GAP_SESSIONS = 1250  # about five years
MONTH_SESSIONS = 21


@dataclass(slots=True)
class Daily:
    """One index's daily candles, oldest first, one per IST date."""

    dates: list[str]
    open: list[float | None]
    high: list[float | None]
    low: list[float | None]
    close: list[float]

    def __len__(self) -> int:
        return len(self.dates)


def load_daily(store: HistoryStore, symbol: str) -> Daily:
    by_day: dict[str, Any] = {}
    for row in store.candles(symbol, "1d", 0, 2**31):
        if row["close"] is not None:
            by_day[ist_day(row["ts"])] = row  # a later stamp for the same day wins
    days = sorted(by_day)
    return Daily(
        dates=days,
        open=[by_day[d]["open"] for d in days],
        high=[by_day[d]["high"] for d in days],
        low=[by_day[d]["low"] for d in days],
        close=[float(by_day[d]["close"]) for d in days],
    )


def _r(value: float | None, places: int = 2) -> float | None:
    return None if value is None or math.isnan(value) else round(value, places)


def _pct(now: float | None, then: float | None) -> float | None:
    if now is None or not then:
        return None
    return (now / then - 1) * 100


def sma(values: list[float], n: int, end: int | None = None) -> float | None:
    end = len(values) if end is None else end
    if end < n:
        return None
    return sum(values[end - n:end]) / n


def rolling_sma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    total = 0.0
    for i, value in enumerate(values):
        total += value
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def rsi(values: list[float], n: int = 14) -> float | None:
    """Wilder's RSI of the whole series (needs n + 1 values)."""
    if len(values) <= n:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        change = values[i] - values[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / n, losses / n
    for i in range(n + 1, len(values)):
        change = values[i] - values[i - 1]
        avg_gain = (avg_gain * (n - 1) + max(change, 0.0)) / n
        avg_loss = (avg_loss * (n - 1) + max(-change, 0.0)) / n
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def realised_vol(values: list[float], n: int = 20) -> float | None:
    """Annualised standard deviation of the last n daily log returns, in %."""
    if len(values) <= n:
        return None
    returns = [math.log(values[i] / values[i - 1]) for i in range(len(values) - n, len(values)) if values[i - 1]]
    if len(returns) < 2:
        return None
    average = sum(returns) / len(returns)
    variance = sum((r - average) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance) * math.sqrt(252) * 100


def percentile_rank(values: list[float], value: float) -> float | None:
    """Share of ``values`` at or below ``value``, in %."""
    if not values:
        return None
    return sum(1 for v in values if v <= value) / len(values) * 100


def trend_of(close: float, sma50: float | None, sma200: float | None) -> str:
    if sma50 is None or sma200 is None:
        return "not enough history"
    if close > sma50 > sma200:
        return "up"
    if close < sma50 < sma200:
        return "down"
    return "mixed"


# --------------------------------------------------------------------------- #
# one index
# --------------------------------------------------------------------------- #

def snapshot(series: Daily, symbol: str) -> dict[str, Any]:
    base = {"symbol": symbol, "name": NAMES.get(symbol, symbol)}
    if len(series) < 2:
        return {**base, "available": False}
    c = series.close
    last = c[-1]
    changes = {label: _r(_pct(last, c[-1 - k])) if len(c) > k else None for label, k in PERIODS}
    year = series.dates[-1][:4]
    before = [i for i, day in enumerate(series.dates) if day[:4] < year]
    changes["YTD"] = _r(_pct(last, c[before[-1]])) if before else None
    averages = {n: sma(c, n) for n in (20, 50, 200)}
    highs = [h for h in series.high[-252:] if h is not None] or c[-252:]
    lows = [low for low in series.low[-252:] if low is not None] or c[-252:]
    high52, low52 = max(highs), min(lows)
    out = {
        **base,
        "available": True,
        "as_of": series.dates[-1],
        "first": series.dates[0],
        "sessions": len(series),
        "close": _r(last),
        "change_pct": changes,
        "sma": {str(n): _r(v) for n, v in averages.items()},
        "vs_sma_pct": {str(n): _r(_pct(last, v)) for n, v in averages.items()},
        "rsi14": _r(rsi(c[-400:]), 1),
        "high_52w": _r(high52),
        "low_52w": _r(low52),
        "from_high_pct": _r(_pct(last, high52)),
        "from_low_pct": _r(_pct(last, low52)),
    }
    if symbol == "INDIAVIX":
        out["percentile_1y"] = _r(percentile_rank(c[-252:], last), 0)
        out["percentile_5y"] = _r(percentile_rank(c[-1260:], last), 0)
        out["band"] = band_of(last)
    else:
        out["trend"] = trend_of(last, averages[50], averages[200])
        out["realised_vol_20d"] = _r(realised_vol(c, 20), 1)
    return out


def chart(series: Daily, period: str) -> dict[str, Any]:
    """Closes with their 50- and 200-session averages, at most ~600 points."""
    sessions = CHART_PERIODS.get(period.upper(), 252)
    sma50 = rolling_sma(series.close, 50)
    sma200 = rolling_sma(series.close, 200)
    start = 0 if sessions is None else max(0, len(series) - sessions)
    indices = list(range(start, len(series)))
    step = max(1, math.ceil(len(indices) / 600))
    picked = indices[::step]
    if indices and picked[-1] != indices[-1]:
        picked.append(indices[-1])
    return {
        "period": period.upper() if period.upper() in CHART_PERIODS else "1Y",
        "every": step,
        "points": [
            {"date": series.dates[i], "close": _r(series.close[i]), "sma50": _r(sma50[i]), "sma200": _r(sma200[i])}
            for i in picked
        ],
    }


# --------------------------------------------------------------------------- #
# VIX regime
# --------------------------------------------------------------------------- #

def band_of(vix: float) -> str:
    for low, high, label in VIX_BANDS:
        if (low is None or vix >= low) and (high is None or vix < high):
            return label
    return VIX_BANDS[-1][2]  # pragma: no cover


def vix_regime(nifty: Daily, vix: Daily) -> dict[str, Any]:
    if len(nifty) < 30 or len(vix) < 2:
        return {"available": False}
    vix_on = dict(zip(vix.dates, vix.close))
    c = nifty.close
    rows: dict[str, dict[str, list[float]]] = {label: {"r5": [], "r21": [], "within": []} for *_, label in VIX_BANDS}
    used: list[str] = []
    for i, day in enumerate(nifty.dates):
        level = vix_on.get(day)
        if level is None or i + 5 >= len(c):
            continue
        bucket = rows[band_of(level)]
        bucket["r5"].append((c[i + 5] / c[i] - 1) * 100)
        if i + MONTH_SESSIONS < len(c):
            move = (c[i + MONTH_SESSIONS] / c[i] - 1) * 100
            bucket["r21"].append(move)
            bucket["within"].append(1.0 if abs(move) <= level * math.sqrt(MONTH_SESSIONS / 252) else 0.0)
        used.append(day)
    if not used:
        return {"available": False}

    def summary(values: list[float]) -> dict[str, Any]:
        if not values:
            return {"average": None, "median": None, "up_pct": None}
        return {
            "average": _r(mean(values)),
            "median": _r(median(values)),
            "up_pct": _r(sum(1 for v in values if v > 0) / len(values) * 100, 0),
        }

    current = vix.close[-1]
    implied = current * math.sqrt(MONTH_SESSIONS / 252)
    all_within = [w for bucket in rows.values() for w in bucket["within"]]
    return {
        "available": True,
        "since": used[0],
        "until": used[-1],
        "current": {
            "vix": _r(current),
            "as_of": vix.dates[-1],
            "band": band_of(current),
            "implied_1m_move_pct": _r(implied),
            "implied_1m_move_points": _r(c[-1] * implied / 100, 0),
            "nifty": _r(c[-1]),
        },
        "bands": [
            {
                "band": label,
                "days": len(rows[label]["r5"]),
                "next_5_sessions": summary(rows[label]["r5"]),
                "next_21_sessions": summary(rows[label]["r21"]),
                "average_abs_21_pct": _r(mean(abs(v) for v in rows[label]["r21"])) if rows[label]["r21"] else None,
                "within_implied_pct": _r(mean(rows[label]["within"]) * 100, 0) if rows[label]["within"] else None,
            }
            for *_, label in VIX_BANDS
        ],
        "within_implied_pct": _r(mean(all_within) * 100, 0) if all_within else None,
        "note": (
            "For every session since VIX data starts: NIFTY's return over the next 5 and 21 sessions, "
            "grouped by that day's VIX. 'Inside VIX's range' = the 21-session move was smaller than "
            "VIX x sqrt(21/252), the one-standard-deviation move VIX implied."
        ),
    }


# --------------------------------------------------------------------------- #
# seasonality and gaps
# --------------------------------------------------------------------------- #

def seasonality(series: Daily) -> dict[str, Any]:
    if len(series) < 30:
        return {"available": False}
    c = series.close
    by_weekday: dict[int, list[float]] = {i: [] for i in range(5)}
    for i in range(1, len(series)):
        weekday = date.fromisoformat(series.dates[i]).weekday()
        if weekday < 5:
            by_weekday[weekday].append((c[i] / c[i - 1] - 1) * 100)

    month_end: dict[str, float] = {}
    for day, close in zip(series.dates, c):
        month_end[day[:7]] = close  # the last close of each month
    months = sorted(month_end)
    if months and months[-1] == series.dates[-1][:7]:
        months_done = months[:-1]  # the current month is not over
    else:
        months_done = months
    by_month: dict[int, list[float]] = {i: [] for i in range(1, 13)}
    for previous, this in zip(months_done, months_done[1:]):
        by_month[int(this[5:7])].append((month_end[this] / month_end[previous] - 1) * 100)

    def row(label: str, values: list[float]) -> dict[str, Any]:
        return {
            "label": label,
            "count": len(values),
            "average_pct": _r(mean(values), 3 if len(values) > 100 else 2) if values else None,
            "up_pct": _r(sum(1 for v in values if v > 0) / len(values) * 100, 0) if values else None,
        }

    return {
        "available": True,
        "since": series.dates[0],
        "until": series.dates[-1],
        "weekdays": [row(WEEKDAYS[i], by_weekday[i]) for i in range(5)],
        "months": [row(MONTHS[m - 1], by_month[m]) for m in range(1, 13)],
        "gaps": gaps(series),
    }


def gaps(series: Daily, threshold: float = GAP_PCT, sessions: int = GAP_SESSIONS) -> dict[str, Any]:
    start = max(1, len(series) - sessions)
    up = down = up_filled = down_filled = counted = 0
    for i in range(start, len(series)):
        previous, opened = series.close[i - 1], series.open[i]
        high, low = series.high[i], series.low[i]
        if not previous or opened is None or high is None or low is None:
            continue
        counted += 1
        gap = (opened / previous - 1) * 100
        if gap >= threshold:
            up += 1
            up_filled += low <= previous
        elif gap <= -threshold:
            down += 1
            down_filled += high >= previous
    return {
        "threshold_pct": threshold,
        "sessions": counted,
        "since": series.dates[start] if start < len(series) else None,
        "gap_up": {"days": up, "share_pct": _r(up / counted * 100, 1) if counted else None,
                   "filled_pct": _r(up_filled / up * 100, 0) if up else None},
        "gap_down": {"days": down, "share_pct": _r(down / counted * 100, 1) if counted else None,
                     "filled_pct": _r(down_filled / down * 100, 0) if down else None},
        "note": (
            f"Opens at least {threshold}% above or below the previous close; 'filled' = the same "
            "session traded back to the previous close."
        ),
    }


# --------------------------------------------------------------------------- #
# everything for the view
# --------------------------------------------------------------------------- #

def with_today(series: Daily, day: str, candle: dict[str, Any] | None) -> Daily:
    """The series with today's candle so far after its last stored day (unchanged when it has today)."""
    if not candle or candle.get("close") is None or (series.dates and series.dates[-1] >= day):
        return series
    return Daily(dates=[*series.dates, day], open=[*series.open, candle.get("open")],
                 high=[*series.high, candle.get("high")], low=[*series.low, candle.get("low")],
                 close=[*series.close, float(candle["close"])])


def overview(store: HistoryStore, *, live: dict[str, dict[str, Any]] | None = None, day: str | None = None,
             live_as_of: str | None = None) -> dict[str, Any]:
    """The index cards, VIX regime and seasonality - with ``live`` (today's candle so far per
    index) added after the stored closes when given."""
    series = {symbol: load_daily(store, symbol) for symbol in INDICES}
    if live and day:
        series = {symbol: with_today(s, day, live.get(symbol)) for symbol, s in series.items()}
    stored = [s for s in series.values() if len(s)]
    if not stored:
        return {
            "available": False,
            "note": (
                "No index history stored yet. Download it while a Dhan Data API plan is active: "
                ".venv\\Scripts\\python.exe run.py --dhan-history (COMMANDS.txt, N3)."
            ),
        }
    nifty, vix = series["NIFTY"], series["INDIAVIX"]
    out = {
        "available": True,
        "as_of": max(s.dates[-1] for s in stored),
        "indices": [snapshot(series[symbol], symbol) for symbol in INDICES],
        "vix_regime": vix_regime(nifty, vix),
        "seasonality": seasonality(nifty),
        "live": False,
        "note": "From stored daily candles (Dhan / Upstox history) - closes up to the last stored session, not live.",
    }
    if live and day:
        names = sorted({str(c.get("source")) for c in live.values() if c.get("source")})
        out.update(live=True, live_as_of=live_as_of, note=(
            f"Stored daily closes, with today's level live from {' and '.join(names)} as of {live_as_of} IST "
            "as the last day - it moves until the close, and the stored close replaces it after 16:05."))
    return out


__all__ = [
    "INDICES", "NAMES", "CHART_PERIODS", "Daily", "load_daily", "snapshot", "chart", "vix_regime", "with_today",
    "seasonality", "gaps", "overview", "rsi", "sma", "rolling_sma", "realised_vol", "band_of", "trend_of",
]
