"""FastAPI application factory.

The dashboard is plain HTML/JS served directly by FastAPI, so ``python run.py``
is the only command needed. If a React/Vite frontend is added later, this is
where the prebuilt bundle gets mounted - the single-command run still works.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.api.routes import api_router
from backend.api.state import AppState, get_state, has_state, set_state
from backend.config import paths
from backend.utils.logging_setup import get_logger

_LOGIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in - Stock Market Intelligence</title>
<style>
  :root { --bg:#f5f6f8; --panel:#fff; --text:#1c2230; --muted:#5f6878; --border:#d9dde5;
          --accent:#2f6fed; --warn:#b3261e; color-scheme: light dark; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#10131a; --panel:#181c25; --text:#e6e9ef; --muted:#98a0b0;
            --border:#2a3040; --accent:#6b9bff; --warn:#ff8a80; }
  }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         padding:16px; background:var(--bg); color:var(--text);
         font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .card { width:100%; max-width:380px; background:var(--panel); border:1px solid var(--border);
          border-radius:12px; padding:24px; }
  h1 { font-size:20px; margin:0 0 4px; }
  p { color:var(--muted); margin:0 0 16px; font-size:14px; }
  label { display:block; font-size:14px; margin-bottom:6px; }
  input { width:100%; padding:12px; font-size:16px; border-radius:8px;
          border:1px solid var(--border); background:var(--bg); color:var(--text); }
  button { margin-top:14px; width:100%; padding:12px; font-size:16px; border:0;
           border-radius:8px; background:var(--accent); color:#fff; cursor:pointer; }
  .error { color:var(--warn); font-size:14px; margin:12px 0 0; }
  code { font-size:13px; background:var(--bg); padding:2px 6px; border-radius:4px; }
</style>
</head>
<body>
<main class="card">
  <h1>Stock Market Intelligence</h1>
  {body}
</main>
</body>
</html>"""

_LOGIN_FORM = """<p>Sign in to open the dashboard from this device.</p>
<form method="post" action="/login">
  <input type="hidden" name="next" value="{next}">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" autofocus required>
  <button type="submit">Sign in</button>
</form>
{error}"""

_NOT_SET_UP = """<p>Opening the dashboard from another device needs a password, and none has
been set yet.</p>
<p>On the PC that runs the dashboard, open a terminal in the project folder and run
<code>.venv\\Scripts\\python.exe run.py --set-password</code>, then reload this page.</p>"""


def _safe_next(value: str | None) -> str:
    """Only a path on this site, so the login cannot redirect elsewhere."""
    value = (value or "/").strip()
    if not value.startswith("/") or value.startswith("//") or "\\\\" in value:
        return "/"
    return value


def _login_html(*, next_path: str = "/", error: str = "", configured: bool = True) -> str:
    import html

    if not configured:
        body = _NOT_SET_UP
    else:
        body = _LOGIN_FORM.format(
            next=html.escape(next_path, quote=True),
            error=f'<p class="error">{html.escape(error)}</p>' if error else "",
        )
    return _LOGIN_PAGE.replace("{body}", body)

logger = get_logger(__name__)


def _log_startup_result(task: "asyncio.Task") -> None:
    """Report a background startup job's outcome instead of swallowing it."""
    if task.cancelled():
        logger.info("startup jobs cancelled during shutdown")
        return
    error = task.exception()
    if error is not None:
        logger.error("startup jobs failed: %r", error)
    else:
        logger.info("startup jobs finished")


def build_app(state: AppState | None = None) -> FastAPI:
    """Create the application.

    ``state`` is supplied by ``run.py``, which has already opened the database
    and started the scheduler. When it is ``None`` the app bootstraps its own
    state on startup, which is what the test client and ``uvicorn`` reload mode
    need.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        own_state = state is None
        if own_state:
            from backend.api.bootstrap import bootstrap

            set_state(bootstrap())
        elif not has_state():
            set_state(state)

        current = get_state()
        startup_task = None
        started_scheduler = False
        if current.scheduler is not None and not current.scheduler.running:
            current.scheduler.start()
            started_scheduler = True
            # Startup jobs fetch from the network, so they only run when the
            # caller asked for it. Building the app must never collect as a
            # side effect.
            #
            # They also run as a background task rather than being awaited:
            # the catch-up fetches every source and clusters the results, which
            # takes a while, and the dashboard must be usable immediately
            # instead of hanging until collection finishes.
            if current.run_startup_jobs:
                startup_task = asyncio.create_task(
                    current.scheduler.run_startup_jobs()
                )
                # Keep a reference so the task is not garbage collected, and
                # surface any failure instead of losing it.
                current.startup_task = startup_task
                startup_task.add_done_callback(_log_startup_result)

        yield

        if startup_task is not None and not startup_task.done():
            startup_task.cancel()

        # Stopped here, while the event loop is still running. Left to the
        # caller, it was stopped after the loop had closed, which raised
        # "Event loop is closed".
        if started_scheduler and current.scheduler is not None:
            current.scheduler.shutdown()

        if own_state:
            from backend.database.connection import close_database

            if current.scheduler is not None:
                current.scheduler.shutdown()
            close_database()
            set_state(None)

    app = FastAPI(
        title="Indian Stock Market Intelligence",
        description=(
            "Local, free-first Indian stock-market news and live-market "
            "intelligence system. All timestamps are IST."
        ),
        version="0.1.0-phase1",
        lifespan=lifespan,
    )

    app.include_router(api_router)

    from backend.api import auth

    auth_store = auth.AuthStore()
    limiter = auth.LoginLimiter()
    open_paths = {"/login", "/logout", "/favicon.ico", "/healthz"}
    from backend.config.settings import get_settings

    login_everywhere = (state.settings if state else get_settings()).app.require_login_on_this_machine

    @app.middleware("http")
    async def require_login_from_other_devices(request, call_next):
        # On this PC nothing changes. From any other device - or through a
        # tunnel, which looks local but carries forwarding headers - every
        # page and API call needs a signed-in session.
        path = request.url.path
        local = auth.is_local_request(request.client.host if request.client else None, request.headers)
        if login_everywhere:
            # A server published through a tunnel: nobody is "at this machine".
            local = False
        request.state.local = local
        if local or path in open_paths:
            return await call_next(request)
        settings = auth_store.load()
        if auth.session_valid(settings, request.cookies.get(auth.COOKIE_NAME)):
            return await call_next(request)
        if path.startswith("/api/") or path in ("/docs", "/redoc", "/openapi.json"):
            return JSONResponse(
                {"detail": "sign in required: open the dashboard in a browser and log in"},
                status_code=401,
            )
        from urllib.parse import quote

        return RedirectResponse(f"/login?next={quote(path)}", status_code=303)

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request, next: str = "/") -> Any:
        settings = auth_store.load()
        return HTMLResponse(
            _login_html(next_path=_safe_next(next), configured=settings.configured),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/login", include_in_schema=False)
    async def login_submit(request: Request) -> Any:
        from urllib.parse import parse_qs

        settings = auth_store.load()
        if not settings.configured:
            return HTMLResponse(_login_html(configured=False), status_code=403)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        password = (form.get("password") or [""])[0]
        next_path = _safe_next((form.get("next") or ["/"])[0])
        who = auth.client_key(request.client.host if request.client else None, request.headers)

        wait = limiter.blocked_for(who)
        if wait:
            return HTMLResponse(
                _login_html(
                    next_path=next_path,
                    error=f"Too many wrong passwords. Try again in {wait // 60 + 1} minute(s).",
                ),
                status_code=429,
                headers={"Retry-After": str(wait)},
            )
        # PBKDF2 is deliberately slow; kept off the event loop.
        ok = await asyncio.to_thread(auth.verify_password, password, settings.password_hash)
        if not ok:
            limiter.failed(who)
            logger.warning("dashboard: failed sign-in from %s", who)
            return HTMLResponse(
                _login_html(next_path=next_path, error="That password is not right."),
                status_code=401,
            )
        limiter.succeeded(who)
        logger.info("dashboard: signed in from %s", who)
        response = RedirectResponse(next_path, status_code=303)
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(
            auth.COOKIE_NAME,
            auth.issue_session(settings),
            max_age=auth.SESSION_DAYS * 86400,
            httponly=True,
            samesite="lax",
            secure=secure,
        )
        return response

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> Any:
        # "Is it up?" for the auto-updater. Says nothing else, so it needs no login.
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    @app.get("/logout", include_in_schema=False)
    def logout() -> Any:
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(auth.COOKIE_NAME)
        return response

    @app.middleware("http")
    async def revalidate_dashboard_files(request, call_next):
        # Without this, a browser may keep running the previous version's
        # app.js after an upgrade. "no-cache" is "check first", not "never
        # cache": an unchanged file still comes back as a cheap 304.
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    static_dir = paths.STATIC_DIR
    index_file = static_dir / "index.html"

    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> Any:
        if index_file.exists():
            return FileResponse(index_file)
        return JSONResponse(
            {
                "message": "Dashboard files are missing from frontend/static.",
                "api": "/api/health",
                "docs": "/docs",
            },
            status_code=500,
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Any:
        icon = static_dir / "favicon.ico"
        if icon.exists():
            return FileResponse(icon)
        # 204 must carry no body, so this cannot be a JSONResponse.
        return Response(status_code=204)

    return app


__all__ = ["build_app"]
