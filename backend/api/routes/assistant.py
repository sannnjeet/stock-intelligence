"""The help assistant behind the chat button.

It answers questions about using the dashboard. With ``GEMINI_API_KEY`` in
``.env`` it asks Google's Gemini, sending the guide (backend/assistant/
guide.py), the open tab's name and the conversation - nothing collected, so it
has no prices or news to repeat or misstate. Without a key, or when Gemini
fails, it answers from the guide itself and says so.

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


@router.get("/assistant/status", summary="Is the help assistant on, and is Gemini set up?")
def status() -> dict[str, Any]:
    config = get_state().settings.assistant
    gemini = bool(_api_key())
    return {
        "enabled": config.enabled,
        "mode": "gemini" if gemini else "guide",
        "model": config.model if gemini else None,
        "note": (
            "Questions are answered by Google's Gemini. Only the question, earlier turns and "
            "the open tab's name are sent - never collected data. Do not type passwords or "
            "personal details."
            if gemini else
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

    key = _api_key()
    if not key:
        return {
            "reply": guide_answer(question, tab=request.tab),
            "mode": "guide",
            "note": "From the built-in guide (Gemini is not set up).",
        }
    try:
        reply = await _ask_gemini(key, turns[-(config.max_turns * 2):], request.tab, config)
    except GeminiError as exc:
        logger.warning("assistant: Gemini did not answer: %s", exc)
        return {
            "reply": guide_answer(question, tab=request.tab),
            "mode": "guide",
            "note": f"Gemini could not answer ({exc}), so this is from the built-in guide.",
        }
    return {"reply": reply, "mode": "gemini", "model": config.model}


async def _ask_gemini(key: str, turns: list[ChatTurn], tab: str | None, config: Any) -> str:
    if not _MODEL_NAME.match(config.model):
        raise GeminiError(f"assistant.model {config.model!r} is not a valid model name")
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
        GEMINI_URL.format(model=config.model), body, {"x-goog-api-key": key}, config.timeout_seconds
    )
    if status_code != 200:
        raise GeminiError(_explain(status_code, config.model))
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
        raise GeminiError(f"Google could not be reached: {type(exc).__name__}") from None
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
    return f"Google answered HTTP {status_code}"


__all__ = ["router"]
