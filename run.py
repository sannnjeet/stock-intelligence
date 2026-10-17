#!/usr/bin/env python
"""Entry point.

    python run.py                 start the dashboard and the scheduler
    python run.py --collector     collection only, no dashboard
    python run.py --init-db       create/migrate the database and exit
    python run.py --check         validate config, calendar and sources, exit
    python run.py --once <job>    run one scheduled job immediately and exit
    python run.py --list-jobs     show configured jobs and their state
    python run.py --check-sources fetch every source once and report what works
    python run.py --collect       run one collection pass now and exit

The database is checkpointed and closed on exit so nothing collected is lost
when the machine is switched off.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import threading
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.api.bootstrap import bootstrap  # noqa: E402
from backend.api.state import set_state  # noqa: E402
from backend.config import paths  # noqa: E402
from backend.config.settings import get_settings, load_settings, set_settings  # noqa: E402
from backend.database.connection import close_database  # noqa: E402
from backend.utils.logging_setup import get_logger, setup_logging  # noqa: E402

logger = get_logger(__name__)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="run.py",
        description="Indian stock-market news and live-market intelligence system.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--host", help="dashboard bind address (default from config)")
    parser.add_argument("--port", type=int, help="dashboard port (default from config)")
    parser.add_argument("--config", help="path to an alternative config.yaml")
    parser.add_argument("--db", help="path to an alternative database file")
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="override the configured log level",
    )
    parser.add_argument(
        "--collector",
        action="store_true",
        help=(
            "collector-only mode: run the collection jobs without the dashboard, "
            "so this can live on an always-on device"
        ),
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help=(
            "stop the copy of the system running on this database (dashboard or "
            "collector): asks it to shut down cleanly, and force-stops it only if "
            "it has not stopped within --stop-wait seconds"
        ),
    )
    parser.add_argument(
        "--stop-wait", type=int, default=30, metavar="SECONDS",
        help="how long --stop waits for a clean shutdown before forcing (default 30)",
    )
    parser.add_argument(
        "--remote",
        action="store_true",
        help=(
            "also open the dashboard to your phone / other PCs on the network "
            "(they must sign in; set the password first with --set-password)"
        ),
    )
    parser.add_argument(
        "--set-password",
        action="store_true",
        help="set the password other devices use to sign in, then exit",
    )
    parser.add_argument("--no-browser", action="store_true", help="never open a browser")
    parser.add_argument("--open-browser", action="store_true", help="open the dashboard on start")
    parser.add_argument(
        "--init-db", action="store_true", help="create/migrate the database and exit"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate config, trading calendar and source registry, then exit",
    )
    parser.add_argument("--once", metavar="JOB", help="run one configured job now and exit")
    parser.add_argument("--list-jobs", action="store_true", help="list configured jobs and exit")
    parser.add_argument(
        "--check-sources",
        action="store_true",
        help=(
            "fetch every configured source once, report which work, and mark "
            "the working ones verified in the database"
        ),
    )
    parser.add_argument(
        "--collect",
        action="store_true",
        help="run one collection pass over the current pre-market window and exit",
    )
    parser.add_argument(
        "--source",
        metavar="NAME",
        action="append",
        help="limit --check-sources/--collect to this source (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output for --check")
    parser.add_argument(
        "--dhan-check",
        action="store_true",
        help="check the Dhan token in .env works: prints live NIFTY, SENSEX and India VIX",
    )
    parser.add_argument(
        "--upstox-check",
        action="store_true",
        help="check the Upstox analytics token in .env works: prints live NIFTY, SENSEX, VIX, crude oil and gold",
    )
    parser.add_argument(
        "--ticks-status",
        action="store_true",
        help="what the tick recorder has kept: days, contracts, seconds and size",
    )
    parser.add_argument(
        "--ticks-export",
        nargs=2,
        metavar=("UNDERLYING", "DAY"),
        help="a recorded day as CSV, e.g. --ticks-export NIFTY 2026-10-09 (to data/exports/)",
    )
    parser.add_argument(
        "--breeze-check",
        action="store_true",
        help="does ICICI Breeze serve 1-second option history, and how far back (needs ICICI_BREEZE_* in .env)",
    )
    parser.add_argument(
        "--breeze-backfill",
        nargs="*",
        metavar="DAY",
        help="download past option days at 1 second from ICICI Breeze now (config: backtest.breeze_seconds; "
             "or --breeze-backfill 2023-01-01 2023-12-31), newest first, until today's 4,500 requests are used",
    )
    parser.add_argument(
        "--breeze-status",
        action="store_true",
        help="how much 1-second option history from Breeze is kept, and today's Breeze requests",
    )
    parser.add_argument(
        "--breeze-export",
        metavar="DAY",
        help="a day's 1-second option prices from Breeze as CSV, e.g. --breeze-export 2023-10-19 (to data/exports/)",
    )
    parser.add_argument(
        "--gemini-check",
        action="store_true",
        help="which Gemini models the GEMINI_API_KEY in .env may use, and whether the analyst report's answer",
    )
    parser.add_argument(
        "--claude-check",
        action="store_true",
        help="check the ANTHROPIC_API_KEY in .env works: one small question to Claude, with what it cost",
    )
    parser.add_argument(
        "--ai-check",
        action="store_true",
        help="each AI the analyst report can use (Gemini, Gemini Flash-Lite, Groq, OpenRouter, Cohere): key set? does it "
             "answer? who writes what",
    )
    parser.add_argument(
        "--upstox-history",
        action="store_true",
        help=("store history from Upstox (free): index and ETF/stock candles, and the last week's option prices "
              "(what the daily job does when Dhan is not set up)"),
    )
    parser.add_argument(
        "--dhan-history",
        action="store_true",
        help=(
            "download index candles and past option prices from Dhan into "
            "data/market_history.db (resumes where it stopped)"
        ),
    )
    parser.add_argument(
        "--since", action="append", metavar="UNDERLYING=YYYY-MM-DD",
        help=(
            "with --dhan-history: where an underlying's option history starts "
            "(default NIFTY=2021-01-01, SENSEX=2023-01-01, CRUDEOIL=2022-01-01; repeatable)"
        ),
    )
    parser.add_argument(
        "--next-expiry-history",
        action="store_true",
        help=(
            "download the next expiry's option prices for the stored history's expiry days (for STBT on "
            "an expiry day): checks Dhan's answer first, resumes where it stopped"
        ),
    )
    parser.add_argument(
        "--next-week-history",
        action="store_true",
        help=(
            "download every stored day's next weekly option prices (NIFTY, SENSEX) - for a backtest leg in "
            "the next weekly expiry: from Dhan (its Data API plan; checked first, resumes), else from Upstox "
            "(free: the last week's days; the daily job keeps adding each day)"
        ),
    )
    parser.add_argument(
        "--etf-history", nargs="?", const="", metavar="SYMBOLS",
        help=(
            "download daily (from 2010) and 1-minute (last 5 years) candles from Dhan for the main NSE ETFs "
            "- or for the comma-separated symbols given (ETFs or stocks); resumes where it stopped"
        ),
    )
    parser.add_argument(
        "--stockmock-check", metavar="FILE",
        help=(
            "replay a StockMock export's legs (its Excel file) against the stored minutes under several "
            "readings of the rules - ATM spot, stop-loss level, Wait & Trade reference - and count how often "
            "each agrees with StockMock"
        ),
    )
    parser.add_argument(
        "--bars", nargs="+", metavar="ARG",
        help=(
            "show the stored option minutes: 'NIFTY' = per year, how many ATM minutes have a high or low "
            "beyond their open and close; 'NIFTY 2026-02-03 25800CE 09:15-09:45' = that strike's minutes "
            "(add MONTH for the monthly series)"
        ),
    )
    parser.add_argument(
        "--expiry-check", nargs="?", const="", metavar="UNDERLYING",
        help=(
            "compare the expiry dates the backtest estimates with the days the stored option history "
            "really rolled to the next expiry (all series, or one underlying: NIFTY, SENSEX, CRUDEOIL)"
        ),
    )
    parser.add_argument(
        "--bharatstock-check", nargs="?", const="RELIANCE", metavar="SYMBOL",
        help=(
            "check the BharatStock API key in .env works: prints one stock's ratios, latest yearly figures "
            "and shareholding (never the key)"
        ),
    )
    parser.add_argument(
        "--crude-futures",
        action="store_true",
        help=(
            "ask Dhan for MCX crude oil futures' 1-minute candles from 2022 (each way it might give them), "
            "print its answers, and download with the first way that works"
        ),
    )
    parser.add_argument(
        "--months", type=int, default=None,
        help="with --dhan-history: only this many months back, for every underlying",
    )
    parser.add_argument(
        "--keep-free-gb", type=float, default=2.0,
        help="with --dhan-history: stop when less than this is free on the history file's drive (default 2)",
    )
    return parser.parse_args(argv)


# --------------------------------------------------------------------------- #
# sub-commands
# --------------------------------------------------------------------------- #

def cmd_init_db(args: argparse.Namespace) -> int:
    from backend.database.connection import init_database
    from backend.database.migrations import current_version

    settings = get_settings()
    setup_logging(settings.logging, level_override=args.log_level)
    db = init_database(settings.database, path=args.db)
    print(f"database : {getattr(db, 'path', '?')}")
    print(f"schema   : version {current_version(db)}")
    print(f"tables   : {len(db.table_names())}")
    close_database()
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Validate everything that can be validated without network access."""
    settings = get_settings()
    setup_logging(settings.logging, level_override=args.log_level or "WARNING")

    from backend.market_calendar.trading_calendar import get_calendar
    from backend.market_calendar.windows import get_premarket_window
    from backend.scheduler.jobs import handler_state, registry_summary
    from backend.sources.registry import get_registry

    report: dict[str, object] = {"ok": True, "checks": {}}

    report["checks"]["config"] = {
        "ok": True,
        "file": str(args.config or "config/config.yaml"),
        "timezone": settings.app.timezone,
        "premarket_window": (
            f"{settings.market.premarket.collection_start} -> {settings.market.premarket.cutoff}"
        ),
        "movement_windows": [
            f"+{w.price_change_pct}% / {w.minutes}m" for w in settings.movement_alerts.windows
        ],
    }

    calendar = get_calendar(reload=True)
    validation = calendar.validate()
    report["checks"]["calendar"] = validation.to_dict()
    if not validation.ok:
        report["ok"] = False

    try:
        window = get_premarket_window(calendar=calendar)
        report["checks"]["premarket_window"] = window.to_dict()
    except Exception as exc:
        report["checks"]["premarket_window"] = {"ok": False, "error": str(exc)}
        report["ok"] = False

    registry = get_registry(reload=True)
    report["checks"]["sources"] = registry.summary()

    jobs: list[dict[str, object]] = []
    for job in settings.scheduler.jobs:
        state = handler_state(job.handler)
        jobs.append({"name": job.name, "handler": job.handler, "state": state})
        if state == "unknown":
            report["ok"] = False
    report["checks"]["jobs"] = {"jobs": jobs, "handlers": registry_summary()}

    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["ok"] else 1

    print()
    print("CONFIGURATION")
    print(f"  timezone            : {settings.app.timezone}")
    print(f"  pre-market window   : previous trading day "
          f"{settings.market.premarket.collection_start} -> "
          f"{settings.market.premarket.cutoff}")
    print(f"  movement triggers   : "
          f"{', '.join(f'+{w.price_change_pct}%/{w.minutes}m' for w in settings.movement_alerts.windows)}")
    print(f"  database            : {settings.database.resolved_path}")

    print()
    print("TRADING CALENDAR")
    print(f"  file                : {calendar.source_path}")
    print(f"  years loaded        : {', '.join(str(y) for y in sorted(calendar.years_loaded)) or 'none'}")
    for error in validation.errors:
        print(f"  ERROR   {error}")
    for warning in validation.warnings:
        print(f"  WARNING {warning}")
    if validation.ok and not validation.warnings:
        print("  ok")

    window_info = report["checks"].get("premarket_window", {})
    if isinstance(window_info, dict) and "description" in window_info:
        print()
        print("PRE-MARKET WINDOW (next session)")
        print(f"  {window_info['description']}")
        print(f"  trading date        : {window_info['trading_date']}")
        print(f"  previous trading day: {window_info['previous_trading_date']}")
        print(f"  duration            : {window_info['duration_hours']} hours")

    summary = registry.summary()
    print()
    print("SOURCES")
    print(f"  configured          : {summary['total']} ({summary['enabled']} enabled, "
          f"{summary['verified']} verified)")
    print(f"  by group            : "
          f"{', '.join(f'{k}={v}' for k, v in summary['by_group'].items() if v)}")
    print(f"  by backfill         : "
          f"{', '.join(f'{k}={v}' for k, v in summary['by_backfill'].items() if v)}")
    print(f"  adapters available  : {', '.join(summary['adapters_available']) or 'none yet'}")
    print(f"  adapters pending    : {', '.join(summary['adapters_pending']) or 'none'}")

    handlers = registry_summary()
    print()
    print("SCHEDULED JOBS")
    for job in jobs:
        marker = {"implemented": "ok     ", "pending": "pending", "unknown": "ERROR  "}[job["state"]]
        extra = ""
        if job["state"] == "pending":
            extra = f"  ({handlers['pending'].get(job['handler'], '')})"
        elif job["state"] == "unknown":
            extra = "  (handler does not exist - check config.yaml)"
        print(f"  {marker} {job['name']:<28} {job['handler']}{extra}")

    print()
    print("RESULT:", "OK" if report["ok"] else "PROBLEMS FOUND")
    print()
    return 0 if report["ok"] else 1


def cmd_list_jobs(args: argparse.Namespace) -> int:
    settings = get_settings()
    setup_logging(settings.logging, level_override="WARNING")
    from backend.scheduler.jobs import PENDING_HANDLERS, handler_state

    print(f"{'JOB':<28} {'HANDLER':<34} {'TRIGGER':<10} STATE")
    for job in settings.scheduler.jobs:
        state = handler_state(job.handler)
        if not job.enabled:
            state = "disabled"
        trigger = job.trigger
        if job.trigger == "cron":
            trigger = f"{job.hour or 0:02d}:{job.minute or 0:02d}"
        elif job.trigger == "interval":
            trigger = f"every {job.hours or 0}h{job.minutes or 0}m{job.seconds or 0}s"
        note = ""
        if state == "pending":
            note = f"  <- {PENDING_HANDLERS.get(job.handler, '')}"
        print(f"{job.name:<28} {job.handler:<34} {trigger:<10} {state}{note}")
    return 0


def cmd_check_sources(args: argparse.Namespace) -> int:
    """Fetch every source once and report what actually works.

    This is how the ``verified: false`` flags in ``config/sources.yaml`` get
    resolved: a source that fetches and parses is marked verified in the
    database, and one that does not is reported with its exact error instead of
    being quietly assumed to work.
    """
    settings = get_settings()
    state = bootstrap(
        settings=settings,
        db_path=args.db,
        start_scheduler=False,
        log_level=args.log_level or "WARNING",
    )

    from backend.collection.pipeline import CollectionPipeline
    from backend.database.repositories.sources import SourceRepository

    pipeline = CollectionPipeline(state.db, settings, registry=state.registry)
    source_repo = SourceRepository(state.db)

    names = args.source or [
        spec.name
        for spec in state.registry.specs(enabled_only=True)
        if state.registry.has_adapter(spec.adapter)
    ]
    pending = [
        spec for spec in state.registry.specs(enabled_only=True)
        if not state.registry.has_adapter(spec.adapter)
    ]

    if not names:
        print("No source has an implemented adapter yet.")
        close_database()
        return 1

    async def check_all():
        results = []
        for name in names:
            results.append((name, await pipeline.run_source(name)))
        return results

    try:
        results = asyncio.run(check_all())
    finally:
        pass

    rows = []
    working = 0
    for name, report in results:
        if report.ok:
            working += 1
            source_repo.set_verified(name, True)
        rows.append((name, report))

    if args.json:
        print(json.dumps(
            {
                "checked": len(rows),
                "working": working,
                "pending_adapter": [spec.name for spec in pending],
                "results": {name: report.to_dict() for name, report in rows},
            },
            indent=2,
        ))
    else:
        print()
        print(f"{'SOURCE':<32} {'OK':<4} {'HTTP':<6} {'ITEMS':<7} {'NEW':<6} {'UNDATED':<8} DETAIL")
        for name, report in rows:
            detail = ""
            if report.errors:
                detail = report.errors[0][:80]
            elif report.filtered_out:
                detail = f"{report.filtered_out} filtered as off-topic"
            print(
                f"{name:<32} {'yes' if report.ok else 'NO':<4} "
                f"{str(report.http_status or '-'):<6} {report.items:<7} "
                f"{report.new_items:<6} {report.undated:<8} {detail}"
            )
        print()
        print(f"{working} of {len(rows)} sources working; "
              f"{len(rows) - working} failed.")
        if pending:
            print(f"{len(pending)} source(s) still have no adapter: "
                  f"{', '.join(spec.name for spec in pending)}")
        print()

    close_database()
    return 0 if working else 1


def cmd_collect(args: argparse.Namespace) -> int:
    """Run one collection pass over the current pre-market window."""
    settings = get_settings()
    state = bootstrap(
        settings=settings,
        db_path=args.db,
        start_scheduler=False,
        log_level=args.log_level,
    )

    from backend.collection.pipeline import CollectionPipeline
    from backend.market_calendar.windows import get_premarket_window

    window = get_premarket_window(calendar=state.calendar)
    pipeline = CollectionPipeline(
        state.db, settings, registry=state.registry,
        concurrency=settings.collection.concurrency,
    )

    try:
        report = asyncio.run(
            pipeline.run(
                window.window,
                source_names=args.source,
                trading_date=window.trading_date,
            )
        )
    finally:
        pass

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
    else:
        print()
        print(window.describe())
        print()
        print("COLLECTION")
        print(f"  {report.summary()}")
        print()
        if report.coverage:
            print(report.coverage.block())
            print()

    close_database()
    return 0


def cmd_once(args: argparse.Namespace) -> int:
    settings = get_settings()
    state = bootstrap(
        settings=settings,
        collector_mode=args.collector,
        db_path=args.db,
        start_scheduler=True,
        log_level=args.log_level,
    )
    assert state.scheduler is not None
    try:
        result = asyncio.run(state.scheduler.run_now(args.once, ignore_gating=True))
    finally:
        close_database()
    if result is None:
        print(f"job {args.once!r} did not run - see the log above")
        return 1
    print(f"job {args.once!r}: {result.message or 'done'} ({result.items} items)")
    return 0


def _database_file(args: argparse.Namespace, settings) -> str:
    """The database this run would open, as a path the lock can sit beside."""
    return str(paths.resolve(args.db)) if args.db else str(settings.database.resolved_path)


def _already_running_message(database: str, port: int) -> str:
    return (
        "Another copy of the system is already running on this database "
        f"({database}).\n"
        "Only one copy may run at a time, or every source would be collected "
        "twice.\n"
        "  - If it is the dashboard, just open it in your browser "
        f"(usually http://127.0.0.1:{port}/).\n"
        "  - To restart it, stop the other copy first (Ctrl+C in its window), "
        "then run this again."
    )


def _port_problem(host: str, port: int) -> str | None:
    """Why ``host:port`` cannot be used, or ``None`` if it is free."""
    import socket

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            # Without this Windows lets a second socket share the port.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((host, port))
    except OSError:
        return (
            f"Port {port} on {host} is already in use by another program, so the "
            "dashboard cannot start there.\n"
            f"  - Run it on another port:  python run.py --port {port + 1}\n"
            "  - Or close the program using that port."
        )
    finally:
        probe.close()
    return None


def _process_command_line(pid: int) -> str | None:
    """The command line of process ``pid``, or ``None`` if it cannot be read."""
    import subprocess

    try:
        if os.name == "nt":
            result = subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True, text=True, timeout=20,
            )
        else:
            result = subprocess.run(
                ["ps", "-o", "command=", "-p", str(int(pid))],
                capture_output=True, text=True, timeout=10,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (result.stdout or "").strip()
    return text or None


def _pid_listening_on(port: int) -> int | None:
    """The process listening on ``port``, for a copy that left no .pid record."""
    import subprocess

    try:
        if os.name == "nt":
            output = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=20
            ).stdout
            for line in output.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].endswith(f":{port}"):
                    return int(parts[4])
        else:
            output = subprocess.run(
                ["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                capture_output=True, text=True, timeout=10,
            ).stdout.split()
            return int(output[0]) if output else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _is_run_py(command: str | None) -> bool:
    """Is this command line running a file called exactly ``run.py``?

    Matched on the file name of each argument, not as a substring, so
    ``old_run.py`` or ``run.pyc`` does not count.
    """
    import shlex

    if not command:
        return False
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        tokens = command.split()
    return any(Path(token.strip('"')).name.lower() == "run.py" for token in tokens)


def _force_stop(pid: int) -> None:
    """End ``pid`` and its child processes.

    On Windows the .venv python.exe is a launcher that starts the real
    interpreter as a child, so each run is two processes; /T ends both.
    """
    import subprocess

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30
        )
    else:
        import signal as _signal

        os.kill(pid, _signal.SIGKILL)


def cmd_stop(args: argparse.Namespace) -> int:
    """Stop the copy running on this database: cleanly, or by force if it must."""
    import time

    from backend.utils.instance_lock import InstanceLock

    settings = get_settings()
    database = _database_file(args, settings)
    lock = InstanceLock(database)

    if lock.probe():
        print("Not running: no copy of the system is using this database.")
        return 0

    info = lock.read_info() or {}
    pid = info.get("pid")
    what = info.get("mode", "copy")
    where = f" on port {info['port']}" if info.get("port") else ""
    since = f", started {info['started_at']} UTC" if info.get("started_at") else ""
    print(f"Stopping the running {what}{where} (process {pid or 'unknown'}{since})...", flush=True)

    lock.request_stop()
    wait = max(0, args.stop_wait)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if lock.probe():
            lock.stop_path.unlink(missing_ok=True)
            print("Stopped cleanly.")
            return 0
        time.sleep(0.5)

    # Still running: it may be in a long job, or started before --stop
    # existed and so not watching for the request.
    if pid is None:
        port = args.port or settings.app.port
        pid = _pid_listening_on(port)
        if pid is None:
            print(
                f"It did not stop within {wait} s and its process could not be found "
                "(it left no process record and nothing is listening on port "
                f"{port}). See README: Stopping it manually.",
                file=sys.stderr,
            )
            return 1
        print(f"Found it by its port ({port}): process {pid}.")

    command = _process_command_line(int(pid))
    if not _is_run_py(command):
        print(
            f"It did not stop within {wait} s, and process {pid} does not look like "
            f"run.py ({command or 'command line unreadable'}), so it was not "
            "force-stopped. See README: Stopping it manually.",
            file=sys.stderr,
        )
        return 1

    print(f"It did not stop within {wait} s; force-stopping process {pid}...")
    _force_stop(int(pid))
    for _ in range(20):
        if lock.probe():
            lock.stop_path.unlink(missing_ok=True)
            print("Stopped (forced). The database is safe; the next start catches up.")
            return 0
        time.sleep(0.5)
    print("It could not be stopped. See README: Stopping it manually.", file=sys.stderr)
    return 1


def _master_username(args: argparse.Namespace) -> str:
    try:
        return load_settings(args.config, use_env=True).accounts.master_username
    except Exception:  # noqa: BLE001 - a broken config must not block setting a password
        return "admin"


def cmd_set_password(args: argparse.Namespace) -> int:
    """Set the master account's password. Typed here, never echoed."""
    import getpass

    from backend.api.auth import MIN_PASSWORD_LENGTH, AuthStore

    master = _master_username(args)
    print(
        "Set the password of the master account - yours - for opening the dashboard "
        "from your phone or another PC.\n"
        f"You will sign in with the username '{master}' and this password.\n"
        f"Use at least {MIN_PASSWORD_LENGTH} characters; a longer phrase is better. "
        "Typing is hidden."
    )
    first = getpass.getpass("New password: ")
    if len(first) < MIN_PASSWORD_LENGTH:
        print(f"Too short: use at least {MIN_PASSWORD_LENGTH} characters. Nothing changed.", file=sys.stderr)
        return 2
    if getpass.getpass("Type it again: ") != first:
        print("The two entries differ. Nothing changed.", file=sys.stderr)
        return 2
    store = AuthStore()
    store.set_password(first)
    print(
        f"Password set (stored only as a salted hash in {store.path}).\n"
        f"Sign in with the username '{master}'.\n"
        "Every device of every account that was signed in has been signed out.\n"
        "Start with remote access:  python run.py --remote"
    )
    return 0


def _network_addresses() -> list[tuple[str, str]]:
    """This PC's addresses another device could use, with a plain label."""
    import ipaddress
    import socket

    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    try:
        # The address used for outgoing traffic. connect() on UDP sends nothing.
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("10.255.255.255", 1))
        found.add(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass

    tailscale = ipaddress.ip_network("100.64.0.0/10")
    out: list[tuple[str, str]] = []
    for text in sorted(found):
        address = ipaddress.ip_address(text)
        if address.is_loopback or address.is_link_local:
            continue
        if address in tailscale:
            out.append((text, "Tailscale - from anywhere, on your Tailscale devices"))
        elif address.is_private:
            out.append((text, "same Wi-Fi / network"))
    return out


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from backend.api.app import build_app
    from backend.utils.instance_lock import InstanceLock

    settings = get_settings()
    remote = bool(args.remote or settings.app.remote_access)
    host = args.host or ("0.0.0.0" if remote else settings.app.host)
    port = args.port or settings.app.port

    if host not in ("127.0.0.1", "localhost", "::1"):
        from backend.api.auth import AuthStore

        if not AuthStore().load().configured:
            # Other devices would only ever see a "not set up" page; better to
            # say so here, where the fix is.
            print(
                "Remote access needs a password first, so other devices can sign in.\n"
                "  1. Run:   python run.py --set-password\n"
                "  2. Then:  python run.py --remote",
                file=sys.stderr,
            )
            return 2

    # Both checks come before anything starts: a second copy used to launch
    # its scheduler and startup collection before discovering the port was
    # taken.
    database = _database_file(args, settings)
    lock = InstanceLock(database)
    if not lock.acquire(mode="dashboard", host=host, port=port):
        print(_already_running_message(database, port), file=sys.stderr)
        return 2
    problem = _port_problem(host, port)
    if problem:
        lock.release()
        print(problem, file=sys.stderr)
        return 2

    state = bootstrap(
        settings=settings,
        collector_mode=False,
        db_path=args.db,
        start_scheduler=True,
        log_level=args.log_level,
    )
    set_state(state)

    open_browser = settings.app.open_browser or args.open_browser
    if args.no_browser:
        open_browser = False
    if open_browser:
        url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/"
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()

    app = build_app(state)

    logger.info("dashboard: http://%s:%d/  (API docs at /docs)", host, port)
    if host in ("0.0.0.0", "::"):
        addresses = _network_addresses()
        lines = [f"  On this PC:          http://127.0.0.1:{port}/"]
        lines += [f"  From other devices:  http://{ip}:{port}/   ({label})" for ip, label in addresses]
        if not addresses:
            lines.append("  (no network address found - is this PC connected to a network?)")
        print(
            "\nOpen the dashboard from your phone or another PC at:\n"
            + "\n".join(lines)
            + "\nThey will ask for the password you set. If a device cannot connect,\n"
            "allow Python through Windows Firewall on Private networks (README: "
            "Accessing it from your phone).\n",
            flush=True,
        )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=(args.log_level or settings.logging.level).lower(),
            access_log=False,
        )
    )

    def stop_requested() -> None:
        logger.info("stop requested (run.py --stop): shutting down")
        server.should_exit = True

    lock.watch_for_stop(stop_requested)
    try:
        server.run()
    finally:
        if state.scheduler is not None:
            state.scheduler.shutdown()
        close_database()
        set_state(None)
        lock.release()
    return 0


def cmd_collector(args: argparse.Namespace) -> int:
    """Collection only: no dashboard, no heavy processing.

    Intended for an always-on device so the overnight window is genuinely
    covered while the main machine is off.
    """
    from backend.utils.instance_lock import InstanceLock

    settings = get_settings()
    database = _database_file(args, settings)
    lock = InstanceLock(database)
    if not lock.acquire(mode="collector"):
        print(_already_running_message(database, settings.app.port), file=sys.stderr)
        return 2
    state = bootstrap(
        settings=settings,
        collector_mode=True,
        db_path=args.db,
        start_scheduler=True,
        log_level=args.log_level,
    )
    set_state(state)
    assert state.scheduler is not None

    stopper: dict[str, object] = {}

    def stop_requested() -> None:
        logger.info("stop requested (run.py --stop): shutting down")
        request = stopper.get("request")
        if callable(request):
            request()
        else:
            stopper["pending"] = True

    lock.watch_for_stop(stop_requested)

    async def main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        stopper["request"] = lambda: loop.call_soon_threadsafe(stop.set)
        if stopper.get("pending"):
            stop.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                # Windows: KeyboardInterrupt is handled by the caller instead.
                pass
        state.scheduler.start()
        # The catch-up runs beside the wait for a stop request, not before
        # it, so --stop and Ctrl+C work during a long catch-up too.
        startup = asyncio.create_task(state.scheduler.run_startup_jobs())
        logger.info(
            "collector running (jobs: %s). Ctrl+C to stop.",
            ", ".join(settings.collector_mode.jobs) or "none configured",
        )
        await stop.wait()
        if not startup.done():
            startup.cancel()
            try:
                await startup
            except asyncio.CancelledError:
                logger.info("startup catch-up cancelled: stop requested")

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("collector interrupted")
    finally:
        state.scheduler.shutdown()
        close_database()
        set_state(None)
        lock.release()
    return 0


def cmd_dhan_check(args: argparse.Namespace) -> int:
    """Is the Dhan token in .env working? Prints prices, never the token."""
    from backend.market_data.dhan_client import DhanClient, DhanError, configured
    from backend.market_data.dhan_instruments import INDICES

    if not configured():
        print(
            "Dhan is not set up: put DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env "
            "(generate the token at web.dhan.co -> My Profile -> Access DhanHQ APIs).",
            file=sys.stderr,
        )
        return 2

    async def check() -> dict:
        async with DhanClient() as dhan:
            ids = [INDICES[key]["id"] for key in ("NIFTY", "SENSEX", "INDIAVIX", "BANKNIFTY")]
            return await dhan.post("/marketfeed/ohlc", {"IDX_I": ids})

    try:
        answer = asyncio.run(check())
    except DhanError as exc:
        print(f"Dhan did not accept it: {exc}", file=sys.stderr)
        return 1
    quotes = ((answer or {}).get("data") or {}).get("IDX_I") or {}
    names = {str(meta["id"]): meta["name"] for meta in INDICES.values()}
    print("Dhan works. Live index prices:")
    for security_id, quote in quotes.items():
        last = quote.get("last_price")
        close = (quote.get("ohlc") or {}).get("close")
        change = f"{(last - close) / close * 100:+.2f}%" if last and close else ""
        print(f"  {names.get(str(security_id), security_id):<12} {last:>12,.2f}  {change}")
    return 0


def cmd_upstox_check(args: argparse.Namespace) -> int:
    """Is the Upstox analytics token in .env working? Prints prices, never the token."""
    from datetime import date

    from backend.commodities.market import SEGMENT, pick_contract
    from backend.market_data import live, upstox_client
    from backend.market_data.dhan_instruments import INDICES, instruments

    if not upstox_client.configured():
        print(
            "Upstox is not set up: put UPSTOX_ANALYTICS_TOKEN in .env (generate it at "
            "account.upstox.com -> Apps -> Analytics; free, valid for a year).",
            file=sys.stderr,
        )
        return 2

    async def check() -> list[tuple[str, dict]]:
        listed = await instruments()
        rows: list[tuple[str, dict]] = []
        indices = await live.upstox_quotes("IDX_I", [INDICES[k]["id"] for k in ("NIFTY", "SENSEX", "INDIAVIX")])
        for key in ("NIFTY", "SENSEX", "INDIAVIX"):
            if INDICES[key]["id"] in indices:
                rows.append((INDICES[key]["name"], live.quote_view(indices[INDICES[key]["id"]])))
        contracts = [pick_contract(listed.commodities.get(name) or [], date.today()) for name in ("CRUDEOIL", "GOLD")]
        mcx = await live.upstox_quotes(SEGMENT, [c["id"] for c in contracts if c])
        for contract in contracts:
            if contract and contract["id"] in mcx:
                rows.append((contract["name"], live.quote_view(mcx[contract["id"]])))
        return rows

    rows = asyncio.run(check())
    if not rows:
        print(f"Upstox gave no prices: {upstox_client.status()['last_error'] or 'no answer'}", file=sys.stderr)
        return 1
    print("Upstox works. Live prices:")
    for name, view in rows:
        change = f"{view['change_pct']:+.2f}%" if view.get("change_pct") is not None else ""
        print(f"  {name:<18} {view['last']:>12,.2f}  {change}")

    async def option_minutes() -> str:
        """One listed NIFTY option's 1-minute candles: do they come (the daily history needs them)?"""
        from datetime import timedelta

        from backend.market_data import upstox_history
        from backend.market_data.upstox_client import UpstoxClient, UpstoxError

        listed = (await upstox_history.contracts()).get("NIFTY") or []
        if not listed:
            return "could not read Upstox's contract list"
        expiry = min(c["expiry"] for c in listed)
        strikes = sorted({c["strike"] for c in listed if c["expiry"] == expiry})
        strike = strikes[len(strikes) // 2]
        contract = next(c for c in listed if c["expiry"] == expiry and c["strike"] == strike and c["type"] == "CE")
        today = date.today()
        try:
            async with UpstoxClient() as upstox:
                series = await upstox_history.candles(upstox, contract["key"], "minutes", 1,
                                                      today - timedelta(days=4), today, today)
        except UpstoxError as exc:
            return f"refused - {exc}"
        return f"{len(series['timestamp']):,} one-minute candles for NIFTY {strike:g} CE {expiry} (last 5 days)"

    print(f"  Option history: {asyncio.run(option_minutes())}")

    async def world() -> str:
        """Market -> Global Index: do Upstox's world indices come?"""
        from backend.market_data import global_indices, live as live_prices

        live_prices.cache.clear()
        got = await global_indices.snapshot()
        priced = [i for i in got["items"] if i["last"] is not None]
        if got.get("error") and not priced:
            return got["error"]
        shown = ", ".join(f"{i['name']} {i['last']:,.2f}" + (f" ({i['change_pct']:+.2f}%)" if i["change_pct"] is not None else "")
                          for i in priced[:6])
        unpriced = [name for name in got.get("missing") or [] if name not in (got.get("refused") or [])]
        return (f"{len(priced)} of {len(got['items'])} priced - {shown}" if priced else "Upstox gave no prices for them") + (
            f"; none for {', '.join(unpriced)}" if priced and unpriced else "") + (
            f". {got['error']}" if got.get("error") else "") + (
            f" ({got['source'].split('; ', 1)[1]})" if "; " in (got.get("source") or "") else "")

    print(f"  Global indices: {asyncio.run(world())}")

    async def feed() -> str:
        """Upstox's live feed (WebSocket): does it connect and push prices?"""
        from backend.market_data import upstox_stream

        listed = await instruments()
        crude = pick_contract(listed.commodities.get("CRUDEOIL") or [], date.today())
        names = {INDICES["NIFTY"]["upstox"]: "NIFTY 50"}
        if crude:
            names[live.upstox_key(SEGMENT, crude["id"])] = crude["name"]
        got = await upstox_stream.check(list(names))
        if got["error"]:
            return f"could not connect - {got['error']}"
        prices = []
        for key, name in names.items():
            view = live.quote_view(upstox_stream.as_quote(got["feeds"].get(key.upper()) or {}))
            if view["last"] is not None:
                change = f" ({view['change_pct']:+.2f}%)" if view["change_pct"] is not None else ""
                prices.append(f"{name} {view['last']:,.2f}{change}")
        if not prices:
            return f"connected, but no prices came in 15 seconds ({got['messages']} messages) - are the markets shut?"
        return f"works - {', '.join(prices)} pushed as they trade"

    print(f"  Live feed: {asyncio.run(feed())}")
    return 0


def cmd_ticks_status(args: argparse.Namespace) -> int:
    """What the tick recorder has kept, day by day."""
    from backend.config import paths
    from backend.config.settings import get_settings
    from backend.market_data.tick_recorder import TickStore

    config = get_settings().tick_recorder
    file = paths.resolve(config.path)
    if not file.exists():
        print(f"Nothing recorded yet ({file} does not exist). The server records from 09:15 on a trading day "
              "when UPSTOX_ANALYTICS_TOKEN is set and tick_recorder.enabled is true.")
        return 0
    from datetime import datetime as moment_type

    from backend.market_data.history_store import IST

    store = TickStore(file)
    days = store.summary()
    print(f"Tick recorder: {file} ({file.stat().st_size / 1e6:,.1f} MB)")
    for day in days:
        print(f"  {day['day']}  {day['contracts']:>4} contracts  {day['rows']:>11,} ticks  "
              f"{day['bytes'] / 1e6:>7.1f} MB  {day['gaps']} gap(s)")
    if not days:
        print("  nothing stored yet")
        return 0
    gaps = store.gaps(days[-1]["day"])
    if gaps:
        print(f"Gaps on {days[-1]['day']} (data missing there):")
        for gap in gaps[:20]:
            start = moment_type.fromtimestamp(gap["start"] / 1000, IST).strftime("%H:%M:%S")
            end = moment_type.fromtimestamp(gap["end"] / 1000, IST).strftime("%H:%M:%S")
            print(f"  {start} - {end}  {gap['reason']}")
    return 0


def cmd_ticks_export(args: argparse.Namespace) -> int:
    """One underlying's recorded day as CSV."""
    from backend.config import paths
    from backend.config.settings import get_settings
    from backend.market_data.tick_recorder import TickStore, export_csv

    underlying, day = args.ticks_export[0].upper(), args.ticks_export[1]
    file = paths.resolve(get_settings().tick_recorder.path)
    if not file.exists():
        print(f"Nothing recorded yet ({file} does not exist).", file=sys.stderr)
        return 1
    out = paths.DATA_DIR / "exports" / f"ticks-{underlying}-{day}.csv"
    rows = export_csv(TickStore(file), underlying, day, out)
    if not rows:
        print(f"No seconds of {underlying} recorded on {day}.", file=sys.stderr)
        return 1
    print(f"{rows:,} rows -> {out}")
    return 0


def cmd_breeze_check(args: argparse.Namespace) -> int:
    """Does ICICI Breeze serve 1-second option prices - for today's contracts, and for expired ones how
    far back? Asks 15 minutes of a few NIFTY (and one SENSEX) contracts. Never prints a key."""
    from datetime import date as day_type, datetime as moment_type, time as clock, timedelta

    import httpx

    from backend.backtest import engine
    from backend.market_calendar.trading_calendar import get_calendar
    from backend.market_data import breeze_client
    from backend.market_data.history_store import IST, history_store, ist_day

    api_key, session = breeze_client.keys()
    if not api_key or not session:
        print("Breeze is not set up. With an ICICI Direct account (the API is free):\n"
              "  1. https://api.icicidirect.com/apiuser/home -> register an app; copy its API key.\n"
              "  2. notepad .env  and add  ICICI_BREEZE_API_KEY=<the API key>\n"
              f"  3. Each day: open {breeze_client.LOGIN_URL}\n"
              "     sign in on ICICI's page, copy the apisession=... value from the address you land on,\n"
              "     and put it in .env as  ICICI_BREEZE_SESSION=<that value>\n"
              "Never paste either into a chat. No restart needed.", file=sys.stderr)
        return 2
    calendar = get_calendar()
    store = history_store()
    closes = {ist_day(r["ts"]): float(r["close"]) for r in store.candles("NIFTY", "1d", 0, 2**31) if r["close"]}
    sensex = {ist_day(r["ts"]): float(r["close"]) for r in store.candles("SENSEX", "1d", 0, 2**31) if r["close"]}

    def trading_before(day: day_type) -> day_type:
        while day.weekday() >= 5 or not calendar.is_trading_day(day):
            day -= timedelta(days=1)
        return day

    def close_on(prices: dict[str, float], day: day_type) -> float | None:
        known = [d for d in prices if d <= day.isoformat()]
        return prices[max(known)] if known else None

    now = moment_type.now(IST)
    today = now.date() if now.time() >= clock(9, 40) else now.date() - timedelta(days=1)
    latest = trading_before(today)
    probes = []
    for label, back in (("today's contract", 0), ("expired a week ago", 8), ("expired ~3 months ago", 91),
                        ("expired ~1 year ago", 365), ("expired ~3 years ago", 3 * 365)):
        if back == 0:
            day = latest
            expiry = engine._expiry("NIFTY", "WEEK", day, calendar)
        else:
            expiry = engine._expiry("NIFTY", "WEEK", latest - timedelta(days=back), calendar)
            day = expiry
        spot = close_on(closes, day)
        probes.append((f"NIFTY {label}", "NIFTY", "NFO", expiry, day, round(spot / 50) * 50 if spot else None))
    s_expiry = engine._expiry("SENSEX", "WEEK", latest, calendar)
    s_spot = close_on(sensex, latest)
    probes.append(("SENSEX today's contract", "BSESEN", "BFO", s_expiry, latest, round(s_spot / 100) * 100 if s_spot else None))

    async def run() -> int:
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                token = await breeze_client.session_token(client, api_key, session)
            except breeze_client.BreezeError as exc:
                print(f"Breeze: {exc}", file=sys.stderr)
                return 1
            print("Breeze session: ok. 1-second prices asked for 09:20-09:35 IST (900 seconds) of each:")
            served = []
            for label, code, exchange, expiry, day, strike in probes:
                name = f"{label}: {code} {strike:g} CE, expiry {expiry}, on {day}" if strike else f"{label}: no stored price to pick a strike"
                if not strike:
                    print(f"  {name}")
                    continue
                start = moment_type.combine(day, clock(9, 20))
                try:
                    rows = await breeze_client.option_seconds(
                        client, api_key, token, stock_code=code, exchange=exchange, expiry=expiry, right="call",
                        strike=strike, start=start, end=start + timedelta(seconds=899))
                except breeze_client.BreezeError as exc:
                    print(f"  {name}\n      no prices - Breeze said: {exc}")
                    continue
                stamps = [str(r.get("datetime") or "") for r in rows]
                print(f"  {name}\n      {len(rows)} rows" + (f", {stamps[0]} .. {stamps[-1]}" if rows else ""))
                if rows:
                    served.append(label)
            print("Served: " + (", ".join(served) if served else "nothing") + ".")
            return 0 if served else 1

    return asyncio.run(run())


def cmd_breeze_backfill(args: argparse.Namespace) -> int:
    """Past option days at 1 second from Breeze, now, in this window (the dashboard's breeze_backfill job
    does the same every 30 minutes). Ctrl+C stops it; the next run carries on."""
    from datetime import date as day_type

    from backend.config.settings import get_settings
    from backend.market_calendar.trading_calendar import get_calendar
    from backend.market_data import breeze_backfill
    from backend.market_data.history_store import history_store

    config = get_settings().backtest.breeze_seconds
    given = list(args.breeze_backfill or [])
    if len(given) not in (0, 2):
        print("Give both days or neither: --breeze-backfill 2023-01-01 2023-12-31", file=sys.stderr)
        return 2
    try:
        start = day_type.fromisoformat(given[0] if given else config.start)
        end = day_type.fromisoformat(given[1] if given else config.end)
    except ValueError:
        print("Days are YYYY-MM-DD, e.g. --breeze-backfill 2023-01-01 2023-12-31", file=sys.stderr)
        return 2
    try:
        calendar = get_calendar()
    except Exception:  # noqa: BLE001 - the stored candles still give the days
        calendar = None
    print(f"Breeze 1-second history: {config.underlying} {start} - {end} (newest first), nearest weekly expiry"
          + (" and the next" if config.next_week else "") + f", the day's range + {config.strikes} strikes each side. "
          "Ctrl+C stops; the next run carries on.")
    try:
        report = asyncio.run(breeze_backfill.run(
            history_store(), underlying=config.underlying.upper(), start=start, end=end, strikes=config.strikes,
            next_week=config.next_week, calendar=calendar, say=lambda text: print(f"  {text}", flush=True)))
    except KeyboardInterrupt:
        print("Stopped. Run it again to carry on.")
        return 0
    print(f"{report['options']} option-days kept ({report['seconds']:,} seconds), {report['requests']} requests"
          + (f", back to {report['oldest']}" if report["oldest"] else "") + f".\n{report['stopped']}")
    return 0


def cmd_breeze_status(args: argparse.Namespace) -> int:
    from backend.config.settings import get_settings
    from backend.market_data import breeze_backfill
    from backend.market_data.history_store import history_store

    config = get_settings().backtest.breeze_seconds
    state = breeze_backfill.status(history_store(), config.underlying.upper())
    print(f"Breeze 1-second history ({config.underlying} {config.start} - {config.end}, "
          f"{'on' if config.enabled else 'off'}: backtest.breeze_seconds):")
    if state["days"]:
        print(f"  {state['days']} days ({state['first']} - {state['last']}), {state['options']:,} option-days, "
              f"{state['seconds']:,} seconds, {state['bytes'] / 1e6:,.1f} MB")
    else:
        print("  nothing kept yet")
    if state["nothing_before"]:
        print(f"  Breeze has nothing before {state['nothing_before']} (found on an earlier run)")
    print(f"  Breeze requests today: {state['requests_today']:,} of {state['per_day']:,}")
    return 0


def cmd_breeze_export(args: argparse.Namespace) -> int:
    """A day's kept 1-second option prices as CSV."""
    import csv
    from datetime import date as day_type

    from backend.config import paths
    from backend.config.settings import get_settings
    from backend.market_data.history_store import history_store

    underlying = get_settings().backtest.breeze_seconds.underlying.upper()
    try:
        day = day_type.fromisoformat(args.breeze_export).isoformat()
    except ValueError:
        print("The day is YYYY-MM-DD, e.g. --breeze-export 2023-10-19", file=sys.stderr)
        return 2
    store = history_store()
    kept = sorted(store.second_days_kept(underlying, day))
    if not kept:
        print(f"No 1-second prices of {underlying} kept for {day} (run.py --breeze-status).", file=sys.stderr)
        return 1
    out = paths.DATA_DIR / "exports" / f"breeze-{underlying}-{day}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "expiry", "strike", "type", "open", "high", "low", "close", "volume", "oi"])
        for expiry, strike, kind in kept:
            _, seconds = store.second_day(underlying=underlying, expiry=expiry, strike=strike, option_type=kind, day=day)
            for second, o, h, l, c, volume, oi in seconds:
                stamp = f"{second // 3600:02d}:{second % 3600 // 60:02d}:{second % 60:02d}"
                writer.writerow([stamp, expiry, f"{strike:g}", kind, o, h, l, c, volume, oi])
                rows += 1
    print(f"{rows:,} rows ({len(kept)} options) -> {out}")
    return 0


def cmd_gemini_check(args: argparse.Namespace) -> int:
    """Which Gemini models the key may use, and does each the reports ask answer? Never prints the key."""
    import httpx

    from backend.ai import llm
    from backend.api.routes.assistant import _post
    from backend.config.settings import get_settings

    key = llm.gemini_key()
    if not key:
        print("Gemini is not set up: put GEMINI_API_KEY in .env (free at https://aistudio.google.com/app/apikey).",
              file=sys.stderr)
        return 2
    settings = get_settings()
    asked = list(dict.fromkeys([*settings.ai.gemini_report_models, settings.assistant.model]))

    async def check() -> tuple[int, list[str], list[tuple[str, str]]]:
        async with httpx.AsyncClient(timeout=30) as client:
            listing = await client.get("https://generativelanguage.googleapis.com/v1beta/models",
                                       params={"pageSize": 200}, headers={"x-goog-api-key": key})
        names = []
        if listing.status_code == 200:
            names = sorted(m["name"].split("/", 1)[-1] for m in listing.json().get("models", [])
                           if "generateContent" in (m.get("supportedGenerationMethods") or []) and "gemini" in m["name"])
        answers = []
        for model in asked:
            status, payload = await _post(llm.GEMINI_URL.format(model=model),
                                          {"contents": [{"role": "user", "parts": [{"text": "Reply with the word ok."}]}],
                                           "generationConfig": {"maxOutputTokens": 64}},
                                          {"x-goog-api-key": key}, 60)
            answers.append((model, "answers" if status == 200 else llm.gemini_error(status, payload, model)[0]))
        return listing.status_code, names, answers

    status, names, answers = asyncio.run(check())
    if status != 200:
        print(f"Google did not list the models (HTTP {status}) - is the key right?", file=sys.stderr)
    else:
        print(f"Gemini models this key may use ({len(names)}):")
        for name in names:
            print(f"  {name}")
    print("The models the reports ask, in order:")
    for model, said in answers:
        print(f"  {model:<28} {said}")
    if not any(said == "answers" for _, said in answers):
        print("None answered just now. Change ai.gemini_report_models in config.yaml to models listed above, "
              "or try again in a few minutes if Google said overloaded.")
        return 1
    return 0


def cmd_ai_check(args: argparse.Namespace) -> int:
    """Each AI the analyst report can use: is its key set, does it answer one small question,
    and who would write which part. Never prints a key."""
    from backend.ai import workers
    from backend.analysis import research_team
    from backend.api.routes.assistant import _post
    from backend.config.settings import get_settings

    config = get_settings().ai
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}

    async def check(worker: workers.Worker) -> str:
        try:
            answer = await workers.ask(worker, system="Answer in JSON.", text='Reply {"ok": true}.', schema=schema,
                                       documents=[], config=config, gemini_post=_post)
        except Exception as exc:  # noqa: BLE001 - reported, whatever it is
            return f"does not answer: {exc}"
        return f"answers ({answer.model})" + (f" - {answer.note}" if answer.note else "")

    async def run() -> list[tuple[workers.Worker, str]]:
        out = []
        for worker in workers.every(config):
            if not workers.key(worker):
                out.append((worker, f"not set up - {worker.key_env} in .env (free key: {worker.signup})"))
            else:
                out.append((worker, await check(worker)))
        free = await workers.free_models()
        if free is not None:
            out.append((workers.Worker("note", "OpenRouter's free models now", [], 0, 0),
                        ", ".join(free[:6]) + (f" (+{len(free) - 6} more)" if len(free) > 6 else "") if free else "none"))
        return out

    results = asyncio.run(run())
    for worker, said in results:
        print(f"  {worker.label:<16} {said}")
    working = [w for w, said in results if said.startswith("answers")]
    available = workers.available(config)
    if research_team.wanted(config, available, []):
        print("The analyst report is written by a team - who is first for each part:")
        for part, label in research_team.plan(config).items():
            print(f"  {research_team.TITLES[part]:<16} {label}")
    elif available:
        print(f"The analyst report is written by one AI in one request ({available[0].label}); "
              "a second AI's key makes it a team (ai.team_mode).")
    return 0 if working else 1


def cmd_claude_check(args: argparse.Namespace) -> int:
    """Is the Anthropic key in .env working, with the model and settings the reports use? Never prints the key."""
    from backend.ai import llm
    from backend.config.settings import get_settings

    key = llm.anthropic_key()
    if not key:
        print(
            "Claude is not set up: put ANTHROPIC_API_KEY in .env (create it at console.anthropic.com -> API keys, "
            "and add credit under Billing; a claude.ai subscription does not include API use).",
            file=sys.stderr,
        )
        return 2
    config = get_settings().ai
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}, "about": {"type": "string"}},
              "required": ["ok", "about"], "additionalProperties": False}
    try:
        data, usage = asyncio.run(llm.ask_claude(
            key=key, system="Answer in a few words.", text="Reply ok = true, and say in five words what you are.",
            schema=schema, documents=[], model=config.claude_model, effort="low", max_tokens=2000, timeout=120))
    except llm.AIError as exc:
        print(f"Claude did not answer: {exc}", file=sys.stderr)
        return 1
    spent = llm.cost(config.claude_model, usage)
    print(f"Claude works ({config.claude_model}): {data.get('about', '')!r} - "
          f"{usage['input_tokens']:,} + {usage['output_tokens']:,} tokens"
          f"{f', about ${spent:.4f}' if spent is not None else ''}.")
    gemini = "set up" if llm.gemini_key() else "not set up (GEMINI_API_KEY)"
    print(f"  Gemini, the fallback: {gemini}")
    return 0


def cmd_upstox_history(args: argparse.Namespace) -> int:
    """Store what Upstox gives for free and is not stored yet; prints progress, never the token."""
    from backend.market_data import upstox_client, upstox_history
    from backend.market_data.upstox_client import UpstoxError

    if not upstox_client.configured():
        print(upstox_history.NOT_SET_UP, file=sys.stderr)
        return 2
    try:
        result = asyncio.run(upstox_history.topup(report=print))
    except UpstoxError as exc:
        print(f"Upstox stopped it: {exc}", file=sys.stderr)
        return 1
    stocks = result.get("etfs_and_stocks") or {}
    print(f"Done: {result['rows']:,} index and option data points, {result['option_rows']:,} of them option minutes; "
          f"{stocks.get('symbols', 0)} ETFs/stocks: {stocks.get('daily_rows', 0):,} daily and "
          f"{stocks.get('minute_rows', 0):,} minute candles.")
    for error in result.get("errors") or []:
        print(f"  problem: {error}")
    return 0


def cmd_dhan_history(args: argparse.Namespace) -> int:
    """Download market history from Dhan into data/market_history.db."""
    from datetime import date

    from backend.market_data.dhan_client import DhanError, configured
    from backend.market_data.dhan_history import OPTION_SINCE, LowDiskSpace, download
    from backend.market_data.history_store import history_store

    if not configured():
        print("Dhan is not set up: put DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env.", file=sys.stderr)
        return 2
    since = dict(OPTION_SINCE)
    for item in args.since or []:
        name, _, day = item.partition("=")
        try:
            since[name.strip().upper()] = date.fromisoformat(day.strip())
        except ValueError:
            print(f"--since needs UNDERLYING=YYYY-MM-DD, not {item!r}", file=sys.stderr)
            return 2
    unknown = set(since) - set(OPTION_SINCE)
    if unknown:
        print(f"no option history for {', '.join(sorted(unknown))}; use {', '.join(OPTION_SINCE)}", file=sys.stderr)
        return 2
    setup_logging(get_settings().logging)
    store = history_store()
    print(f"Downloading into {store.path} - this can take a while; stopping is safe (it resumes).")
    if args.months is None:
        print("Option history from " + ", ".join(f"{key} {day}" for key, day in since.items()) + ".")
    try:
        progress = asyncio.run(download(
            store, option_since=since, option_months=args.months, report=print,
            keep_free_gb=args.keep_free_gb,
        ))
    except LowDiskSpace as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except DhanError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        print(json.dumps(store.summary(), indent=2, default=str))
        return 1
    except KeyboardInterrupt:
        print("Stopped - run it again to continue where it left off.")
        return 1
    print(json.dumps({"this_run": progress.to_dict(), "stored": store.summary()}, indent=2, default=str))
    # Then each expiry day's next-expiry prices (STBT on an expiry day).
    next_failed = _next_expiry_history(store, recheck=False, keep_free_gb=args.keep_free_gb)
    return 0 if not progress.failed and not next_failed else 1


def _next_expiry_history(store, *, recheck: bool, keep_free_gb: float = 2.0, all_days: bool = False) -> int:
    """Download the expiry days' next-expiry prices - or (``all_days``) every day's next weekly,
    for a backtest leg in it; print what happened. Returns 1 on a problem."""
    from backend.market_data import next_expiry
    from backend.market_data.dhan_client import DhanError
    from backend.market_data.dhan_history import LowDiskSpace

    print("Next weekly prices for every stored day (a backtest leg in the next weekly expiry):" if all_days
          else "Next-expiry prices for the expiry days (STBT on an expiry day):")
    try:
        done = asyncio.run(next_expiry.download(store, report=print, recheck=recheck, keep_free_gb=keep_free_gb,
                                                all_days=all_days, flags=("WEEK",) if all_days else None))
    except LowDiskSpace as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except DhanError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped - run it again to continue where it left off.")
        return 1
    print(json.dumps(done, indent=2, default=str))
    return 1 if any(part.get("failed") for part in done.values()) else 0


def cmd_stockmock_check(args: argparse.Namespace) -> int:
    """Which reading of the rules agrees with a StockMock export most often."""
    from backend.backtest.stockmock_check import check, parse_export
    from backend.market_data.history_store import history_store

    try:
        export = parse_export(args.stockmock_check)
    except (OSError, KeyError, StopIteration, ValueError) as exc:
        print(f"could not read {args.stockmock_check} as a StockMock export ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2
    print(f"StockMock export: {export.underlying} {export.flag}, {len(export.legs)} legs, entry {export.entry_time:%H:%M}, "
          f"exit {export.exit_time:%H:%M}, stop-loss {export.sl_pct}%, Wait & Trade {export.wait_pct}%, "
          f"slippage {export.slippage_pct}% - replaying against the stored minutes (a minute or two)...")
    found = check(history_store(), export)
    print("\nATM - which index price at the entry time gives StockMock's strike:")
    for name, row in found["atm"].items():
        print(f"  {name:22} same strike on {row['same_strike']} of {row['of']} days; "
              f"median difference from StockMock's spot {row['median_diff_from_stockmocks_spot']}")
    if found["stop_loss"]:
        print("\nStop-loss - where its level comes from (legs StockMock entered):")
        for name, counts in found["stop_loss"].items():
            print(f"  {name:42} " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])))
    if found["wait_and_trade"]:
        print("\nWait & Trade - its reference price at the entry time (entry minute the same as StockMock's):")
        for name, counts in found["wait_and_trade"].items():
            print(f"  {name:26} " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])))
    return 0


def cmd_bars(args: argparse.Namespace) -> int:
    """Stored option minutes: a per-year wick summary, or one strike's minutes on a day."""
    from datetime import date, datetime

    from backend.market_data.bar_check import minute_bars, parse_strike, wick_summary
    from backend.market_data.history_store import history_store

    words = [w for w in args.bars if w.upper() not in ("WEEK", "MONTH")]
    flag = "MONTH" if any(w.upper() == "MONTH" for w in args.bars) else "WEEK"
    underlying = words[0].upper()
    store = history_store()
    if len(words) == 1:
        print(f"{underlying} {flag}, ATM option minutes per year (a 'wick': the high above both open and close, "
              "or the low below both):")
        for row in wick_summary(store, underlying, flag):
            print(f"  {row['year']}: {row['minutes']:>9,} minutes - with a wick {row['wick_pct']:>5}%, "
                  f"no high/low stored {row['no_high_low_pct']:>5}%, average high-low range {row['average_range_pct']}%")
        return 0
    try:
        day = date.fromisoformat(words[1])
        strike, kind = parse_strike(words[2])
        span = words[3] if len(words) > 3 else "09:15-15:30"
        start, end = (datetime.strptime(part, "%H:%M").time() for part in span.split("-"))
    except (IndexError, ValueError) as exc:
        print(f"use: --bars NIFTY 2026-02-03 25800CE 09:15-09:45 ({exc})", file=sys.stderr)
        return 2
    rows = minute_bars(store, underlying, flag, day, strike, kind, start, end)
    if not rows:
        print(f"no stored minutes for {underlying} {flag} {strike:g}{kind} on {day} between {start:%H:%M} and {end:%H:%M}")
        return 1
    print(f"{underlying} {flag} {strike:g}{kind} on {day} (offset = its distance from the ATM that minute):")
    print("  time  offset     open     high      low    close     iv      index o/h/l/c")
    for r in rows:
        fmt = lambda v: f"{v:8.2f}" if v is not None else "       -"  # noqa: E731
        index = "/".join(f"{v:.2f}" for v in r["index"]) if r["index"] else "-"
        print(f"  {r['time']} {r['offset']:>+5}  {fmt(r['open'])} {fmt(r['high'])} {fmt(r['low'])} {fmt(r['close'])} "
              f"{fmt(r['iv'])}  {index}")
    return 0


def cmd_expiry_check(args: argparse.Namespace) -> int:
    """Estimated expiry days against the days the stored history rolled (no Dhan needed)."""
    from backend.market_data.dhan_history import OPTION_SERIES
    from backend.market_data.expiry_check import ROLL_RATIO, check
    from backend.market_data.history_store import history_store

    wanted = (args.expiry_check or "").strip().upper()
    series = [(u, f) for u, f in OPTION_SERIES if not wanted or u == wanted]
    if not series:
        print(f"no option history for {wanted}; use {', '.join(sorted({u for u, _ in OPTION_SERIES}))}", file=sys.stderr)
        return 2
    store = history_store()
    print(f"A roll: the next morning's ATM straddle at least {ROLL_RATIO}x the evening's (the history moved to the next expiry).")
    mismatches = checked = 0
    for underlying, flag in series:
        found = check(store, underlying, flag)
        checked += bool(found["days"])
        if not found["days"]:
            print(f"\n{found['series']}: no history stored")
            continue
        print(f"\n{found['series']}: {found['days']} days, {found['first']} to {found['last']} - "
              f"{found['estimated']} estimated expiry days, {found['rolled']} rolls, {found['agree']} agree")
        for d in found["differ"][:60]:
            what = "estimated as expiry, but no roll" if d["estimated"] else "rolled, but not estimated as expiry"
            numbers = (f"straddle {d['close']:.2f} at the close -> {d['next_open']:.2f} next open (x{d['ratio']})"
                       if d["close"] and d["next_open"] else "no straddle to compare")
            print(f"  {d['day']} {d['weekday']}: {what} - {numbers}")
        if len(found["differ"]) > 60:
            print(f"  ... and {len(found['differ']) - 60} more")
        mismatches += len(found["differ"])
    print("\n" + ("No option history stored to check." if not checked else "All estimated expiry days match the data."
                  if not mismatches else f"{mismatches} days differ - send this to be fixed."))
    return 0


def cmd_next_expiry_history(args: argparse.Namespace) -> int:
    """Only the expiry days' next-expiry prices (the history itself already stored)."""
    from backend.market_data.dhan_client import configured
    from backend.market_data.history_store import history_store

    if not configured():
        print("Dhan is not set up: put DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env.", file=sys.stderr)
        return 2
    setup_logging(get_settings().logging)
    store = history_store()
    print(f"Into {store.path} - stopping is safe (it resumes).")
    return _next_expiry_history(store, recheck=True, keep_free_gb=args.keep_free_gb)


def cmd_next_week_history(args: argparse.Namespace) -> int:
    """Every stored day's next weekly prices (NIFTY, SENSEX): for a backtest leg in the next weekly
    expiry. Dhan's history for every stored day (its Data API plan); else Upstox (free): only the
    contracts still listed - the last week's days - and, from then on, the daily job's."""
    from backend.market_data import dhan_client, upstox_client, upstox_history
    from backend.market_data.history_store import history_store

    setup_logging(get_settings().logging)
    store = history_store()
    print(f"Into {store.path} - stopping is safe (it resumes).")
    if dhan_client.configured():
        if _next_expiry_history(store, recheck=True, keep_free_gb=args.keep_free_gb, all_days=True) == 0:
            return 0
        print("Dhan did not give them all (its history needs Dhan's Data API plan) - asking Upstox (free) too.")
    if not upstox_client.configured():
        print("Neither Dhan's Data API nor Upstox is set up: UPSTOX_ANALYTICS_TOKEN in .env (free) gives the "
              "next weekly from the last week on.", file=sys.stderr)
        return 2
    print("Upstox (free) gives only contracts still listed: the next weekly prices of about the last week's days. "
          "From now on the daily 16:05 job stores every day's (backtest.next_week_daily). Older days: only paid "
          "sources have them (Dhan's Data API plan, Upstox's Expired Instruments).")
    try:
        done = asyncio.run(upstox_history.topup(store, report=print, with_equities=False, next_week=True))
    except upstox_client.UpstoxError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped - run it again to continue where it left off.")
        return 1
    if done.get("skipped") or done.get("error"):
        print(f"Not fetched: {done.get('skipped') or done.get('error')}", file=sys.stderr)
        return 1
    stored = store.option_days_available
    for underlying in ("NIFTY", "SENSEX"):
        days = stored(underlying, "WEEK", expiry_code=2)
        print(f"  {underlying}: next weekly prices stored for {len(days)} day(s)"
              + (f", {days[0]} to {days[-1]}" if days else ""))
    return 1 if done.get("errors") else 0


def cmd_crude_futures(args: argparse.Namespace) -> int:
    """Crude oil futures' minutes from 2022, if Dhan gives them: probe, then download."""
    from datetime import date

    from backend.market_data import crude_futures
    from backend.market_data.dhan_client import DhanClient, DhanError, configured
    from backend.market_data.dhan_instruments import instruments
    from backend.market_data.history_store import history_store

    if not configured():
        print("Dhan is not set up: put DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env.", file=sys.stderr)
        return 2
    setup_logging(get_settings().logging)
    store = history_store()

    async def go() -> int:
        found = await instruments()
        near = crude_futures.near_contract(found.commodities.get("CRUDEOIL") or [], date.today())
        async with DhanClient() as dhan:
            print(f"Asking Dhan for crude oil futures, {crude_futures.PROBE_WINDOW[0]} to {crude_futures.PROBE_WINDOW[1]}:")
            answers = await crude_futures.probe(dhan, near)
            for answer in answers:
                got = (f"{answer.rows} candles, {answer.first} to {answer.last}, first close {answer.close}"
                       if answer.rows else f"nothing - {answer.said}")
                print(f"  {answer.way}: {got}")
            ways = crude_futures.ways(near)
            chosen = [ways[i] for i, a in enumerate(answers) if a.rows]
            minute = next((w for w in chosen if w[1] == "1m"), None)
            daily = next((w for w in chosen if w[1] == "1d"), None)
            if minute is None:
                print("Dhan gives no 1-minute crude candles for 2022 in any of these ways"
                      + (" - only daily ones, downloading those." if daily else "."))
            for way in (minute, daily):
                if way is None:
                    continue
                print(f"Downloading {way[0]} from {crude_futures.SINCE} (resumable) ...")
                done = await crude_futures.download(store, dhan, way, report=print)
                if way is minute and done.rows:
                    crude_futures.remember(store, way[0])  # the daily job keeps it up to date
                print(f"  {done.interval}: {done.pieces} pieces, {done.rows:,} candles"
                      + (f"; Dhan keeps nothing before {done.older_than_dhan_keeps}" if done.older_than_dhan_keeps else "")
                      + (f"; problems: {done.errors}" if done.errors else ""))
        stored = [c for c in store.summary().get("candles", []) if c.get("symbol") == crude_futures.KEY]
        print(json.dumps({"stored": stored}, indent=2, default=str))
        return 0 if minute is not None else 1

    try:
        return asyncio.run(go())
    except DhanError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped - run it again to continue where it left off.")
        return 1


def cmd_etf_history(args: argparse.Namespace) -> int:
    """Daily and 1-minute candles of the main ETFs (or the symbols given), from Dhan."""
    from backend.market_data.dhan_client import DhanError, configured
    from backend.market_data.dhan_instruments import instruments
    from backend.market_data.equity_history import MAIN_ETFS, equity_key, keep_up
    from backend.market_data.history_store import history_store

    if not configured():
        print("Dhan is not set up: put DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env.", file=sys.stderr)
        return 2
    setup_logging(get_settings().logging)
    symbols = [s.strip().upper() for s in (args.etf_history or "").split(",") if s.strip()] or list(MAIN_ETFS)
    store = history_store()

    async def go() -> int:
        found = await instruments()
        ids = {s: found.equity_id(s) for s in symbols}
        unknown = [s for s, i in ids.items() if i is None]
        if unknown:
            print(f"Not in Dhan's list of NSE stocks and ETFs (check the spelling): {', '.join(unknown)}")
        print(f"Downloading daily (from 2010) and 1-minute (last 5 years) candles for {len(ids) - len(unknown)} "
              f"symbols into {store.path} - stopping is safe, it resumes:")
        await keep_up(store, {s: i for s, i in ids.items() if i is not None}, report=print)
        stored = {(c["symbol"], c["interval"]): c for c in store.summary().get("candles", [])}
        for symbol in symbols:
            for interval in ("1d", "1m"):
                c = stored.get((equity_key(symbol), interval))
                if c:
                    print(f"  {symbol} {interval}: {c['count']:,} candles, {c['first']} to {c['last']}")
        return 0 if not unknown else 1

    try:
        return asyncio.run(go())
    except DhanError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped - run it again to continue where it left off.")
        return 1


def cmd_bharatstock_check(args: argparse.Namespace) -> int:
    """One stock's data from BharatStock, to see the key works and what the figures look like."""
    import httpx

    from backend.analysis import company

    key = company.bharatstock_key()
    if not key:
        print("No BHARATSTOCK_API_KEY in .env. Sign up at https://bharatstockapi.com, create a key, then:\n"
              "  notepad .env   and add the line   BHARATSTOCK_API_KEY=<your key>\n"
              "(Do not paste the key anywhere else.)", file=sys.stderr)
        return 2
    symbol = (args.bharatstock_check or "RELIANCE").strip().upper()

    async def go() -> int:
        async with httpx.AsyncClient(timeout=30) as client:
            try:
                detail = await company._bharatstock(client, key, f"/stocks/{symbol}")
                annual = await company._bharatstock(client, key, f"/stocks/{symbol}/financials",
                                                    {"period_type": "annual", "page_size": 1})
                holding = await company._bharatstock(client, key, f"/stocks/{symbol}/shareholding", {"page_size": 1})
            except company.FundamentalsError as exc:
                print(f"BharatStock: {exc}", file=sys.stderr)
                return 1
        metrics = detail.get("metrics") or {}
        year = ((annual or {}).get("data") or [{}])[0]
        latest = ((holding or {}).get("data") or [{}])[0]
        print(f"BharatStock works. {detail.get('company_name')} ({symbol}), {detail.get('sector')} / {detail.get('industry')}")
        print(f"  market cap {metrics.get('market_cap')}, P/E {metrics.get('pe_ratio')}, ROE {metrics.get('roe')}, "
              f"ROCE {metrics.get('roce')}, debt/equity {metrics.get('debt_to_equity')}")
        print(f"  year {year.get('fiscal_year')} ({year.get('consolidation_type')}): revenue {year.get('revenue')}, "
              f"net profit {year.get('net_profit')}, total assets {year.get('total_assets')}, "
              f"cash from operations {year.get('cash_flow_operating')}")
        print(f"  shareholding {latest.get('as_on_date')}: promoter {latest.get('promoter_pct')}%, "
              f"FII {latest.get('fii_pct')}%, DII {latest.get('dii_pct')}%, public {latest.get('public_pct')}%")
        return 0

    return asyncio.run(go())


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.config:
        # Install the alternative config before anything reads settings.
        set_settings(load_settings(args.config))

    if args.stop:
        return cmd_stop(args)
    if args.dhan_check:
        return cmd_dhan_check(args)
    if args.upstox_check:
        return cmd_upstox_check(args)
    if args.ticks_status:
        return cmd_ticks_status(args)
    if args.ticks_export:
        return cmd_ticks_export(args)
    if args.breeze_check:
        return cmd_breeze_check(args)
    if args.breeze_backfill is not None:
        return cmd_breeze_backfill(args)
    if args.breeze_status:
        return cmd_breeze_status(args)
    if args.breeze_export:
        return cmd_breeze_export(args)
    if args.gemini_check:
        return cmd_gemini_check(args)
    if args.claude_check:
        return cmd_claude_check(args)
    if args.ai_check:
        return cmd_ai_check(args)
    if args.upstox_history:
        return cmd_upstox_history(args)
    if args.dhan_history:
        return cmd_dhan_history(args)
    if args.next_expiry_history:
        return cmd_next_expiry_history(args)
    if args.next_week_history:
        return cmd_next_week_history(args)
    if args.expiry_check is not None:
        return cmd_expiry_check(args)
    if args.bars:
        return cmd_bars(args)
    if args.stockmock_check:
        return cmd_stockmock_check(args)
    if args.crude_futures:
        return cmd_crude_futures(args)
    if args.bharatstock_check is not None:
        return cmd_bharatstock_check(args)
    if args.etf_history is not None:
        return cmd_etf_history(args)
    if args.set_password:
        return cmd_set_password(args)
    if args.init_db:
        return cmd_init_db(args)
    if args.check:
        return cmd_check(args)
    if args.list_jobs:
        return cmd_list_jobs(args)
    if args.check_sources:
        return cmd_check_sources(args)
    if args.collect:
        return cmd_collect(args)
    if args.once:
        return cmd_once(args)
    if args.collector:
        return cmd_collector(args)
    return cmd_serve(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\ninterrupted")
        close_database()
        raise SystemExit(130)
