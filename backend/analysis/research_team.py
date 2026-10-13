"""The analyst report written by a team of free AIs, each taking its own part.

With two or more AIs' keys set (Gemini - Flash and Flash-Lite as two members - Groq,
OpenRouter, Cohere: :mod:`backend.ai.workers`; ``ai.team_mode``), the report
:mod:`backend.analysis.research` asks one AI for is split:

1. **The documents** - each attached file read on its own (``ai.team.documents``; a few at
   a time): Gemini takes a PDF as it is; the others its text (pypdf), as many pages as fit
   their free tier. Each reading names the document's kind and period, management's tone,
   guidance, the numbers that matter, promises against delivery, red flags and short quotes.
2. **Fundamentals, management, valuation and the chart** - at once, each by a different AI
   while there are enough (``ai.team``: who is first for which), each given only its part of
   the brief - trimmed (fewer years, candles, headlines) until it fits the AI's request size.
   Management reads the documents' readings.
3. **The risks and the verdict** - by the first of ``ai.team.verdict``, from the four parts
   and the key numbers.

A part whose AI does not answer goes to the next in its list (the page says why); one no AI
could write is shown as such; without a verdict there is no report. The report records who
wrote each part (``by_part``) and each document's reading (``documents_read``).
"""

from __future__ import annotations

import asyncio
import io
import json
import re
from typing import Any, Callable

from backend.ai import llm, workers
from backend.analysis import research
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

PARTS = ("management", "fundamentals", "valuation", "technical")
TITLES = {"fundamentals": "Fundamentals", "management": "Management", "valuation": "Valuation",
          "technical": "Chart", "verdict": "Verdict", "documents": "Documents"}
LEVELS = 4                  # how far a part's brief can be trimmed: 0 (all of it) .. 3
MOST_PDF_CHARS = 3_000_000  # a document's text read at most

PERSONA = """You are a seasoned Indian equity research analyst with 20 years of experience across fundamental \
analysis, technical analysis and behavioural finance, writing for one private investor's own dashboard. They asked for \
the truth about this company, even if it is uncomfortable - not a balanced, diplomatic answer. Amounts are in Rs crore \
unless named otherwise; percentages are percent."""

RULES = """Rules:
- Use only what you are given. Never invent a number, an event, a quote or a peer figure. Quote the numbers you rely on.
- What it lacks (no transcripts, no pledge data, no peer ratios, too little history), say plainly in data_gaps and in \
your part, and judge with what there is.
- Be direct and specific. No filler, no "on the one hand" hedging, no disclaimers - the page carries its own."""

TASKS = {
    "fundamentals": "FUNDAMENTALS - is the business genuinely healthy or only good on the surface? Revenue quality, "
                    "margin trajectory, cash from operations against reported profit, debt structure, ROE "
                    "sustainability. Flag accounting red flags (the brief's \"screens\" are hints worked out from "
                    "the numbers - check them, do not just repeat them).",
    "management": "MANAGEMENT DNA - read the documents' readings (annual report, MD&A, concall transcripts) between the "
                  "lines: confident or defensive, overpromising and underdelivering, tone against last year; check what "
                  "they promised against the results in the numbers. A promoter pledge or a falling promoter stake is a "
                  "red flag - call it out. Without transcripts or MD&A, management can only be read from filings, "
                  "shareholding and the numbers - say so, and mark the rating unclear unless the evidence is strong.",
    "valuation": "VALUATION REALITY - is the market pricing in perfection? Current P/E and EV/EBITDA against the "
                 "stock's own history (its year ends) and its peers, against the growth the numbers show. Say whether "
                 "the investor is paying a premium for growth that may never come.",
    "technical": "TECHNICAL STRUCTURE - where it is in its cycle (accumulation, markup, distribution or markdown), key "
                 "support and resistance (prices in rupees from the brief's levels and candles), and whether volume "
                 "confirms the price or diverges from it. live_today, when given, is today's price and intraday "
                 "action - use it.",
    "verdict": "RISKS AND THE FINAL VERDICT - you are given the other analysts' four parts (fundamentals, management, "
               "valuation, chart) and the key numbers. Name the 3 things that could destroy the thesis: one sector, one "
               "company-specific, one macro. Then the verdict: Buy, Hold or Avoid; conviction out of 10; the price in "
               "rupees at which it becomes interesting if not now (interesting_at; null only if no price would make it "
               "interesting) and why; one line that sums the stock up. Where the parts disagree, weigh them and say "
               "which you believe.",
}

DOC_SYSTEM = """You are a seasoned Indian equity research analyst reading ONE company document - an annual report, \
MD&A, concall transcript, investor presentation or results - for the colleague who writes the report's management part \
and its verdict. Read it between the lines.

Pull out: what kind of document it is and its period; management's tone (confident, measured or defensive - and \
against last year where it shows); guidance and targets given (numbers, dates); the numbers that matter (growth, \
margins, order book, debt, capex, cash); earlier promises and whether they were kept, where it shows; red flags \
(evasive answers, changed accounting, related-party dealings, auditor remarks, pledges, one-offs, guidance cut, key \
people leaving); and up to 5 short quotes, at most 20 words each, that show the tone.

Use only the document - never invent. If you were given only some of its pages, judge only those and say so in the \
summary. Be specific: name numbers, and page numbers where you have them."""

_LIST = {"type": "array", "items": {"type": "string"}}
DOC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["annual report", "concall transcript", "MD&A", "investor presentation",
                                            "results", "other"]},
        "period": {"type": "string"},
        "tone": {"type": "string", "enum": ["confident", "measured", "defensive", "unclear"]},
        "summary": {"type": "string"},
        "guidance": _LIST, "numbers": _LIST, "promises_vs_delivery": _LIST, "red_flags": _LIST, "quotes": _LIST,
    },
    "required": ["kind", "period", "tone", "summary", "guidance", "numbers", "promises_vs_delivery", "red_flags", "quotes"],
    "additionalProperties": False,
}


def _schema(*names: str) -> dict[str, Any]:
    props = research.SCHEMA["properties"]
    return {"type": "object", "properties": {**{n: props[n] for n in names}, "data_gaps": props["data_gaps"]},
            "required": [*names, "data_gaps"], "additionalProperties": False}


SCHEMAS = {"fundamentals": _schema("fundamentals"), "management": _schema("management"),
           "valuation": _schema("valuation"), "technical": _schema("technical"), "verdict": _schema("risks", "verdict")}


def system(part: str) -> str:
    return f"{PERSONA}\n\nYou write ONE part of a team's report - other analysts write the rest; stay in yours.\n\n" \
           f"{TASKS[part]}\n\n{RULES}"


def tokens(text: str) -> int:
    """About how many tokens a text is - generous (numbers and JSON take more than words)."""
    return len(text) // 3 + 1


# --------------------------------------------------------------------------- #
# each part's brief
# --------------------------------------------------------------------------- #

def _last(items: Any, n: int) -> list[Any]:
    return list(items or [])[-n:] if n > 0 else []


def _first(items: Any, n: int) -> list[Any]:
    return list(items or [])[:n] if n > 0 else []


def _live(brief: dict[str, Any], level: int) -> Any:
    live = brief.get("live_today")
    if not isinstance(live, dict) or level < 2:
        return live
    return {k: v for k, v in live.items() if k != "intraday_15m"}


def _reading(reading: dict[str, Any], level: int) -> dict[str, Any]:
    most = (8, 5, 3, 2)[level]
    out = {k: reading.get(k) for k in ("name", "kind", "period", "tone", "summary", "read")}
    for key in ("guidance", "numbers", "promises_vs_delivery", "red_flags"):
        out[key] = _first(reading.get(key), most)
    if level < 2:
        out["quotes"] = _first(reading.get("quotes"), 5)
    return out


def part_brief(part: str, brief: dict[str, Any], level: int, *, readings: list[dict[str, Any]] | None = None,
               parts: dict[str, Any] | None = None) -> dict[str, Any]:
    """What one part's AI reads: its share of the brief, trimmed more at each ``level`` (0-3)."""
    f = brief.get("fundamentals_worked_out") or {}
    common = {"company": brief.get("company"), "as_of": brief.get("as_of"), "live_today": _live(brief, level),
              "missing": brief.get("missing")}
    years = (10, 6, 4, 3)[level]
    if part == "fundamentals":
        return {**common, "ratios_now": brief.get("ratios_now"),
                "annual_statements": _last(brief.get("annual_statements"), years),
                "quarterly_statements": _last(brief.get("quarterly_statements"), (8, 6, 5, 5)[level]),
                "fundamentals_worked_out": {**f, "years": _last(f.get("years"), years)} if f else None,
                "shareholding_by_quarter": _last(brief.get("shareholding_by_quarter"), (8, 4, 2, 1)[level]),
                "corporate_actions_1y": _first(brief.get("corporate_actions_1y"), (12, 6, 3, 0)[level])}
    if part == "management":
        growth = [{k: y.get(k) for k in ("period", "revenue_growth_pct", "operating_margin_pct", "roe_pct", "cfo_to_profit")}
                  for y in _last(f.get("years"), years)]
        read = [_reading(r, level) for r in (readings or []) if not r.get("error")]
        return {**common, "documents_attached": brief.get("documents_attached"), "documents_read": read,
                "documents_not_read": [{"name": r["name"], "why": r["error"]} for r in (readings or []) if r.get("error")],
                "shareholding_by_quarter": _last(brief.get("shareholding_by_quarter"), (8, 6, 4, 2)[level]),
                "screens": f.get("screens"), "growth_by_year": growth, "latest_quarter": f.get("latest_quarter"),
                "filings_90d": _first(brief.get("filings_90d"), (40, 20, 10, 5)[level]),
                "news_30d": _first(brief.get("news_30d"), (40, 20, 10, 5)[level]),
                "corporate_actions_1y": _first(brief.get("corporate_actions_1y"), (12, 6, 3, 0)[level])}
    if part == "valuation":
        value = brief.get("valuation") or {}
        ratios = brief.get("ratios_now") or {}
        if level >= 2:
            ratios = {k: v for k, v in ratios.items() if k in research.PEER_METRICS or "price" in k}
        return {**common, "valuation": {**value, "year_ends": _last(value.get("year_ends"), years)},
                "peers": brief.get("peers"), "ratios_now": ratios,
                "growth": {k: v for k, v in f.items() if "cagr" in k or k in ("cfo_to_profit_3y", "latest_quarter")},
                "brokers_calls_6m": _first(brief.get("brokers_calls_6m"), (12, 8, 4, 2)[level]),
                "price_summary": brief.get("price_summary")}
    if part == "technical":
        chart = brief.get("chart") or {}
        if chart.get("available"):
            chart = {**chart, "weekly_candles_2y": _last(chart.get("weekly_candles_2y"), (104, 52, 26, 13)[level]),
                     "daily_candles_60d": _last(chart.get("daily_candles_60d"), (60, 40, 20, 10)[level])}
        return {**common, "chart": chart, "price_summary": brief.get("price_summary")}
    if part == "verdict":
        chart = brief.get("chart") or {}
        value = brief.get("valuation") or {}
        most = (8, 6, 4, 2)[level]
        written = {}
        for name, data in (parts or {}).items():
            section = dict(data or {})
            for key in ("points", "red_flags"):
                if key in section:
                    section[key] = _first(section[key], most)
            written[name] = section
        return {"company": brief.get("company"), "as_of": brief.get("as_of"), "live_today": _live(brief, 2),
                "parts": written,
                "key_numbers": {
                    "valuation_now": value.get("now"), "pe_median_of_year_ends": value.get("pe_median_of_year_ends"),
                    "ev_ebitda_median_of_year_ends": value.get("ev_ebitda_median_of_year_ends"),
                    "growth": {k: v for k, v in f.items() if "cagr" in k or k in ("cfo_to_profit_3y", "latest_quarter")},
                    "screens": f.get("screens"),
                    "chart": {k: chart.get(k) for k in ("close", "sma50", "sma200", "vs_sma200_pct", "rsi14", "high_52w",
                                                        "low_52w", "from_high_pct", "returns_pct")} if chart.get("available") else None},
                "documents": [{k: r.get(k) for k in ("name", "kind", "period", "tone", "summary")}
                              for r in (readings or []) if not r.get("error")],
                "news_30d": [{"at": n.get("at"), "headline": n.get("headline")}
                             for n in _first(brief.get("news_30d"), (15, 10, 5, 3)[level])],
                "brokers_calls_6m": _first(brief.get("brokers_calls_6m"), (8, 5, 3, 2)[level]),
                "missing": brief.get("missing")}
    raise ValueError(f"no such part: {part}")


def fitted(part: str, worker: workers.Worker, build: Callable[[int], dict[str, Any]]) -> str | None:
    """The part's brief as text, trimmed until it fits the worker's request size; None if it never does."""
    room = worker.max_input_tokens - tokens(system(part)) - tokens(json.dumps(SCHEMAS[part])) - 300
    for level in range(LEVELS):
        text = json.dumps(build(level), default=str, separators=(",", ":"))
        if tokens(text) <= room:
            return text
    return None


# --------------------------------------------------------------------------- #
# who takes what
# --------------------------------------------------------------------------- #

def _preference(part: str, available: list[workers.Worker], team: dict[str, list[str]]) -> list[workers.Worker]:
    """The part's AIs in order: Claude first when switched on, then ``ai.team[part]``, then the rest."""
    named = [n for n in team.get(part, []) if n != "claude"]
    by_name = {w.name: w for w in available}
    order = [by_name["claude"]] if "claude" in by_name else []
    order += [by_name[n] for n in named if n in by_name]
    return order + [w for w in available if w not in order]


def assign(available: list[workers.Worker], team: dict[str, list[str]]) -> dict[str, list[workers.Worker]]:
    """Each part's AIs in the order they are asked: one part each while there are enough AIs
    (the first free one of its list); the verdict goes to the first of its own list."""
    out: dict[str, list[workers.Worker]] = {}
    taken: set[str] = set()
    for part in PARTS:
        order = _preference(part, available, team)
        first = next((w for w in order if w.name not in taken), order[0] if order else None)
        if first is not None:
            taken.add(first.name)
            out[part] = [first] + [w for w in order if w is not first]
        else:
            out[part] = []
    out["verdict"] = _preference("verdict", available, team)
    out["documents"] = _preference("documents", available, team)
    return out


def plan(config: Any) -> dict[str, str]:
    """Who would write each part now, for the page: {part: "Gemini"}."""
    order = assign(workers.available(config), config.team)
    return {part: ws[0].label for part, ws in order.items() if ws}


def wanted(config: Any, available: list[workers.Worker], documents: list[llm.Document]) -> bool:
    """Is the report written by a team (else one AI, in one request)?"""
    if not available:
        return False
    if not any(w.name in ("gemini", "claude") for w in available):
        return True                       # one request is Gemini's (or Claude's) way only
    if config.team_mode != "auto":
        return config.team_mode == "always"
    # Services, not models: Gemini alone (Flash and Flash-Lite, one key) still writes in one request.
    services = {w.key_env for w in available if w.name != "claude"}
    return len(services) >= 2 or len(documents) > 3 or sum(d.size for d in documents) > llm.GEMINI_INLINE_BYTES


# --------------------------------------------------------------------------- #
# the documents
# --------------------------------------------------------------------------- #

def pdf_pages(data: bytes) -> list[str]:
    """A PDF's text, page by page (empty for a scanned page) - at most MOST_PDF_CHARS of it."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        pages, size = [], 0
        for page in reader.pages:
            try:
                text = page.extract_text() or ""
            except Exception:  # noqa: BLE001 - one bad page does not stop the rest
                text = ""
            text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()
            pages.append(text)
            size += len(text)
            if size > MOST_PDF_CHARS:
                break
        return pages
    except Exception as exc:  # noqa: BLE001 - a file pypdf cannot open is reported, not raised
        logger.info("PDF text not read: %s", exc)
        return []


def _as_text(pages: list[str], room_chars: int) -> tuple[str, str]:
    """As many pages as fit, and which ones they are."""
    out, size, last = [], 0, 0
    for i, text in enumerate(pages, 1):
        chunk = f"[page {i}]\n{text}\n"
        if size + len(chunk) > room_chars:
            if not out:
                out.append(chunk[:room_chars])
                last = i
            break
        out.append(chunk)
        size += len(chunk)
        last = i
    read = f"pages 1-{last} of {len(pages)}" if last < len(pages) else f"all {len(pages)} pages"
    return "".join(out), read


async def read_documents(documents: list[llm.Document], order: list[workers.Worker], *, company: dict[str, Any],
                         config: Any, gemini_post: llm.Post, post: workers.Post,
                         progress: Callable[[str], None]) -> list[dict[str, Any]]:
    """Each document read on its own by the first of ``order`` that can: its reading, or why not."""
    gate = asyncio.Semaphore(config.documents_at_once)
    pages: dict[int, list[str]] = {}
    lock = asyncio.Lock()
    done = 0
    about = f"Company: {company.get('name') or company.get('symbol')} ({company.get('symbol')}), {company.get('sector') or ''}."

    async def text_of(i: int, doc: llm.Document) -> list[str]:
        async with lock:
            if i not in pages:
                pages[i] = (await asyncio.to_thread(pdf_pages, doc.data) if doc.media_type == "application/pdf"
                            else [doc.data.decode("utf-8", "replace")])
        return pages[i]

    async def one(i: int, doc: llm.Document) -> dict[str, Any]:
        nonlocal done
        async with gate:
            why_not: list[str] = []
            for worker in order:
                if worker.reads_pdf and doc.media_type == "application/pdf" and doc.size <= llm.GEMINI_INLINE_BYTES:
                    text, attached, read = f"{about}\nRead the attached document '{doc.name}'.", [doc], "all of it"
                else:
                    texts = await text_of(i, doc)
                    if not any(t.strip() for t in texts):
                        why_not.append(f"{worker.label}: no text in it (a scanned PDF?) - only Gemini reads one as it is")
                        continue
                    room = (worker.max_input_tokens - tokens(DOC_SYSTEM) - tokens(json.dumps(DOC_SCHEMA)) - 300) * 3
                    if room < 4000:
                        why_not.append(f"{worker.label}: too little room for a document")
                        continue
                    body, read = _as_text(texts, room - len(about) - 200)
                    text, attached = f"{about}\nDocument '{doc.name}' ({read}):\n\n{body}", []
                try:
                    answer = await workers.ask(worker, system=DOC_SYSTEM, text=text, schema=DOC_SCHEMA, documents=attached,
                                               config=config, gemini_post=gemini_post, post=post)
                except llm.AIError as exc:
                    why_not.append(f"{worker.label}: {exc}")
                    continue
                done += 1
                progress(f"Reading the documents: {done} of {len(documents)} read")
                data = answer.data
                return {"name": doc.name, "by": worker.label, "model": answer.model, "read": read,
                        "kind": str(data.get("kind") or "other"), "period": str(data.get("period") or "")[:80],
                        "tone": str(data.get("tone") or "unclear").lower(), "summary": str(data.get("summary") or "")[:2500],
                        **{k: research._texts(data.get(k), 10, 400)
                           for k in ("guidance", "numbers", "promises_vs_delivery", "red_flags")},
                        "quotes": research._texts(data.get("quotes"), 5, 200)}
            done += 1
            return {"name": doc.name, "by": None, "error": "; ".join(why_not) or "no AI could read it"}

    progress(f"Reading the documents: 0 of {len(documents)} read")
    return list(await asyncio.gather(*(one(i, d) for i, d in enumerate(documents))))


# --------------------------------------------------------------------------- #
# the report
# --------------------------------------------------------------------------- #

async def _part(part: str, order: list[workers.Worker], build: Callable[[int], dict[str, Any]], *, config: Any,
                gemini_post: llm.Post, post: workers.Post) -> tuple[llm.Answer, workers.Worker, list[str]]:
    """The part written by the first of ``order`` that fits and answers; why the ones before did not."""
    why_not: list[str] = []
    for worker in order:
        text = fitted(part, worker, build)
        if text is None:
            why_not.append(f"{worker.label}: its free tier's request size ({worker.max_input_tokens:,} tokens) is too small")
            continue
        try:
            answer = await workers.ask(worker, system=system(part), text=text, schema=SCHEMAS[part], documents=[],
                                       config=config, gemini_post=gemini_post, post=post)
            return answer, worker, why_not
        except llm.AIError as exc:
            logger.info("analyst report: %s did not write %s: %s", worker.label, part, exc)
            why_not.append(f"{worker.label}: {exc}")
    raise llm.AIError("; ".join(why_not) or "no AI has a key")


async def write(brief: dict[str, Any], documents: list[llm.Document], *, config: Any, gemini_post: llm.Post,
                post: workers.Post = workers.post_json, progress: Callable[[str], None] = lambda text: None) -> llm.Answer:
    """The report, written by the team: an :class:`llm.Answer` whose data is the finished report
    (already :func:`research.normalise`-d, with ``by_part`` and ``documents_read``)."""
    available = workers.available(config)
    if not available:
        raise llm.AIError("no AI key - put GEMINI_API_KEY in .env (free at aistudio.google.com/app/apikey)")
    order = assign(available, config.team)
    notes: list[str] = []
    readings: list[dict[str, Any]] = []
    if documents:
        readings = await read_documents(documents, order["documents"], company=brief.get("company") or {}, config=config,
                                        gemini_post=gemini_post, post=post, progress=progress)
        for reading in readings:
            if reading.get("error"):
                notes.append(f"{reading['name']} was not read: {reading['error']}.")

    state = {part: f"{order[part][0].label} …" if order[part] else "no AI" for part in PARTS}

    def show() -> None:
        progress("Writing - " + " · ".join(f"{TITLES[p]}: {state[p]}" for p in PARTS))

    async def run(part: str) -> tuple[llm.Answer, workers.Worker, list[str]] | llm.AIError:
        try:
            result = await _part(part, order[part], lambda level: part_brief(part, brief, level, readings=readings),
                                 config=config, gemini_post=gemini_post, post=post)
            state[part] = f"{result[1].label} ✓"
            return result
        except llm.AIError as exc:
            state[part] = "not written"
            return exc
        finally:
            show()

    show()
    results = dict(zip(PARTS, await asyncio.gather(*(run(p) for p in PARTS))))
    data: dict[str, Any] = {}
    by_part: dict[str, dict[str, str]] = {}
    gaps: list[str] = []
    costs: list[float] = []
    for part in PARTS:
        result = results[part]
        if isinstance(result, llm.AIError):
            data[part] = {"rating": "unclear", "summary": f"Not written - no AI answered: {result}", "points": [],
                          "red_flags": []}
            if part == "technical":
                data[part] = {"phase": "unclear", "summary": data[part]["summary"], "points": [], "support": [],
                              "resistance": [], "volume": "unclear"}
            notes.append(f"{TITLES[part]} was not written: {result}.")
            continue
        answer, worker, why_not = result
        data[part] = answer.data.get(part) or {}
        gaps += research._texts(answer.data.get("data_gaps"), 10, 300)
        by_part[part] = {"by": worker.label, "model": answer.model}
        if answer.cost_usd:
            costs.append(answer.cost_usd)
        if why_not:
            notes.append(f"{TITLES[part]} written by {worker.label} because {'; '.join(why_not)}.")
    progress("Writing the verdict - " + (order["verdict"][0].label if order["verdict"] else "no AI"))
    written = {p: data[p] for p in PARTS if p in by_part}
    try:
        answer, worker, why_not = await _part(
            "verdict", order["verdict"],
            lambda level: part_brief("verdict", brief, level, readings=readings, parts=written),
            config=config, gemini_post=gemini_post, post=post)
    except llm.AIError as exc:
        raise llm.AIError(f"no AI wrote the verdict ({exc})") from None
    data["risks"], data["verdict"] = answer.data.get("risks") or [], answer.data.get("verdict") or {}
    gaps += research._texts(answer.data.get("data_gaps"), 10, 300)
    by_part["verdict"] = {"by": worker.label, "model": answer.model}
    if answer.cost_usd:
        costs.append(answer.cost_usd)
    if why_not:
        notes.append(f"The verdict written by {worker.label} because {'; '.join(why_not)}.")
    data["data_gaps"] = list(dict.fromkeys(gaps))
    report = research.normalise(data)
    report["by_part"] = by_part
    report["documents_read"] = readings
    names = list(dict.fromkeys(p["by"] for p in by_part.values()))
    return llm.Answer(data=report, by="team", model=", ".join(names), note=" ".join(notes) or None,
                      usage={"parts": by_part}, cost_usd=round(sum(costs), 4) if costs else None)


__all__ = ["DOC_SCHEMA", "DOC_SYSTEM", "PARTS", "SCHEMAS", "assign", "fitted", "part_brief", "pdf_pages", "plan",
           "read_documents", "system", "tokens", "wanted", "write"]
