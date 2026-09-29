"""Historical analytics tests (Phase 9).

What these hold the history layer to:

* **Timing is decided by the NSE session**, not by "the next day": an event
  after Friday's close reacts on Monday; one on a holiday on the session
  after it.
* **Returns are chained through NSE's PREV_CLOSE**, so an ex-date adjustment
  does not read as a crash - and a session missing from the stored files
  stops the measurement instead of silently dropping its move.
* **Nothing is estimated.** A horizon that has not happened is NULL, never 0,
  and every missing number has a stated reason.
* **An observation is a stock-session.** Five events on one crash day count
  once; listing days and compliance paperwork are set aside.
* **Statistics refuse small samples**, headline claims come only from
  groups that are not small, and nothing is worded as a cause.

Fixture dates are 2025, which the test calendar covers completely:
Fri 15 Aug (Independence Day) and Wed 27 Aug (Ganesh Chaturthi) are holidays.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

import pytest

from backend.database.repositories.events import EventRepository
from backend.database.repositories.market import DailyQuoteRepository
from backend.database.repositories.securities import SecurityRepository
from backend.history.analytics import HistoryAnalytics, dedupe
from backend.history.backtest import STANDING_CAVEATS, BacktestRule, run_backtest
from backend.history.reactions import (
    MAX_HORIZON,
    STATUS_AWAITING,
    STATUS_BEFORE_HISTORY,
    STATUS_COMPLETE,
    STATUS_NO_CALENDAR,
    STATUS_NO_PRICE,
    STATUS_NO_TIME,
    STATUS_PARTIAL,
    STATUS_UNLINKED,
    ReactionCalculator,
)
from backend.history.stats import SampleRule, describe, share, spearman
from backend.models.enums import ConfirmationStatus, Sentiment
from backend.ranking.importance import ImportanceScorer
from backend.utils.timeutils import IST, now_utc, to_db

#: Words no answer, reading or caveat may use: they claim a cause.
CAUSAL = ("caused", "because of", "due to", "driven by", "led to", "triggered", "resulted in")

START, END = date(2025, 8, 1), date(2025, 9, 19)


def at(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=IST)


class Market:
    """Builds stored securities, prices and events for one test."""

    def __init__(self, db, calendar):
        self.db = db
        self.calendar = calendar
        self.securities = SecurityRepository(db)
        self.quotes = DailyQuoteRepository(db)
        self.events = EventRepository(db)
        self.days = calendar.trading_days_between(START, END)
        self._n = 0

    def security(self, symbol: str, *, series: str = "EQ") -> int:
        self._n += 1
        security_id, _, _ = self.securities.upsert_from_exchange(
            isin=f"INE{self._n:03d}A01010",
            nse_symbol=symbol,
            company_name=f"{symbol.title()} Limited",
            series=series,
        )
        return security_id

    def prices(
        self,
        security_id: int,
        closes: dict[date, float],
        *,
        opens: dict[date, float] | None = None,
        volumes: dict[date, int] | None = None,
        prev_closes: dict[date, float] | None = None,
        days: list[date] | None = None,
        default_close: float = 100.0,
        default_volume: int = 1_000_000,
    ) -> None:
        """A continuous price path: each PREV_CLOSE is the last stored close."""
        previous = default_close
        for day in days or self.days:
            close = closes.get(day, previous)
            prev = (prev_closes or {}).get(day, previous)
            self.quotes.store(
                security_id=security_id,
                trading_date=day.isoformat(),
                prev_close=prev,
                open=(opens or {}).get(day, close),
                high=max(close, (opens or {}).get(day, close)) * 1.01,
                low=min(close, (opens or {}).get(day, close)) * 0.99,
                close=close,
                volume=(volumes or {}).get(day, default_volume),
                provider="test",
            )
            previous = close

    def flat_market(self, count: int = 9, *, moves: dict[date, float] | None = None) -> None:
        """``count`` EQ stocks that all move by ``moves[day]`` percent."""
        for i in range(count):
            security_id = self.security(f"MKT{i}")
            closes, level = {}, 100.0
            for day in self.days:
                level *= 1 + (moves or {}).get(day, 0.0) / 100
                closes[day] = level
            self.prices(security_id, closes)

    def event(
        self,
        security_id: int | None,
        when: datetime | None,
        *,
        key: str | None = None,
        precision: str = "exact",
        event_type: str | None = "big_order",
        sentiment: Sentiment | None = Sentiment.POSITIVE,
        headline: str = "Company wins a Rs 500 crore order",
        status: ConfirmationStatus = ConfirmationStatus.CONFIRMED,
        category: str | None = "business_event",
    ) -> int:
        self._n += 1
        event_id = self.events.create(
            event_key=key or f"ev-{self._n}",
            canonical_headline=headline,
            confirmation_status=status,
            event_at=when,
            event_at_precision=precision if when else None,
            event_type=event_type,
            category=category,
            sentiment=sentiment,
        )
        self.events.update_by_id(
            event_id, {"primary_security_id": security_id, "source_count": 1}
        )
        return event_id

    def rebuild(self, *, calendar=None, scorer=None):
        return ReactionCalculator(self.db, calendar or self.calendar, scorer=scorer).rebuild()

    def reaction(self, event_id: int) -> dict:
        row = self.db.query_one("SELECT * FROM event_reactions WHERE event_id = ?", [event_id])
        assert row is not None
        return dict(row)


@pytest.fixture
def market(db, calendar):
    return Market(db, calendar)


# --------------------------------------------------------------------------- #
# when could the market first react?
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("moment", "precision", "timing", "reaction", "ambiguous"),
    [
        (at(date(2025, 8, 20), 7, 40), "exact", "pre_open", date(2025, 8, 20), False),
        (at(date(2025, 8, 20), 11, 0), "exact", "during_session", date(2025, 8, 20), False),
        (at(date(2025, 8, 20), 16, 10), "exact", "after_close", date(2025, 8, 21), False),
        # Friday after the close reacts on Monday - never "tomorrow".
        (at(date(2025, 8, 22), 18, 0), "exact", "after_close", date(2025, 8, 25), False),
        # A Saturday event reacts on Monday.
        (at(date(2025, 8, 23), 10, 0), "exact", "non_trading_day", date(2025, 8, 25), False),
        # Thursday after close, with Friday 15 Aug a holiday: Monday 18 Aug.
        (at(date(2025, 8, 14), 17, 0), "exact", "after_close", date(2025, 8, 18), False),
        # Known to the day only: before or after the close is unknowable.
        (at(date(2025, 8, 20), 0, 0), "day", "time_unknown", date(2025, 8, 20), True),
        # An hour-precision time straddling the 09:15 open is ambiguous.
        (at(date(2025, 8, 20), 9, 0), "hour", "pre_open", date(2025, 8, 20), True),
        (at(date(2025, 8, 20), 11, 0), "hour", "during_session", date(2025, 8, 20), False),
    ],
)
def test_the_reaction_session_follows_the_nse_calendar(
    db, calendar, moment, precision, timing, reaction, ambiguous
):
    calc = ReactionCalculator(db, calendar)
    assert calc.classify(moment, precision) == (timing, reaction, ambiguous)


# --------------------------------------------------------------------------- #
# what the stock did
# --------------------------------------------------------------------------- #

@pytest.fixture
def order_win(market):
    """ALPHA reacts to an after-close order win; the market rises 1% that day."""
    d = market.days
    reaction_day = date(2025, 8, 21)
    market.flat_market(moves={reaction_day: 1.0})
    alpha = market.security("ALPHA")
    i = d.index(reaction_day)
    closes = {reaction_day: 110.0, d[i + 1]: 115.5, d[i + 3]: 121.0, d[i + 5]: 99.0, d[i + 10]: 104.5}
    market.prices(
        alpha,
        closes,
        opens={reaction_day: 108.0},
        volumes={reaction_day: 5_000_000},
    )
    event = market.event(alpha, at(date(2025, 8, 20), 18, 0))
    market.rebuild()
    return {"event": event, "alpha": alpha, "day": reaction_day, "days": d, "i": i}


def test_the_reaction_is_measured_from_the_close_before_the_event(market, order_win):
    r = market.reaction(order_win["event"])
    assert r["status"] == STATUS_COMPLETE
    assert r["event_timing"] == "after_close"
    assert r["reaction_date"] == "2025-08-21"
    assert r["ref_date"] == "2025-08-20"
    assert r["ref_close"] == pytest.approx(100.0)
    assert r["gap_pct"] == pytest.approx(8.0)
    assert r["ret_d0"] == pytest.approx(10.0)
    assert r["intraday_d0"] == pytest.approx((110 / 108 - 1) * 100)


def test_later_horizons_are_counted_in_sessions_not_days(market, order_win):
    """+3 skips the weekend and +5 skips the 27 Aug holiday."""
    r = market.reaction(order_win["event"])
    assert r["ret_d1"] == pytest.approx(15.5)
    assert r["ret_d3"] == pytest.approx(21.0)
    assert r["ret_d5"] == pytest.approx(-1.0)
    assert r["ret_d10"] == pytest.approx(4.5)
    # From the reaction session's open - what acting at once would have seen.
    assert r["open_ret_d1"] == pytest.approx((115.5 / 108 - 1) * 100)


def test_the_market_is_subtracted_over_the_same_sessions(market, order_win):
    r = market.reaction(order_win["event"])
    assert r["market_ret_d0"] == pytest.approx(1.0)
    assert r["excess_ret_d0"] == pytest.approx(9.0)
    # The market stayed flat after, so the +1 excess keeps the 1% gap.
    assert r["excess_ret_d1"] == pytest.approx(15.5 - 1.0)


def test_volume_is_judged_against_the_stocks_own_baseline(market, order_win):
    r = market.reaction(order_win["event"])
    assert r["avg_volume_ref"] == pytest.approx(1_000_000)
    assert r["volume_ratio_d0"] == pytest.approx(5.0)


def test_the_largest_move_within_ten_sessions_is_located(market, order_win):
    r = market.reaction(order_win["event"])
    assert r["peak_ret_d10"] == pytest.approx(21.0)
    assert r["peak_session_d10"] == 3


def test_an_adjusted_prev_close_does_not_read_as_a_crash(market):
    """A 1:1 bonus halves the price. NSE halves PREV_CLOSE the same day."""
    market.flat_market()
    beta = market.security("BETA")
    d = market.days
    ex = d.index(date(2025, 8, 25))
    closes = {d[ex]: 51.0}
    market.prices(beta, closes, prev_closes={d[ex]: 50.0})
    event = market.event(beta, at(date(2025, 8, 21), 18, 0))
    market.rebuild()

    r = market.reaction(event)
    # 22 Aug is the reaction session; 25 Aug is +1 - the ex-date.
    assert r["ret_d1"] == pytest.approx(2.0)  # 51 / 50, not 51 / 100


def test_a_horizon_that_has_not_happened_is_null_not_zero(market):
    market.flat_market()
    alpha = market.security("ALPHA")
    market.prices(alpha, {})
    last = market.days[-1]
    event = market.event(alpha, at(market.days[-3], 18, 0))
    market.rebuild()

    r = market.reaction(event)
    assert r["status"] == STATUS_PARTIAL
    assert r["reaction_date"] == market.days[-2].isoformat()
    assert r["ret_d1"] is not None
    assert r["ret_d3"] is None and r["ret_d10"] is None
    assert "1 of 10 later sessions" in r["status_reason"]
    assert last.isoformat() >= r["reaction_date"]


def test_a_day_without_a_row_stops_the_horizons_with_its_reason(market):
    """A suspended stock's missing day is not a flat day."""
    market.flat_market()
    alpha = market.security("ALPHA")
    suspended = date(2025, 8, 26)
    market.prices(alpha, {}, days=[d for d in market.days if d != suspended])
    event = market.event(alpha, at(date(2025, 8, 20), 18, 0))
    market.rebuild()

    r = market.reaction(event)
    assert r["status"] == STATUS_COMPLETE
    assert r["ret_d1"] is not None
    assert r["ret_d3"] is None
    assert "2025-08-26" in r["status_reason"]


@pytest.mark.parametrize(
    ("setup", "status"),
    [
        ("after_last_file", STATUS_AWAITING),
        ("before_first_file", STATUS_BEFORE_HISTORY),
        ("no_time", STATUS_NO_TIME),
        ("uncovered_year", STATUS_NO_CALENDAR),
        ("no_row", STATUS_NO_PRICE),
    ],
)
def test_every_unmeasured_event_says_why(market, setup, status):
    market.flat_market()
    alpha = market.security("ALPHA")
    market.prices(alpha, {}, days=market.days if setup != "no_row" else market.days[:5])
    when = {
        "after_last_file": at(END + timedelta(days=5), 10),
        "before_first_file": at(date(2025, 7, 10), 10),
        "no_time": None,
        "uncovered_year": at(date(2019, 3, 5), 10),
        "no_row": at(date(2025, 8, 20), 18),
    }[setup]
    event = market.event(alpha, when)
    market.rebuild()

    r = market.reaction(event)
    assert r["status"] == status
    assert r["status_reason"]
    assert r["ret_d0"] is None


def test_a_relinked_event_is_recomputed_and_an_unlinked_one_says_so(market, order_win):
    market.events.update_by_id(order_win["event"], {"primary_security_id": None})
    market.rebuild()
    assert market.reaction(order_win["event"])["status"] == STATUS_UNLINKED
    assert market.reaction(order_win["event"])["ret_d0"] is None


def test_the_rebuild_is_repeatable(market, order_win):
    before = market.reaction(order_win["event"])
    market.rebuild()
    after = market.reaction(order_win["event"])
    before.pop("computed_at"), after.pop("computed_at")
    assert before == after


# --------------------------------------------------------------------------- #
# NSE's data over an incomplete calendar
# --------------------------------------------------------------------------- #

def _calendar_without(calendar, missing: date):
    """The same calendar with one holiday forgotten - like the 2026 file."""
    from backend.market_calendar.trading_calendar import TradingCalendar

    return TradingCalendar(
        holidays={d: h for d, h in calendar._holidays.items() if d != missing},
        special_sessions=calendar._special,
        years_loaded=calendar.years_loaded,
        weekend_days=(5, 6),
        min_holidays_per_year=1,
        strict_unknown_years=True,
        session_open=time(9, 15),
        session_close=time(15, 30),
    )


def test_a_forgotten_holiday_is_recognised_from_nses_own_prices(market, calendar):
    """The calendar says 27 Aug traded; no file exists and 28 Aug's PREV_CLOSE
    continues from 26 Aug, so nothing traded - 28 Aug is the reaction session."""
    market.flat_market()
    alpha = market.security("ALPHA")
    market.prices(alpha, {date(2025, 8, 28): 120.0})
    event = market.event(alpha, at(date(2025, 8, 26), 18, 0))
    market.rebuild(calendar=_calendar_without(calendar, date(2025, 8, 27)))

    r = market.reaction(event)
    assert r["reaction_date"] == "2025-08-28"
    assert r["ret_d0"] == pytest.approx(20.0)
    assert "no session between 2025-08-26 and 2025-08-28" in r["status_reason"]


def test_a_session_missing_from_the_files_stops_the_measurement(market):
    """A real session with no stored file breaks PREV_CLOSE market-wide.

    Chaining straight across it would silently drop that session's move."""
    lost = date(2025, 8, 26)
    kept = [d for d in market.days if d != lost]
    for i in range(9):
        sid = market.security(f"MKT{i}")
        # Everyone moved on the lost day, so the next PREV_CLOSE is 105.
        market.prices(sid, {}, days=kept, prev_closes={date(2025, 8, 28): 105.0})
    alpha = market.security("ALPHA")
    market.prices(alpha, {}, days=kept, prev_closes={date(2025, 8, 28): 105.0})
    event = market.event(alpha, at(date(2025, 8, 21), 18, 0))
    market.rebuild()

    r = market.reaction(event)
    assert r["ret_d1"] is not None          # 25 Aug
    assert r["ret_d3"] is None              # would span the lost 26 Aug
    assert "missing from the stored files" in r["status_reason"]


# --------------------------------------------------------------------------- #
# confounders
# --------------------------------------------------------------------------- #

def test_a_listing_session_is_flagged(market):
    """On listing day PREV_CLOSE is the issue price, not a traded close."""
    market.flat_market()
    newco = market.security("NEWCO")
    listing = date(2025, 8, 21)
    market.prices(
        newco, {listing: 175.0},
        prev_closes={listing: 100.0},
        days=[d for d in market.days if d >= listing],
    )
    event = market.event(newco, at(listing, 10, 5), event_type="ipo", category="corporate_action")
    market.rebuild()
    r = market.reaction(event)
    assert r["listing_session"] == 1


def test_several_events_on_one_session_share_one_observation(market, order_win):
    """Five events on one crash day are one reaction, not five."""
    for n in range(4):
        market.event(
            order_win["alpha"], at(date(2025, 8, 20), 18, n + 1),
            event_type=None, sentiment=None, headline=f"Alpha shares jump, report {n}",
        )
    market.rebuild()
    rows = market.db.query(
        "SELECT cluster_size, cluster_lead, event_type FROM event_reactions "
        "WHERE security_id = ? AND reaction_date = '2025-08-21'",
        [order_win["alpha"]],
    )
    assert len(rows) == 5
    assert all(r["cluster_size"] == 5 for r in rows)
    leads = [r for r in rows if r["cluster_lead"]]
    # The typed, substantive event represents the session.
    assert len(leads) == 1 and leads[0]["event_type"] == "big_order"

    analytics = HistoryAnalytics(market.db, _settings(market))
    assert len(dedupe(analytics.observations())) == 1


def test_compliance_paperwork_is_set_aside_but_a_typed_event_is_not(db, market, registry):
    from backend.database.repositories.sources import SourceRepository
    from backend.models.enums import BackfillCapability, SourceTier

    registry.sync_to_database(db)
    source = SourceRepository(db).register(
        name="nse_hist", adapter="nse_announcements", source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.DATE_RANGE,
    )
    market.flat_market()
    alpha = market.security("ALPHA")
    market.prices(alpha, {})
    paperwork = market.event(alpha, at(date(2025, 8, 20), 18), event_type=None, category=None)
    typed = market.event(alpha, at(date(2025, 8, 21), 18))
    stamp = to_db(now_utc())
    for n, event_id in enumerate((paperwork, typed)):
        article = db.insert("articles", {
            "source_id": source, "original_headline": "Closure of Trading Window",
            "detected_at": stamp, "status": "CONFIRMED", "created_at": stamp, "updated_at": stamp,
        })
        db.insert("article_events", {
            "article_id": article, "event_id": event_id, "role": "canonical", "added_at": stamp,
        })
        db.insert("announcements", {
            "source_id": source, "exchange": "NSE", "external_id": f"x{n}",
            "subject": "has informed the Exchange regarding the Trading Window closure",
            "category": "Trading Window", "article_id": article,
            "detected_at": stamp, "created_at": stamp,
        })
    market.rebuild()
    assert market.reaction(paperwork)["procedural"] == 1
    assert market.reaction(typed)["procedural"] == 0


def test_was_watched_follows_the_watchlist_window(market, order_win):
    stamp = to_db(at(date(2025, 8, 18), 12))
    market.db.insert("watchlist", {
        "security_id": order_win["alpha"], "added_at": stamp,
        "removed_at": to_db(at(date(2025, 8, 29), 12)),
        "pinned": 0, "created_at": stamp, "updated_at": stamp,
    })
    market.rebuild()
    assert market.reaction(order_win["event"])["was_watched"] == 1


# --------------------------------------------------------------------------- #
# importance, as ranked at the time
# --------------------------------------------------------------------------- #

def test_the_stored_score_leaves_out_the_reaction_it_is_judged_against(market, order_win, settings):
    scorer = ImportanceScorer.from_settings(settings)
    market.rebuild(scorer=scorer)
    stored = market.reaction(order_win["event"])["importance_score"]

    event = dict(market.db.query_one("SELECT * FROM events WHERE id = ?", [order_win["event"]]))
    expected = scorer.score(
        event, now=datetime.fromisoformat(event["event_at"]), has_market_data=False
    )
    assert stored == pytest.approx(expected.value)
    assert any("abnormal_reaction" in f for f in expected.unavailable_factors)
    # Recency taken at the event's own time: an old event is not marked down.
    assert expected.factors.get("recency") == pytest.approx(float(dict(settings.ranking.weights)["recency"]))


# --------------------------------------------------------------------------- #
# statistics that refuse small samples
# --------------------------------------------------------------------------- #

def test_below_the_minimum_only_the_count_is_given():
    stat = describe([1.0, 2.0, 3.0], SampleRule(min_sample=5, small_sample=20))
    assert stat["n"] == 3 and stat["sufficient"] is False
    assert "mean" not in stat and "median" not in stat
    assert "at least 5" in stat["warning"]


def test_a_small_sample_carries_a_warning():
    stat = describe(range(8), SampleRule(min_sample=5, small_sample=20))
    assert stat["sufficient"] is True
    assert stat["median"] == pytest.approx(3.5)
    assert "small sample" in stat["warning"]


def test_a_missing_value_is_dropped_not_treated_as_zero():
    stat = describe([None, None, 2.0, 2.0, 2.0, 2.0, 2.0], SampleRule(5, 20))
    assert stat["n"] == 5 and stat["missing"] == 2
    assert stat["mean"] == pytest.approx(2.0)


def test_share_applies_the_same_rule():
    assert share([True, False], SampleRule(5, 20))["sufficient"] is False
    result = share([True] * 3 + [False] * 3 + [None], SampleRule(5, 20))
    assert result["n"] == 6 and result["share"] == pytest.approx(0.5)


def test_spearman():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 1, 1, 1], [1, 2, 3, 4]) is None
    assert spearman([1, 2], [1, 2]) is None


# --------------------------------------------------------------------------- #
# analytics
# --------------------------------------------------------------------------- #

def _settings(market):
    from backend.config import paths
    from backend.config.settings import load_settings

    return load_settings(paths.CONFIG_FILE, use_env=False)


@pytest.fixture
def many(market, settings):
    """Twenty-four stocks with big-order events, twelve with management changes."""
    d = market.days
    reaction_day = date(2025, 8, 21)
    # Enough flat stocks that the 36 test stocks cannot move the market
    # median themselves - as 2,300 real ones cannot.
    market.flat_market(count=60)
    orders, changes = [], []
    for n in range(24):
        sid = market.security(f"ORD{n}")
        market.prices(sid, {reaction_day: 100.0 + (n % 6) + 1})  # all rise 1-6%
        orders.append(market.event(sid, at(date(2025, 8, 20), 18)))
    for n in range(12):
        sid = market.security(f"MGT{n}")
        market.prices(sid, {reaction_day: 99.0})
        changes.append(market.event(
            sid, at(date(2025, 8, 20), 18), event_type="management_change",
            sentiment=Sentiment.NEGATIVE, category="business_event",
        ))
    market.rebuild(scorer=ImportanceScorer.from_settings(settings))
    return {"orders": orders, "changes": changes, "analytics": HistoryAnalytics(market.db, settings, market.calendar)}


def test_what_followed_each_event_type(many):
    table = many["analytics"].by_event_type(horizon=0)
    by_type = {g["event_type"]: g for g in table["groups"]}
    orders = by_type["big_order"]
    assert orders["observations"] == 24
    assert orders["excess_return"]["sufficient"] is True
    assert orders["excess_return"]["share_positive"] == pytest.approx(1.0)
    # Twelve is enough for figures, with a small-sample warning.
    assert "small sample" in by_type["management_change"]["excess_return"]["warning"]


def test_a_headline_claim_comes_only_from_a_group_that_is_not_small(many):
    q1 = many["analytics"].questions()[0]
    assert "Big order" in q1["answer"]
    assert "Management change" not in q1["answer"]


def test_the_five_questions_are_answered_without_claiming_a_cause(many):
    questions = many["analytics"].questions()
    assert [q["id"] for q in questions] == [
        "similar_announcements", "stock_reactions", "unusual_volume",
        "movement_before_news", "move_duration",
    ]
    for q in questions:
        assert q["answer"] and q["basis"]
        text = q["answer"].lower()
        for word in CAUSAL:
            assert word not in text, f"{q['id']}: '{word}'"


def test_intraday_answers_say_they_need_a_live_feed(many):
    by_id = {q["id"]: q for q in many["analytics"].questions()}
    assert "live feed" in by_id["move_duration"]["answer"]


def test_similar_events_are_only_earlier_ones(market, many):
    later_stock = market.security("LATER")
    market.prices(later_stock, {})
    later = market.event(later_stock, at(date(2025, 9, 10), 18))
    market.rebuild()

    first = many["orders"][0]
    tiers = {t["tier"]: t for t in many["analytics"].similar(first)["tiers"]}
    # Every other order was published at the same moment, not before it.
    assert tiers["any stock"]["observations"] == 0

    tiers = {t["tier"]: t for t in many["analytics"].similar(later)["tiers"]}
    assert tiers["any stock"]["observations"] == 24
    assert tiers["same stock"]["observations"] == 0


def test_similar_events_match_sentiment_when_the_event_has_one(market, many):
    sid = market.security("NEGORDER")
    market.prices(sid, {})
    negative = market.event(sid, at(date(2025, 9, 10), 18), sentiment=Sentiment.NEGATIVE)
    market.rebuild()
    detail = many["analytics"].similar(negative)
    assert "negative sentiment" in detail["rule"]
    assert {t["tier"]: t["observations"] for t in detail["tiers"]}["any stock"] == 0


def test_an_untyped_event_has_nothing_to_compare_with(market, many):
    sid = market.security("UNTYPED")
    market.prices(sid, {})
    event = market.event(sid, at(date(2025, 9, 10), 18), event_type=None)
    market.rebuild()
    assert many["analytics"].similar(event)["available"] is False


def test_the_calibration_reading_is_evidence_not_cause(many):
    result = many["analytics"].calibration(horizon=0)
    assert result["observations"] == 36
    assert "Spearman" in result["reading"]
    for word in CAUSAL:
        assert word not in result["reading"].lower()
    by_label = {row["sentiment"]: row for row in result["sentiment"]}
    # The positive-labelled orders all rose; the negative management changes fell.
    assert by_label["Positive"]["direction_agreed"]["share"] == pytest.approx(1.0)
    assert by_label["Negative"]["direction_agreed"]["share"] == pytest.approx(1.0)


def test_search_keeps_an_events_own_fields_when_it_has_no_reaction(market, many):
    """The reaction table repeats event columns; NULLs there must not win."""
    unlinked = market.event(None, at(date(2025, 9, 1), 10), headline="Unplaced rumour")
    rows = many["analytics"].search(text="Unplaced rumour")
    assert len(rows) == 1
    row = rows[0]
    assert row["event_id"] == unlinked
    assert row["event_type"] == "big_order"
    assert row["confirmation_status"] == "CONFIRMED"
    assert row["reaction_status"] == "no_security"


def test_search_can_ask_for_measured_reactions_only(many):
    rows = many["analytics"].search(event_type="big_order", measured_only=True)
    assert len(rows) == 24
    assert all(r["ret_d0"] is not None for r in rows)


def test_a_watched_stock_is_measured_from_the_close_after_it_was_added(market, many):
    sid = market.security("WATCHED")
    d = market.days
    market.prices(sid, {date(2025, 8, 21): 110.0})
    stamp = to_db(at(date(2025, 8, 20), 16, 0))  # after 20 Aug's close
    market.db.insert("watchlist", {
        "security_id": sid, "added_at": stamp, "pinned": 0,
        "created_at": stamp, "updated_at": stamp,
    })
    entry = next(
        e for e in many["analytics"].watchlist_after_added()["entries"]
        if e["nse_symbol"] == "WATCHED"
    )
    # Added after 20 Aug's close: the first session watched through is 21 Aug.
    assert entry["ret_s1"] == pytest.approx(10.0)


# --------------------------------------------------------------------------- #
# backtests
# --------------------------------------------------------------------------- #

def test_a_backtest_describes_what_followed_and_carries_its_caveats(many):
    result = run_backtest(many["analytics"], BacktestRule(event_types=["big_order"], horizon=0))
    assert result["observations"] == 24
    assert result["return"]["share_positive"] == pytest.approx(1.0)
    for caveat in STANDING_CAVEATS:
        assert caveat in result["caveats"]
    assert any("overnight gap" in c for c in result["caveats"])
    for caveat in result["caveats"]:
        for word in CAUSAL:
            assert word not in caveat.lower() or "do not show" in caveat.lower()


def test_the_open_basis_gives_no_market_adjusted_figure(many):
    result = run_backtest(many["analytics"], BacktestRule(event_types=["big_order"], horizon=1, basis="open"))
    assert result["excess_return"] is None
    assert any("close to close" in c for c in result["caveats"])


def test_a_backtest_filters(many):
    none = run_backtest(many["analytics"], BacktestRule(event_types=["big_order"], sentiments=["negative"]))
    assert none["observations"] == 0
    some = run_backtest(many["analytics"], BacktestRule(sentiments=["negative"], horizon=0))
    assert some["observations"] == 12


def test_a_backtest_leaves_out_what_has_not_happened_rather_than_zero(many):
    result = run_backtest(many["analytics"], BacktestRule(event_types=["big_order"], horizon=10))
    assert result["measured_at_horizon"] == 24  # history runs long enough
    path = {p["horizon"]: p for p in result["path"]}
    assert path[10]["n"] == 24


@pytest.mark.parametrize(
    "rule",
    [
        BacktestRule(horizon=2),
        BacktestRule(basis="midpoint"),
        BacktestRule(timings=["lunchtime"]),
        BacktestRule(date_from=date(2025, 9, 1), date_to=date(2025, 8, 1)),
    ],
)
def test_an_invalid_rule_is_refused(many, rule):
    with pytest.raises(ValueError):
        run_backtest(many["analytics"], rule)


# --------------------------------------------------------------------------- #
# a regulation citation is not an event
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("Pursuant to SEBI (Prohibition of Insider Trading) Regulations, 2015 the Trading Window", False),
        ("Intimation under Regulation 30 of SEBI (Listing Obligations and Disclosure Requirements) Regulations, 2015", False),
        ("Disclosure under Regulation 29(2) of SEBI (SAST) Regulations, 2011", False),
        ("as per SEBI (LODR) the company", False),
        ("pursuant to SEBI circular no. SEBI/HO/CFD/CMD1/CIR/P/2019/140", False),
        ("Regulation 30 of SEBI (Listing Obligations Disclosure Re", False),  # truncated
        ("SEBI imposes Rs 5 lakh penalty on promoter", True),
        ("Sebi bars 12 entities from securities market", True),
        ("Securities and Exchange Board of India (SEBI) imposes penalty", True),
    ],
)
def test_citations_are_stripped_and_actions_kept(text, kept):
    from backend.categorization.citations import strip_regulatory_citations

    stripped = strip_regulatory_citations(text).lower()
    assert ("sebi" in stripped or "securities and exchange board" in stripped) is kept


def test_a_trading_window_closure_is_not_a_sebi_event(db):
    from backend.categorization.keywords import KeywordClassifier

    clf = KeywordClassifier.from_database(db)
    closure = clf.classify(
        "XYZ Limited has informed the Exchange regarding the Trading Window closure "
        "pursuant to SEBI (Prohibition of Insider Trading) Regulations, 2015"
    )
    assert closure.event_type is None or closure.event_type.value != "sebi"

    action = clf.classify("SEBI imposes Rs 10 lakh penalty on XYZ promoters")
    assert action.event_type is not None and action.event_type.value == "sebi"


def test_a_sast_disclosure_is_not_an_acquisition(db):
    from backend.categorization.keywords import KeywordClassifier

    clf = KeywordClassifier.from_database(db)
    result = clf.classify(
        "The Exchange has received the disclosure under Regulation 29(2) of SEBI "
        "(Substantial Acquisition of Shares and Takeovers) Regulations, 2011"
    )
    assert result.event_type is None or result.event_type.value != "acquisition"


def test_migration_015_changes_only_what_citations_typed(db, registry):
    from backend.database.migrations import _migration_015_citations_are_not_events
    from backend.database.repositories.sources import SourceRepository
    from backend.models.enums import BackfillCapability, SourceTier

    registry.sync_to_database(db)
    source = SourceRepository(db).register(
        name="nse_m15", adapter="nse_announcements", source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.DATE_RANGE,
    )
    stamp = to_db(now_utc())
    events = EventRepository(db)

    def item(headline: str, stored_type: str | None) -> tuple[int, int]:
        article = db.insert("articles", {
            "source_id": source, "original_headline": headline, "event_type": stored_type,
            "detected_at": stamp, "status": "CONFIRMED", "created_at": stamp, "updated_at": stamp,
            "raw_metadata_json": json.dumps({"announcement": {"category": None}}),
        })
        event = events.create(
            event_key=f"m15-{article}", canonical_headline=headline,
            confirmation_status=ConfirmationStatus.CONFIRMED, event_type=stored_type,
        )
        db.insert("article_events", {
            "article_id": article, "event_id": event, "role": "canonical", "added_at": stamp,
        })
        return article, event

    closure = item(
        "XYZ Ltd: Trading Window closure pursuant to SEBI (Prohibition of Insider "
        "Trading) Regulations, 2015", "sebi",
    )
    action = item("SEBI imposes penalty on ABC promoters", "sebi")
    # Typed some other way than the classifier would have: left alone.
    manual = item(
        "Pursuant to SEBI (Prohibition of Insider Trading) Regulations, 2015 notice",
        "board_meeting",
    )

    _migration_015_citations_are_not_events(db)

    def types(pair):
        article = db.query_one("SELECT event_type, raw_metadata_json FROM articles WHERE id = ?", [pair[0]])
        event = db.query_one("SELECT event_type FROM events WHERE id = ?", [pair[1]])
        return article["event_type"], event["event_type"], json.loads(article["raw_metadata_json"])

    art, ev, meta = types(closure)
    assert art != "sebi" and ev == art
    assert meta["reclassified_from"] == "sebi"
    assert types(action)[:2] == ("sebi", "sebi")
    assert types(manual)[:2] == ("board_meeting", "board_meeting")


# --------------------------------------------------------------------------- #
# a holiday stored as a copy of the day before
# --------------------------------------------------------------------------- #

def test_the_provider_refuses_a_file_dated_another_day():
    from backend.market_data.providers.bhavcopy import NseBhavcopyProvider

    csv_text = (
        "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, "
        "LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, "
        "NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
        "RELIANCE, EQ, 11-Sep-2026, 1274.00, 1267.00, 1270.00, 1255.00, 1257.50, "
        "1257.50, 1260.00, 8777736, 110000.00, 200000, 5000000, 57.00\n"
    )
    provider = NseBhavcopyProvider({})
    assert provider._parse(csv_text, date(2026, 9, 14)) == {}
    assert "RELIANCE" in provider._parse(csv_text, date(2026, 9, 11))


def test_migration_016_removes_a_copied_day_and_keeps_real_ones(market):
    from backend.database.migrations import _migration_016_remove_mislabelled_price_days

    d = market.days
    copy_of = d.index(date(2025, 8, 21))
    for i in range(120):
        sid = market.security(f"S{i}")
        market.prices(sid, {day: 100.0 + i + n for n, day in enumerate(d)}, days=d[: copy_of + 1])
        row = dict(market.db.query_one(
            "SELECT * FROM daily_quotes WHERE security_id = ? AND trading_date = ?",
            [sid, d[copy_of].isoformat()],
        ))
        row.pop("id")
        row["trading_date"] = d[copy_of + 1].isoformat()
        market.db.insert("daily_quotes", row)

    _migration_016_remove_mislabelled_price_days(market.db)
    stored = {r["trading_date"] for r in market.db.query("SELECT DISTINCT trading_date FROM daily_quotes")}
    assert d[copy_of + 1].isoformat() not in stored
    assert d[copy_of].isoformat() in stored and d[0].isoformat() in stored


def test_procedural_events_is_linear_and_matches_the_rule(db):
    from backend.sources.official import procedural_events

    assert procedural_events(db, []) == {}
    assert procedural_events(db, [1, 2, 3]) == {}
