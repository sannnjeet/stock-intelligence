"""A small client for a local Ollama server.

Two endpoints of Ollama's HTTP API are used:

* ``GET  /api/tags`` - which models are pulled, so "is it usable?" has an
  honest answer before anything is sent;
* ``POST /api/chat`` - one non-streaming exchange with ``format: "json"`` and
  temperature 0, so the same question gets the same answer and the reply is
  parseable.

Nothing here decides anything. The caller validates every reply against
deterministic guards before a single stored value changes. A server that is
down, slow or missing the model raises :class:`LocalAiUnavailable`, and the
core system carries on without it - spec section 25 and the checklist both
require the system to work with no model at all.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

#: Loopback hosts. Anything else means article text leaves this machine,
#: which the status reports rather than hides.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


class LocalAiUnavailable(RuntimeError):
    """The local model could not be reached or did not answer."""


@dataclass(slots=True)
class ChatResult:
    """One reply: the raw text, and its JSON if it parsed."""

    text: str
    parsed: dict[str, Any] | None
    model: str
    duration_ms: int


class OllamaClient:
    """Talks to Ollama. Synchronous: callers run it off the event loop."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._transport = transport

    @classmethod
    def from_settings(cls, settings) -> "OllamaClient":
        cfg = settings.local_ai
        return cls(cfg.base_url, cfg.model, timeout=cfg.timeout_seconds)

    @property
    def is_local(self) -> bool:
        return (urlparse(self.base_url).hostname or "") in _LOCAL_HOSTS

    def _client(self, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout or self.timeout,
            transport=self._transport,
        )

    # ---------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        """Reachable? Model pulled? Never raises."""
        out: dict[str, Any] = {
            "base_url": self.base_url,
            "model": self.model,
            "local": self.is_local,
            "reachable": False,
            "model_available": False,
            "models": [],
            "error": None,
        }
        try:
            with self._client(timeout=min(self.timeout, 5.0)) as client:
                response = client.get("/api/tags")
                response.raise_for_status()
                models = [m.get("name") or m.get("model") for m in response.json().get("models", [])]
        except (httpx.HTTPError, ValueError) as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
            return out
        out["reachable"] = True
        out["models"] = [m for m in models if m]
        out["model_available"] = self._model_listed(out["models"])
        if not out["model_available"]:
            out["error"] = (
                f"model {self.model!r} is not pulled on this server; "
                f"run: ollama pull {self.model}"
            )
        return out

    def _model_listed(self, models: list[str]) -> bool:
        # "llama3.1" in config matches "llama3.1:latest" on the server.
        wanted = {self.model, f"{self.model}:latest"}
        return any(name in wanted for name in models)

    # ------------------------------------------------------------------ chat

    def chat_json(self, system: str, user: str, *, max_tokens: int = 400) -> ChatResult:
        """One question, one JSON answer. Raises :class:`LocalAiUnavailable`."""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": "json",
            # Deterministic as far as the server allows: the same question
            # should get the same answer on a re-run.
            "options": {"temperature": 0, "seed": 7, "num_predict": max_tokens},
        }
        started = time.perf_counter()
        try:
            with self._client() as client:
                response = client.post("/api/chat", json=payload)
                response.raise_for_status()
                body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LocalAiUnavailable(f"{type(exc).__name__}: {exc}") from exc

        text = ((body.get("message") or {}).get("content") or "").strip()
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = None
        return ChatResult(
            text=text,
            parsed=parsed if isinstance(parsed, dict) else None,
            model=body.get("model") or self.model,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )


__all__ = ["ChatResult", "LocalAiUnavailable", "OllamaClient"]
