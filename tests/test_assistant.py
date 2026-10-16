"""The help assistant: guide answers without a key, Gemini with one.

Google is never called: ``_post`` is replaced by a stand-in that records what
would have been sent. What matters is what leaves the machine (the guide, the
conversation and the tab name - nothing collected), that the key travels in a
header rather than a URL, and that any failure falls back to the guide and
says so.
"""

from __future__ import annotations

import pytest

from backend.api.routes import assistant
from backend.api.state import set_state
from backend.assistant.guide import best_topics, guide_answer, system_prompt
from tests.test_api_market import StubProvider, make_client


@pytest.fixture
def client(db, settings, calendar, registry, monkeypatch):
    registry.sync_to_database(db)
    monkeypatch.setattr(assistant, "_limiter", assistant._Limiter())
    monkeypatch.setattr(assistant, "_api_key", lambda: None)
    with make_client(db, settings, calendar, registry, provider=StubProvider("eod")) as c:
        yield c
    set_state(None)


def ask(client, text, tab="market"):
    return client.post("/api/assistant/chat", json={"messages": [{"role": "user", "text": text}], "tab": tab})


# --------------------------------------------------------------------------- #
# the guide
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("question, title", [
    ("why does pre-market say INCOMPLETE?", "Pre-Market tab"),
    ("how do I see the full headline and where it came from", "Full headlines and source links"),
    ("how can I add a stock to my watchlist", "Hot Stocks tab (watchlist)"),
    ("where is the candlestick chart for a stock", "Stock view (chart and analysis)"),
    ("what does REPORTED mean", "Confirmation statuses"),
])
def test_the_guide_finds_the_right_topic(question, title):
    assert title in [topic.title for topic in best_topics(question)]


def test_a_passing_word_does_not_drag_in_another_tab():
    titles = [topic.title for topic in best_topics("why does pre-market say incomplete?")]
    assert titles == ["Pre-Market tab"]


def test_an_unrelated_question_gets_the_overview():
    assert best_topics("zzzz qqqq")[0].title == "What this dashboard is"


def test_the_prompt_forbids_advice_and_invented_figures():
    prompt = system_prompt("market")
    assert "Never give investment advice" in prompt
    assert "cannot see anything stored" in prompt
    assert "'market' tab" in prompt
    assert "## Market tab" in prompt


# --------------------------------------------------------------------------- #
# without a key
# --------------------------------------------------------------------------- #

def test_without_a_key_it_answers_from_the_guide(client):
    payload = client.get("/api/assistant/status").json()
    assert payload["mode"] == "guide"
    answer = ask(client, "why does pre-market say incomplete").json()
    assert answer["mode"] == "guide"
    assert "Pre-Market" in answer["reply"]
    assert "built-in guide" in answer["note"]


def test_the_last_message_must_be_a_question(client):
    response = client.post("/api/assistant/chat", json={"messages": [{"role": "assistant", "text": "hi"}]})
    assert response.status_code == 400


def test_the_assistant_can_be_turned_off(client, settings):
    settings.assistant.enabled = False
    try:
        assert ask(client, "hello").status_code == 404
    finally:
        settings.assistant.enabled = True


def test_questions_are_rate_limited(client, settings):
    settings.assistant.requests_per_minute = 2
    try:
        assert ask(client, "one").status_code == 200
        assert ask(client, "two").status_code == 200
        assert ask(client, "three").status_code == 429
    finally:
        settings.assistant.requests_per_minute = 20


# --------------------------------------------------------------------------- #
# with a key
# --------------------------------------------------------------------------- #

@pytest.fixture
def gemini(monkeypatch):
    sent = {}

    async def fake_post(url, body, headers, timeout):
        sent.update(url=url, body=body, headers=headers)
        return sent.get("status", 200), sent.get("payload", {
            "candidates": [{"content": {"parts": [{"text": "Open the **Market** tab."}]}}]
        })

    monkeypatch.setattr(assistant, "_api_key", lambda: "test-key-123")
    monkeypatch.setattr(assistant, "_post", fake_post)
    return sent


def test_with_a_key_gemini_answers(client, gemini):
    answer = ask(client, "where are the top gainers?").json()
    assert answer == {"reply": "Open the **Market** tab.", "mode": "gemini", "model": "gemini-flash-latest"}
    assert client.get("/api/assistant/status").json()["mode"] == "gemini"


def test_the_key_goes_in_a_header_never_the_url(client, gemini):
    ask(client, "hello")
    assert gemini["headers"] == {"x-goog-api-key": "test-key-123"}
    assert "test-key-123" not in gemini["url"]
    assert gemini["url"].endswith("/models/gemini-flash-latest:generateContent")


def test_only_the_guide_and_the_conversation_are_sent(client, gemini):
    client.post("/api/assistant/chat", json={"tab": "news", "messages": [
        {"role": "user", "text": "first question"},
        {"role": "assistant", "text": "first answer"},
        {"role": "user", "text": "second question"},
    ]})
    body = gemini["body"]
    assert set(body) == {"system_instruction", "contents", "generationConfig"}
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    assert [c["parts"][0]["text"] for c in body["contents"]] == ["first question", "first answer", "second question"]
    assert "'news' tab" in body["system_instruction"]["parts"][0]["text"]


@pytest.mark.parametrize("status, reason", [(429, "quota"), (403, "not accepted"), (404, "not available")])
def test_a_gemini_failure_falls_back_to_the_guide(client, gemini, status, reason):
    gemini["status"] = status
    gemini["payload"] = {"error": {"message": "nope"}}
    answer = ask(client, "what does the market tab show").json()
    assert answer["mode"] == "guide"
    assert reason in answer["note"]
    assert "Market" in answer["reply"]


def test_an_empty_gemini_answer_falls_back(client, gemini):
    gemini["payload"] = {"candidates": []}
    assert ask(client, "hello").json()["mode"] == "guide"


def test_guide_answer_is_plain_text_with_titles():
    assert guide_answer("dark mode").startswith("**Look, theme and refresh**")


# --------------------------------------------------------------------------- #
# one AI fails: the next answers
# --------------------------------------------------------------------------- #

@pytest.fixture
def others(monkeypatch):
    """Groq and Cohere keys set (never real ones); their answers recorded and scripted."""
    from backend.ai import llm

    keys = {"GROQ_API_KEY": "gsk-test", "COHERE_API_KEY": "co-test"}
    monkeypatch.setattr(llm, "_env", lambda name: keys.get(name))
    sent = {"calls": [], "replies": {}}

    async def fake_chat(url, body, headers, timeout):
        sent["calls"].append((url.split("/")[2], body["model"], headers, body["messages"]))
        status, payload = sent["replies"].get(url.split("/")[2], (200, {
            "model": body["model"], "choices": [{"message": {"content": f"<think>hm</think>From {body['model']}."}}]}))
        return status, payload, {}

    monkeypatch.setattr(assistant, "_post_chat", fake_chat)
    return sent


def test_a_busy_gemini_model_hands_over_to_the_next_gemini_model(client, gemini, monkeypatch):
    calls = []

    async def first_busy(url, body, headers, timeout):
        calls.append(url)
        if "gemini-flash-latest" in url:
            return 503, {"error": {"message": "overloaded"}}
        return 200, {"candidates": [{"content": {"parts": [{"text": "From Flash-Lite."}]}}]}

    monkeypatch.setattr(assistant, "_post", first_busy)
    answer = ask(client, "where are the top gainers?").json()
    assert answer["reply"] == "From Flash-Lite." and answer["mode"] == "gemini" and answer["model"] == "gemini-flash-lite-latest"
    assert "overloaded" in answer["note"] and len(calls) == 2


def test_when_gemini_cannot_another_ai_answers(client, gemini, others):
    gemini["status"], gemini["payload"] = 429, {"error": {"message": "quota"}}
    client.post("/api/assistant/chat", json={"tab": "news", "messages": [
        {"role": "user", "text": "first question"}, {"role": "assistant", "text": "first answer"},
        {"role": "user", "text": "second question"}]})
    answer = ask(client, "what does the market tab show").json()
    assert answer["mode"] == "groq" and answer["reply"] == "From openai/gpt-oss-120b."       # its thinking left out
    assert answer["note"].startswith("Answered by Groq (openai/gpt-oss-120b)") and "quota" in answer["note"]
    host, model, headers, messages = others["calls"][0]
    assert host == "api.groq.com" and headers == {"Authorization": "Bearer gsk-test"}
    assert messages[0]["role"] == "system" and [m["role"] for m in messages[1:]] == ["user", "assistant", "user"]
    assert "'news' tab" in messages[0]["content"]


def test_a_refusing_ai_hands_over_to_the_next(client, gemini, others):
    gemini["status"], gemini["payload"] = 503, {}
    others["replies"]["api.groq.com"] = (401, {"error": {"message": "bad key"}})     # not accepted: the next AI
    answer = ask(client, "hello").json()
    assert answer["mode"] == "cohere" and answer["reply"] == "From command-a-plus-05-2026."
    assert "GROQ_API_KEY was not accepted" in answer["note"]
    assert [c[0] for c in others["calls"]] == ["api.groq.com", "api.cohere.ai"]       # Groq once, then Cohere


def test_only_when_none_can_does_the_guide_answer(client, gemini, others):
    gemini["status"], gemini["payload"] = 403, {}
    others["replies"]["api.groq.com"] = (429, {"error": {"message": "Rate limit reached for requests per day (RPD)"}})
    others["replies"]["api.cohere.ai"] = (500, {})
    answer = ask(client, "what does the market tab show").json()
    assert answer["mode"] == "guide" and answer["note"].startswith("No AI could answer")
    assert "GEMINI_API_KEY was not accepted" in answer["note"] and "Cohere" in answer["note"] and "Market" in answer["reply"]


def test_the_status_names_every_ai_that_answers(client, others):
    status = client.get("/api/assistant/status").json()
    assert status["mode"] == "ai" and status["answering"] == ["Groq", "Cohere"]
    assert "answered by Groq (then Cohere if it cannot)" in status["note"]
    answer = ask(client, "hello").json()
    assert answer["mode"] == "groq"                                                     # no Gemini key: Groq first


def test_the_ais_together_keep_within_the_links_time(client, gemini, others, monkeypatch):
    monkeypatch.setattr(assistant, "TOTAL_SECONDS", 3.0)       # less than one try needs
    answer = ask(client, "what does the market tab show").json()
    assert answer["mode"] == "guide" and others["calls"] == [] and "no time left" in answer["note"]
