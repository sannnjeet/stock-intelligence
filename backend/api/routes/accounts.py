"""Accounts: who is signed in, and the master account's list of accounts.

``/api/me`` is for everyone. ``/api/admin/...`` is the master account's
alone and shows how many people have accounts, when each joined and last
signed in, and how many Hot Stocks each has - never which stocks. There is no
email, so the master account resetting a password is the only way back into
a forgotten account.
"""

from __future__ import annotations

import asyncio
import html
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from backend.alerts.telegram_bot import TelegramApi, TelegramError, bot_token
from backend.api import auth
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user, master_only
from backend.database.repositories.telegram import PREFERENCES, TelegramRepository
from backend.database.repositories.users import UserRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.utils.timeutils import now_utc, to_db

router = APIRouter()


def _check_new_password(password: str) -> None:
    minimum = get_state().settings.accounts.min_password_length
    if len(password) < minimum:
        raise HTTPException(400, f"use a password of at least {minimum} characters")
    if len(password) > 128:
        raise HTTPException(400, "use a password of at most 128 characters")


@router.get("/me", summary="The signed-in account")
def me(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    config = get_state().settings.accounts
    return {
        **user.to_dict(),
        # The PC running the dashboard is signed in as the owner, and has
        # nothing to sign out of.
        "can_sign_out": not user.local,
        "can_change_password": not user.is_admin,
        "signup_open": bool(config.allow_signup),
    }


@router.post("/me/password", summary="Change your own password")
async def change_my_password(
    payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)
) -> dict[str, Any]:
    if user.is_admin:
        raise HTTPException(
            400, "the master password is changed on the server with: run.py --set-password"
        )
    current = str(payload.get("current") or "")
    new = str(payload.get("new") or "")
    users = UserRepository(get_state().db)
    row = users.get(user.id)
    ok = await asyncio.to_thread(auth.verify_or_waste_time, current, row["password_hash"] if row else None)
    if not ok:
        raise HTTPException(403, "your current password is not right")
    _check_new_password(new)
    users.set_password(user.id, await asyncio.to_thread(auth.hash_password, new))
    return {"changed": True, "note": "signed out everywhere else; sign in again with the new password"}


@router.get("/admin/users", summary="Every account (master account only)")
def list_users(user: CurrentUser = Depends(master_only)) -> dict[str, Any]:
    state = get_state()
    users = UserRepository(state.db)
    config = state.settings.accounts
    return {
        "summary": users.summary(),
        "limit": config.max_users,
        "signup_open": bool(config.allow_signup),
        "users": [UserRepository.view(row) for row in users.accounts()],
    }


def _other_account(user_id: int) -> dict[str, Any]:
    row = UserRepository(get_state().db).get(user_id)
    if row is None:
        raise HTTPException(404, f"no account with id {user_id}")
    if row["is_admin"]:
        raise HTTPException(400, "the master account is managed on the server, not here")
    return row


@router.post("/admin/users/{user_id}/password", summary="Set a new password for an account")
async def reset_password(
    user_id: int, payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(master_only)
) -> dict[str, Any]:
    row = _other_account(user_id)
    password = str(payload.get("password") or "")
    _check_new_password(password)
    UserRepository(get_state().db).set_password(
        user_id, await asyncio.to_thread(auth.hash_password, password)
    )
    return {
        "reset": True,
        "username": row["username"],
        "note": "they are signed out everywhere; give them the new password",
    }


@router.post("/admin/users/{user_id}/block", summary="Block or unblock an account")
def block_account(
    user_id: int, payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(master_only)
) -> dict[str, Any]:
    row = _other_account(user_id)
    blocked = bool(payload.get("blocked", True))
    UserRepository(get_state().db).set_blocked(user_id, blocked)
    return {"username": row["username"], "blocked": blocked}


# --------------------------------------------------------------------------- #
# personal Telegram alerts
# --------------------------------------------------------------------------- #

#: The alert service polls about every 25 seconds; silence longer than this
#: means it is not running on this copy (a PC, or the token was revoked).
SERVICE_SILENT_SECONDS = 180


async def _bot_name(repo: TelegramRepository, token: str) -> str | None:
    name = await asyncio.to_thread(repo.bot_username)
    if name:
        return name
    try:
        me = await TelegramApi(token).get_me()
    except TelegramError:
        return None
    name = me.get("username")
    if name:
        await asyncio.to_thread(repo.set_bot_username, name)
    return name


def _telegram_view(user: CurrentUser) -> dict[str, Any]:
    state = get_state()
    repo = TelegramRepository(state.db)
    service = repo.service_state()
    polled = service.get("last_poll_at")
    running = bool(polled and (now_utc() - polled).total_seconds() < SERVICE_SILENT_SECONDS)
    return {
        "link": TelegramRepository.view(repo.link_for(user.id)),
        "hot_stocks": WatchlistRepository(state.db, user_id=user.id).stats().get("active", 0),
        "sent": repo.sent_count(user.id),
        "service_running": running,
        "service_error": service.get("last_error") if not running else None,
    }


@router.get("/me/telegram", summary="Your Telegram alerts")
async def my_telegram(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    state = get_state()
    config = state.settings.telegram_alerts
    token = bot_token()
    available = bool(config.enabled and token)
    view = await asyncio.to_thread(_telegram_view, user)
    return {
        "available": available,
        "bot_username": await _bot_name(TelegramRepository(state.db), token) if available else None,
        "link_minutes": config.link_code_minutes,
        **view,
    }


def _require_available() -> str:
    token = bot_token()
    if not (get_state().settings.telegram_alerts.enabled and token):
        raise HTTPException(409, "Telegram alerts are not set up on this dashboard")
    return token


@router.post("/me/telegram/connect", summary="A one-time link that connects your Telegram")
async def connect_telegram(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    token = _require_available()
    state = get_state()
    repo = TelegramRepository(state.db)
    bot = await _bot_name(repo, token)
    if not bot:
        raise HTTPException(502, "Telegram could not be reached - try again in a minute")
    code, expires = await asyncio.to_thread(
        repo.new_code, user.id, minutes=state.settings.telegram_alerts.link_code_minutes
    )
    return {"url": f"https://t.me/{bot}?start={code}", "expires_at": to_db(expires), "bot_username": bot}


@router.post("/me/telegram/preferences", summary="What you want to be told about")
def telegram_preferences(
    payload: dict[str, Any] = Body(...), user: CurrentUser = Depends(current_user)
) -> dict[str, Any]:
    repo = TelegramRepository(get_state().db)
    if repo.link_for(user.id) is None:
        raise HTTPException(404, "Telegram is not connected for this account")
    wanted = {key: bool(value) for key, value in payload.items() if key in (*PREFERENCES, "paused")}
    repo.set_preferences(user.id, **wanted)
    if wanted.get("paused") is False:
        repo.record_delivery(user.id, error=None)
    return {"link": TelegramRepository.view(repo.link_for(user.id))}


@router.post("/me/telegram/test", summary="Send yourself a test message")
async def telegram_test(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    token = _require_available()
    repo = TelegramRepository(get_state().db)
    link = await asyncio.to_thread(repo.link_for, user.id)
    if link is None:
        raise HTTPException(404, "Telegram is not connected for this account")
    try:
        await TelegramApi(token).send_message(
            link["chat_id"],
            f"✅ Test message for <b>{html.escape(user.username)}</b>. Alerts for your Hot Stocks "
            "will arrive in this chat.",
        )
    except TelegramError as exc:
        raise HTTPException(502, f"Telegram did not accept it: {exc.description}") from None
    return {"sent": True}


@router.delete("/me/telegram", summary="Disconnect your Telegram")
def disconnect_telegram(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    return {"disconnected": TelegramRepository(get_state().db).unlink(user.id)}


__all__ = ["router"]
