"""ETFs' daily NAVs, from AMFI's public NAV file.

AMFI (the Association of Mutual Funds in India) publishes every scheme's NAV each
evening in one text file, ``NAVAll.txt`` (www.amfiindia.com/spages/NAVAll.txt sends to
:data:`NAV_URL`). Its robots.txt allows it; its terms allow personal, non-commercial
use and forbid storing "any significant portion" of the site - so only the ETFs' rows
are kept (the schemes whose ISIN NSE lists as an ETF: about 1-2% of the file), for
``etf.nav_keep_days`` (400), in ``etf_navs`` (migration 28). Read each evening (job
``etf_daily_update``) and when the ETFs tab finds its NAVs a trading day behind.

The file: a header line, then sections ("Open Ended Schemes(Other Scheme - Other
ETFs)") and fund houses ("Nippon India Mutual Fund") on lines of their own, and one
scheme a line, semicolon-separated. Columns are found by the header's names (AMFI added
Plan and Option in 2026): Scheme Code; ISIN Div Payout/ ISIN Growth; ISIN Div
Reinvestment; Scheme Name; [Plan; Option;] Net Asset Value; Date (12-Oct-2026).
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta
from typing import Any

from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc, to_db

logger = get_logger(__name__)

NAV_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"
#: Not read again within this many seconds (unless forced) - one file a day is all there is.
READ_EVERY = 3600
_LAST_READ: dict[str, Any] = {"at": 0.0, "result": None}

#: The 2026 layout's names, and the six-column one before it.
_COLUMNS = {"code": "scheme code", "isin": "isin div payout", "isin2": "isin div reinvestment",
            "name": "scheme name", "nav": "net asset value", "date": "date"}
_OLD_LAYOUT = {"code": 0, "isin": 1, "isin2": 2, "name": 3, "nav": 4, "date": 5}


class NavError(Exception):
    """AMFI's file could not be read; the message says why."""


def _header(cells: list[str]) -> dict[str, int] | None:
    names = [c.strip().lower() for c in cells]
    if not names or not names[0].startswith("scheme code"):
        return None
    out: dict[str, int] = {}
    for key, wanted in _COLUMNS.items():
        for i, name in enumerate(names):
            if name.startswith(wanted) or (key == "isin" and "isin growth" in name):
                out.setdefault(key, i)
                break
    return out if {"code", "isin", "name", "nav", "date"} <= set(out) else None


def _day(text: str) -> str | None:
    for layout in ("%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text.strip(), layout).date().isoformat()
        except ValueError:
            continue
    return None


def parse(text: str, isins: set[str]) -> list[dict[str, Any]]:
    """The rows of the schemes whose ISIN is one of ``isins``: {isin, scheme_code, scheme_name,
    nav, nav_date, section, amc}. A row without a usable NAV ("N.A.") or date is skipped."""
    columns: dict[str, int] | None = None
    section = amc = ""
    out: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if ";" not in line:
            if re.match(r"^(open|close|interval)\s*ended|^interval fund", line, re.I):
                section = line
            else:
                amc = line
            continue
        cells = [c.strip() for c in line.split(";")]
        header = _header(cells)
        if header is not None:
            columns = header
            continue
        layout = columns or _OLD_LAYOUT
        if len(cells) <= max(layout.values()):
            continue
        found = [cells[layout[k]] for k in ("isin", "isin2") if k in layout and cells[layout[k]] in isins]
        if not found:
            continue
        try:
            nav = float(cells[layout["nav"]].replace(",", ""))
        except ValueError:
            continue
        day = _day(cells[layout["date"]])
        if day is None or not nav > 0:
            continue
        out.append({"isin": found[0], "scheme_code": cells[layout["code"]], "scheme_name": cells[layout["name"]],
                    "nav": nav, "nav_date": day, "section": section, "amc": amc})
    return out


async def fetch(*, timeout: float = 60) -> str:
    """The whole file (about 1.5 MB)."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(NAV_URL)
    except httpx.HTTPError as exc:
        raise NavError(f"AMFI could not be reached ({type(exc).__name__})") from None
    if response.status_code != 200:
        raise NavError(f"AMFI answered HTTP {response.status_code}")
    return response.text


def keep(db: Any, rows: list[dict[str, Any]], *, keep_days: int, today: date) -> int:
    """Store the rows (a NAV already kept for that day is replaced) and drop NAVs older than
    ``keep_days``. Returns how many were stored."""
    stamp = to_db(now_utc())
    with db.transaction() as conn:
        for row in rows:
            conn.execute(
                "INSERT OR REPLACE INTO etf_navs (isin, nav_date, nav, scheme_code, scheme_name, section, amc, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [row["isin"], row["nav_date"], row["nav"], row["scheme_code"], row["scheme_name"], row["section"],
                 row["amc"], stamp])
        conn.execute("DELETE FROM etf_navs WHERE nav_date < ?", [(today - timedelta(days=keep_days)).isoformat()])
    return len(rows)


def latest(db: Any) -> dict[str, dict[str, Any]]:
    """Each ETF's latest NAV kept, by ISIN."""
    rows = db.query(
        "SELECT n.* FROM etf_navs n JOIN (SELECT isin, MAX(nav_date) AS day FROM etf_navs GROUP BY isin) m "
        "ON n.isin = m.isin AND n.nav_date = m.day")
    return {row["isin"]: dict(row) for row in rows}


def history(db: Any, isin: str) -> list[tuple[str, float]]:
    """One ETF's NAVs kept, oldest first: (day, NAV)."""
    return [(row["nav_date"], float(row["nav"])) for row in db.query(
        "SELECT nav_date, nav FROM etf_navs WHERE isin = ? ORDER BY nav_date", [isin])]


def newest_day(db: Any) -> str | None:
    return db.scalar("SELECT MAX(nav_date) FROM etf_navs")


async def update(db: Any, isins: set[str], *, keep_days: int, today: date, force: bool = False) -> dict[str, Any]:
    """Read AMFI's file and keep the ETFs' NAVs: {"stored", "nav_date"} - or {"skipped": why}."""
    if not isins:
        return {"skipped": "no ETF list yet (Dhan's instrument list could not be read)"}
    if not force and time.time() - _LAST_READ["at"] < READ_EVERY:
        if _LAST_READ.get("error"):
            raise NavError(f"{_LAST_READ['error']} (tried {int((time.time() - _LAST_READ['at']) // 60)} minutes ago)")
        if _LAST_READ.get("result") is not None:
            return {**_LAST_READ["result"], "cached": True}
    _LAST_READ.update(at=time.time(), error=None)
    import asyncio

    try:
        text = await fetch()
        rows = parse(text, isins)
        if not rows:
            raise NavError("AMFI's file had no ETF rows - its layout may have changed")
    except NavError as exc:
        _LAST_READ["error"] = str(exc)
        raise
    stored = await asyncio.to_thread(keep, db, rows, keep_days=keep_days, today=today)
    result = {"stored": stored, "nav_date": max(r["nav_date"] for r in rows)}
    _LAST_READ["result"] = result
    logger.info("AMFI NAVs: %d ETFs, latest %s", stored, result["nav_date"])
    return result


__all__ = ["NAV_URL", "NavError", "fetch", "history", "keep", "latest", "newest_day", "parse", "update"]
