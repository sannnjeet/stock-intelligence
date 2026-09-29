"""One running copy per database, and a clean exit when it cannot start.

Reported from real use: with the dashboard already on port 8000, a second
``run.py`` started its scheduler and startup collection, then failed to bind
the port, then crashed with "Event loop is closed". These hold the fix:

* a second copy on the same database stops before starting anything;
* a port held by another program is reported in one sentence, before
  anything starts;
* the scheduler is stopped while the event loop is still alive, so shutting
  down can never raise "Event loop is closed".
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- #
# the lock
# --------------------------------------------------------------------------- #

def test_the_lock_refuses_a_second_process(tmp_path):
    from backend.utils.instance_lock import InstanceLock

    database = tmp_path / "db.sqlite"
    code = (
        "import sys; sys.path.insert(0, r'%s'); "
        "from backend.utils.instance_lock import InstanceLock; "
        "print(InstanceLock(r'%s').acquire())" % (PROJECT, database)
    )

    lock = InstanceLock(database)
    assert lock.acquire()
    try:
        other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        assert other.stdout.strip() == "False"
    finally:
        lock.release()

    other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert other.stdout.strip() == "True"


def test_a_dead_holder_leaves_no_stale_lock(tmp_path):
    """The OS releases the lock when the process ends, crash included."""
    from backend.utils.instance_lock import InstanceLock

    database = tmp_path / "db.sqlite"
    code = (
        "import os, sys; sys.path.insert(0, r'%s'); "
        "from backend.utils.instance_lock import InstanceLock; "
        "InstanceLock(r'%s').acquire(); os._exit(1)" % (PROJECT, database)
    )
    subprocess.run([sys.executable, "-c", code], timeout=30)
    lock = InstanceLock(database)
    assert lock.acquire()
    lock.release()


# --------------------------------------------------------------------------- #
# run.py refuses early and plainly
# --------------------------------------------------------------------------- #

def test_a_taken_port_is_reported_before_anything_starts():
    import run

    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        problem = run._port_problem("127.0.0.1", port)
    finally:
        holder.close()
    assert problem is not None
    assert f"Port {port}" in problem and f"--port {port + 1}" in problem

    assert run._port_problem("127.0.0.1", _free_port()) is None


def _run_py(tmp_path, *extra, timeout=60):
    import yaml

    config = yaml.safe_load((PROJECT / "config" / "config.yaml").read_text(encoding="utf-8"))
    config["scheduler"]["enabled"] = False  # nothing may collect in a test
    config["app"]["open_browser"] = False
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return [sys.executable, str(PROJECT / "run.py"), "--config", str(config_file), "--no-browser", *extra]


def test_a_second_copy_on_the_same_database_stops_cleanly(tmp_path):
    """The reported case, end to end with two real processes."""
    database = tmp_path / "live.db"
    port = _free_port()
    first = subprocess.Popen(
        _run_py(tmp_path, "--db", str(database), "--port", str(port)),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=PROJECT,
    )
    try:
        import httpx

        for _ in range(60):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.5)
        else:
            pytest.fail("the first copy did not start")

        second = subprocess.run(
            _run_py(tmp_path, "--db", str(database), "--port", str(port)),
            capture_output=True, text=True, timeout=60, cwd=PROJECT,
        )
        output = second.stdout + second.stderr
        assert second.returncode == 2
        assert "Another copy of the system is already running" in output
        assert f"http://127.0.0.1:{port}/" in output
        # Nothing was started, and nothing crashed.
        for sign in ("scheduler started", "Started server process", "Traceback", "Event loop is closed"):
            assert sign not in output, sign
    finally:
        first.terminate()
        first.wait(timeout=30)


# --------------------------------------------------------------------------- #
# shutting down never raises "Event loop is closed"
# --------------------------------------------------------------------------- #

def test_serving_stops_the_scheduler_while_the_loop_is_alive(db, settings, calendar, registry):
    """What run.py does: pass its own state in, serve, then clean up."""
    import uvicorn

    from backend.api.app import build_app
    from backend.api.state import AppState, set_state
    from backend.scheduler.scheduler import JobScheduler

    registry.sync_to_database(db)
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry,
                     run_startup_jobs=False)
    state.scheduler = JobScheduler(db, settings=settings, calendar=calendar)
    set_state(state)

    server = uvicorn.Server(uvicorn.Config(
        build_app(state), host="127.0.0.1", port=_free_port(), log_level="warning",
    ))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started and state.scheduler.running
    finally:
        server.should_exit = True
        thread.join(timeout=15)

    # Stopped by the app while its loop was running...
    assert not state.scheduler.running
    # ...so run.py's own clean-up after the loop has closed is a no-op.
    state.scheduler.shutdown()
    set_state(None)


def test_shutdown_after_the_loop_closed_does_not_raise(db, settings, calendar):
    import asyncio

    from backend.scheduler.scheduler import JobScheduler

    scheduler = JobScheduler(db, settings=settings, calendar=calendar)

    async def start():
        scheduler.start()

    loop = asyncio.new_event_loop()
    loop.run_until_complete(start())
    loop.close()

    scheduler.shutdown()  # used to raise RuntimeError: Event loop is closed
    assert not scheduler.running


# --------------------------------------------------------------------------- #
# run.py --stop
# --------------------------------------------------------------------------- #

def _kill_tree(proc) -> None:
    """Test clean-up only: make sure nothing a test started outlives it."""
    if proc.poll() is None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
        proc.wait(timeout=30)


def _wait_for_lock(database, *, held: bool, timeout: float = 60) -> bool:
    from backend.utils.instance_lock import InstanceLock

    lock = InstanceLock(database)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lock.probe() is (not held):
            return True
        time.sleep(0.25)
    return False


def _stop(tmp_path, database, *extra):
    return subprocess.run(
        _run_py(tmp_path, "--db", str(database), "--stop", *extra),
        capture_output=True, text=True, timeout=120, cwd=PROJECT,
    )


def test_stop_when_nothing_is_running(tmp_path):
    result = _stop(tmp_path, tmp_path / "idle.db")
    assert result.returncode == 0
    assert "Not running" in result.stdout


@pytest.mark.parametrize("mode", ["dashboard", "collector"])
def test_stop_shuts_a_running_copy_down_cleanly(tmp_path, mode):
    database = tmp_path / f"{mode}.db"
    extra = ["--port", str(_free_port())] if mode == "dashboard" else ["--collector"]
    running = subprocess.Popen(
        _run_py(tmp_path, "--db", str(database), *extra),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=PROJECT,
    )
    try:
        assert _wait_for_lock(database, held=True), "the copy did not start"
        result = _stop(tmp_path, database)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Stopping the running {mode}" in result.stdout
        assert "Stopped cleanly." in result.stdout
        assert "forc" not in result.stdout  # no force needed
        running.wait(timeout=30)
        # Nothing left behind for the next start to trip over.
        assert not Path(f"{database}.pid").exists()
        assert not Path(f"{database}.stop").exists()
    finally:
        _kill_tree(running)


OLD_STYLE = """
import socket, sys, time
sys.path.insert(0, {project!r})
from backend.utils.instance_lock import InstanceLock
lock = InstanceLock({database!r})
assert lock._try_lock()
server = socket.socket()
server.bind(("127.0.0.1", {port}))
server.listen(1)
while True:
    time.sleep(1)
"""


def test_stop_force_stops_a_copy_that_does_not_respond(tmp_path):
    """A copy from before --stop existed: no watcher, no .pid record.

    It is found by the port it listens on, confirmed to be run.py, and
    force-stopped once the grace period runs out.
    """
    database = tmp_path / "old.db"
    port = _free_port()
    script = tmp_path / "old" / "run.py"  # named like the real thing
    script.parent.mkdir()
    script.write_text(OLD_STYLE.format(project=str(PROJECT), database=str(database), port=port))
    running = subprocess.Popen([sys.executable, str(script)], cwd=PROJECT)
    try:
        assert _wait_for_lock(database, held=True)
        result = _stop(tmp_path, database, "--port", str(port), "--stop-wait", "2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Found it by its port ({port})" in result.stdout
        assert "Stopped (forced)" in result.stdout
        assert _wait_for_lock(database, held=False, timeout=10)
    finally:
        _kill_tree(running)


NOT_THE_APP = """
import sys, time
sys.path.insert(0, {project!r})
from backend.utils.instance_lock import InstanceLock
lock = InstanceLock({database!r})  # kept: a dropped lock object releases the lock
assert lock.acquire(mode="dashboard")
while True:
    time.sleep(1)
"""


def test_stop_never_force_stops_anything_but_run_py(tmp_path):
    database = tmp_path / "other.db"
    script = tmp_path / "something_else.py"
    script.write_text(NOT_THE_APP.format(project=str(PROJECT), database=str(database)))
    running = subprocess.Popen([sys.executable, str(script)], cwd=PROJECT)
    try:
        assert _wait_for_lock(database, held=True)
        result = _stop(tmp_path, database, "--stop-wait", "1")
        assert result.returncode == 1
        assert "does not look like run.py" in result.stderr
        assert running.poll() is None, "a process that is not run.py was stopped"
    finally:
        _kill_tree(running)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (r"D:\News\.venv\Scripts\python.exe run.py --port 8000", True),
        (r'"C:\Program Files\py\python.exe" "D:\My Stuff\News\run.py"', True),
        (r"python.exe C:\tmp\old_run.py", False),
        (r"python.exe run.pyc", False),
        (None, False),
    ],
)
def test_run_py_is_matched_exactly(command, expected):
    import run

    assert run._is_run_py(command) is expected


def test_a_leftover_stop_request_does_not_stop_a_new_copy(tmp_path):
    from backend.utils.instance_lock import InstanceLock

    lock = InstanceLock(tmp_path / "db")
    lock.stop_path.write_text("left over")
    assert lock.acquire(mode="dashboard")
    try:
        assert not lock.stop_path.exists()
    finally:
        lock.release()


def test_the_watcher_calls_back_once_when_a_stop_is_requested(tmp_path):
    from backend.utils.instance_lock import InstanceLock

    lock = InstanceLock(tmp_path / "db")
    assert lock.acquire(mode="dashboard")
    called = threading.Event()
    try:
        lock.watch_for_stop(called.set, interval=0.1)
        InstanceLock(tmp_path / "db").request_stop()
        assert called.wait(5)
        assert not lock.stop_path.exists()
    finally:
        lock.release()
