"""Accounts: who is signed in, and the master account's list of accounts.

``/api/me`` is for everyone. ``/api/admin/...`` is the master account's
alone and shows how many people have accounts, when each joined and last
signed in, and how many Hot Stocks each has - never which stocks. There is no
email, so the master account resetting a password is the only way back into
a forgotten account.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from backend.api import auth
from backend.api.state import get_state
from backend.api.users import CurrentUser, current_user, master_only
from backend.database.repositories.users import UserRepository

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


__all__ = ["router"]
