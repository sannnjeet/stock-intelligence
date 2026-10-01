"""The Upgrades & Downgrades board (Hot Stocks tab).

* :func:`scan` reads the headlines of articles not seen yet into
  ``broker_calls`` - fast, so it runs before each answer instead of on a
  schedule; a new parser version re-reads everything once.
* :func:`board` lists the calls of a period, newest first: a call reported
  by several outlets is one row with the others as links. Each broker's calls
  on a stock are read in order, so a rating better or worse than that
  broker's previous one is an upgrade or a downgrade even when the headline
  does not say so. Upside is the target against the stock's last NSE close.

Everything links to the article it came from. Nothing is advice: it is
what brokers said, as reported.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any

from backend.brokers.calls import parse
from backend.database.repositories.securities import alias_key
from backend.entities.resolver import EntityResolver
from backend.utils.timeutils import now_utc, to_db

#: Bump when :mod:`backend.brokers.calls` reads headlines differently.
PARSER_VERSION = 1
SCAN_BATCH = 5000
NEWS_GROUPS = ("news", "global")
PERIODS = {"1W": 7, "1M": 30, "3M": 91, "6M": 182, "1Y": 365}
KINDS = ("all", "buy", "sell", "upgrades", "downgrades", "initiations", "upside")
#: Short names headlines use that are not a company's name in the master.
COMMON_NAMES = {
    "mahindra finance": "M&MFIN", "m&m finance": "M&MFIN", "m&m": "M&M", "l&t": "LT", "sbi": "SBIN",
    "ril": "RELIANCE", "hul": "HINDUNILVR", "ge shipping": "GESHIP", "great eastern shipping": "GESHIP",
    "aster dm healthcare": "ASTERDM", "bajaj auto": "BAJAJ-AUTO", "m&m financial": "M&MFIN",
    "kotak bank": "KOTAKBANK", "icici bank": "ICICIBANK", "hdfc life": "HDFCLIFE", "sbi life": "SBILIFE",
    "dr reddy": "DRREDDY", "dr reddys": "DRREDDY", "zomato": "ETERNAL",
}
SENTIMENT = (("BUY", ("BUY", "OUTPERFORM", "OVERWEIGHT")), ("ACCUMULATE", ("ACCUMULATE", "ADD")),
             ("HOLD / NEUTRAL", ("HOLD", "NEUTRAL")), ("REDUCE", ("REDUCE",)),
             ("SELL", ("SELL", "UNDERPERFORM", "UNDERWEIGHT")))


def resolve_stock(db: Any, resolver: EntityResolver, name: str) -> int | None:
    """The listed security a headline's stock name means, or None if not certain."""
    key = alias_key(name)
    symbol = COMMON_NAMES.get(key)
    if symbol:
        found = resolver.resolve(symbol)
        if found.resolved:
            return found.security_id
    variants = [name, f"{name}'s", name.replace(" and ", " & "), name.replace(" & ", " and ")]
    for variant in dict.fromkeys(variants):
        found = resolver.resolve(variant)
        if found.resolved:
            return found.security_id
    if len(key) < 4:
        return None
    # A unique active company whose name starts with these words ("Allied
    # Blenders" -> "Allied Blenders and Distillers", "Great Eastern Shipping"
    # -> "The Great Eastern Shipping Company"), or matches them with the
    # spaces left out ("Dr Lal Pathlabs" -> "Dr. Lal Path Labs").
    for sql, value in (
        ("a.normalized LIKE ?", f"{key} %"),
        ("a.normalized LIKE ?", f"the {key}%"),
        ("replace(a.normalized, ' ', '') = ?", key.replace(" ", "")),
        ("replace(a.normalized, ' ', '') LIKE ?", key.replace(" ", "") + "%"),
    ):
        rows = db.query(
            "SELECT DISTINCT a.security_id FROM security_aliases a JOIN securities s ON s.id = a.security_id "
            f"WHERE s.active = 1 AND {sql} LIMIT 2",
            [value],
        )
        if len(rows) == 1:
            return int(rows[0]["security_id"])
    return None


def scan(db: Any) -> int:
    """Read new articles' headlines into ``broker_calls``. Returns calls added."""
    state = db.query_one("SELECT last_article_id, parser_version FROM broker_call_scan WHERE id = 1")
    last = int(state["last_article_id"]) if state else 0
    if state and int(state["parser_version"]) != PARSER_VERSION:
        db.execute("DELETE FROM broker_calls")
        last = 0
    resolver = EntityResolver(db)
    added = 0
    while True:
        rows = db.query(
            "SELECT a.id, a.original_headline, COALESCE(a.published_at, a.source_updated_at, a.detected_at) AS at "
            "FROM articles a JOIN sources s ON s.id = a.source_id "
            "WHERE a.id > ? AND s.source_group IN (?, ?) ORDER BY a.id LIMIT ?",
            [last, *NEWS_GROUPS, SCAN_BATCH],
        )
        if not rows:
            break
        now = to_db(now_utc())
        for row in rows:
            call = parse(row["original_headline"])
            if call is None or not row["at"]:
                continue
            added += db.execute(
                "INSERT OR IGNORE INTO broker_calls (article_id, security_id, stock_name, broker, rating, rating_rank, "
                "action, target, upside_stated, called_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [row["id"], resolve_stock(db, resolver, call.stock), call.stock, call.broker, call.rating, call.rank,
                 call.action, call.target, call.upside_stated, row["at"], now],
            )
        last = int(rows[-1]["id"])
        db.execute(
            "INSERT OR REPLACE INTO broker_call_scan (id, last_article_id, parser_version, scanned_at) VALUES (1, ?, ?, ?)",
            [last, PARSER_VERSION, now],
        )
        if len(rows) < SCAN_BATCH:
            break
    return added


def _all_calls(db: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in db.query(
        """
        SELECT c.*, a.url, a.original_headline, s.name AS source_name,
               sec.nse_symbol, sec.company_name, sec.isin,
               (SELECT q.close FROM daily_quotes q WHERE q.security_id = c.security_id
                ORDER BY q.trading_date DESC LIMIT 1) AS last_close,
               (SELECT q.trading_date FROM daily_quotes q WHERE q.security_id = c.security_id
                ORDER BY q.trading_date DESC LIMIT 1) AS close_date
        FROM broker_calls c
        JOIN articles a ON a.id = c.article_id
        JOIN sources s ON s.id = a.source_id
        LEFT JOIN securities sec ON sec.id = c.security_id
        ORDER BY c.called_at, c.id
        """
    )]


def _stock_key(call: dict[str, Any]) -> str:
    return f"id:{call['security_id']}" if call.get("security_id") else f"name:{alias_key(call['stock_name'])}"


def _derive(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per call (outlets merged), with upgrades/downgrades worked out
    from each broker's previous call on the same stock."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}

    def same_call(row: dict[str, Any], call: dict[str, Any]) -> bool:
        """The same broker's call on the same stock that day, told by another outlet
        (one may leave out the rating or the target)."""
        return (row["rating"] is None or call["rating"] is None or row["rating"] == call["rating"]) and (
            row["target"] is None or call["target"] is None or row["target"] == call["target"])

    for call in calls:
        base = (call["broker"], _stock_key(call), call["called_at"][:10])
        found = next((row for k, row in merged.items() if k[:3] == base and same_call(row, call)), None)
        if found is not None:
            row = found
            if call["source_name"] != row["source"] and all(o["source"] != call["source_name"] for o in row["also_in"]):
                row["also_in"].append({"source": call["source_name"], "url": call["url"]})
            if row["action"] in {"call", "maintain"} and call["action"] not in {"call", "maintain"}:
                row["action"] = call["action"]  # the outlet that said "upgrade" wins
            if row["rating"] is None and call["rating"]:
                row["rating"], row["rank"] = call["rating"], call["rating_rank"]
            if row["target"] is None and call["target"]:
                row["target"] = call["target"]
                if call["last_close"]:
                    row["upside_pct"] = round((call["target"] / call["last_close"] - 1) * 100, 1)
                    row["upside_from"] = "last close"
            continue
        key = (*base, len(merged))
        upside = None
        if call["target"] and call["last_close"]:
            upside = (call["target"] / call["last_close"] - 1) * 100
        elif call["upside_stated"] is not None:
            upside = call["upside_stated"]
        merged[key] = {
            "id": call["id"],
            "called_at": call["called_at"],
            "broker": call["broker"],
            "stock": call["stock_name"],
            "symbol": call["nse_symbol"],
            "isin": call["isin"],
            "security_id": call["security_id"],
            "company_name": call["company_name"],
            "rating": call["rating"],
            "rank": call["rating_rank"],
            "action": call["action"],
            "derived": False,
            "target": call["target"],
            "last_close": call["last_close"],
            "close_date": call["close_date"],
            "upside_pct": round(upside, 1) if upside is not None else None,
            "upside_from": "last close" if call["target"] and call["last_close"] else ("stated" if upside is not None else None),
            "previous": None,
            "headline": call["original_headline"],
            "url": call["url"],
            "source": call["source_name"],
            "also_in": [],
        }
    rows = sorted(merged.values(), key=lambda r: (r["called_at"], r["id"]))
    previous: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["broker"], f"id:{row['security_id']}" if row["security_id"] else f"name:{alias_key(row['stock'])}")
        before = previous.get(key)
        if before is not None:
            row["previous"] = {"rating": before["rating"], "target": before["target"], "called_at": before["called_at"]}
            if row["action"] in {"call", "maintain"}:
                if row["rank"] is not None and before["rank"] is not None and row["rank"] != before["rank"]:
                    row["action"], row["derived"] = ("upgrade" if row["rank"] > before["rank"] else "downgrade"), True
                elif row["target"] and before["target"] and row["target"] != before["target"]:
                    row["action"], row["derived"] = ("target_raised" if row["target"] > before["target"] else "target_cut"), True
        previous[key] = row
    return rows


def board(db: Any, *, period: str = "1M", kind: str = "all", q: str | None = None,
          broker: str | None = None, limit: int = 200) -> dict[str, Any]:
    days = PERIODS.get(period.upper(), 30)
    since = to_db(now_utc() - timedelta(days=days))
    rows = [r for r in _derive(_all_calls(db)) if r["called_at"] >= since]
    rows.reverse()  # newest first
    in_period = rows

    brokers = Counter(r["broker"] for r in in_period)
    sentiment = {label: sum(1 for r in in_period if r["rating"] in ratings) for label, ratings in SENTIMENT}

    def stock_label(r: dict[str, Any]) -> str:
        return r["symbol"] or r["stock"]

    buys = Counter(stock_label(r) for r in in_period if (r["rank"] or 0) >= 1)
    sells = Counter(stock_label(r) for r in in_period if (r["rank"] or 0) <= -1)
    reports = Counter(stock_label(r) for r in in_period)

    text = (q or "").strip().lower()
    if text:
        rows = [r for r in rows if text in " ".join(filter(None, (r["stock"], r["symbol"], r["company_name"], r["broker"]))).lower()]
    if broker:
        rows = [r for r in rows if r["broker"] == broker]
    if kind == "buy":
        rows = [r for r in rows if (r["rank"] or 0) >= 1]
    elif kind == "sell":
        rows = [r for r in rows if (r["rank"] or 0) <= -1]
    elif kind == "upgrades":
        rows = [r for r in rows if r["action"] in {"upgrade", "target_raised"}]
    elif kind == "downgrades":
        rows = [r for r in rows if r["action"] in {"downgrade", "target_cut"}]
    elif kind == "initiations":
        rows = [r for r in rows if r["action"] == "initiate"]
    elif kind == "upside":
        rows = sorted((r for r in rows if r["upside_pct"] is not None), key=lambda r: -r["upside_pct"])

    counts = defaultdict(int)
    for r in in_period:
        counts["all"] += 1
        counts["buy"] += (r["rank"] or 0) >= 1
        counts["sell"] += (r["rank"] or 0) <= -1
        counts["upgrades"] += r["action"] in {"upgrade", "target_raised"}
        counts["downgrades"] += r["action"] in {"downgrade", "target_cut"}
        counts["initiations"] += r["action"] == "initiate"
        counts["upside"] += r["upside_pct"] is not None
    return {
        "period": period.upper() if period.upper() in PERIODS else "1M",
        "kind": kind,
        "total": len(rows),
        "count": min(len(rows), limit),
        "calls": rows[:limit],
        "counts": {k: counts.get(k, 0) for k in KINDS},
        "brokers": [{"name": name, "calls": n} for name, n in brokers.most_common()],
        "sentiment": [{"rating": label, "calls": n} for label, n in sentiment.items()],
        "most": {
            "buys": [{"stock": s, "calls": n} for s, n in buys.most_common(8)],
            "sells": [{"stock": s, "calls": n} for s, n in sells.most_common(8)],
            "reports": [{"stock": s, "calls": n} for s, n in reports.most_common(8)],
        },
        "since": db.scalar("SELECT MIN(called_at) FROM broker_calls"),
        "note": (
            "Brokers' calls as reported in news headlines (Moneycontrol, ET, Mint, Financial Express and "
            "others) - each links to its article. Upgrade / downgrade: the headline says so, or the "
            "broker's rating is better / worse than its previous call on the stock seen here. Upside is the "
            "target against the last NSE close. What brokers said, not advice."
        ),
    }


__all__ = ["KINDS", "PARSER_VERSION", "PERIODS", "board", "resolve_stock", "scan"]
