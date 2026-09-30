"""The sign-in and create-account pages (``/login``, ``/signup``, ``/logout``).

Plain server-rendered forms, so they work before any of the dashboard's
JavaScript has loaded and with nothing but a browser.

Rules that hold whatever is typed:

* a username is letters and numbers, 3-20 characters, unique regardless of
  case, and never one of the reserved names (the owner's included);
* a wrong username and a wrong password get the same answer, in the same
  time, so a guesser cannot learn which names exist;
* failed sign-ins are limited per address, and so are new accounts, with a
  ceiling on how many accounts there can be at all;
* the page only ever redirects to a path on this site.
"""

from __future__ import annotations

import asyncio
import html
from typing import Any, Callable
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from backend.api import auth
from backend.api.state import get_state
from backend.database.repositories.users import (
    RESERVED_NAMES,
    UserRepository,
    username_key,
    valid_username,
)
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>{title} - Stock Market Intelligence</title>
<link rel="icon" type="image/svg+xml" href="/static/img/logo.svg">
<style>
  :root { --bg:#060a13; --panel:#0f1626; --panel-2:#131c30; --text:#e6edf7; --muted:#8593aa;
          --border:#1d2940; --accent:#22d3ee; --accent-2:#8b5cf6; --bad:#f0455a; --ok:#16c784; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f3f6fb; --panel:#ffffff; --panel-2:#f1f4fa; --text:#0f172a; --muted:#5b6780;
            --border:#dde4ef; --accent:#0891b2; --accent-2:#7c3aed; --bad:#dc2626; --ok:#059669; }
  }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         padding:16px; color:var(--text); background:var(--bg);
         background-image: radial-gradient(circle at 15% 10%, rgba(34,211,238,.12), transparent 40%),
                           radial-gradient(circle at 85% 90%, rgba(139,92,246,.12), transparent 40%);
         font: 15px/1.5 "Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .card { width:100%; max-width:400px; background:var(--panel); border:1px solid var(--border);
          border-radius:18px; padding:28px 26px; box-shadow:0 20px 60px rgba(0,0,0,.35); }
  .brand { display:flex; align-items:center; gap:12px; margin-bottom:18px; }
  .mark { width:44px; height:44px; border-radius:13px; display:grid; place-items:center;
          background:linear-gradient(135deg, var(--accent), var(--accent-2));
          box-shadow:0 8px 24px rgba(34,211,238,.3); }
  .name { font-weight:800; font-size:16px; }
  .name span { background:linear-gradient(90deg, var(--accent), var(--accent-2));
               -webkit-background-clip:text; background-clip:text; color:transparent; }
  h1 { font-size:20px; margin:0 0 4px; }
  p { color:var(--muted); margin:0 0 16px; font-size:14px; }
  label { display:block; font-size:13px; font-weight:600; margin:12px 0 6px; }
  input { width:100%; padding:12px 13px; font-size:16px; border-radius:10px;
          border:1px solid var(--border); background:var(--panel-2); color:var(--text); }
  input:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(34,211,238,.18); }
  .rule { font-size:12px; color:var(--muted); margin-top:5px; }
  button { margin-top:18px; width:100%; padding:12px; font-size:15px; font-weight:700; border:0;
           border-radius:10px; color:#fff; cursor:pointer;
           background:linear-gradient(135deg, var(--accent), var(--accent-2)); }
  .error { color:var(--bad); font-size:14px; margin:14px 0 0; }
  .switch { margin:18px 0 0; font-size:14px; text-align:center; }
  .switch a { color:var(--accent); font-weight:600; text-decoration:none; }
  code { font-size:13px; background:var(--panel-2); padding:2px 6px; border-radius:4px; }
</style>
</head>
<body>
<main class="card">
  <div class="brand">
    <span class="mark" aria-hidden="true">
      <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 5.5C11.3 4.1 9.7 3.4 8.3 3.9 7.2 4.3 6.5 5.2 6.4 6.3 5 6.4 3.9 7.6 4 9c.05.6.3 1.1.6 1.5-1 .6-1.6 1.7-1.4 2.9.2 1.2 1.1 2.1 2.2 2.4-.1 1.3.6 2.5 1.8 3 1.2.5 2.6.2 3.5-.7.4.6.8 1 1.3 1.2"/>
        <path d="M12 5.5c.7-1.4 2.3-2.1 3.7-1.6 1.1.4 1.8 1.3 1.9 2.4 1.4.1 2.5 1.3 2.4 2.7-.05.6-.3 1.1-.6 1.5 1 .6 1.6 1.7 1.4 2.9-.2 1.2-1.1 2.1-2.2 2.4.1 1.3-.6 2.5-1.8 3-1.2.5-2.6.2-3.5-.7-.4.6-.8 1-1.3 1.2"/>
        <path d="M12 5.5v13.8M8.4 7.6c1.1 0 2 .8 2.1 1.9M15.6 7.6c-1.1 0-2 .8-2.1 1.9"/>
      </svg>
    </span>
    <div class="name">Stock Market <span>Intelligence</span></div>
  </div>
  {body}
</main>
</body>
</html>"""

_SIGN_IN = """<h1>Sign in</h1>
<p>Use your own username and password.</p>
<form method="post" action="/login">
  <input type="hidden" name="next" value="{next}">
  <label for="username">Username</label>
  <input id="username" name="username" value="{username}" autocomplete="username"
         autocapitalize="none" spellcheck="false" {focus_user} required>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" {focus_password} required>
  <button type="submit">Sign in</button>
</form>
{error}
{switch}"""

_SIGN_UP = """<h1>Create your account</h1>
<p>Your own Hot Stocks list, private to you. No email or phone number needed.</p>
<form method="post" action="/signup">
  <input type="hidden" name="next" value="{next}">
  <label for="username">Username</label>
  <input id="username" name="username" value="{username}" autocomplete="username"
         autocapitalize="none" spellcheck="false" pattern="[A-Za-z0-9]{{3,20}}" maxlength="20" autofocus required>
  <div class="rule">Letters and numbers only, 3&ndash;20 characters.</div>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="new-password" minlength="{min_length}" required>
  <div class="rule">At least {min_length} characters. There is no email, so keep it safe &mdash;
    only the owner of this dashboard can reset it.</div>
  <label for="confirm">Type the password again</label>
  <input id="confirm" name="confirm" type="password" autocomplete="new-password" minlength="{min_length}" required>
  <button type="submit">Create account</button>
</form>
{error}
<p class="switch">Already have an account? <a href="/login?next={next_q}">Sign in</a></p>"""

_NOT_SET_UP = """<h1>Not set up yet</h1>
<p>Opening the dashboard from another device needs the owner's password, and none has
been set yet.</p>
<p>On the PC that runs the dashboard, open a terminal in the project folder and run
<code>.venv\\Scripts\\python.exe run.py --set-password</code>, then reload this page.</p>"""


def safe_next(value: str | None) -> str:
    """Only a path on this site, so the login cannot redirect elsewhere."""
    value = (value or "/").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def _error(text: str) -> str:
    return f'<p class="error">{html.escape(text)}</p>' if text else ""


def _page(title: str, body: str) -> str:
    return _PAGE.replace("{title}", html.escape(title)).replace("{body}", body)


def sign_in_html(
    *, next_path: str = "/", error: str = "", username: str = "", configured: bool = True,
    signup_open: bool = False,
) -> str:
    if not configured:
        return _page("Sign in", _NOT_SET_UP)
    switch = (
        '<p class="switch">New here? '
        f'<a href="/signup?next={quote(next_path)}">Create an account</a></p>'
        if signup_open
        else ""
    )
    body = _SIGN_IN.format(
        next=html.escape(next_path, quote=True),
        username=html.escape(username, quote=True),
        focus_user="" if username else "autofocus",
        focus_password="autofocus" if username else "",
        error=_error(error),
        switch=switch,
    )
    return _page("Sign in", body)


def sign_up_html(
    *, next_path: str = "/", error: str = "", username: str = "", min_length: int = 8,
) -> str:
    body = _SIGN_UP.format(
        next=html.escape(next_path, quote=True),
        next_q=quote(next_path),
        username=html.escape(username, quote=True),
        min_length=int(min_length),
        error=_error(error),
    )
    return _page("Create account", body)


def _closed_html() -> str:
    return _page(
        "Create account",
        "<h1>Sign-ups are closed</h1><p>New accounts cannot be created right now. "
        'Ask the owner of this dashboard.</p><p class="switch"><a href="/login">Sign in</a></p>',
    )


def _form(body: bytes) -> dict[str, str]:
    parsed = parse_qs(body.decode("utf-8", "replace"))
    return {key: (values[0] if values else "") for key, values in parsed.items()}


def _set_session(response, request: Request, token: str) -> None:
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=secure,
    )


def install(
    app: FastAPI,
    *,
    auth_store: auth.AuthStore,
    limiter: auth.LoginLimiter,
    signup_limiter: auth.SignupLimiter,
    master_id: Callable[[], int],
) -> None:
    """Add the sign-in, create-account and sign-out routes."""

    def accounts_config():
        return get_state().settings.accounts

    def signup_open() -> bool:
        return bool(accounts_config().allow_signup)

    @app.get("/login", include_in_schema=False)
    def login_page(next: str = "/") -> Any:
        settings = auth_store.load()
        return HTMLResponse(
            sign_in_html(
                next_path=safe_next(next),
                configured=settings.configured,
                signup_open=signup_open(),
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/login", include_in_schema=False)
    async def login_submit(request: Request) -> Any:
        settings = auth_store.load()
        if not settings.configured:
            return HTMLResponse(sign_in_html(configured=False), status_code=403)
        form = _form(await request.body())
        username = form.get("username", "").strip()
        password = form.get("password", "")
        next_path = safe_next(form.get("next"))
        who = auth.client_key(request.client.host if request.client else None, request.headers)

        def page(error: str, status: int, **headers: str) -> HTMLResponse:
            return HTMLResponse(
                sign_in_html(
                    next_path=next_path, error=error, username=username, signup_open=signup_open()
                ),
                status_code=status,
                headers=headers or None,
            )

        wait = limiter.blocked_for(who)
        if wait:
            return page(
                f"Too many wrong passwords. Try again in {wait // 60 + 1} minute(s).",
                429,
                **{"Retry-After": str(wait)},
            )

        users = UserRepository(get_state().db)
        is_master = username_key(username) == username_key(accounts_config().master_username)
        row = None if is_master else users.by_username(username)
        stored = settings.password_hash if is_master else (row["password_hash"] if row else None)
        # PBKDF2 is deliberately slow; kept off the event loop.
        ok = await asyncio.to_thread(auth.verify_or_waste_time, password, stored)
        if not ok:
            limiter.failed(who)
            logger.warning("dashboard: failed sign-in from %s", who)
            return page("That username and password do not match.", 401)
        if row is not None and row["blocked"]:
            return page("This account has been blocked. Ask the owner of this dashboard.", 403)

        limiter.succeeded(who)
        user_id = master_id() if is_master else int(row["id"])
        account = users.get(user_id)
        users.record_login(user_id)
        logger.info("dashboard: %s signed in from %s", account["username"], who)
        response = RedirectResponse(next_path, status_code=303)
        _set_session(
            response,
            request,
            auth.issue_session(settings, user_id=user_id, user_key=account["session_key"]),
        )
        return response

    @app.get("/signup", include_in_schema=False)
    def signup_page(next: str = "/") -> Any:
        settings = auth_store.load()
        if not settings.configured:
            return HTMLResponse(sign_in_html(configured=False), status_code=403)
        if not signup_open():
            return HTMLResponse(_closed_html(), status_code=403)
        return HTMLResponse(
            sign_up_html(next_path=safe_next(next), min_length=accounts_config().min_password_length),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/signup", include_in_schema=False)
    async def signup_submit(request: Request) -> Any:
        settings = auth_store.load()
        if not settings.configured:
            return HTMLResponse(sign_in_html(configured=False), status_code=403)
        config = accounts_config()
        if not config.allow_signup:
            return HTMLResponse(_closed_html(), status_code=403)
        form = _form(await request.body())
        username = form.get("username", "").strip()
        password = form.get("password", "")
        confirm = form.get("confirm", "")
        next_path = safe_next(form.get("next"))
        who = auth.client_key(request.client.host if request.client else None, request.headers)

        def page(error: str, status: int) -> HTMLResponse:
            return HTMLResponse(
                sign_up_html(
                    next_path=next_path, error=error, username=username,
                    min_length=config.min_password_length,
                ),
                status_code=status,
            )

        wait = signup_limiter.blocked_for(who, config.signups_per_hour)
        if wait:
            return page(
                f"Too many new accounts from this connection. Try again in {wait // 60 + 1} minute(s).",
                429,
            )
        if not valid_username(username):
            return page("Use 3-20 letters and numbers only - no spaces or symbols.", 400)
        key = username_key(username)
        if key in RESERVED_NAMES or key == username_key(config.master_username):
            return page("That username is taken. Try another.", 409)
        if len(password) < config.min_password_length:
            return page(f"Use a password of at least {config.min_password_length} characters.", 400)
        if len(password) > 128:
            return page("Use a password of at most 128 characters.", 400)
        if password != confirm:
            return page("The two passwords are not the same.", 400)

        users = UserRepository(get_state().db)
        if users.by_username(username) is not None:
            return page("That username is taken. Try another.", 409)
        if users.total() >= config.max_users:
            return page("No new accounts can be created right now. Ask the owner of this dashboard.", 403)

        password_hash = await asyncio.to_thread(auth.hash_password, password)
        try:
            user_id = users.create(username=username, password_hash=password_hash)
        except Exception:
            # Two people choosing the same name at the same moment: the
            # unique index keeps one; the other is told the name is taken.
            return page("That username is taken. Try another.", 409)
        signup_limiter.created(who)
        users.record_login(user_id)
        account = users.get(user_id)
        logger.info("dashboard: new account %s from %s", username, who)
        response = RedirectResponse(next_path, status_code=303)
        _set_session(
            response,
            request,
            auth.issue_session(settings, user_id=user_id, user_key=account["session_key"]),
        )
        return response

    @app.get("/logout", include_in_schema=False)
    def logout() -> Any:
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(auth.COOKIE_NAME)
        return response


__all__ = ["install", "safe_next", "sign_in_html", "sign_up_html"]
