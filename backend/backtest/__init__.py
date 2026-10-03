"""Backtest options strategies over many past days, from stored minute prices.

:mod:`backend.backtest.engine` replays a strategy - legs chosen by distance
from ATM, entry and exit times, per-leg stop-loss / target and Wait & Trade,
an overall stop-loss / target, and an optional Range Breakout on the index -
day by day through ``market_history.db``, and sums up what it would have
made. :mod:`backend.backtest.rules` buys and sells an ETF or stock (or the best
of a list) by rules on its daily candles; :mod:`backend.backtest.investing` replays
a SIP; :mod:`backend.backtest.charges` prices each order's brokerage, taxes and
fees. Paper only: nothing here can place an order.
"""
