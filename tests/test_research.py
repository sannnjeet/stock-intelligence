"""The Stock Analysis tab's analyst report, and the AI behind the tab.

What must hold:

* the brief gives the model numbers worked out from the data, not raw dumps:
  statement periods dated, growth, margins, cash against profit, debt, ROE,
  screens for the usual warning signs, P/E and EV/EBITDA at each year end,
  the chart's averages, RSI, volume on up and down days, swing support and
  resistance, weekly candles;
* the answer's schema is one Claude's structured outputs accept (every
  object closed, every field required), and a reply is trimmed to what the
  page draws - an unknown call or phase never gets through, conviction 1-10;
* Gemini answers (free): its models in order - Flash when Pro's quota is
  used up - saying why; Google's refusal is read: a model not in the key's
  free tier, or with its day used up, is skipped for hours; an overloaded or
  per-minute-limited one is asked again after the wait Google gives; Claude is never asked unless ai.provider is
  "claude", and then first - through Anthropic's own package, its JSON
  schema, the effort set, refusal fallbacks on, documents before the
  question - with Gemini after it, saying why; with neither key the reason
  names both;
* the report is written in the background (a job the page asks after),
  kept, and shown again; only PDFs and text are taken, within the limits;
  without a key, or over the day's limit, nothing is started.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time as clock
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.ai import llm
from backend.analysis import research
from backend.api.routes import stock_analysis as route
from backend.config.settings import get_settings
from tests.test_stock_analysis import NOW, analyst  # noqa: F401 - fixture
from tests.test_accounts import auth_file, make_client, stocks  # noqa: F401 - fixtures

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


# --------------------------------------------------------------------------- #
# the brief
# --------------------------------------------------------------------------- #

def test_statement_periods_are_dated():
    assert research.fiscal_end({"fiscal_year": "FY2025"}) == date(2025, 3, 31)
    assert research.fiscal_end({"fiscal_year": "2024-25"}) == date(2025, 3, 31)
    assert research.fiscal_end({"fiscal_year": "FY26", "quarter": "Q3"}) == date(2025, 12, 31)
    assert research.fiscal_end({"fiscal_year": "FY2025", "period_end_date": "2024-12-31"}) == date(2024, 12, 31)
    assert research.fiscal_end({"fiscal_year": ""}) is None


def bars_of(closes, *, start=date(2023, 1, 2), volume=lambda i, c, p: 1000.0):
    out, day = [], start
    for i, close in enumerate(closes):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        prev = closes[i - 1] if i else close
        out.append({"date": day.isoformat(), "open": prev, "high": max(prev, close) + 1, "low": min(prev, close) - 1,
                    "close": close, "volume": volume(i, close, prev)})
        day += timedelta(days=1)
    return out


def test_the_chart_worked_out():
    # Down to a swing low near 100, up to a swing high near 130, back to 115 - volume heavier on up days.
    path = [150 - i for i in range(50)] + [100 + i * 0.6 for i in range(50)] + [130 - i * 0.3 for i in range(50)]
    bars = bars_of(path, volume=lambda i, c, p: 3000.0 if c > p else 1000.0)
    chart = research.technicals(bars, delivery=[40.0] * 60)
    assert chart["available"] and chart["close"] == pytest.approx(115.3)
    assert chart["sma200"] is None and chart["sma50"] is not None and chart["rsi14"] is not None
    assert chart["high_52w"] == pytest.approx(151) and chart["low_52w"] == pytest.approx(99)
    assert chart["volume"]["up_day_vs_down_day_volume_50d"] is None or chart["volume"]["up_day_vs_down_day_volume_50d"] >= 0
    support = [lv["price"] for lv in chart["levels"]["support"]]
    resistance = [lv["price"] for lv in chart["levels"]["resistance"]]
    assert any(98 <= p <= 102 for p in support) and any(128 <= p <= 131 for p in resistance)
    assert chart["delivery_pct"] == {"avg_20d": 40.0, "avg_60d": 40.0}
    assert len(chart["daily_candles_60d"]) == 60 and chart["weekly_candles_2y"][-1][4] == pytest.approx(115.3)
    assert research.technicals(bars[:10])["available"] is False


ANNUAL = [  # rupees, as BharatStock gives them; newest first
    {"fiscal_year": f"FY{year}", "revenue": rev * 1e7, "operating_profit": op * 1e7, "net_profit": pat * 1e7,
     "profit_before_tax": pat * 1.3e7, "finance_costs": 10e7, "other_income": oi * 1e7,
     "depreciation_and_amortisation": 20e7, "cash_flow_operating": cfo * 1e7, "capex": -40e7,
     "trade_receivables_current": rec * 1e7, "total_equity": eq * 1e7, "paid_up_equity_capital": cap * 1e7,
     "borrowings_non_current": debt * 1e7, "borrowings_current": 0, "cash_and_cash_equivalents": 50e7, "eps": eps}
    for year, rev, op, pat, oi, cfo, rec, eq, cap, debt, eps in [
        (2025, 1600, 240, 160, 60, 60, 400, 1100, 60, 900, 16.0),
        (2024, 1400, 238, 150, 30, 80, 300, 950, 50, 600, 15.0),
        (2023, 1200, 228, 140, 20, 110, 200, 820, 50, 400, 14.0),
        (2022, 1000, 200, 120, 10, 120, 150, 700, 50, 300, 12.0),
    ]
]
SHAREHOLDING = [{"as_on_date": f"2025-{m:02d}-30", "promoter_pct": p, "fii_pct": 20.0}
                for m, p in ((3, 55.0), (6, 54.0), (9, 52.5))] + [{"as_on_date": "2024-12-31", "promoter_pct": 56.0}]


def test_the_fundamentals_worked_out_and_their_warning_signs():
    annual = research._statement(ANNUAL)
    assert [a["period"] for a in annual] == ["FY2022", "FY2023", "FY2024", "FY2025"] and annual[-1]["revenue"] == 1600
    digest = research.fundamentals_digest(annual, [], SHAREHOLDING)
    last = digest["years"][-1]
    assert last["operating_margin_pct"] == 15.0 and last["cfo_to_profit"] == pytest.approx(0.38, abs=0.01)
    assert last["debt"] == 900 and last["net_debt"] == 850 and last["free_cash_flow"] == 20
    assert digest["revenue_cagr_3y_pct"] == pytest.approx(16.96, abs=0.05)
    flags = " | ".join(digest["screens"])
    for sign in ("cash from operations averaged", "receivable days rose", "other income was", "debt grew",
                 "paid-up equity capital rose", "operating margin fell", "promoter holding fell"):
        assert sign in flags, sign


def test_valuation_at_each_year_end():
    annual = research._statement(ANNUAL)
    closes = {date(2022, 3, 31): 240.0, date(2023, 3, 31): 280.0, date(2024, 3, 28): 300.0, date(2025, 3, 31): 480.0}
    bars = [{"date": d.isoformat(), "open": c, "high": c, "low": c, "close": c, "volume": 1.0} for d, c in sorted(closes.items())]
    bars.append({"date": "2025-10-01", "open": 500.0, "high": 500.0, "low": 500.0, "close": 500.0, "volume": 1.0})
    view = research.valuation(annual, bars, {"market_cap": 5000.0, "pe_ratio": 31.2})
    by_year = {h["period"]: h for h in view["year_ends"]}
    assert by_year["FY2022"]["pe"] == 20.0 and by_year["FY2025"]["pe"] == 30.0
    assert by_year["FY2024"]["pe"] == 20.0          # the last close before 31 March (the 28th)
    assert view["pe_median_of_year_ends"] == 20.0 and view["now"]["pe"] == 31.2
    # EV/EBITDA: 10 crore shares (5000 / 500); FY2025 at 480 = 4800 + 900 debt - 50 cash over 260 EBITDA.
    assert by_year["FY2025"]["ev_ebitda"] == pytest.approx(21.7, abs=0.05)
    assert view["now"]["ev_ebitda_on_last_year"] == pytest.approx(22.5, abs=0.05)


def test_the_schema_is_one_structured_outputs_accept():
    def check(node, where):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False, where
                assert set(node["required"]) == set(node["properties"]), where
            for key, value in node.items():
                check(value, f"{where}.{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                check(value, f"{where}[{i}]")
    check(research.SCHEMA, "report")
    from backend.analysis import stock_ai
    check(stock_ai.SCHEMA, "outlook")


def test_a_reply_is_trimmed_to_what_the_page_draws():
    report = research.normalise({
        "fundamentals": {"rating": "Healthy", "summary": "ok", "points": ["a"] * 12, "red_flags": []},
        "management": {"rating": "evasive", "summary": "", "points": [], "red_flags": ["pledge"]},
        "technical": {"phase": "Markup", "support": [-1, 100.123, "x", 98], "resistance": [130], "volume": "loud"},
        "risks": [{"kind": "regulatory", "risk": "a rule"}, {"kind": "macro", "risk": ""}],
        "verdict": {"call": "strong buy", "conviction": 15, "interesting_at": "450.5", "one_line": "x"},
    })
    assert report["fundamentals"]["rating"] == "healthy" and len(report["fundamentals"]["points"]) == 8
    assert report["management"]["rating"] == "unclear" and report["valuation"]["rating"] == "unclear"
    assert report["technical"]["phase"] == "markup" and report["technical"]["support"] == [98.0, 100.12]
    assert report["technical"]["volume"] == "unclear"
    assert report["risks"] == [{"kind": "company", "risk": "a rule"}]
    assert report["verdict"] == {"call": "Hold", "conviction": 10, "interesting_at": 450.5, "interesting_why": "",
                                 "one_line": "x"}


# --------------------------------------------------------------------------- #
# Claude first, Gemini after
# --------------------------------------------------------------------------- #

class FakeStream:
    def __init__(self, message):
        self.message = message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_final_message(self):
        return self.message


def fake_anthropic(monkeypatch, *, reply=None, stop_reason="end_turn"):
    """Anthropic's client as llm uses it; what it was asked is kept."""
    import anthropic

    asked = {}

    class Messages:
        def stream(self, **kwargs):
            asked.update(kwargs)
            usage = SimpleNamespace(input_tokens=20000, output_tokens=5000, cache_read_input_tokens=0,
                                    cache_creation_input_tokens=0)
            content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=json.dumps(reply or {}))]
            return FakeStream(SimpleNamespace(stop_reason=stop_reason, content=content, usage=usage))

    class Client:
        def __init__(self, **kwargs):
            asked["client"] = kwargs
            self.beta = SimpleNamespace(messages=Messages())

        async def close(self):
            pass

    monkeypatch.setattr(anthropic, "AsyncAnthropic", Client)
    monkeypatch.setattr(llm, "anthropic_key", lambda: "sk-ant-test")
    return asked


def ask(**changes):
    async def post(url, body, headers, timeout):
        raise AssertionError("Gemini was asked")

    base = dict(system="S", text='{"x": 1}', schema={"type": "object"}, claude_model="claude-opus-5-5", effort="high",
                max_tokens=32000, timeout=600, gemini_models=["gemini-flash-latest"], gemini_max_tokens=4096,
                gemini_timeout=60, post=post)
    return asyncio.run(llm.ask_json(**{**base, **changes}))


def test_claude_is_asked_first_with_the_schema_and_the_documents(monkeypatch):
    asked = fake_anthropic(monkeypatch, reply={"verdict": "x"})
    answer = ask(provider="claude", documents=[llm.Document("FY25 annual report.pdf", "application/pdf", PDF),
                            llm.Document("concall.txt", "text/plain", b"Management said demand is strong.")])
    assert answer.by == "claude" and answer.data == {"verdict": "x"} and answer.model == "claude-opus-5-5"
    assert asked["client"]["api_key"] == "sk-ant-test" and asked["model"] == "claude-opus-5-5"
    assert asked["output_config"] == {"effort": "high", "format": {"type": "json_schema", "schema": {"type": "object"}}}
    assert asked["fallbacks"] == "default" and asked["betas"] == ["server-side-fallback-2026-07-01"]
    blocks = asked["messages"][0]["content"]
    assert [b["type"] for b in blocks] == ["document", "document", "text"]       # documents before the question
    assert base64.b64decode(blocks[0]["source"]["data"]) == PDF and blocks[0]["title"] == "FY25 annual report.pdf"
    assert blocks[1]["source"] == {"type": "text", "media_type": "text/plain", "data": "Management said demand is strong."}
    assert answer.usage["input_tokens"] == 20000 and answer.cost_usd == pytest.approx(0.18)   # 20k x $4/M + 5k x $20/M


def test_gemini_answers_when_claude_cannot(monkeypatch):
    fake_anthropic(monkeypatch, stop_reason="refusal")
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")
    sent = []

    async def gemini(url, body, headers, timeout):
        sent.append(body)
        return 200, {"candidates": [{"content": {"parts": [{"text": '```json\n{"ok": true}\n```'}]}}]}

    big = llm.Document("huge.pdf", "application/pdf", PDF + b" " * (llm.GEMINI_INLINE_BYTES + 1))
    answer = ask(provider="claude", post=gemini, documents=[llm.Document("small.pdf", "application/pdf", PDF), big])
    assert answer.by == "gemini" and answer.data == {"ok": True} and answer.cost_usd is None
    assert "Claude declined" in answer.note and "Too large for Gemini, so not read: huge.pdf" in answer.note
    parts = sent[0]["contents"][0]["parts"]
    assert parts[0]["inline_data"]["mime_type"] == "application/pdf" and parts[-1] == {"text": '{"x": 1}'}
    assert "JSON schema" in sent[0]["system_instruction"]["parts"][0]["text"] and len(parts) == 2


def test_without_either_key_the_reason_names_both(monkeypatch):
    monkeypatch.setattr(llm, "gemini_key", lambda: None)
    with pytest.raises(llm.AIError) as raised:
        ask(provider="claude")
    assert "no ANTHROPIC_API_KEY" in str(raised.value) and "no GEMINI_API_KEY" in str(raised.value)
    with pytest.raises(llm.AIError) as raised:
        ask()                                                  # Gemini only: Claude is not mentioned
    assert "ANTHROPIC" not in str(raised.value) and "no GEMINI_API_KEY" in str(raised.value)
    assert not llm.ready("gemini") and llm.writer("gemini", ["gemini-pro-latest"], "claude-opus-5-5") is None


def test_gemini_by_default_pro_then_flash(monkeypatch):
    asked = fake_anthropic(monkeypatch, reply={"never": True})   # a Claude key is there, but not switched on
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")
    tried = []

    async def gemini(url, body, headers, timeout):
        tried.append(url.split("/models/")[1].split(":")[0])
        if "pro" in url:
            return 429, None
        return 200, {"candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]}

    answer = ask(post=gemini, gemini_models=["gemini-pro-latest", "gemini-flash-latest", "gemini-pro-latest"])
    assert answer.by == "gemini" and answer.model == "gemini-flash-latest" and answer.data == {"ok": 1}
    assert tried == ["gemini-pro-latest", "gemini-flash-latest"] and "messages" not in asked
    assert "gemini-pro-latest hit the free per-minute limit" in answer.note
    assert llm.writer("gemini", ["gemini-pro-latest", "gemini-flash-latest"], "x") == \
        "Gemini (gemini-pro-latest, else gemini-flash-latest)"


def quota_429(*, value="0", quota="GenerateRequestsPerDayPerProjectPerModel-FreeTier", retry=None):
    details = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                                "quotaId": quota, "quotaValue": value}]}]
    if retry:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry})
    return {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "You exceeded your current quota.",
                      "details": details}}


def test_googles_refusals_are_read():
    why, wait, rest = llm.gemini_error(429, quota_429(), "gemini-pro-latest")
    assert "not in this key's free tier" in why and wait is None and rest == "not_free"
    why, wait, rest = llm.gemini_error(429, quota_429(value="250"), "gemini-flash-latest")
    assert "requests for today are used up" in why and wait is None and rest == "day_used"
    why, wait, rest = llm.gemini_error(429, quota_429(value="10", quota="GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
                                                      retry="7s"), "gemini-flash-latest")
    assert "per-minute" in why and wait == 7.0 and rest is None
    why, wait, rest = llm.gemini_error(503, {"error": {"code": 503, "message": "The model is overloaded."}}, "gemini-flash-latest")
    assert "overloaded" in why and wait == 10.0 and rest is None
    assert llm.gemini_error(403, None, "m")[1] is None


def test_a_busy_model_is_asked_again_and_a_closed_one_skipped(monkeypatch):
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")
    waits, tried = [], []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(llm.asyncio, "sleep", sleep)
    answers = {"gemini-pro-latest": [(429, quota_429())],
               "gemini-flash-latest": [(503, {"error": {"code": 503}}), (503, {"error": {"code": 503}}),
                                       (200, {"candidates": [{"content": {"parts": [{"text": '{"ok": 2}'}]}}]})]}

    async def gemini(url, body, headers, timeout):
        model = url.split("/models/")[1].split(":")[0]
        tried.append(model)
        return answers[model].pop(0)

    models = ["gemini-pro-latest", "gemini-flash-latest"]
    answer = ask(post=gemini, gemini_models=models, gemini_retries=2)
    assert answer.model == "gemini-flash-latest" and answer.data == {"ok": 2}
    assert tried == ["gemini-pro-latest", "gemini-flash-latest", "gemini-flash-latest", "gemini-flash-latest"]
    assert waits == [10.0, 20.0]                                   # overloaded: 10 s, then 20 s
    # Pro is not on this key's free tier: the next report does not ask it again.
    assert llm.resting("gemini-pro-latest") and "not in this key's free tier" in answer.note
    answers["gemini-flash-latest"] = [(200, {"candidates": [{"content": {"parts": [{"text": '{"ok": 3}'}]}}]})]
    tried.clear()
    again = ask(post=gemini, gemini_models=models, gemini_retries=2)
    assert again.data == {"ok": 3} and tried == ["gemini-flash-latest"]
    # Still overloaded after the retries: the reason says to try again later.
    answers["gemini-flash-latest"] = [(503, {"error": {"code": 503}})] * 3
    with pytest.raises(llm.AIError, match="try again in a few minutes"):
        ask(post=gemini, gemini_models=models, gemini_retries=2)


def test_a_cut_off_or_broken_claude_answer_is_an_error(monkeypatch):
    monkeypatch.setattr(llm, "gemini_key", lambda: None)
    fake_anthropic(monkeypatch, stop_reason="max_tokens")
    with pytest.raises(llm.AIError, match="cut off"):
        ask(provider="claude")


# --------------------------------------------------------------------------- #
# the page's routes
# --------------------------------------------------------------------------- #

def wait(client, job):
    for _ in range(200):
        state = client.get(f"/api/stock-analysis/research-jobs/{job}").json()
        if state["status"] != "running":
            return state
        clock.sleep(0.05)
    raise AssertionError("the report was not written")


def test_a_report_is_written_kept_and_shown(analyst, monkeypatch):  # noqa: F811
    client, _ = analyst
    monkeypatch.setattr(llm, "gemini_key", lambda: None)
    assert client.post("/api/stock-analysis/TCS/research", json={}).status_code == 409      # no AI key
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")
    asked = {}

    async def answer(**kwargs):
        asked.update(kwargs)
        return llm.Answer(data={"verdict": {"call": "Avoid", "conviction": 7, "interesting_at": 2900,
                                            "interesting_why": "nearer its 200-day average", "one_line": "Priced for perfection."},
                                "technical": {"phase": "markup", "support": [3250], "resistance": [3300], "volume": "confirming"}},
                          by="gemini", model="gemini-pro-latest")

    monkeypatch.setattr(route.llm, "ask_json", answer)
    pdf = base64.b64encode(PDF).decode()
    docx = base64.b64encode(b"PK\x03\x04 a Word file").decode()
    refused = client.post("/api/stock-analysis/TCS/research", json={"documents": [{"name": "notes.docx", "data": docx}]})
    assert refused.status_code == 400 and "only PDF or plain-text" in refused.json()["detail"]
    too_many = [{"name": f"r{i}.pdf", "data": pdf} for i in range(get_settings().ai.max_documents + 1)]
    assert client.post("/api/stock-analysis/TCS/research", json={"documents": too_many}).status_code == 400

    job = client.post("/api/stock-analysis/tcs/research", json={"documents": [{"name": "Q2 concall.pdf", "data": pdf}]}).json()["job"]
    state = wait(client, job)
    assert state["status"] == "done", state["error"]
    report = state["result"]
    assert report["symbol"] == "TCS" and report["by"] == "gemini" and report["model"] == "gemini-pro-latest"
    assert report["cost_usd"] is None
    assert report["report"]["verdict"]["call"] == "Avoid" and report["report"]["technical"]["support"] == [3250.0]
    assert report["documents"] == [{"name": "Q2 concall.pdf", "type": "application/pdf", "bytes": len(PDF)}]
    # What the model was given: the worked-out chart and the documents, the analyst's brief, nothing of the account.
    brief = json.loads(asked["text"])
    assert brief["company"]["symbol"] == "TCS" and brief["chart"]["available"] and brief["chart"]["sessions"] == 300
    assert brief["documents_attached"] == ["Q2 concall.pdf"] and asked["documents"][0].data == PDF
    assert asked["schema"] is research.SCHEMA and "tear this company apart" in asked["system"]
    assert asked["provider"] == "gemini" and asked["gemini_retries"] == 2
    assert asked["gemini_models"] == ["gemini-pro-latest", "gemini-flash-latest", "gemini-flash-lite-latest"]
    assert "asha1" not in asked["text"] and "watchlist" not in asked["text"]
    shown = client.get("/api/stock-analysis/TCS/research").json()
    assert shown["report"]["id"] == report["id"] and shown["reports_today"] == 1
    assert shown["writer"] == "Gemini (gemini-pro-latest, else gemini-flash-latest, gemini-flash-lite-latest)"
    assert shown["provider"] == "gemini"


def test_the_days_limit_and_a_failing_ai(analyst, monkeypatch):  # noqa: F811
    client, _ = analyst
    monkeypatch.setattr(llm, "gemini_key", lambda: "g-key")

    async def fails(**kwargs):
        raise llm.AIError("Gemini gemini-pro-latest: the GEMINI_API_KEY was not accepted")

    monkeypatch.setattr(route.llm, "ask_json", fails)
    state = wait(client, client.post("/api/stock-analysis/TCS/research", json={}).json()["job"])
    assert state["status"] == "error" and "was not accepted" in state["error"]
    assert client.get("/api/stock-analysis/TCS/research").json()["report"] is None
    monkeypatch.setattr(get_settings().ai, "reports_per_day", 0)
    over = client.post("/api/stock-analysis/TCS/research", json={})
    assert over.status_code == 429 and "ai.reports_per_day" in over.json()["detail"]
