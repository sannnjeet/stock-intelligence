"""Who is asking: the signed-in account behind a request.

The login middleware in ``backend.api.app`` puts a :class:`CurrentUser` on
every request it lets through. Routes that are personal - Hot Stocks, the
Pre-Market report's Hot Stocks block, the "watched" marks - take it with
``Depends(current_user)``; the master account's own pages take
``Depends(master_only)``.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: int
    username: str
    is_admin: bool
    #: At the PC running the dashboard, where nobody signs in.
    local: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "username": self.username,
            "is_admin": self.is_admin,
            "local": self.local,
        }


def current_user(request: Request) -> CurrentUser:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "sign in required: open the dashboard in a browser and log in")
    return user


def master_only(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(403, "only the master account can see this")
    return user


__all__ = ["CurrentUser", "current_user", "master_only"]
