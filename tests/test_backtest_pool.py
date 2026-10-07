"""A basket's strategies several at a time, and each result as it finishes.

What must hold:

* run in worker processes, a basket gives the same results as one at a time,
  in the basket's order;
* each strategy is announced as it begins and its result as it ends, so the
  page can show it while the rest wait;
* the progress counts every strategy's days, ending at the total;
* stopping a run stops its workers;
* the number of workers: the setting, or half the cores (at most 4); one for
  a single strategy.
"""

from __future__ import annotations

import pytest

from backend.backtest import engine, pool
from tests.test_backtest import spec, store  # noqa: F401 - fixture


def strategies():
    return [(f"s{n}", name, spec(legs=legs)) for n, (name, legs) in enumerate([
        ("Calls", [{"side": "SELL", "option_type": "CE", "offset": 0}]),
        ("Puts", [{"side": "SELL", "option_type": "PE", "offset": 0}]),
        ("Straddle", [{"side": "SELL", "option_type": "CE", "offset": 0}, {"side": "SELL", "option_type": "PE", "offset": 0}]),
        ("Wide", [{"side": "SELL", "option_type": "CE", "offset": 2}, {"side": "SELL", "option_type": "PE", "offset": -2}]),
    ])]


def test_workers_give_the_same_results_as_one_at_a_time(store):  # noqa: F811
    alone = engine.run_basket(store, strategies())
    began, ended, seen = [], [], []
    together = engine.run_basket(store, strategies(), workers=2, on_start=began.append,
                                 on_result=lambda index, item: ended.append((index, item["name"])),
                                 progress=lambda done, total: seen.append((done, total)))
    assert [s["name"] for s in together["strategies"]] == ["Calls", "Puts", "Straddle", "Wide"]
    for one, other in zip(alone["strategies"], together["strategies"]):
        assert one["result"]["trades"] == other["result"]["trades"]
    assert together["combined"]["total_pnl"] == alone["combined"]["total_pnl"]
    assert sorted(began) == [0, 1, 2, 3] and sorted(ended) == [(0, "Calls"), (1, "Puts"), (2, "Straddle"), (3, "Wide")]
    assert seen and seen[-1][0] == seen[-1][1] == 12      # 3 days x 4 strategies


def test_one_at_a_time_reports_each_strategy_as_it_ends(store):  # noqa: F811
    events = []
    engine.run_basket(store, strategies()[:2], on_start=lambda i: events.append(("start", i)),
                      on_result=lambda i, item: events.append(("end", i, len(item["result"]["trades"]))))
    assert events == [("start", 0), ("end", 0, 3), ("start", 1), ("end", 1, 3)]


def test_combined_so_far_from_the_finished_strategies(store):  # noqa: F811
    basket = engine.run_basket(store, strategies())
    first_two = engine.combine(basket["strategies"][:2], [s for _, _, s in strategies()[:2]])
    assert first_two["total_pnl"] == pytest.approx(
        sum(s["result"]["total_pnl"] for s in basket["strategies"][:2]), abs=0.05)


def test_stopping_stops_the_workers(store):  # noqa: F811
    with pytest.raises(engine.Cancelled):
        engine.run_basket(store, strategies(), workers=2, progress=lambda done, total: True)


def test_how_many_workers(monkeypatch):
    monkeypatch.setattr(pool.os, "cpu_count", lambda: 16)
    assert pool.workers_for(200) == 4 and pool.workers_for(1) == 1 and pool.workers_for(3) == 3
    assert pool.workers_for(200, setting=2) == 2 and pool.workers_for(200, setting=1) == 1
    monkeypatch.setattr(pool.os, "cpu_count", lambda: 2)
    assert pool.workers_for(200) == 1
