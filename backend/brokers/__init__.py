"""Broker calls: brokers' ratings and target prices, read from news headlines.

Brokers' research reports are not collected directly - the sites that
aggregate them (Trendlyne, for one) do not allow their data to be copied
into another database. What *is* collected is the news: Moneycontrol, ET,
Mint, Financial Express and others publish each notable call as a headline
("Buy Petronet LNG; target of Rs 362: Motilal Oswal", "Nomura initiates
coverage on Allied Blenders with Buy"). :mod:`backend.brokers.calls` reads
those headlines into structured calls; :mod:`backend.brokers.board` serves
them as the Hot Stocks tab's Upgrades & Downgrades board, each linked to the
article it came from.
"""
