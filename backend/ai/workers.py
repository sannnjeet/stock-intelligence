"""More free AIs for the analyst report: Groq, OpenRouter's free models, Cohere - and
Gemini Flash-Lite as a member of its own.

Groq, OpenRouter and Cohere answer in OpenAI's chat-completions shape (``POST
{base_url}/chat/completions``), so one function asks any of them; ``ai.workers`` in
config.yaml names each one's address, the .env name of its key and its models. Their free
tiers, as each published them in October 2026 (they change - each service's console shows
a key's own limits):

* **Groq** (``GROQ_API_KEY``, console.groq.com/keys, no card): gpt-oss-120b - about
  30 requests and 8,000 tokens a minute, 1,000 requests a day - so the parts it takes
  are trimmed to ~5,000 tokens (``max_input_tokens``).
* **OpenRouter** (``OPENROUTER_API_KEY``, openrouter.ai/keys): the models whose names
  end ":free" - 20 requests a minute, 50 a day (1,000 once $10 of credit has ever been
  bought; nothing has to be). Its free catalogue changes: "auto:free" picks from the
  current list. A free model's provider may keep what it is sent.
* **Cohere** (``COHERE_API_KEY``, dashboard.cohere.com/api-keys): a free trial key, no
  card - 20 requests a minute, 1,000 a month; not for production or commercial use.
* **Gemini Flash-Lite** (the same ``GEMINI_API_KEY``): Google's free tier counts each
  model apart, so in a team Flash-Lite takes a part of its own beside Flash
  (``ai.gemini_lite_member``).

What any of them is sent: the stock's public market data and the documents attached to
a report - never the account, its Hot Stocks or watchlist. Not used: Mistral (its free
plan asks for an upgrade), Cerebras (a card, and its free credit lapses in 30 days) and
GitHub Models (retired 30 July 2026).

Each worker (:class:`Worker`) - Gemini and, when switched on, Claude too - is asked
through :func:`ask`, which answers an :class:`backend.ai.llm.Answer` whoever wrote it.
Keys are read from .env on every use (no restart), go only in the request's header, are
never logged and never shown.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from backend.ai import llm
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: (status, JSON payload or None, response headers) for one POST.
Post = Callable[[str, dict[str, Any], dict[str, str], float], Awaitable[tuple[int, Any, dict[str, str]]]]

OPENROUTER_MODELS = "https://openrouter.ai/api/v1/models"
#: OpenRouter's free models, as last listed: (when, ids best first).
_FREE: tuple[float, list[str]] = (0.0, [])
FREE_LIST_SECONDS = 6 * 3600
#: Not for a written analysis: guards, coders, tiny or speech models.
_NOT_ANALYSTS = re.compile(r"guard|safety|cod(e|er)|embed|ocr|audio|tts|whisper|laguna|nano|lfm|2\.6b|-xs", re.I)
#: A refusal's wait longer than this is not waited for: the next model or AI is asked instead.
MAX_WAIT = 60.0


@dataclass(slots=True)
class Worker:
    """One AI that can take a part of the report."""

    name: str                       # "gemini" | "claude" | a key of ai.workers
    label: str                      # "Gemini", "Groq", ...
    models: list[str]
    max_input_tokens: int
    max_output_tokens: int
    reads_pdf: bool = False         # takes a PDF as it is (Gemini, Claude); else its text
    json_mode: bool = True
    base_url: str = ""
    key_env: str = ""
    signup: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


GEMINIS = ("gemini", "gemini_lite")


def key(worker: Worker) -> str | None:
    if worker.name in GEMINIS:
        return llm.gemini_key()
    if worker.name == "claude":
        return llm.anthropic_key()
    return llm._env(worker.key_env)


def every(config: Any) -> list[Worker]:
    """Every AI the report could use, whether its key is set or not - Claude only when switched on."""
    out = []
    if config.provider == "claude":
        out.append(Worker("claude", "Claude", [config.claude_model], 150000, config.report_max_tokens, reads_pdf=True,
                          key_env="ANTHROPIC_API_KEY", signup="console.anthropic.com"))
    models = list(dict.fromkeys(config.gemini_report_models))
    out.append(Worker("gemini", "Gemini", models, config.gemini_max_input_tokens,
                      config.gemini_report_max_tokens, reads_pdf=True, key_env="GEMINI_API_KEY",
                      signup="aistudio.google.com/app/apikey"))
    lite = [m for m in models if "lite" in m]
    if config.gemini_lite_member and lite:
        out.append(Worker("gemini_lite", "Gemini Flash-Lite", lite + [m for m in models if m not in lite],
                          config.gemini_max_input_tokens, config.gemini_report_max_tokens, reads_pdf=True,
                          key_env="GEMINI_API_KEY", signup="aistudio.google.com/app/apikey"))
    for name, w in config.workers.items():
        out.append(Worker(name, w.label, list(w.models), w.max_input_tokens, w.max_output_tokens, json_mode=w.json_mode,
                          base_url=w.base_url.rstrip("/"), key_env=w.key_env, signup=w.signup))
    return out


def available(config: Any) -> list[Worker]:
    """The AIs whose keys are set, in :func:`every`'s order."""
    return [w for w in every(config) if key(w)]


# --------------------------------------------------------------------------- #
# OpenAI-shaped services
# --------------------------------------------------------------------------- #

async def post_json(url: str, body: dict[str, Any], headers: dict[str, str], timeout: float) -> tuple[int, Any, dict[str, str]]:
    """One HTTP call. Kept apart so tests can stand in for the services."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise llm.AIError(f"{url.split('/')[2]} could not be reached ({type(exc).__name__})") from None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return response.status_code, payload, {k.lower(): v for k, v in response.headers.items()}


async def free_models() -> list[str] | None:
    """OpenRouter's free models that answer in JSON and suit an analysis, largest context first
    (listed without a key, kept 6 hours); None when the list cannot be read."""
    global _FREE
    if _FREE[1] and time.time() - _FREE[0] < FREE_LIST_SECONDS:
        return _FREE[1]
    import httpx

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            listing = (await client.get(OPENROUTER_MODELS)).json()
    except (httpx.HTTPError, ValueError):
        return _FREE[1] or None
    found = []
    for model in (listing or {}).get("data") or []:
        ident, params = str(model.get("id") or ""), model.get("supported_parameters") or []
        if (ident.endswith(":free") and not _NOT_ANALYSTS.search(ident) and int(model.get("context_length") or 0) >= 32000
                and ("response_format" in params or "structured_outputs" in params)):
            found.append((int(model.get("context_length") or 0), ident))
    _FREE = (time.time(), [ident for _, ident in sorted(found, reverse=True)])
    return _FREE[1]


async def models_for(worker: Worker) -> tuple[list[str], list[str]]:
    """The models to ask, in order, and why any configured one is left out. "auto:free" stands
    for OpenRouter's current free models; a named ":free" model it no longer lists is skipped."""
    if not any(m == "auto:free" or m.endswith(":free") for m in worker.models):
        return list(worker.models), []
    listed = await free_models()
    out, skipped = [], []
    for model in worker.models:
        if model == "auto:free":
            out += [m for m in (listed or [])[:4] if m not in out]
        elif listed is not None and model.endswith(":free") and model not in listed:
            skipped.append(f"{model} is no longer among {worker.label}'s free models")
        elif model not in out:
            out.append(model)
    return out, skipped


def _message(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "")
    return str(error or payload.get("message") or payload.get("detail") or "")


def _wait(headers: dict[str, str], message: str) -> float | None:
    """How long the service says to wait: retry-after, or "try again in 1m2.5s"."""
    try:
        return float(headers.get("retry-after", ""))
    except ValueError:
        pass
    match = re.search(r"try again in\s+(?:(\d+)m)?\s*([\d.]+)s", message)
    if match:
        return int(match.group(1) or 0) * 60 + float(match.group(2))
    match = re.search(r"try again in\s+(\d+)m(?!s)", message)
    return int(match.group(1)) * 60 if match else None


def refusal(status: int, payload: Any, headers: dict[str, str], worker: Worker, model: str) -> tuple[str, float | None, float, str]:
    """What a refused request means: (why, in words; seconds to wait before asking again - None
    when not worth it; how long to rest the model, in seconds (0: not); then "retry" (the same
    model), "model" (the next model) or "worker" (the next AI))."""
    message = _message(payload)
    label = f"{worker.label} {model}"
    if status in (401, 403):
        return f"{worker.label}: the {worker.key_env} was not accepted", None, 0, "worker"
    if status == 402:
        return f"{worker.label} asks for credit (the account's balance is below zero)", None, 0, "worker"
    if status == 404 and "data policy" in message.lower():
        return (f"{worker.label}: its privacy settings let no free model take the request - allow free models at "
                "openrouter.ai/settings/privacy"), None, 0, "worker"
    if status == 404:
        return f"{label} is not available (it may have been withdrawn - change ai.workers in config.yaml)", None, 0, "model"
    if status == 413 or (status == 400 and re.search(r"context|too long|too large|reduce", message, re.I)):
        return f"{label}: the request is too large for its free tier", None, 0, "model"
    if status == 429:
        wait = _wait(headers, message)
        if re.search(r"per[- ]day|daily|\(TPD\)|\(RPD\)|per[- ]month|monthly", message, re.I):
            rest = min(max(wait or 0, 3600), 6 * 3600)
            return f"{label}'s free requests for today are used up", None, rest, "model"
        if "upstream" in message.lower():
            return f"{label} is busy at its provider", None, 0, "model"
        wait = wait if wait is not None else 20.0
        if wait > MAX_WAIT:
            return f"{label} hit its free limit for the next {wait / 60:.0f} minutes", None, wait, "model"
        return f"{label} hit its free per-minute limit", wait, 0, "retry"
    if status in (500, 502, 503, 504, 529):
        return f"{label} is overloaded or down for a moment (HTTP {status})", 10.0, 0, "retry"
    if status == 400:
        return f"{label} rejected the request ({message[:160] or 'HTTP 400'})", None, 0, "model"
    return f"{label} answered HTTP {status}", None, 0, "model"


def _reply(payload: Any) -> tuple[str, str]:
    """The reply's text and why it stopped."""
    choice = ((payload or {}).get("choices") or [{}])[0] if isinstance(payload, dict) else {}
    content = (choice.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content or ""), str(choice.get("finish_reason") or "")


def parse_json(text: str) -> dict[str, Any]:
    """The JSON object in a reply - past any thinking aloud or ``` fences."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    data = json.loads(text[start:end + 1] if start >= 0 else text)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


async def ask_openai(worker: Worker, *, api_key: str, system: str, text: str, schema: dict[str, Any], timeout: float,
                     post: Post = post_json, retries: int = 2) -> tuple[dict[str, Any], str, list[str]]:
    """The answer of the first of the worker's models that gives one: (JSON, model, why the ones
    before it did not). :class:`llm.AIError` with every reason when none does."""
    models, why_not = await models_for(worker)
    if not models:
        raise llm.AIError("; ".join(why_not) or f"{worker.label}: no model to ask (ai.workers in config.yaml)")
    instruction = f"{system}\n\nReply with one JSON object only, matching this JSON schema:\n{json.dumps(schema)}"
    for model in models:
        skip = llm.resting(f"{worker.name}|{model}")
        if skip and model != models[-1]:
            why_not.append(f"{worker.label} {model}: {skip}")
            continue
        body: dict[str, Any] = {"model": model, "temperature": 0.3, "max_tokens": worker.max_output_tokens,
                                "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": text}],
                                **worker.extra}
        if worker.json_mode:
            body["response_format"] = {"type": "json_object"}
        move = "model"
        for attempt in range(retries + 1):
            status, payload, headers = await post(f"{worker.base_url}/chat/completions", body,
                                                  {"Authorization": f"Bearer {api_key}"}, timeout)
            if status == 200:
                reply, stopped = _reply(payload)
                if stopped == "length":
                    why_not.append(f"{worker.label} {model}'s answer was cut off (too long)")
                    move = "model"
                    break
                try:
                    return parse_json(reply), str((payload or {}).get("model") or model), why_not
                except ValueError:
                    why_not.append(f"{worker.label} {model}'s answer was not the expected JSON")
                    move = "model"
                    break
            why, wait, rest, move = refusal(status, payload, headers, worker, model)
            if rest:
                llm._RESTING[f"{worker.name}|{model}"] = (time.time() + rest, why)
            if move != "retry" or attempt >= retries or wait is None:
                why_not.append(why)
                break
            logger.info("%s busy (%s) - asking again in %.0f s", worker.label, why, wait * (attempt + 1))
            await asyncio.sleep(wait * (attempt + 1))
        if move == "worker":
            break
    raise llm.AIError("; ".join(why_not))


# --------------------------------------------------------------------------- #
# any worker
# --------------------------------------------------------------------------- #

async def ask(worker: Worker, *, system: str, text: str, schema: dict[str, Any], documents: list[llm.Document] | None,
              config: Any, gemini_post: llm.Post, post: Post = post_json) -> llm.Answer:
    """One worker's answer, whoever it is. Documents go only to one that reads PDFs; the others
    are given their text inside ``text``."""
    api_key = key(worker)
    if not api_key:
        raise llm.AIError(f"{worker.label}: no {worker.key_env} in .env")
    if worker.name in GEMINIS:
        return await llm.ask_json(system=system, text=text, schema=schema, documents=documents or [], provider="gemini",
                                  claude_model=config.claude_model, effort=config.report_effort,
                                  max_tokens=config.report_max_tokens, timeout=config.timeout_seconds,
                                  gemini_models=worker.models, gemini_max_tokens=worker.max_output_tokens,
                                  gemini_timeout=config.timeout_seconds, post=gemini_post,
                                  gemini_retries=config.gemini_retries)
    if worker.name == "claude":
        model = worker.models[0]
        data, usage = await llm.ask_claude(key=api_key, system=system, text=text, schema=schema, documents=documents or [],
                                           model=model, effort=config.report_effort, max_tokens=worker.max_output_tokens,
                                           timeout=config.timeout_seconds)
        return llm.Answer(data=data, by="claude", model=model, usage=usage, cost_usd=llm.cost(model, usage))
    data, model, why_not = await ask_openai(worker, api_key=api_key, system=system, text=text, schema=schema,
                                            timeout=config.timeout_seconds, post=post, retries=config.gemini_retries)
    return llm.Answer(data=data, by=worker.name, model=model,
                      note=f"Written by {model} because {'; '.join(why_not)}." if why_not else None)


__all__ = ["MAX_WAIT", "Post", "Worker", "ask", "ask_openai", "available", "every", "free_models", "key", "models_for",
           "parse_json", "post_json", "refusal"]
