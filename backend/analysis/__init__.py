"""Market analysis for the Market tab's Analysis view.

* :mod:`backend.analysis.indices` - index trend, momentum, the VIX regime,
  seasonality and opening gaps, from the stored daily candles;
* :mod:`backend.analysis.expiry` - how weekly expiry days behave, from the
  stored minute prices of the options;
* :mod:`backend.analysis.sectors` - sector performance over 1, 5 and 20
  sessions, from NSE's end-of-day file.

All of it reads only stored data (``market_history.db`` and the main
database), so it keeps working when no Dhan plan is active. Every figure is
a description of the past - what happened - not a forecast.
"""
