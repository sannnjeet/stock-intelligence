"""FastAPI application factory.

The dashboard is plain HTML/JS served directly by FastAPI, so ``python run.py``
is the only command needed. If a React/Vite frontend is added later, this is
where the prebuilt bundle gets mounted - the single-command run still works.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.api.routes import api_router
from backend.api.state import AppState, get_state, has_state, set_state
from backend.config import paths
from backend.utils.logging_setup import get_logger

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

        # Personal Telegram alerts: a long-polling loop, not a scheduled job,
        # so reading the bot every few seconds does not fill the job log. Only
        # where the scheduler really runs (the server) - a PC with collection
        # switched off must not read the same bot too.
        # Price alerts check live prices on their own loop, on the server too.
        alerts_task = prices_task = ticks_task = None
        if current.run_startup_jobs and current.scheduler is not None and current.scheduler.running:
            from backend.alerts.personal import PersonalAlerts
            from backend.alerts.prices import PriceAlerts

            alerts_task = asyncio.create_task(
                PersonalAlerts(current.db, current.settings).run_forever()
            )
            prices_task = asyncio.create_task(
                PriceAlerts(current.db, current.settings, calendar=current.calendar).run_forever()
            )
            # Second-by-second option prices from Upstox's live feed, kept from today on.
            if current.settings.tick_recorder.enabled:
                from backend.market_data.tick_recorder import Recorder

                ticks_task = asyncio.create_task(
                    Recorder(current.settings.tick_recorder, calendar=current.calendar).run_forever()
                )

        yield

        for task in (alerts_task, prices_task, ticks_task):
            if task is not None:
                task.cancel()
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

    from backend.api import auth, login
    from backend.api.users import CurrentUser
    from backend.database.repositories.users import UserRepository

    auth_store = auth.AuthStore()
    limiter = auth.LoginLimiter()
    signup_limiter = auth.SignupLimiter()
    open_paths = {"/login", "/signup", "/logout", "/favicon.ico", "/healthz"}
    from backend.config.settings import get_settings

    login_everywhere = (state.settings if state else get_settings()).app.require_login_on_this_machine
    master_cache: dict[tuple[int, str], int] = {}

    def master_id() -> int:
        """The owner's account, created on first use. Cached per database."""
        current = get_state()
        name = current.settings.accounts.master_username
        key = (id(current.db), name.lower())
        if key not in master_cache:
            master_cache[key] = UserRepository(current.db).ensure_master(name)
        return master_cache[key]

    def signed_in_user(token: str | None) -> CurrentUser | None:
        settings = auth_store.load()
        users = UserRepository(get_state().db)
        found: dict[str, dict] = {}

        def key_for(user_id: int) -> str | None:
            row = users.get(user_id)
            if row is None or row["blocked"]:
                return None
            found["row"] = row
            return row["session_key"]

        user_id = auth.session_user_id(settings, token, key_for=key_for)
        if user_id is None:
            return None
        row = found["row"]
        return CurrentUser(id=user_id, username=row["username"], is_admin=bool(row["is_admin"]))

    @app.middleware("http")
    async def require_login_from_other_devices(request, call_next):
        # On this PC nothing changes: no login, and it acts as the owner. From
        # any other device - or through a tunnel, which looks local but
        # carries forwarding headers - every page and API call needs a
        # signed-in account.
        path = request.url.path
        local = auth.is_local_request(request.client.host if request.client else None, request.headers)
        if login_everywhere:
            # A server published through a tunnel: nobody is "at this machine".
            local = False
        request.state.local = local
        if path in open_paths or path.startswith("/static/img/"):
            return await call_next(request)
        if local:
            master = UserRepository(get_state().db).get(master_id())
            request.state.user = CurrentUser(
                id=int(master["id"]), username=master["username"], is_admin=True, local=True
            )
            return await call_next(request)
        user = signed_in_user(request.cookies.get(auth.COOKIE_NAME))
        if user is not None:
            request.state.user = user
            return await call_next(request)
        if path.startswith("/api/") or path in ("/docs", "/redoc", "/openapi.json"):
            return JSONResponse(
                {"detail": "sign in required: open the dashboard in a browser and log in"},
                status_code=401,
            )
        from urllib.parse import quote

        return RedirectResponse(f"/login?next={quote(path)}", status_code=303)

    def websocket_user(websocket) -> CurrentUser | None:
        """The same check as the login middleware (which sees HTTP only), for a WebSocket:
        the owner at this PC, else the signed-in account of the login cookie."""
        local = auth.is_local_request(websocket.client.host if websocket.client else None, websocket.headers)
        if login_everywhere:
            local = False
        if local:
            master = UserRepository(get_state().db).get(master_id())
            return CurrentUser(id=int(master["id"]), username=master["username"], is_admin=True, local=True)
        return signed_in_user(websocket.cookies.get(auth.COOKIE_NAME))

    app.state.websocket_user = websocket_user

    login.install(
        app,
        auth_store=auth_store,
        limiter=limiter,
        signup_limiter=signup_limiter,
        master_id=master_id,
    )

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> Any:
        # "Is it up?" for the auto-updater. Says nothing else, so it needs no login.
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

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
