"""A small Telegram Bot API client for personal alerts.

The bot token is part of every request URL, so nothing here ever logs a URL,
a request or an exception that could carry one: errors are reduced to the
method name, the HTTP status and Telegram's own description.

The token and the owner's chat are read from ``.env`` each time (as the help
assistant reads its key), so adding or changing them needs no restart.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from backend.config import paths

API_BASE = "https://api.telegram.org"


def env_value(name: str) -> str | None:
    """A value from ``.env`` (read now) or the environment."""
    value = ""
    env_file = paths.PROJECT_ROOT / ".env"
    if env_file.exists():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get(name) or ""
    value = (value or os.environ.get(name) or "").strip().strip('"').strip("'")
    return value or None


def bot_token() -> str | None:
    return env_value("TELEGRAM_BOT_TOKEN")


def owner_chat() -> str | None:
    return env_value("TELEGRAM_CHAT_ID")


class TelegramError(Exception):
    """A Bot API call that did not succeed. Never carries the token."""

    def __init__(self, method: str, status: int | None, description: str) -> None:
        super().__init__(f"telegram {method}: {status or 'no answer'} {description}".strip())
        self.method = method
        self.status = status
        self.description = description

    @property
    def chat_gone(self) -> bool:
        """The person blocked the bot, left the group, or the chat no longer exists."""
        text = self.description.lower()
        return self.status == 403 or (
            self.status == 400 and ("chat not found" in text or "user is deactivated" in text)
        )

    @property
    def bad_token(self) -> bool:
        return self.status in (401, 404)


class TelegramApi:
    """``getMe``, ``getUpdates`` and ``sendMessage`` - all that alerts need."""

    def __init__(
        self,
        token: str,
        *,
        base: str = API_BASE,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token
        self._base = base.rstrip("/")
        self._transport = transport

    async def call(self, method: str, *, http_timeout: float = 20, **params: Any) -> Any:
        url = f"{self._base}/bot{self._token}/{method}"
        try:
            async with httpx.AsyncClient(timeout=http_timeout, transport=self._transport) as client:
                response = await client.post(url, json=params)
        except httpx.TimeoutException:
            raise TelegramError(method, None, "timed out") from None
        except httpx.HTTPError as exc:
            # The exception's text can include the URL, and so the token.
            raise TelegramError(method, None, f"could not reach Telegram ({type(exc).__name__})") from None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400 or not payload.get("ok"):
            raise TelegramError(
                method, response.status_code, str(payload.get("description") or "request refused")
            )
        return payload.get("result")

    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe")

    async def get_updates(self, *, offset: int | None, timeout: int = 0) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        # ``timeout`` is Telegram's long-poll wait; the HTTP request must outlast it.
        return await self.call("getUpdates", http_timeout=timeout + 15, **params) or []

    async def send_message(self, chat_id: str | int, text: str) -> dict[str, Any]:
        return await self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text[:4096],
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


__all__ = ["TelegramApi", "TelegramError", "bot_token", "env_value", "owner_chat"]
