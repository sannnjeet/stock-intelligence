"""One running copy per database - and a way to stop it.

Two copies of the dashboard (or a dashboard and a collector) on the same
database would each run the scheduler - collecting every source twice and
writing the same rows from two processes. Found when a second ``run.py``
started its scheduler and startup catch-up before discovering its port was
taken.

Three files sit beside the database:

``<db>.lock``
    An operating-system file lock, held for the life of the process. The OS
    releases it when the process exits for any reason, crash included, so it
    can never be left stale. Whether it is held is the only reliable answer
    to "is a copy running?".
``<db>.pid``
    Written by the process that holds the lock, right after taking it: its
    process ID, what it is running and when it started. ``run.py --stop``
    reads it to know which process to stop.
``<db>.stop``
    Written by ``run.py --stop``. The running copy checks for it every second
    and shuts down cleanly when it appears, exactly as it would on Ctrl+C.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Callable


class InstanceLock:
    def __init__(self, database_path: str | Path) -> None:
        self.path = Path(f"{database_path}.lock")
        self.info_path = Path(f"{database_path}.pid")
        self.stop_path = Path(f"{database_path}.stop")
        self._handle: IO[str] | None = None

    # --------------------------------------------------------------- the lock

    def _try_lock(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def _unlock(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None

    def acquire(self, **info: Any) -> bool:
        """Take the lock and record who holds it. ``False`` if another process does."""
        if not self._try_lock():
            return False
        # A stop request left behind for an earlier copy must not stop this one.
        self.stop_path.unlink(missing_ok=True)
        record = {
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **info,
        }
        self.info_path.write_text(json.dumps(record), encoding="utf-8")
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        info = self.read_info()
        if info and info.get("pid") == os.getpid():
            self.info_path.unlink(missing_ok=True)
        self._unlock()

    def probe(self) -> bool:
        """Is the lock free? Checked without taking it or touching any file."""
        if not self._try_lock():
            return False
        self._unlock()
        return True

    @property
    def held(self) -> bool:
        return self._handle is not None

    # ------------------------------------------------------------- stopping

    def read_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def request_stop(self) -> None:
        self.stop_path.write_text(
            datetime.now(timezone.utc).isoformat(timespec="seconds"), encoding="utf-8"
        )

    def watch_for_stop(self, on_stop: Callable[[], None], *, interval: float = 1.0) -> threading.Thread:
        """Call ``on_stop`` once when a stop is requested. Runs in a daemon thread."""

        def watch() -> None:
            stopped = threading.Event()
            while not stopped.wait(interval):
                if self._handle is None:
                    return  # released: nothing left to watch for
                if self.stop_path.exists():
                    self.stop_path.unlink(missing_ok=True)
                    on_stop()
                    return

        thread = threading.Thread(target=watch, name="stop-watcher", daemon=True)
        thread.start()
        return thread


__all__ = ["InstanceLock"]
