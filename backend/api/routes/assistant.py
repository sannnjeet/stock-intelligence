"""The help assistant behind the chat button.

It answers questions about using the dashboard. With ``GEMINI_API_KEY`` in
``.env`` it asks Google's Gemini, sending the guide (backend/assistant/
guide.py), the open tab's name and the conversation - nothing collected, so it
has no prices or news to repeat or misstate.

When one AI cannot answer (busy, its free quota used up, down, too slow), the next
is asked (:func:`_answer`): Gemini's assistant model, then the analyst report's other
Gemini models (Google counts each model's free quota apart), then Groq, OpenRouter
and Cohere - whichever have keys in ``.env`` (``ai.workers``). Only when none can does
it answer from the guide itself, and say why.

The key is read from ``.env`` on each question, so adding one needs no
restart. It is sent in a request header, never in a URL, and never logged.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.ai import workers as ai_workers
from backend.api.state import get_state
from backend.assistant.guide import guide_answer, system_prompt
from backend.config import paths
from backend.utils.logging_setup import get_logger

router = APIRouter()
logger = get_logger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_MODEL_NAME = re.compile(r"^[A-Za-z0-9.\-]+$")


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=20000)


class ChatRequest(BaseModel):
    messages: list[ChatTurn] = Field(min_length=1, max_length=200)
    tab: str | None = Field(default=None, max_length=40)


class GeminiError(Exception):
    """Gemini did not answer; the message says why, in plain words."""


def _api_key() -> str | None:
    """GEMINI_API_KEY from .env (read now, so no restart is needed) or the environment."""
    value = ""
    env_file = paths.PROJECT_ROOT / ".env"
    if env_file.exists():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get("GEMINI_API_KEY") or ""
    value = (value or os.environ.get("GEMINI_API_KEY") or "").strip()
    return value or None


class _Limiter:
    """At most N questions a minute, across everyone - the free quota is shared."""

    def __init__(self) -> None:
        self._times: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self, per_minute: int) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._times and now - self._times[0] > 60:
                self._times.popleft()
            if len(self._times) >= per_minute:
                return False
            self._times.append(now)
            return True


_limiter = _Limiter()


#: Every AI asked for one question, together, at most (the public link ends a request at ~100 s).
TOTAL_SECONDS = 80.0


def _others(settings: Any) -> list[ai_workers.Worker]:
    """The other AIs that can answer when Gemini cannot - those whose keys are in .env (not Claude:
    paid per use)."""
    return [w for w in ai_workers.every(settings.ai) if w.name not in (*ai_workers.GEMINIS, "claude") and ai_workers.key(w)]


@router.get("/assistant/status", summary="Is the help assistant on, and which AIs answer it?")
def status() -> dict[str, Any]:
    settings = get_state().settings
    config = settings.assistant
    gemini = bool(_api_key())
    others = [w.label for w in _others(settings)]
    answering = (["Gemini"] if gemini else []) + others
    return {
        "enabled": config.enabled,
        "mode": "gemini" if gemini else "ai" if others else "guide",
        "model": config.model if gemini else None,
        "answering": answering,
        "note": (
            f"Questions are answered by {answering[0]}"
            + (f" (then {', '.join(answering[1:])} if it cannot)" if len(answering) > 1 else "")
            + ". Only the question, earlier turns and the open tab's name are sent - never collected data. "
            "Do not type passwords or personal details."
            if answering else
            "Answers come from the built-in guide. Put GEMINI_API_KEY in .env for smarter answers."
        ),
    }


@router.post("/assistant/chat", summary="Ask the help assistant about the dashboard")
async def chat(request: ChatRequest) -> dict[str, Any]:
    config = get_state().settings.assistant
    if not config.enabled:
        raise HTTPException(404, "the assistant is turned off (assistant.enabled in config.yaml)")

    turns = [turn for turn in request.messages if turn.text.strip()]
    if not turns or turns[-1].role != "user":
        raise HTTPException(400, "the last message must be a question")
    question = turns[-1].text.strip()
    if len(question) > config.max_question_chars:
        raise HTTPException(400, f"please keep a question under {config.max_question_chars} characters")
    if not _limiter.allow(config.requests_per_minute):
        raise HTTPException(429, "Too many questions right now - please try again in a minute.")

    settings = get_state().settings
    if not _api_key() and not _others(settings):
        return {
            "reply": guide_answer(question, tab=request.tab),
            "mode": "guide",
            "note": "From the built-in guide (Gemini is not set up).",
        }
    try:
        reply, by, model, why_not = await _answer(turns[-(config.max_turns * 2):], request.tab, config, settings)
    except GeminiError as exc:
        logger.warning("assistant: no AI answered: %s", exc)
        return {
            "reply": guide_answer(question, tab=request.tab),
            "mode": "guide",
            "note": f"No AI could answer ({exc}), so this is from the built-in guide.",
        }
    if by == "gemini" and model == config.model:
        return {"reply": reply, "mode": "gemini", "model": model}
    label = "Gemini" if by == "gemini" else next((w.label for w in _others(settings) if w.name == by), by)
    return {"reply": reply, "mode": by, "model": model,
            "note": f"Answered by {label} ({model}) - {'; '.join(why_not)}." if why_not else f"Answered by {label} ({model})."}


async def _answer(turns: list[ChatTurn], tab: str | None, config: Any, settings: Any) -> tuple[str, str, str, list[str]]:
    """The first answer of: Gemini's assistant model, the report's other Gemini models, then the other
    AIs with keys (ai.workers) - (reply, who, model, why the ones before did not). GeminiError with
    every reason when none answers."""
    why_not: list[str] = []
    # Within the public link's limit on one request (about 100 s): each try gets what is left.
    deadline = time.monotonic() + TOTAL_SECONDS
    left = lambda: min(config.timeout_seconds, deadline - time.monotonic())  # noqa: E731
    key = _api_key()
    if key:
        for model in dict.fromkeys([config.model, *settings.ai.gemini_report_models]):
            if left() < 5:
                break
            try:
                return await _ask_gemini(key, turns, tab, config, model, timeout=left()), "gemini", model, why_not
            except GeminiError as exc:
                why_not.append(f"Gemini {model}: {exc}")
                if "not accepted" in str(exc):
                    break                    # the same key for every Gemini model
    for worker in _others(settings):
        if left() < 5:
            why_not.append("no time left for the other AIs")
            break
        try:
            reply, model = await _ask_chat(worker, turns, tab, config, left)
            return reply, worker.name, model, why_not
        except GeminiError as exc:
            why_not.append(str(exc))
    raise GeminiError("; ".join(why_not) or "no AI is set up")


async def _ask_chat(worker: ai_workers.Worker, turns: list[ChatTurn], tab: str | None, config: Any,
                    left: Any = None) -> tuple[str, str]:
    """Groq, OpenRouter or Cohere (OpenAI's chat shape): the first of its models to answer."""
    key = ai_workers.key(worker)
    if not key:
        raise GeminiError(f"{worker.label}: no {worker.key_env} in .env")
    models, why_not = await ai_workers.models_for(worker)
    messages = [{"role": "system", "content": system_prompt(tab)}] + [
        {"role": "assistant" if turn.role == "assistant" else "user", "content": turn.text[: config.max_question_chars * 4]}
        for turn in turns]
    for model in models[:3]:
        timeout = left() if left is not None else config.timeout_seconds
        if timeout < 5:
            break
        body = {"model": model, "temperature": 0.3, "max_tokens": 800, "messages": messages, **worker.extra}
        try:
            status_code, payload, headers = await _post_chat(f"{worker.base_url}/chat/completions", body,
                                                             {"Authorization": f"Bearer {key}"}, timeout)
        except Exception as exc:  # noqa: BLE001 - the next model or AI is asked
            why_not.append(f"{worker.label} {model}: could not be reached ({type(exc).__name__})")
            continue
        if status_code == 200:
            choice = ((payload or {}).get("choices") or [{}])[0] if isinstance(payload, dict) else {}
            content = (choice.get("message") or {}).get("content")
            if isinstance(content, list):
                content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            text = re.sub(r"<think>.*?</think>", "", str(content or ""), flags=re.S).strip()
            if text:
                return text, str((payload or {}).get("model") or model)
            why_not.append(f"{worker.label} {model}: it returned no answer")
            continue
        why, _wait, _rest, move = ai_workers.refusal(status_code, payload, headers, worker, model)
        why_not.append(why)
        if move == "worker":
            break
    raise GeminiError("; ".join(why_not) or f"{worker.label}: no model to ask")


async def _post_chat(url: str, body: dict[str, Any], headers: dict[str, str], timeout: float) -> tuple[int, Any, dict[str, str]]:
    """One call to an OpenAI-shaped service. Kept apart so tests can stand in for them."""
    return await ai_workers.post_json(url, body, headers, timeout)


async def _ask_gemini(key: str, turns: list[ChatTurn], tab: str | None, config: Any, model: str | None = None,
                      timeout: float | None = None) -> str:
    model = model or config.model
    if not _MODEL_NAME.match(model):
        raise GeminiError(f"model {model!r} is not a valid model name")
    body = {
        "system_instruction": {"parts": [{"text": system_prompt(tab)}]},
        "contents": [
            {
                "role": "model" if turn.role == "assistant" else "user",
                "parts": [{"text": turn.text[: config.max_question_chars * 4]}],
            }
            for turn in turns
        ],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 800},
    }
    status_code, payload = await _post(
        GEMINI_URL.format(model=model), body, {"x-goog-api-key": key}, timeout or config.timeout_seconds
    )
    if status_code != 200:
        raise GeminiError(_explain(status_code, model))
    candidates = (payload or {}).get("candidates") or []
    parts = ((candidates[0] if candidates else {}).get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts).strip()
    if not text:
        raise GeminiError("it returned no answer - it may have declined the question")
    return text


async def _post(url: str, body: dict[str, Any], headers: dict[str, str], timeout: float) -> tuple[int, Any]:
    """One HTTP call. Kept apart so tests can stand in for Google."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        # A slow answer (ReadTimeout) is the commonest "crash": the next model or AI is asked.
        raise GeminiError(f"Google did not answer in time or could not be reached ({type(exc).__name__})") from None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return response.status_code, payload


def _explain(status_code: int, model: str) -> str:
    if status_code in (401, 403):
        return "the GEMINI_API_KEY was not accepted"
    if status_code == 404:
        return f"model {model} is not available to this key - change assistant.model in config.yaml"
    if status_code == 429:
        return "the free Gemini quota is used up for now"
    if status_code == 400:
        return "Google rejected the request (HTTP 400) - check the key and assistant.model"
    if status_code in (500, 502, 503, 504):
        return f"Gemini was overloaded or down for a moment (HTTP {status_code})"
    return f"Google answered HTTP {status_code}"


__all__ = ["router"]
