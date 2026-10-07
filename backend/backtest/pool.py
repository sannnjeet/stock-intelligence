"""A basket's strategies several at a time, each in its own process.

A backtest replays every minute of every day in Python, so one strategy keeps one
CPU core busy; a basket of 200 on a server with spare cores finishes several times
sooner with a few running side by side. Each worker opens the price history itself
(``market_history.db``, read) and is handed the trading calendar once; strategies
are given out in the basket's order, so the first ones finish first, and each
result comes back as soon as it is done (:func:`backend.backtest.engine.run_basket`).

Windows starts a worker as a fresh Python ("spawn"): it imports this module, not
the dashboard - ``run.py`` starts only under ``__main__``.
"""

from __future__ import annotations

import multiprocessing
import os
import queue as queue_module
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from typing import Any, Callable

from backend.backtest import engine
from backend.market_data.history_store import HistoryStore

#: At most this many at once, whatever the cores: the server is shared.
MOST_WORKERS = 4


def workers_for(count: int, setting: int = 0) -> int:
    """How many strategies to run at once: ``setting`` (``backtest.workers``), or with 0 half the
    cores, at most 4 - and one for a single strategy."""
    if count < 2:
        return 1
    wanted = setting or min(MOST_WORKERS, (os.cpu_count() or 2) // 2)
    return max(1, min(wanted, count))


# --------------------------------------------------------------------------- #
# in each worker
# --------------------------------------------------------------------------- #

_store: HistoryStore | None = None
_calendar: Any = None
_stop: Any = None
_updates: Any = None


def _begin(path: str, calendar: Any, stop: Any, updates: Any) -> None:
    global _store, _calendar, _stop, _updates
    _store, _calendar, _stop, _updates = HistoryStore(path), calendar, stop, updates


def _play(index: int, spec: Any) -> tuple[int, dict[str, Any]]:
    """One strategy: tells the dashboard it began, how far it is (twice a second at most), and
    stops at the next day once the run is stopped."""
    _updates.put((index, 0, 0))
    last = [0.0]

    def progress(done: int, total: int) -> bool:
        now = time.monotonic()
        if done == total or now - last[0] >= 0.5:
            last[0] = now
            _updates.put((index, done, total))
        return _stop.is_set()

    if isinstance(spec, engine.Spec):
        return index, engine.run(_store, spec, _calendar, progress=progress)
    return index, spec.run(_store, _calendar, progress=progress)


# --------------------------------------------------------------------------- #
# in the dashboard
# --------------------------------------------------------------------------- #

def run_all(store: HistoryStore, specs: list[Any], calendar: Any, *, workers: int, tally: Any,
            progress: Callable[[int, int], bool | None] | None,
            on_start: Callable[[int], None] | None,
            on_result: Callable[[int, dict[str, Any]], None]) -> None:
    """Run ``specs`` ``workers`` at a time; ``on_result(index, result)`` as each finishes. A
    strategy's error ends the run (as one at a time); so does ``progress`` answering True
    (:class:`engine.Cancelled`)."""
    context = multiprocessing.get_context("spawn")
    stop, updates = context.Event(), context.Queue()
    begun: set[int] = set()

    def began(index: int) -> None:
        if index not in begun:
            begun.add(index)
            if on_start is not None:
                on_start(index)

    def drain() -> bool:
        """The workers' news so far; True when the run is to stop."""
        stopping = False
        while True:
            try:
                index, done, total = updates.get_nowait()
            except queue_module.Empty:
                return stopping
            began(index)
            if total:
                tally.set(index, done, total)
                if progress is not None and progress(*tally.days()):
                    stopping = True

    pool = ProcessPoolExecutor(max_workers=workers, mp_context=context, initializer=_begin,
                               initargs=(str(store.path), calendar, stop, updates))
    try:
        waiting = {pool.submit(_play, index, spec) for index, spec in enumerate(specs)}
        while waiting:
            finished, waiting = wait(waiting, timeout=0.3, return_when=FIRST_COMPLETED)
            stopping = drain()
            for future in sorted(finished, key=lambda f: f.result()[0] if not f.exception() else -1):
                index, result = future.result()
                began(index)
                on_result(index, result)
            if stopping:
                raise engine.Cancelled()
    except BaseException:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)
        updates.close()


__all__ = ["MOST_WORKERS", "run_all", "workers_for"]
