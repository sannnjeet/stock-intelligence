"""The analyst report by a team of free AIs, and today's live data in its brief.

What must hold:

* Groq, OpenRouter and Cohere are asked in OpenAI's shape - the key only in the
  Authorization header, a JSON reply asked for, the schema in the instructions -
  and their refusals are read: a wrong key moves to the next AI, a per-minute
  limit is waited out (as long as the service says, a minute at most), a day's
  limit rests the model for hours, a request too large or a withdrawn model moves
  to the next model; a reply's thinking aloud and fences are stripped; OpenRouter's
  "auto:free" stands for its current free models;
* each part goes to a different AI while there are enough (``ai.team``), the
  verdict to the first of its own list, and one that does not answer is replaced
  by the next - the report says who wrote each part and why any stood in;
* each AI is given only its part of the brief, trimmed until it fits its free
  tier's request size - never sent one that cannot fit;
* each document is read on its own: a PDF as it is by Gemini, its text (pypdf)
  by the others; a document no AI could read is named, not hidden;
* the brief carries today's live quote and minutes (VWAP, the day's high and low
  and when, the last hour, 15-minute candles), and today's candle so far;
* the page's route writes a team report with up to 10 documents and lists which
  AIs are set up (names of .env keys only).
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import date, datetime, timedelta

import pytest

from backend.ai import llm, workers
from backend.analysis import research, research_team
from backend.api.routes import stock_analysis as route
from backend.api.state import get_state
from backend.config.settings import get_settings
from backend.utils.timeutils import IST
from tests.test_research import wait
from tests.test_stock_analysis import analyst, NOW  # noqa: F401 - fixture
from tests.test_accounts import _signup, auth_file, make_client, stocks  # noqa: F401 - fixtures


def text_pdf(*pages: str) -> bytes:
    """A small real PDF with one line of text a page."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Kids [{' '.join(f'{4 + 2 * i} 0 R' for i in range(len(pages)))}] /Count {len(pages)} >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                       f"/Contents {5 + 2 * i} 0 R >>")
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    return out


GROQ = workers.Worker("groq", "Groq", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"], 4500, 3000,
                      base_url="https://api.groq.com/openai/v1", key_env="GROQ_API_KEY")


def ok(data, model="m"):
    return 200, {"model": model, "choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}]}, {}


# --------------------------------------------------------------------------- #
# OpenAI-shaped services
# --------------------------------------------------------------------------- #

def test_their_refusals_are_read():
    def read(status, message, headers=None):
        return workers.refusal(status, {"error": {"message": message}}, headers or {}, GROQ, "openai/gpt-oss-120b")

    why, wait_s, rest, move = read(401, "Invalid API Key")
    assert "GROQ_API_KEY was not accepted" in why and move == "worker" and not rest
    why, wait_s, rest, move = read(429, "Rate limit reached on requests per minute (RPM)", {"retry-after": "7"})
    assert "per-minute" in why and wait_s == 7.0 and move == "retry"
    why, wait_s, rest, move = read(429, "Rate limit reached for model on tokens per day (TPD): Limit 200000. "
                                        "Please try again in 7m12.5s.")
    assert "used up" in why and wait_s is None and 3600 <= rest <= 6 * 3600 and move == "model"
    assert read(429, "Rate limited. Please try again in 1m30s.")[3] == "model"       # longer than a minute: not waited
    assert read(413, "Request too large for model on tokens per minute (TPM)")[3] == "model"
    assert read(404, "model not found")[3] == "model"
    why, _, _, move = read(404, "No endpoints found matching your data policy (Free model training)")
    assert "openrouter.ai/settings/privacy" in why and move == "worker"
    assert read(503, "overloaded")[1:] == (10.0, 0, "retry")
    assert read(402, "Insufficient credits")[3] == "worker"


def test_one_is_asked_in_openais_shape_and_the_next_model_stands_in(monkeypatch):
    sent, waits = [], []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(workers.asyncio, "sleep", sleep)
    llm._RESTING.clear()
    answers = [(429, {"error": {"message": "Rate limit reached on requests per minute"}}, {"retry-after": "2"}),
               (429, {"error": {"message": "Rate limit reached on tokens per day (TPD)"}}, {}),
               (200, {"model": "qwen/qwen3.8-27b", "choices": [{"finish_reason": "stop", "message": {
                   "content": '<think>numbers first</think>```json\n{"fundamentals": {"rating": "weak"}}\n```'}}]}, {})]

    async def post(url, body, headers, timeout):
        sent.append((url, body, headers))
        return answers.pop(0)

    data, model, why_not = asyncio.run(workers.ask_openai(GROQ, api_key="gsk-test", system="S", text="T",
                                                          schema={"type": "object"}, timeout=60, post=post))
    assert data == {"fundamentals": {"rating": "weak"}} and model == "qwen/qwen3.8-27b"
    assert waits == [2.0] and "used up" in why_not[0]
    url, body, headers = sent[0]
    assert url == "https://api.groq.com/openai/v1/chat/completions" and headers == {"Authorization": "Bearer gsk-test"}
    assert body["response_format"] == {"type": "json_object"} and body["max_tokens"] == 3000
    assert body["messages"][0]["role"] == "system" and "JSON schema" in body["messages"][0]["content"]
    assert body["messages"][1] == {"role": "user", "content": "T"}
    assert [b["model"] for _, b, _ in sent] == ["openai/gpt-oss-120b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    # The day's limit rests that model: the next report starts with the other.
    assert llm.resting("groq|openai/gpt-oss-120b")
    answers.append(ok({"x": 1}))
    sent.clear()
    asyncio.run(workers.ask_openai(GROQ, api_key="k", system="S", text="T", schema={}, timeout=60, post=post))
    assert [b["model"] for _, b, _ in sent] == ["qwen/qwen3.8-27b"]
    llm._RESTING.clear()

    # A wrong key: no other model of the same service is tried.
    async def refused(url, body, headers, timeout):
        sent.append(body["model"])
        return 401, {"error": {"message": "Invalid API Key"}}, {}

    sent.clear()
    with pytest.raises(llm.AIError, match="GROQ_API_KEY was not accepted"):
        asyncio.run(workers.ask_openai(GROQ, api_key="k", system="S", text="T", schema={}, timeout=60, post=refused))
    assert sent == ["openai/gpt-oss-120b"]


def test_openrouters_free_models_stand_for_auto(monkeypatch):
    router = workers.Worker("openrouter", "OpenRouter", ["gone/model:free", "auto:free"], 40000, 6000,
                            base_url="https://openrouter.ai/api/v1", key_env="OPENROUTER_API_KEY")

    async def listed():
        return ["big/a:free", "mid/b:free"]

    monkeypatch.setattr(workers, "free_models", listed)
    models, skipped = asyncio.run(workers.models_for(router))
    assert models == ["big/a:free", "mid/b:free"] and "no longer among OpenRouter's free models" in skipped[0]
    assert asyncio.run(workers.models_for(GROQ)) == (GROQ.models, [])


# --------------------------------------------------------------------------- #
# who takes what, and what each is given
# --------------------------------------------------------------------------- #

GEMINI = workers.Worker("gemini", "Gemini", ["gemini-flash-latest"], 200000, 8000, reads_pdf=True, key_env="GEMINI_API_KEY")
LITE = workers.Worker("gemini_lite", "Gemini Flash-Lite", ["gemini-flash-lite-latest"], 200000, 8000, reads_pdf=True,
                      key_env="GEMINI_API_KEY")
COHERE = workers.Worker("cohere", "Cohere", ["command-a-plus-05-2026"], 40000, 6000, key_env="COHERE_API_KEY")
ROUTER = workers.Worker("openrouter", "OpenRouter", ["auto:free"], 40000, 6000, key_env="OPENROUTER_API_KEY")


def test_each_part_goes_to_a_different_ai_while_there_are_enough():
    team = get_settings().ai.team
    # Gemini (Flash and Flash-Lite), Groq and OpenRouter: one part each, the verdict Gemini's.
    four = research_team.assign([GEMINI, LITE, GROQ, ROUTER], team)
    firsts = {part: order[0].name for part, order in four.items()}
    assert firsts == {"management": "gemini", "fundamentals": "groq", "valuation": "openrouter",
                      "technical": "gemini_lite", "verdict": "gemini", "documents": "gemini"}
    # With Cohere too: Cohere the valuation, OpenRouter the chart.
    five = research_team.assign([GEMINI, LITE, GROQ, ROUTER, COHERE], team)
    assert (five["valuation"][0].name, five["technical"][0].name) == ("cohere", "openrouter")
    assert [w.name for w in five["fundamentals"]] == ["groq", "cohere", "openrouter", "gemini_lite", "gemini"]   # stand-ins
    two = research_team.assign([GEMINI, GROQ], team)
    assert {p: o[0].name for p, o in two.items() if p in research_team.PARTS} == {
        "management": "gemini", "fundamentals": "groq", "valuation": "groq", "technical": "groq"}
    config = get_settings().ai
    assert not research_team.wanted(config, [GEMINI], [])                     # Gemini alone: one request, as before
    assert not research_team.wanted(config, [GEMINI, LITE], [])               # one service, however many models
    assert research_team.wanted(config, [GEMINI, GROQ], [])
    assert research_team.wanted(config, [GROQ], [])                           # one request is Gemini's way only
    many = [llm.Document(f"r{i}.pdf", "application/pdf", b"%PDF-1.4") for i in range(4)]
    assert research_team.wanted(config, [GEMINI], many)                       # too many for one request
    assert not research_team.wanted(config.model_copy(update={"team_mode": "never"}), [GEMINI, GROQ], [])


def test_gemini_flash_lite_is_a_member_of_its_own(monkeypatch):
    config = get_settings().ai
    every = {w.name: w for w in workers.every(config)}
    assert "mistral" not in every and every["cohere"].key_env == "COHERE_API_KEY"
    assert every["gemini"].models == ["gemini-flash-latest", "gemini-flash-lite-latest"]
    assert every["gemini_lite"].models == ["gemini-flash-lite-latest", "gemini-flash-latest"]       # its own first
    assert "gemini_lite" not in {w.name for w in workers.every(config.model_copy(update={"gemini_lite_member": False}))}
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")
    assert [w.name for w in workers.available(config)] == ["gemini", "gemini_lite"]               # the one Gemini key
    asked = {}

    async def ask_json(**kwargs):
        asked.update(kwargs)
        return llm.Answer(data={"ok": 1}, by="gemini", model=kwargs["gemini_models"][0])

    monkeypatch.setattr(llm, "ask_json", ask_json)
    answer = asyncio.run(workers.ask(every["gemini_lite"], system="S", text="T", schema={}, documents=[], config=config,
                                     gemini_post=None))
    assert answer.model == "gemini-flash-lite-latest" and asked["provider"] == "gemini"


def big_brief(years=10):
    row = {f"line_{k}": 123456.78 + k for k in range(60)}
    return {"company": {"symbol": "TCS"}, "as_of": "2026-10-02", "missing": [], "ratios_now": {"pe_ratio": 30},
            "annual_statements": [{"period": f"FY{15 + i}", **row} for i in range(years)],
            "quarterly_statements": [], "fundamentals_worked_out": {"years": [], "screens": []},
            "shareholding_by_quarter": [], "corporate_actions_1y": []}


def test_a_part_is_trimmed_to_fit_a_small_free_tier():
    brief = big_brief()
    build = lambda level: research_team.part_brief("fundamentals", brief, level)  # noqa: E731
    roomy = research_team.fitted("fundamentals", GEMINI, build)
    assert len(json.loads(roomy)["annual_statements"]) == 10
    small = research_team.fitted("fundamentals", GROQ, build)
    assert small is not None and research_team.tokens(small) < GROQ.max_input_tokens
    assert 3 <= len(json.loads(small)["annual_statements"]) < 10
    assert json.loads(small)["annual_statements"][-1]["period"] == "FY24"                # the latest years kept
    tiny = workers.Worker("x", "Tiny", ["m"], 2000, 1000)
    assert research_team.fitted("fundamentals", tiny, build) is None                       # never sent too much


def test_a_pdfs_text_page_by_page():
    pages = research_team.pdf_pages(text_pdf("Revenue grew 20 percent", "Margins fell", "Debt rose"))
    assert [p.strip() for p in pages] == ["Revenue grew 20 percent", "Margins fell", "Debt rose"]
    text, read = research_team._as_text(pages, 40)
    assert read == "pages 1-1 of 3" and "Revenue grew" in text
    assert research_team._as_text(pages, 10_000)[1] == "all 3 pages"
    assert research_team.pdf_pages(b"%PDF-1.4 broken") == []


# --------------------------------------------------------------------------- #
# the whole report
# --------------------------------------------------------------------------- #

def fake_team(monkeypatch, team=None, *, fails=()):
    """The team's answers, without asking anyone: who was asked what is kept. ``team``: the AIs
    with keys (else those whose keys the test set)."""
    asked = []

    async def ask(worker, *, system, text, schema, documents, config, gemini_post, post=None):
        part = "document" if schema is research_team.DOC_SCHEMA else next(k for k in schema["properties"] if k != "data_gaps")
        asked.append({"who": worker.name, "part": part, "text": text, "documents": documents})
        if (worker.name, part) in fails:
            raise llm.AIError(f"{worker.label} hit its free per-minute limit")
        if part == "document":
            return llm.Answer(data={"kind": "concall transcript", "period": "Q2 FY27", "tone": "Defensive",
                                    "summary": "Guidance cut twice.", "guidance": ["10% growth"], "numbers": [],
                                    "promises_vs_delivery": ["promised 15%, delivered 8%"], "red_flags": ["evasive"],
                                    "quotes": ["we remain cautiously optimistic"]}, by=worker.name, model=f"{worker.name}-m")
        if part == "risks":
            return llm.Answer(data={"risks": [{"kind": "macro", "risk": "US slowdown"}],
                                    "verdict": {"call": "Avoid", "conviction": 7, "interesting_at": 2900,
                                                "interesting_why": "x", "one_line": "Priced for perfection."},
                                    "data_gaps": ["no pledge data"]}, by=worker.name, model=f"{worker.name}-m")
        if part == "technical":
            return llm.Answer(data={"technical": {"phase": "markup", "summary": "up", "points": [], "support": [3250],
                                                  "resistance": [3300], "volume": "confirming"}, "data_gaps": []},
                              by=worker.name, model=f"{worker.name}-m")
        return llm.Answer(data={part: {"rating": "weak" if part == "fundamentals" else "unclear", "summary": f"{part} by "
                                       f"{worker.name}", "points": ["p"], "red_flags": []}, "data_gaps": ["no pledge data"]},
                          by=worker.name, model=f"{worker.name}-m")

    if team is not None:
        monkeypatch.setattr(workers, "available", lambda config: list(team))
    monkeypatch.setattr(workers, "ask", ask)
    return asked


def test_the_team_writes_it_and_says_who_wrote_what(monkeypatch):
    asked = fake_team(monkeypatch, [GEMINI, GROQ, COHERE], fails={("groq", "fundamentals")})
    brief = big_brief(4)
    brief.update({"valuation": {"now": {"pe": 30}, "year_ends": []}, "peers": [], "chart": {"available": False},
                  "filings_90d": [], "news_30d": [{"at": "2026-10-01", "headline": "TCS wins a deal"}],
                  "brokers_calls_6m": [], "documents_attached": ["q2.pdf", "notes.txt"],
                  "live_today": {"last": 3299.5, "change_pct": 1.2}})
    pdf = llm.Document("q2.pdf", "application/pdf", text_pdf("Revenue grew"))
    notes = llm.Document("notes.txt", "text/plain", b"Management said demand is soft.")
    stages = []
    answer = asyncio.run(research_team.write(brief, [pdf, notes], config=get_settings().ai, gemini_post=None,
                                            progress=stages.append))
    report = answer.data
    assert answer.by == "team" and answer.model == "Gemini, Cohere, Groq"
    assert {p: b["by"] for p, b in report["by_part"].items()} == {
        "management": "Gemini", "fundamentals": "Cohere", "valuation": "Cohere", "technical": "Groq", "verdict": "Gemini"}
    assert "Fundamentals written by Cohere because Groq: Groq hit its free per-minute limit" in answer.note
    assert report["fundamentals"]["rating"] == "weak" and report["verdict"]["call"] == "Avoid"
    assert report["technical"]["support"] == [3250.0] and report["data_gaps"] == ["no pledge data"]
    # The documents: each read on its own - the PDF given as it is, the text inside the question.
    reads = [a for a in asked if a["part"] == "document"]
    assert len(reads) == 2 and all(a["who"] == "gemini" for a in reads)
    by_doc = {a["documents"][0].name if a["documents"] else "text": a for a in reads}
    assert by_doc["q2.pdf"]["documents"][0].data == pdf.data
    assert "Management said demand is soft." in by_doc["text"]["text"]
    assert [d["tone"] for d in report["documents_read"]] == ["defensive", "defensive"]
    assert report["documents_read"][0]["by"] == "Gemini" and report["documents_read"][0]["read"] == "all of it"
    # Each part read only its share: management the readings, the verdict the parts written.
    management = next(a for a in asked if a["part"] == "management")
    assert "Guidance cut twice." in management["text"] and "annual_statements" not in management["text"]
    verdict = next(a for a in asked if a["part"] == "risks")
    assert '"parts"' in verdict["text"] and "management by gemini" in verdict["text"]
    assert any(s.startswith("Reading the documents") for s in stages) and any("Writing" in s for s in stages)


def test_a_part_no_ai_writes_is_marked_and_no_verdict_is_no_report(monkeypatch):
    fake_team(monkeypatch, [GEMINI, GROQ], fails={("groq", "technical"), ("gemini", "technical")})
    brief = big_brief(3)
    brief.update({"valuation": {}, "peers": [], "chart": {"available": False}, "filings_90d": [], "news_30d": [],
                  "brokers_calls_6m": []})
    answer = asyncio.run(research_team.write(brief, [], config=get_settings().ai, gemini_post=None))
    assert "technical" not in answer.data["by_part"] and answer.data["technical"]["phase"] == "unclear"
    assert answer.data["technical"]["summary"].startswith("Not written") and "Chart was not written" in answer.note
    fake_team(monkeypatch, [GEMINI, GROQ], fails={("groq", "risks"), ("gemini", "risks")})
    with pytest.raises(llm.AIError, match="no AI wrote the verdict"):
        asyncio.run(research_team.write(brief, [], config=get_settings().ai, gemini_post=None))


def test_a_document_no_ai_can_read_is_named(monkeypatch):
    fake_team(monkeypatch, [GROQ], fails={("groq", "document")})
    scanned = llm.Document("scan.pdf", "application/pdf", text_pdf(""))
    readings = asyncio.run(research_team.read_documents(
        [scanned], [GROQ], company={"symbol": "TCS"}, config=get_settings().ai, gemini_post=None, post=None,
        progress=lambda text: None))
    assert readings == [{"name": "scan.pdf", "by": None,
                         "error": "Groq: no text in it (a scanned PDF?) - only Gemini reads one as it is"}]


# --------------------------------------------------------------------------- #
# today, live
# --------------------------------------------------------------------------- #

def minutes_series(day=date(2026, 10, 1), n=90):
    start = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
    stamps = [int((start + timedelta(minutes=i)).timestamp()) for i in range(n)]
    closes = [100.0 + i for i in range(n)]
    return {"timestamp": stamps, "open": closes, "high": [c + 0.5 for c in closes], "low": [c - 0.5 for c in closes],
            "close": closes, "volume": [10.0] * n}


def test_todays_minutes_summed_up():
    view = research.intraday(minutes_series(), avg_volume=1800)
    assert view["minutes"] == 90 and (view["from"], view["to"]) == ("09:15", "10:44")
    assert (view["high"], view["high_at"], view["low"], view["low_at"]) == (189.5, "10:44", 99.5, "09:15")
    assert view["vwap"] == pytest.approx(144.5) and view["vs_vwap_pct"] == pytest.approx(30.8, abs=0.05)
    assert view["change_last_30m_pct"] == pytest.approx((189 / 159 - 1) * 100, abs=0.01)
    assert view["volume"] == 900 and view["volume_vs_average_day_pct"] == 50
    assert [c[0] for c in view["intraday_15m"]] == ["09:15", "09:30", "09:45", "10:00", "10:15", "10:30"]
    assert view["intraday_15m"][0] == ["09:15", 100.0, 114.5, 99.5, 114.0, 150]
    assert research.intraday(None) is None and research.intraday({"timestamp": [1], "close": [None]}) is None
    live = research.live_today({"last": 189, "prev_close": 180, "change_pct": 5.0, "volume": 900, "source": "Upstox"},
                               view, at=datetime(2026, 10, 1, 10, 45, tzinfo=IST), market_open=True, avg_volume=1800)
    assert live["market"] == "open" and live["at"] == "2026-10-01 10:45 IST" and live["volume_vs_avg_20d_pct"] == 50
    assert live["today"]["vwap"] == view["vwap"] and len(live["intraday_15m"]) == 6
    assert research.live_today(None, view, at=datetime(2026, 10, 1, tzinfo=IST), market_open=False, avg_volume=None) is None


def test_todays_candle_so_far_joins_the_chart():
    bars = [{"date": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "open": 100.0, "high": 101.0, "low": 99.0,
             "close": 100.0, "volume": 1000.0} for i in range(40)]
    quote = {"last": 110.0, "open": 101.0, "high": 111.0, "low": 100.5, "volume": 5000}
    joined = research.with_today(bars, quote, date(2026, 3, 1))
    assert len(joined) == 41 and joined[-1] == {"date": "2026-03-01", "open": 101.0, "high": 111.0, "low": 100.5,
                                                "close": 110.0, "volume": 5000.0, "live": True}
    assert research.technicals(joined)["last_candle_is_today_so_far"] and research.technicals(joined)["close"] == 110.0
    assert research.with_today(bars, quote, date(2026, 2, 9)) is bars           # stored candles reach today already
    assert research.with_today(bars, None, date(2026, 3, 1)) is bars


class FakeCalendar:
    def is_trading_day(self, day):
        return True

    def is_market_open_at(self, moment):
        return True


def test_the_route_reads_today_live(analyst, monkeypatch):  # noqa: F811
    from backend.market_data import live, live_session, upstox_client, upstox_history

    state = get_state()
    monkeypatch.setattr(state, "calendar", FakeCalendar())
    monkeypatch.setattr(route, "now_ist", lambda: datetime(2026, 10, 1, 10, 45, tzinfo=IST))
    monkeypatch.setattr(live, "configured", lambda: True)
    monkeypatch.setattr(upstox_client, "configured", lambda: True)
    tcs = state.db.query_one("SELECT id, isin FROM securities WHERE nse_symbol = 'TCS'")

    async def quotes(members):
        assert members == [{"id": tcs["id"], "symbol": "TCS", "isin": tcs["isin"]}]
        return {tcs["id"]: {"last": 189.0, "prev_close": 180.0, "open": 100.0, "high": 189.5, "low": 99.5,
                            "change_pct": 5.0, "volume": 900, "source": "Upstox live feed"}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    asked = []

    async def candles(upstox, key, unit, interval, start, end, today):
        asked.append((key, unit, interval, start, end))
        return minutes_series()

    monkeypatch.setattr(live_session, "equity_quotes", quotes)
    monkeypatch.setattr(upstox_client, "UpstoxClient", Client)
    monkeypatch.setattr(upstox_history, "candles", candles)
    bars = [{"date": "2026-09-30", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1800.0}]
    view, joined = asyncio.run(route._live_today(int(tcs["id"]), "TCS", tcs["isin"], bars))
    assert asked == [(f"NSE_EQ|{tcs['isin']}", "minutes", 1, date(2026, 10, 1), date(2026, 10, 1))]
    assert view["last"] == 189.0 and view["market"] == "open" and view["today"]["high_at"] == "10:44"
    assert view["today"]["volume_vs_average_day_pct"] == 50 and joined[-1]["date"] == "2026-10-01"
    # Before the open: the quote, but no minutes and no candle for today.
    monkeypatch.setattr(route, "now_ist", lambda: datetime(2026, 10, 1, 9, 0, tzinfo=IST))
    asked.clear()
    view, joined = asyncio.run(route._live_today(int(tcs["id"]), "TCS", tcs["isin"], bars))
    assert not asked and "today" not in view and joined is bars


def test_the_page_gets_a_team_report_with_ten_documents(analyst, monkeypatch):  # noqa: F811
    client, _ = analyst
    from backend.market_data import live

    monkeypatch.setattr(live, "configured", lambda: False)
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")
    monkeypatch.setattr(llm, "_env", lambda name: "gsk-test" if name == "GROQ_API_KEY" else None)
    asked = fake_team(monkeypatch)
    shown = client.get("/api/stock-analysis/TCS/research").json()
    assert shown["writer"] == "a team - Gemini, Gemini Flash-Lite, Groq" and shown["max_documents"] == 10
    assert shown["team_plan"] == {"management": "Gemini", "fundamentals": "Groq", "valuation": "Gemini Flash-Lite",
                                  "technical": "Gemini Flash-Lite", "verdict": "Gemini", "documents": "Gemini"}
    assert [(w["label"], w["set"], w["key_env"]) for w in shown["workers"]] == [
        ("Gemini", True, "GEMINI_API_KEY"), ("Gemini Flash-Lite", True, "GEMINI_API_KEY"), ("Groq", True, "GROQ_API_KEY"),
        ("OpenRouter", False, "OPENROUTER_API_KEY"), ("Cohere", False, "COHERE_API_KEY")]
    assert "gsk-test" not in json.dumps(shown) and "g-key" not in json.dumps(shown)
    pdf = base64.b64encode(text_pdf("Revenue grew")).decode()
    eleven = [{"name": f"r{i}.pdf", "data": pdf} for i in range(11)]
    assert client.post("/api/stock-analysis/TCS/research", json={"documents": eleven}).status_code == 400
    job = client.post("/api/stock-analysis/TCS/research", json={"documents": eleven[:10]}).json()["job"]
    state = wait(client, job)
    assert state["status"] == "done", state["error"]
    saved = state["result"]
    assert saved["by"] == "team" and saved["model"] == "Gemini, Groq, Gemini Flash-Lite" and len(saved["documents"]) == 10
    assert saved["report"]["by_part"]["fundamentals"]["by"] == "Groq" and len(saved["report"]["documents_read"]) == 10
    assert sum(a["part"] == "document" for a in asked) == 10
    shown = client.get("/api/stock-analysis/TCS/research").json()
    assert shown["report"]["report"]["by_part"]["verdict"]["by"] == "Gemini"
    # What the AIs were given: today's price note, never the account.
    brief_text = next(a["text"] for a in asked if a["part"] == "technical")
    assert "live_today" in brief_text and "asha1" not in brief_text
