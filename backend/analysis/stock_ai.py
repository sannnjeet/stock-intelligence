"""The Stock Analysis tab's AI outlook.

Asks Gemini (``GEMINI_API_KEY``, the assistant's model; Claude first with
``ai.provider: claude`` - :mod:`backend.ai.llm`) to read one stock's
figures and its last week of news and say, from that alone: what has been
happening, whether the week's news and price read positive, mixed or
negative, why, the risks and what to watch. It is an outlook, not advice:
the prompt forbids buy / sell / hold calls and price targets, and the page
says so. (The analyst report, :mod:`backend.analysis.research`, is where a
verdict is asked for.)

What is sent: the stock's name, sector, price figures, and the headlines,
dates, confirmation status and tone of its last week's news, filings and
brokers' calls - public market information, nothing about the account or its
watchlist. One answer per stock per day is kept (in ``stock_ai_views``); new
news that day asks again.

Without a key - or if no model answers - a plain reading of the same
figures stands in, and says that it is not the AI.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from backend.utils.timeutils import now_utc, to_db

OUTLOOKS = ("positive", "mixed", "negative", "insufficient")

#: The answer's shape (Claude is held to it; Gemini is shown it).
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "outlook": {"type": "string", "enum": list(OUTLOOKS)},
        "reasons": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "watch": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "outlook", "reasons", "risks", "watch"],
    "additionalProperties": False,
}

PROMPT = """You are the equity-research assistant of a personal Indian stock-market dashboard.
From ONLY the JSON data given (a stock's price figures and its last week of news, filings and brokers' calls),
write a short, factual outlook. Rules:
- Use only the data given; never invent results, numbers or events. If the news is thin, say so and use "insufficient".
- Do NOT recommend buying, selling or holding, and give no price targets or position advice.
- "outlook" is the tone of the last week's news and price action for the company: positive, mixed, negative or insufficient.
- Treat RUMOUR / UNCONFIRMED items as unconfirmed, and say so if they drive the view.
Reply with JSON only: {"summary": "3-4 sentences on what has been happening", "outlook": "positive|mixed|negative|insufficient",
"reasons": ["2-4 short reasons from the data"], "risks": ["1-3 risks or open questions"], "watch": ["1-3 things to watch next"]}"""


def context(analysis: dict[str, Any]) -> dict[str, Any]:
    """The part of an analysis the model reads (compact, no account data)."""
    price = analysis.get("price") or {}
    return {
        "stock": {k: analysis["stock"].get(k) for k in ("symbol", "name", "sector", "in_fno")},
        "price": {k: price.get(k) for k in ("as_of", "close", "change_pct", "high_52w", "low_52w", "from_high_pct",
                                            "trend", "rsi14", "vs_sma_pct", "volatility_1y_pct", "max_fall_1y_pct",
                                            "volume_20d_vs_1y")},
        "news_last_week": [{k: n.get(k) for k in ("at", "headline", "status", "sentiment", "type", "value", "sources")}
                           for n in analysis.get("news", [])[:25]],
        "filings_last_month": [{"at": f.get("at"), "subject": f.get("subject")} for f in analysis.get("filings", [])[:15]],
        "corporate_actions": [{k: a.get(k) for k in ("action_type", "purpose", "ex_date")}
                              for a in analysis.get("corporate_actions", [])[:8]],
        "brokers_calls": [{k: c.get(k) for k in ("called_at", "broker", "rating", "action", "target")}
                          for c in analysis.get("broker_calls", [])[:8]],
        "fundamentals": analysis.get("fundamentals"),
    }


def fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]


def plain_reading(analysis: dict[str, Any]) -> dict[str, Any]:
    """The same figures read without the AI: the week's tone and the price trend."""
    tone = analysis.get("news_tone") or {}
    price = analysis.get("price") or {}
    pos, neg = tone.get("positive", 0), tone.get("negative", 0)
    week = (price.get("change_pct") or {}).get("1W")
    trend = price.get("trend")
    if pos + neg == 0 and week is None:
        outlook = "insufficient"
    elif pos > neg and (week is None or week >= 0):
        outlook = "positive"
    elif neg > pos and (week is None or week <= 0):
        outlook = "negative"
    else:
        outlook = "mixed"
    reasons = [f"{pos} positive and {neg} negative news items in the last week ({len(analysis.get('news') or [])} in all)"]
    if week is not None:
        reasons.append(f"price {week:+.1f}% over the week{f', trend {trend}' if trend else ''}")
    return {"summary": "A plain reading of the last week's news tone and the price - not the AI.",
            "outlook": outlook, "reasons": reasons, "risks": [], "watch": [], "by": "rules"}


def _parse(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.S)
    data = json.loads(match.group(0) if match else text)
    outlook = str(data.get("outlook", "")).lower()
    return {
        "summary": str(data.get("summary", ""))[:1200],
        "outlook": outlook if outlook in OUTLOOKS else "insufficient",
        "reasons": [str(x)[:300] for x in (data.get("reasons") or [])][:5],
        "risks": [str(x)[:300] for x in (data.get("risks") or [])][:4],
        "watch": [str(x)[:300] for x in (data.get("watch") or [])][:4],
    }


async def ask(analysis: dict[str, Any], *, config: Any, ai_config: Any, post) -> dict[str, Any]:
    """The model's outlook (Gemini; Claude first with ai.provider claude), or the plain reading (with why)
    when none answers. ``config`` is the assistant's (Gemini's model), ``ai_config`` the ai section."""
    from backend.ai import llm

    try:
        answer = await llm.ask_json(
            system=PROMPT, text=json.dumps(context(analysis), default=str), schema=SCHEMA, provider=ai_config.provider,
            claude_model=ai_config.claude_model, effort=ai_config.outlook_effort, max_tokens=4000, timeout=180,
            gemini_models=[config.model], gemini_max_tokens=2048, gemini_timeout=config.timeout_seconds, post=post)
        view = _parse(json.dumps(answer.data))
    except (llm.AIError, ValueError) as exc:
        if not llm.ready(ai_config.provider):
            note = "No GEMINI_API_KEY in .env (free at aistudio.google.com/app/apikey), so this is a plain reading, not the AI."
        else:
            note = f"No AI gave an outlook ({exc}), so this is a plain reading."
        return {**plain_reading(analysis), "note": note}
    return {**view, "by": "ai", "ai": answer.by, "model": answer.model, "note": answer.note, "cost_usd": answer.cost_usd}


def cached(db: Any, symbol: str, day: str, print_: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT view_json FROM stock_ai_views WHERE symbol = ? AND day = ? AND fingerprint = ?",
                       [symbol, day, print_])
    return json.loads(row["view_json"]) if row else None


def keep(db: Any, symbol: str, day: str, print_: str, view: dict[str, Any]) -> None:
    db.execute("INSERT OR REPLACE INTO stock_ai_views (symbol, day, fingerprint, view_json, created_at) VALUES (?, ?, ?, ?, ?)",
               [symbol, day, print_, json.dumps(view), to_db(now_utc())])


__all__ = ["OUTLOOKS", "PROMPT", "SCHEMA", "ask", "cached", "context", "fingerprint", "keep", "plain_reading"]
