"""The AI behind the Stock Analysis tab: Gemini (free), or Claude first when switched on.

* **Gemini** (Google; ``GEMINI_API_KEY``, the help assistant's free key) -
  the default (``ai.provider: gemini``). Each question names the models to
  try in order (the report: Gemini Flash, then Flash-Lite when Flash is
  busy - Pro is not in the free tier); the first that answers does, and the
  page says which and why.
* **Claude** (Anthropic's API; ``ANTHROPIC_API_KEY``, from
  console.anthropic.com - paid per use, separate from a claude.ai Pro/Max
  subscription) - only with ``ai.provider: claude``, and then first, Gemini
  after. Asked through Anthropic's own Python package with a JSON schema (the
  answer always has the fields the page draws); a request its safety filter
  declines by mistake is re-run on another Claude model by the API itself
  (``fallbacks: "default"``). The owner chose Gemini: Claude costs money.

Both keys are read from ``.env`` on every use, so adding one needs no
restart; they go in request headers, are never logged and never shown.
What is sent: the question's public market data and any documents the
person attached - never the account, its Hot Stocks or watchlist.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from backend.config import paths
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Dollars per million tokens (input, output) - Anthropic's list prices, for the page's
#: cost line. Cache reads cost a tenth of input; thinking counts as output.
PRICES = {
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-4-5": (1.0, 5.0),
}
#: Gemini takes documents inline only up to about this much (its request limit is 20 MB).
GEMINI_INLINE_BYTES = 14 * 1024 * 1024
#: Gemini models that will not answer for a while - not in this key's free tier, or their free
#: requests for the day used up: model -> (until when, why). Asked again after that.
_RESTING: dict[str, tuple[float, str]] = {}
REST_HOURS = {"not_free": 12, "day_used": 6}


class AIError(Exception):
    """No model answered; the message says why, in plain words (never a key)."""


@dataclass(slots=True)
class Document:
    """A file the person attached: a PDF or plain text, as it came."""

    name: str
    media_type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(slots=True)
class Answer:
    data: dict[str, Any]
    by: str                     # "claude" | "gemini"
    model: str
    note: str | None = None     # why the fallback answered, or what was left out
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = None


def _env(name: str) -> str | None:
    """A key from .env (read now: no restart needed) or the environment."""
    value = ""
    env_file = paths.PROJECT_ROOT / ".env"
    if env_file.exists():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get(name) or ""
    value = (value or os.environ.get(name) or "").strip()
    return value or None


def anthropic_key() -> str | None:
    return _env("ANTHROPIC_API_KEY")


def gemini_key() -> str | None:
    from backend.api.routes.assistant import _api_key   # the help assistant's key: one place reads it

    return _api_key()


def configured() -> dict[str, bool]:
    return {"claude": anthropic_key() is not None, "gemini": gemini_key() is not None}


def cost(model: str, usage: dict[str, Any]) -> float | None:
    """About what a request cost, in dollars, from its token counts."""
    price = PRICES.get(model)
    if not price:
        return None
    per_in, per_out = price[0] / 1e6, price[1] / 1e6
    return round(usage.get("input_tokens", 0) * per_in + usage.get("output_tokens", 0) * per_out
                 + usage.get("cache_read_input_tokens", 0) * per_in * 0.1
                 + usage.get("cache_creation_input_tokens", 0) * per_in * 1.25, 4)


# --------------------------------------------------------------------------- #
# Claude
# --------------------------------------------------------------------------- #

def _claude_content(text: str, documents: list[Document]) -> list[dict[str, Any]]:
    """The documents first (as Anthropic advises), then the question."""
    blocks: list[dict[str, Any]] = []
    for doc in documents:
        if doc.media_type == "application/pdf":
            source = {"type": "base64", "media_type": "application/pdf",
                      "data": base64.standard_b64encode(doc.data).decode("ascii")}
        else:
            source = {"type": "text", "media_type": "text/plain", "data": doc.data.decode("utf-8", "replace")}
        blocks.append({"type": "document", "source": source, "title": doc.name[:200]})
    blocks.append({"type": "text", "text": text})
    return blocks


def _claude_reason(exc: Exception, model: str) -> str:
    import anthropic

    if isinstance(exc, anthropic.AuthenticationError):
        return "the ANTHROPIC_API_KEY was not accepted"
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "the ANTHROPIC_API_KEY may not use this model"
    if isinstance(exc, anthropic.NotFoundError):
        return f"model {model} is not available to this key - change ai.claude_model in config.yaml"
    if isinstance(exc, anthropic.RateLimitError):
        return "Anthropic's rate limit for this key is reached - try again in a minute"
    if isinstance(exc, anthropic.RequestTooLargeError):
        return "the documents are too large for one request (32 MB at most)"
    if isinstance(exc, anthropic.BadRequestError):
        message = str(getattr(exc, "message", exc))
        if "credit" in message.lower():
            return "the Anthropic account has no credit left - add some at console.anthropic.com (Billing)"
        return f"Anthropic rejected the request ({message[:200]})"
    if isinstance(exc, (anthropic.OverloadedError, anthropic.ServiceUnavailableError, anthropic.InternalServerError)):
        return "Anthropic is overloaded or down for a moment"
    if isinstance(exc, anthropic.APITimeoutError):
        return "Claude took too long to answer"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Anthropic could not be reached"
    if isinstance(exc, anthropic.APIStatusError):
        return f"Anthropic answered HTTP {exc.status_code}"
    return f"{type(exc).__name__}: {exc}"[:200]


async def ask_claude(*, key: str, system: str, text: str, schema: dict[str, Any], documents: list[Document],
                     model: str, effort: str, max_tokens: int, timeout: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Claude's answer as the schema's JSON, and its token counts. Streamed: a long report
    would otherwise run into the HTTP timeout."""
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=key, timeout=timeout, max_retries=2)
    try:
        async with client.beta.messages.stream(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": _claude_content(text, documents)}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            # A request declined by the model's safety filter by mistake is re-run on the
            # model Anthropic recommends for that kind of decline, inside the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            message = await stream.get_final_message()
    except anthropic.AnthropicError as exc:
        raise AIError(_claude_reason(exc, model)) from None
    finally:
        await client.close()
    if message.stop_reason == "refusal":
        raise AIError("Claude declined to write it")
    if message.stop_reason == "max_tokens":
        raise AIError("Claude's answer was cut off (ai.max_tokens is too small)")
    reply = "".join(block.text for block in message.content if getattr(block, "type", "") == "text")
    try:
        data = json.loads(reply)
    except ValueError:
        raise AIError("Claude's answer was not the expected JSON") from None
    used = message.usage
    usage = {name: int(getattr(used, name, 0) or 0) for name in
             ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
    return data, usage


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

Post = Callable[[str, dict[str, Any], dict[str, str], float], Awaitable[tuple[int, Any]]]


def _seconds(text: Any) -> float | None:
    match = re.match(r"^\s*([\d.]+)\s*s\s*$", str(text or ""))
    return float(match.group(1)) if match else None


def gemini_error(status: int, payload: Any, model: str) -> tuple[str, float | None, str | None]:
    """What a refused Gemini request means: (why, in words; seconds to wait before asking again -
    None when asking again soon is pointless; how long to rest the model - "not_free", "day_used"
    or None). Google's answer says which quota it hit and when to retry."""
    from backend.api.routes.assistant import _explain

    error = (payload or {}).get("error") if isinstance(payload, dict) else None
    error = error if isinstance(error, dict) else {}
    message = str(error.get("message") or "")
    details = [d for d in (error.get("details") or []) if isinstance(d, dict)]
    violations = [v for d in details for v in (d.get("violations") or []) if isinstance(v, dict)]
    wait = next((_seconds(d.get("retryDelay")) for d in details if str(d.get("@type", "")).endswith("RetryInfo")), None)
    if status == 429:
        if any(str(v.get("quotaValue")) == "0" for v in violations) or re.search(r"limit:\s*0\b", message):
            return f"{model} is not in this key's free tier (Google allows it no requests)", None, "not_free"
        if any("perday" in str(v.get("quotaId", "")).lower() for v in violations):
            return f"{model}'s free requests for today are used up", None, "day_used"
        return f"{model} hit the free per-minute limit", wait or 30.0, None
    if status in (500, 502, 503, 504):
        return f"Google's {model} is overloaded right now (HTTP {status})", wait or 10.0, None
    return f"{model}: {_explain(status, model)}", None, None


def resting(model: str) -> str | None:
    """Why a model is being skipped for now, or None."""
    until, why = _RESTING.get(model, (0.0, ""))
    if until <= time.time():
        _RESTING.pop(model, None)
        return None
    return f"{why} (not asked again until {time.strftime('%H:%M', time.localtime(until))})"


async def ask_gemini(*, key: str, system: str, text: str, schema: dict[str, Any], documents: list[Document],
                     model: str, max_tokens: int, timeout: float, post: Post, retries: int = 0,
                     max_wait: float = 60.0) -> tuple[dict[str, Any], list[str]]:
    """Gemini's answer as JSON (the schema is given in the prompt), and what was left out. A busy
    model (overloaded, the per-minute limit) is asked again up to ``retries`` times, waiting as
    Google says (at most ``max_wait`` seconds); one that will not answer today is rested."""
    from backend.api.routes.assistant import GeminiError

    parts: list[dict[str, Any]] = []
    left_out: list[str] = []
    room = GEMINI_INLINE_BYTES
    for doc in documents:
        if doc.size > room:
            left_out.append(doc.name)
            continue
        room -= doc.size
        if doc.media_type == "application/pdf":
            parts.append({"inline_data": {"mime_type": "application/pdf",
                                          "data": base64.standard_b64encode(doc.data).decode("ascii")}})
        else:
            parts.append({"text": f"Document '{doc.name}':\n{doc.data.decode('utf-8', 'replace')}"})
    parts.append({"text": text})
    body = {
        "system_instruction": {"parts": [{"text": f"{system}\n\nReply with JSON only, matching this JSON schema:\n"
                                                  f"{json.dumps(schema)}"}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": max_tokens, "responseMimeType": "application/json"},
    }
    for attempt in range(retries + 1):
        try:
            status, payload = await post(GEMINI_URL.format(model=model), body, {"x-goog-api-key": key}, timeout)
        except GeminiError as exc:
            raise AIError(str(exc)) from None
        if status == 200:
            break
        why, wait, rest = gemini_error(status, payload, model)
        if rest:
            _RESTING[model] = (time.time() + REST_HOURS[rest] * 3600, why)
        if wait is None or attempt >= retries or wait > max_wait:
            raise AIError(why)
        logger.info("Gemini %s busy (%s) - asking again in %.0f s", model, why, wait * (attempt + 1))
        await asyncio.sleep(wait * (attempt + 1))
    candidates = (payload or {}).get("candidates") or []
    first = candidates[0] if candidates else {}
    if first.get("finishReason") == "MAX_TOKENS":
        raise AIError(f"{model}'s answer was cut off (too long)")
    reply = "".join(p.get("text", "") for p in (first.get("content") or {}).get("parts") or [])
    start, end = reply.find("{"), reply.rfind("}")
    try:
        return json.loads(reply[start:end + 1] if start >= 0 else reply), left_out
    except ValueError:
        raise AIError(f"{model}'s answer was not the expected JSON") from None


# --------------------------------------------------------------------------- #
# the two together
# --------------------------------------------------------------------------- #

def ready(provider: str) -> bool:
    """Can a question be asked at all: Gemini's key, or Claude's when it is switched on."""
    return gemini_key() is not None or (provider == "claude" and anthropic_key() is not None)


def writer(provider: str, gemini_models: list[str], claude_model: str) -> str | None:
    """Who will write the answer, in words for the page; None without a key."""
    if provider == "claude" and anthropic_key():
        return f"Claude ({claude_model})"
    if gemini_key():
        models = list(dict.fromkeys(gemini_models))
        return f"Gemini ({models[0]}{', else ' + ', '.join(models[1:]) if len(models) > 1 else ''})"
    return None


async def ask_json(*, system: str, text: str, schema: dict[str, Any], documents: list[Document] | None = None,
                   provider: str = "gemini", claude_model: str, effort: str, max_tokens: int, timeout: float,
                   gemini_models: list[str], gemini_max_tokens: int, gemini_timeout: float, post: Post,
                   gemini_retries: int = 0) -> Answer:
    """Gemini's models in order (Claude first with ``provider`` "claude"); the first that answers does.
    :class:`AIError` with every reason when none does."""
    documents = list(documents or [])
    why_not: list[str] = []
    if provider == "claude":
        key = anthropic_key()
        if key:
            try:
                data, usage = await ask_claude(key=key, system=system, text=text, schema=schema, documents=documents,
                                               model=claude_model, effort=effort, max_tokens=max_tokens, timeout=timeout)
                return Answer(data=data, by="claude", model=claude_model, usage=usage, cost_usd=cost(claude_model, usage))
            except AIError as exc:
                logger.warning("Claude did not answer: %s", exc)
                why_not.append(f"Claude: {exc}")
        else:
            why_not.append("Claude: no ANTHROPIC_API_KEY in .env")
    key = gemini_key()
    if not key:
        raise AIError("; ".join([*why_not, "Gemini: no GEMINI_API_KEY in .env (free at aistudio.google.com/app/apikey)"]))
    models = list(dict.fromkeys(gemini_models))
    for model in models:
        skip = resting(model)
        if skip and model != models[-1]:
            why_not.append(skip)
            continue
        try:
            data, left_out = await ask_gemini(key=key, system=system, text=text, schema=schema, documents=documents,
                                              model=model, max_tokens=gemini_max_tokens, timeout=gemini_timeout,
                                              post=post, retries=gemini_retries)
        except AIError as exc:
            logger.warning("Gemini %s did not answer: %s", model, exc)
            why_not.append(str(exc))
            continue
        notes = []
        if why_not:
            notes.append(f"Written by {model} because {'; '.join(why_not)}.")
        if left_out:
            notes.append(f"Too large for Gemini, so not read: {', '.join(left_out)}.")
        return Answer(data=data, by="gemini", model=model, note=" ".join(notes) or None)
    if any("overloaded" in why or "per-minute" in why for why in why_not):
        why_not.append("Google's free models are busy - try again in a few minutes")
    raise AIError("; ".join(why_not))


__all__ = ["AIError", "Answer", "Document", "PRICES", "anthropic_key", "ask_claude", "ask_gemini", "ask_json",
           "configured", "cost", "gemini_error", "gemini_key", "ready", "resting", "writer"]
