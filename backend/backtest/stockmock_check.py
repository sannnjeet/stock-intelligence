"""Set a StockMock export beside the stored prices: which reading matches it?

StockMock's Excel export (Basket -> Export) has, per day and leg, the strike,
entry and exit times and prices, and the index ("spot") at the entry. Each
of its legs is replayed here against the stored minutes of the same strike
under several readings of the rules, and how often each reading agrees with
StockMock is counted - for ``run.py --stockmock-check FILE.xlsx``:

* **ATM spot** - which index price at the entry time gives StockMock's strike:
  the open of the entry minute (what the backtest uses), the close of the
  minute before it, or the close of the entry minute.
* **Stop-loss level** - from the entry price after one slippage (the
  backtest's), from the entry price StockMock shows (two slippages), or that
  over one more slippage - each checked on the minutes' highs (a sold leg)
  from the entry minute on.
* **Wait & Trade** - its reference price at the entry time: the entry
  minute's open (the backtest's) or the minute before's close.

Read without any Excel library (the file is a zip of XML sheets). The
dashboard's Backtest tab takes the file as an upload ("Compare with
StockMock") and shows the same counts.
"""

from __future__ import annotations

import re
import statistics
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import IO, Any

from backend.market_data.bar_check import minute_bars
from backend.market_data.history_store import IST, HistoryStore

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}


def read_xlsx(path: str | Path | IO[bytes]) -> dict[str, list[list[str]]]:
    """Every sheet's rows as strings (blank cells ""), from a file or its bytes."""
    z = zipfile.ZipFile(path)
    shared: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        shared = ["".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t")) for si in root.findall("m:si", NS)]
    workbook = ET.fromstring(z.read("xl/workbook.xml"))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    out: dict[str, list[list[str]]] = {}
    for sheet in workbook.find("m:sheets", NS):
        target = rels[sheet.get(f"{{{NS['r']}}}id")].lstrip("/").removeprefix("xl/")
        root = ET.fromstring(z.read(f"xl/{target}"))
        rows = []
        for row in root.iter(f"{{{NS['m']}}}row"):
            cells: dict[int, str] = {}
            for c in row.findall("m:c", NS):
                letters = re.match(r"[A-Z]+", c.get("r")).group(0)
                col = 0
                for ch in letters:
                    col = col * 26 + ord(ch) - 64
                v = c.find("m:v", NS)
                if c.get("t") == "s" and v is not None:
                    value = shared[int(v.text)]
                elif c.get("t") == "inlineStr":
                    value = "".join(x.text or "" for x in c.iter(f"{{{NS['m']}}}t"))
                else:
                    value = v.text if v is not None and v.text is not None else ""
                cells[col - 1] = value
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
        out[sheet.get("name")] = rows
    return out


@dataclass(slots=True)
class Leg:
    day: date
    side: str          # SELL / BUY
    kind: str          # CE / PE
    strike: float
    entry_time: time | None
    entry: float | None
    exit: float | None
    exit_time: time | None   # None: out at the strategy's exit time


@dataclass(slots=True)
class Export:
    legs: list[Leg]
    spots: dict[date, float]
    entry_time: time
    exit_time: time
    sl_pct: float | None
    wait_pct: float | None   # Wait & Trade %, negative = down
    slippage_pct: float
    underlying: str
    flag: str


def _clock(text: str) -> time | None:
    text = (text or "").strip()
    return datetime.strptime(text[:5], "%H:%M").time() if re.fullmatch(r"\d\d:\d\d(:\d\d)?", text) else None


def _number(text: str) -> float | None:
    try:
        return float(str(text).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


class NotAnExport(ValueError):
    """A file that is not a StockMock export, or has no such strategy."""


def strategies_in(sheets: dict[str, list[list[str]]]) -> list[int]:
    """The strategy numbers an export holds (#S-1, #S-2...)."""
    found = {int(m[1]) for name in sheets if (m := re.match(r"#S-(\d+)-Result\(ByDate\)", name.replace(" ", "")))}
    return sorted(found)


def parse_export(path: str | Path | IO[bytes], strategy: int = 1) -> Export:
    """StockMock's export of one strategy (#S-1 by default)."""
    try:
        sheets = read_xlsx(path)
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise NotAnExport("not an Excel file StockMock exported (Basket -> Export -> Excel)") from exc
    numbers = strategies_in(sheets)
    if strategy not in numbers:
        raise NotAnExport(f"no strategy #S-{strategy} in this file" + (
            f" - it has {', '.join(f'#S-{n}' for n in numbers)}" if numbers else " - it is not a StockMock export"))
    by_date = next(rows for name, rows in sheets.items() if name.replace(" ", "").startswith(f"#S-{strategy}-Result(ByDate)"))
    rules = next((rows for name, rows in sheets.items() if name.replace(" ", "").startswith(f"#S-{strategy}-Strategy")), [])
    text = "\n".join(" | ".join(cell for cell in row) for row in rules)
    found = lambda pattern: re.search(pattern, text)  # noqa: E731
    entry = _clock((found(r"Entry Time : \s*\|\s*(\d\d:\d\d)") or [None, "09:20"])[1])
    exit_ = _clock((found(r"Exit Time : \s*\|\s*(\d\d:\d\d)") or [None, "15:25"])[1])
    sl = found(r"SL % : (\d+(?:\.\d+)?)")
    wait = found(r"W&T % ([+-]) : (\d+(?:\.\d+)?)")
    basket = next((rows for name, rows in sheets.items() if "Basket Strategies" in name), [])
    slip = next((_number(cell.rstrip("%")) for row in basket if f"#S-{strategy}" in row for cell in row
                 if cell.endswith("%")), 0.0) or 0.0
    # The legs' rows name the index and expiry: [Include, L1, 1 Lot, SELL, ATM, CALL, ..., NIFTY, WEEKLY].
    leg_rows = [row for row in rules if len(row) > 12 and row[3] in ("SELL", "BUY")]
    index = (leg_rows[0][11] if leg_rows and leg_rows[0][11] else "NIFTY").upper()
    flag = "MONTH" if leg_rows and leg_rows[0][12].upper().startswith("MONTH") else "WEEK"
    head, columns = by_date[0], by_date[1]
    starts = [i for i, cell in enumerate(head) if cell.startswith("(") and (" Sell " in cell or " Buy " in cell)]
    spot_col = columns.index("Entry Spot") if "Entry Spot" in columns else None
    legs, spots = [], {}
    for row in by_date[2:]:
        if not row or not re.fullmatch(r"\d{4}-\d\d-\d\d", row[0] or ""):
            continue
        day = date.fromisoformat(row[0])
        if spot_col is not None and _number(row[spot_col] if spot_col < len(row) else ""):
            spots[day] = float(row[spot_col])
        for start in starts:
            block = (row + [""] * 10)[start:start + 9]
            strike_text = block[6]
            if not strike_text or strike_text[-2:] not in ("CE", "PE"):
                continue
            entered = bool(block[2])
            legs.append(Leg(day=day, side="SELL" if " Sell " in head[start] else "BUY", kind=strike_text[-2:],
                            strike=float(strike_text[:-2]), entry_time=_clock(block[2]) if entered else None,
                            entry=_number(block[3]) if entered else None, exit=_number(block[4]) if entered else None,
                            exit_time=_clock(block[7]) if entered else None))
    return Export(legs=legs, spots=spots, entry_time=entry or time(9, 20), exit_time=exit_ or time(15, 25),
                  sl_pct=float(sl[1]) if sl else None,
                  wait_pct=(float(wait[2]) * (-1 if wait[1] == "-" else 1)) if wait else None,
                  slippage_pct=slip, underlying=index, flag=flag)


def _minus(at: time, minutes: int) -> time:
    return (datetime.combine(date(2000, 1, 1), at) - timedelta(minutes=minutes)).time()


def check(store: HistoryStore, export: Export) -> dict[str, Any]:
    """How often each reading of the rules agrees with StockMock (see the module notes)."""
    from backend.backtest.engine import _atm

    out: dict[str, Any] = {"days": len({leg.day for leg in export.legs}), "legs": len(export.legs)}
    # 1. ATM: which index price gives StockMock's strike.
    first = export.entry_time
    atm = Counter()
    spot_diffs: dict[str, list[float]] = {"entry minute open": [], "minute before close": [], "entry minute close": []}
    for day in sorted({leg.day for leg in export.legs}):
        strikes = {leg.strike for leg in export.legs if leg.day == day}
        if len(strikes) != 1:
            continue  # legs at different distances from the ATM: not a plain ATM day
        sm_strike = strikes.pop()
        start = int(datetime.combine(day, _minus(first, 1), tzinfo=IST).timestamp())
        candles = {int(r["ts"]): r for r in store.candles(export.underlying, "1m", start, start + 120)}
        before, at = candles.get(start), candles.get(start + 60)
        if not before or not at:
            continue
        atm["days"] += 1
        for name, value in (("entry minute open", at["open"]), ("minute before close", before["close"]),
                            ("entry minute close", at["close"])):
            if value is None:
                continue
            atm[name] += _atm(float(value), 50) == sm_strike
            if day in export.spots:
                spot_diffs[name].append(abs(float(value) - export.spots[day]))
    out["atm"] = {name: {"same_strike": atm[name], "of": atm["days"],
                         "median_diff_from_stockmocks_spot": round(statistics.median(diffs), 2) if diffs else None}
                  for name, diffs in spot_diffs.items()}

    # 2 and 3: each entered (or waiting) leg against its strike's stored minutes.
    s = export.slippage_pct / 100
    sl = (export.sl_pct or 0) / 100
    sl_models = {"from the entry after one slippage (ours)": lambda e: e / (1 - s) * (1 + sl),
                 "from the entry StockMock shows": lambda e: e * (1 + sl),
                 "from the entry shown, over one slippage": lambda e: e * (1 + sl) / (1 + s)}
    sl_counts = {name: Counter() for name in sl_models}
    wait_counts = {"entry minute open (ours)": Counter(), "minute before close": Counter()}
    for leg in export.legs:
        bars = minute_bars(store, export.underlying, export.flag, leg.day, leg.strike, leg.kind,
                           _minus(export.entry_time, 1), _minus(export.exit_time, 1))
        if not bars:
            continue
        by_time = {datetime.strptime(b["time"], "%H:%M").time(): b for b in bars}
        selling = leg.side == "SELL"
        if export.sl_pct and leg.entry is not None and leg.entry_time is not None:
            sm_sl = leg.exit_time if leg.exit_time and leg.exit_time < export.exit_time else None
            for name, level_of in sl_models.items():
                level = level_of(leg.entry)
                hit = next((t for t, b in sorted(by_time.items()) if leg.entry_time <= t < export.exit_time and
                            ((b["high"] or 0) >= level if selling else (b["low"] or 1e9) <= level)), None)
                key = ("agree" if hit == sm_sl else "StockMock's stop-loss, not here" if hit is None
                       else "stop-loss here, not StockMock's" if sm_sl is None else "both, other minute")
                sl_counts[name][key] += 1
        if export.wait_pct:
            down = export.wait_pct < 0
            for name, ref_bar, field in (("entry minute open (ours)", export.entry_time, "open"),
                                         ("minute before close", _minus(export.entry_time, 1), "close")):
                bar = by_time.get(ref_bar)
                if not bar or bar[field] is None:
                    continue
                level = bar[field] * (1 + export.wait_pct / 100)
                hit = next((t for t, b in sorted(by_time.items()) if t >= export.entry_time and
                            ((b["low"] or 1e9) <= level if down else (b["high"] or 0) >= level)), None)
                wait_counts[name]["agree" if hit == leg.entry_time else "differ"] += 1
    out["stop_loss"] = {name: dict(c) for name, c in sl_counts.items()}
    out["wait_and_trade"] = {name: dict(c) for name, c in wait_counts.items()}
    return out


__all__ = ["Export", "Leg", "NotAnExport", "check", "parse_export", "read_xlsx", "strategies_in"]
