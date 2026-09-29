"""The pre-market report and the India Daybook (Phase 5).

The window itself is already covered by ``test_premarket_window.py``; these
test what the report does with it. The rules pinned here are the ones the spec
states outright and the ones that went wrong on real data:

* sector -> stock -> news, with no empty entries;
* the pinned Hot Stocks block, including the "nothing happened" line that is
  the spec's one exception to that rule;
* confirmed and unconfirmed never in the same list;
* compliance filings set aside rather than presented as news;
* the Daybook sorted Positive -> Neutral -> Negative, with correct summary
  counts, and **selected by importance** so a capped Daybook is not all
  positive news.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.database.repositories.announcements import AnnouncementRepository
from backend.database.repositories.events import EventRepository
from backend.database.repositories.reports import PreMarketReportRepository
from backend.database.repositories.securities import SectorRepository, SecurityRepository
from backend.database.repositories.sources import SourceRepository
from backend.database.repositories.watchlist import WatchlistRepository
from backend.models.enums import (
    BackfillCapability,
    ConfirmationStatus,
    Sentiment,
    SourceTier,
)
from backend.premarket.report import PreMarketReportBuilder
from backend.premarket.service import PreMarketService
from backend.rendering.daybook import HEADING, build_lines, render_daybook
from backend.rendering.markdown import render_markdown
from backend.utils.timeutils import IST

#: Inside the Monday window (Friday 15:00 -> Monday 08:30) of the fixed
#: calendar the test suite uses.
FRIDAY_EVENING = datetime(2025, 8, 8, 18, 30, tzinfo=IST)
MONDAY_MORNING = datetime(2025, 8, 11, 7, 45, tzinfo=IST)
#: Before the window opens, so it must not appear.
FRIDAY_LUNCH = datetime(2025, 8, 8, 12, 0, tzinfo=IST)
TRADING_DATE = "2025-08-11"


def make_event(
    db,
    *,
    event_key: str,
    canonical_headline: str,
    confirmation_status,
    event_at=None,
    event_type=None,
    category=None,
    sentiment=None,
    canonical_summary=None,
    financial_value=None,
    financial_value_text=None,
    primary_security_id=None,
    source_count=1,
    official_source_count=0,
    independent_source_count=1,
) -> int:
    """Create an event with the fields the clusterer and linker would have set.

    Those are written straight after creation rather than through
    ``create()``, which does not take them on purpose - in a real run they
    come from clustering and entity linking, not from the caller.
    """
    events = EventRepository(db)
    event_id = events.create(
        event_key=event_key,
        canonical_headline=canonical_headline,
        canonical_summary=canonical_summary,
        confirmation_status=confirmation_status,
        event_at=event_at,
        event_type=event_type,
        category=category,
        sentiment=sentiment,
        financial_value=financial_value,
        financial_value_text=financial_value_text,
    )
    events.update_by_id(
        event_id,
        {
            "primary_security_id": primary_security_id,
            "source_count": source_count,
            "official_source_count": official_source_count,
            "independent_source_count": independent_source_count,
        },
    )
    return event_id


@pytest.fixture
def seeded(db, registry):
    """Securities, sectors and a handful of events inside the window."""
    registry.sync_to_database(db)
    sources = SourceRepository(db)
    nse = sources.register(
        name="nse_test", adapter="nse_announcements", source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.DATE_RANGE,
    )
    paper = sources.register(
        name="paper_test", adapter="rss", source_group="news",
        tier=SourceTier.CREDIBLE_NEWS,
        backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
    )

    sectors = SectorRepository(db)
    it_sector = sectors.get_or_create(
        sector="Information Technology", display_name="IT", importance=1.2
    )
    auto_sector = sectors.get_or_create(
        sector="Automobile and Auto Components", display_name="Auto", importance=1.1
    )

    securities = SecurityRepository(db)
    tcs, _, _ = securities.upsert_from_exchange(
        isin="INE467B01029", nse_symbol="TCS",
        company_name="Tata Consultancy Services Limited", sector_id=it_sector,
        indices=["NIFTY50"],
    )
    maruti, _, _ = securities.upsert_from_exchange(
        isin="INE585B01010", nse_symbol="MARUTI",
        company_name="Maruti Suzuki India Limited", sector_id=auto_sector,
        indices=["NIFTY50"],
    )
    # Listed, but NSE publishes no industry for it.
    smallco, _, _ = securities.upsert_from_exchange(
        isin="INE000S01018", nse_symbol="SMALLCO",
        company_name="Small Company Limited",
    )

    ids: dict[str, int] = {}

    ids["order"] = make_event(
        db,
        event_key="ev-order",
        canonical_headline="Tata Consultancy Services wins a Rs 2,000 crore deal",
        canonical_summary="TCS has won a multi-year contract.",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=MONDAY_MORNING, event_type="big_order", category="business_event",
        sentiment=Sentiment.POSITIVE, primary_security_id=tcs,
        financial_value=2_000 * 10_000_000.0, financial_value_text="Rs 2,000 crore",
        source_count=3, official_source_count=1, independent_source_count=2,
    )
    ids["recall"] = make_event(
        db,
        event_key="ev-recall",
        canonical_headline="Maruti Suzuki recalls 50,000 vehicles over a faulty part",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=FRIDAY_EVENING, event_type="production_change",
        category="business_event", sentiment=Sentiment.NEGATIVE,
        primary_security_id=maruti, source_count=2, independent_source_count=2,
    )
    rumourco, _, _ = securities.upsert_from_exchange(
        isin="INE111R01011", nse_symbol="RUMOURCO",
        company_name="Rumour Company Limited",
    )
    ids["rumour"] = make_event(
        db,
        event_key="ev-rumour",
        canonical_headline="Rumour Company said to be in talks for a stake sale",
        confirmation_status=ConfirmationStatus.RUMOUR,
        event_at=FRIDAY_EVENING, event_type="stake_sale", category="corporate_action",
        sentiment=Sentiment.POSITIVE, primary_security_id=rumourco, source_count=1,
    )
    ids["macro"] = make_event(
        db,
        event_key="ev-macro",
        canonical_headline="Sensex ends higher as global cues improve",
        confirmation_status=ConfirmationStatus.REPORTED,
        event_at=FRIDAY_EVENING, event_type="global_markets",
        category="general_market", sentiment=Sentiment.NEUTRAL, source_count=1,
    )
    # Domestic macro: general-market, but not one of the global-factor types,
    # so it belongs in Market Context rather than Global Factors.
    ids["domestic_macro"] = make_event(
        db,
        event_key="ev-domestic-macro",
        canonical_headline="India IIP growth quickens to 5.2% in August",
        confirmation_status=ConfirmationStatus.REPORTED,
        event_at=FRIDAY_EVENING, event_type="macro",
        category="general_market", sentiment=Sentiment.NEUTRAL, source_count=1,
    )
    ids["outside"] = make_event(
        db,
        event_key="ev-outside",
        canonical_headline="Tata Consultancy Services announces something before the window",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=FRIDAY_LUNCH, event_type="big_order", category="business_event",
        sentiment=Sentiment.POSITIVE, primary_security_id=tcs,
    )
    ids["unsectored"] = make_event(
        db,
        event_key="ev-unsectored",
        canonical_headline="Small Company Limited bags a Rs 40 crore order",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=MONDAY_MORNING, event_type="big_order", category="business_event",
        sentiment=Sentiment.POSITIVE, primary_security_id=smallco,
        financial_value=40 * 10_000_000.0, financial_value_text="Rs 40 crore",
    )
    # A compliance filing: a real, correct official record, but not news.
    ids["procedural"] = make_event(
        db,
        event_key="ev-window",
        canonical_headline="Small Company Limited: Closure of Trading Window",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=FRIDAY_EVENING, category=None, event_type=None,
        sentiment=Sentiment.NEUTRAL, primary_security_id=smallco,
    )
    _attach_filing(
        db, nse, ids["procedural"],
        category="Trading Window",
        subject="Small Company Limited has informed the Exchange about Closure of Trading Window",
    )
    return {
        "events": ids,
        "securities": {"tcs": tcs, "maruti": maruti, "smallco": smallco},
        "sources": {"nse": nse, "paper": paper},
    }


def _attach_filing(db, source_id: int, event_id: int, *, category: str, subject: str) -> None:
    """Give an event an article and an official filing behind it."""
    article_id = db.insert(
        "articles",
        {
            "source_id": source_id,
            "original_headline": subject,
            "status": ConfirmationStatus.CONFIRMED.value,
            "published_precision": "exact",
            "detected_at": "2025-08-08T13:00:00.000000+00:00",
            "is_relevant": 1,
            "created_at": "2025-08-08T13:00:00.000000+00:00",
            "updated_at": "2025-08-08T13:00:00.000000+00:00",
        },
    )
    db.insert(
        "article_events",
        {
            "article_id": article_id,
            "event_id": event_id,
            "added_at": "2025-08-08T13:00:00.000000+00:00",
        },
    )
    AnnouncementRepository(db).store(
        source_id=source_id, exchange="NSE", subject=subject,
        external_id=f"nse:{event_id}", category=category,
        article_id=article_id, exchange_disseminated_at=FRIDAY_EVENING,
    )


@pytest.fixture
def report(db, settings, calendar, registry, seeded):
    builder = PreMarketReportBuilder(db, settings, registry=registry)
    return builder.build(TRADING_DATE, calendar=calendar)


# --------------------------------------------------------------------------- #
# the window
# --------------------------------------------------------------------------- #

def test_the_window_is_friday_close_to_monday_open(report):
    """Spec section 1B: Friday 15:00 -> Monday 08:30, never "yesterday"."""
    assert report.window.trading_date.isoformat() == TRADING_DATE
    assert report.window.previous_trading_date.isoformat() == "2025-08-08"
    assert report.window.start.astimezone(IST).strftime("%a %H:%M") == "Fri 15:00"
    assert report.window.end.astimezone(IST).strftime("%a %H:%M") == "Mon 08:30"
    assert report.window.spans_weekend


def test_an_event_before_the_window_is_excluded(report):
    headlines = [
        item.headline
        for sector in report.sectors
        for stock in sector.stocks
        for item in stock.items
    ]
    assert not any("before the window" in headline for headline in headlines)


def test_non_trading_days_are_named(report):
    assert any("Window spans non-trading days" in note for note in report.notes)


# --------------------------------------------------------------------------- #
# sector -> stock -> news
# --------------------------------------------------------------------------- #

def test_events_are_grouped_sector_then_stock_then_news(report):
    by_sector = {sector.display_name: sector for sector in report.sectors}
    assert "IT" in by_sector
    assert "Auto" in by_sector

    it_stocks = {stock.nse_symbol for stock in by_sector["IT"].stocks}
    assert it_stocks == {"TCS"}

    item = by_sector["IT"].stocks[0].items[0]
    assert "Rs 2,000 crore" in item.headline
    assert item.at_display
    assert item.status == ConfirmationStatus.CONFIRMED.value
    assert item.sentiment == Sentiment.POSITIVE.value
    assert item.event_type_display == "Big order"


def test_no_sector_or_stock_is_empty(report):
    for sector in report.sectors:
        assert sector.stocks, f"{sector.sector} has no stocks"
        for stock in sector.stocks:
            assert stock.items, f"{stock.company_name} has no items"


def test_a_security_with_no_published_sector_gets_its_own_group(report):
    """Never guessed into a sector, and never silently dropped."""
    from backend.premarket.report import UNSECTORED_GROUP

    names = {sector.sector for sector in report.sectors}
    assert UNSECTORED_GROUP in names


def test_sectors_are_ordered_by_what_happened_in_them(report):
    """The catch-all groups always come last, whatever their item count."""
    from backend.premarket.report import UNIDENTIFIED_GROUP, UNSECTORED_GROUP

    names = [sector.sector for sector in report.sectors]
    catch_alls = [n for n in names if n in {UNSECTORED_GROUP, UNIDENTIFIED_GROUP}]
    for name in catch_alls:
        assert names.index(name) >= len(names) - len(catch_alls)


# --------------------------------------------------------------------------- #
# what is kept apart, and what is set aside
# --------------------------------------------------------------------------- #

def test_a_rumour_never_appears_in_a_sector(report):
    """Spec section 6: rumours are never mixed with confirmed information."""
    statuses = {
        item.status
        for sector in report.sectors
        for stock in sector.stocks
        for item in stock.items
    }
    assert ConfirmationStatus.RUMOUR.value not in statuses

    assert [item.headline for item in report.unofficial]
    assert all(
        item.status in {ConfirmationStatus.RUMOUR.value, ConfirmationStatus.UNCONFIRMED.value}
        for item in report.unofficial
    )


def test_market_wide_news_is_context_not_a_stock_event(report):
    """Market-wide news must never be attributed to one stock.

    Where it lands depends on what it is: section 15.1 lists global factors
    and market context as two separate items, so an overnight global-markets
    headline goes to the first and a domestic macro print to the second.
    Neither may end up inside a sector as if it were a company's own news.
    """
    assert any("Sensex" in item.headline for item in report.global_factors)
    assert any("IIP" in item.headline for item in report.market_context)

    headlines = [
        item.headline
        for sector in report.sectors
        for stock in sector.stocks
        for item in stock.items
    ]
    assert not any("Sensex" in headline for headline in headlines)
    assert not any("IIP" in headline for headline in headlines)


def test_global_factors_are_not_also_in_market_context(report):
    """The two lists are disjoint, or the same item would be reported twice."""
    context = {item.headline for item in report.market_context}
    globals_ = {item.headline for item in report.global_factors}
    assert not (context & globals_)


def test_global_factors_are_counted_in_the_event_total(report):
    """A block that is rendered but not counted makes the totals wrong."""
    assert report.global_factors
    assert report.event_count >= len(report.global_factors)


def test_a_compliance_filing_is_set_aside_and_counted(report):
    """A trading-window closure is a real filing, but it is not news."""
    assert report.procedural_filings == 1
    headlines = [
        item.headline
        for sector in report.sectors
        for stock in sector.stocks
        for item in stock.items
    ]
    assert not any("Trading Window" in headline for headline in headlines)
    # Counted out loud, not dropped silently.
    assert any("compliance filing" in note for note in report.notes)


def test_key_risks_are_negative_events_that_happened(report):
    assert report.key_risks
    assert all(item.sentiment == Sentiment.NEGATIVE.value for item in report.key_risks)
    assert any("recalls" in item.headline for item in report.key_risks)


# --------------------------------------------------------------------------- #
# hot stocks
# --------------------------------------------------------------------------- #

def test_watched_stocks_are_pinned_above_the_sectors(db, settings, calendar, registry, seeded):
    WatchlistRepository(db).add(security_id=seeded["securities"]["tcs"])
    report = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )

    assert [stock.nse_symbol for stock in report.hot_stocks] == ["TCS"]
    # And it still appears in its normal sector section.
    it_sector = next(s for s in report.sectors if s.display_name == "IT")
    assert "TCS" in {stock.nse_symbol for stock in it_sector.stocks}


def test_a_watched_stock_with_no_news_is_still_listed(db, settings, calendar, registry, seeded):
    """The spec's one exception to no-empty-entries.

    For a watched stock, "nothing happened" is useful information.
    """
    WatchlistRepository(db).add(security_id=seeded["securities"]["maruti"])
    # Maruti's only event is the recall, so watch something with nothing.
    quiet = SecurityRepository(db).upsert_from_exchange(
        isin="INE999Q01011", nse_symbol="QUIETCO", company_name="Quiet Company Limited"
    )[0]
    WatchlistRepository(db).add(security_id=quiet)

    report = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )
    assert "QUIETCO" in report.hot_stocks_quiet
    assert "MARUTI" not in report.hot_stocks_quiet


def test_watchlist_membership_does_not_change_the_score(db, settings, calendar, registry, seeded):
    """Spec section 14: membership affects display and alerting only."""
    before = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )
    scores_before = {
        item.event_id: item.importance
        for sector in before.sectors
        for stock in sector.stocks
        for item in stock.items
    }

    WatchlistRepository(db).add(security_id=seeded["securities"]["tcs"])
    after = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )
    scores_after = {
        item.event_id: item.importance
        for sector in after.sectors
        for stock in sector.stocks
        for item in stock.items
    }
    assert scores_before == scores_after


# --------------------------------------------------------------------------- #
# the India Daybook
# --------------------------------------------------------------------------- #

def test_daybook_has_the_required_heading_and_summary(report):
    text = render_daybook(report)
    assert text.startswith(HEADING)
    assert "Daybook Summary" in text
    assert "Positive:" in text and "Neutral :" in text and "Negative:" in text


def test_daybook_sorts_positive_then_neutral_then_negative(report):
    lines = build_lines(report)
    order = [line.sentiment for line in lines]
    ranked = sorted(order, key=lambda s: {"Positive": 0, "Neutral": 1, "Negative": 2}[s])
    assert order == ranked


def test_daybook_summary_counts_match_the_lines(report):
    lines = build_lines(report, max_stocks=50)
    text = render_daybook(report, target_max=50)

    positives = sum(1 for line in lines if line.sentiment == Sentiment.POSITIVE.value)
    negatives = sum(1 for line in lines if line.sentiment == Sentiment.NEGATIVE.value)
    assert f"Positive: {positives}" in text
    assert f"Negative: {negatives}" in text
    assert f"Total   : {len(lines)}" in text


def test_daybook_tags_a_non_confirmed_line(db, settings, calendar, registry, seeded):
    # A stock whose ONLY event is REPORTED: the Daybook shows one line per
    # stock, so a confirmed event on the same stock would outrank this one.
    newco = SecurityRepository(db).upsert_from_exchange(
        isin="INE777R01011", nse_symbol="NEWCO", company_name="New Co Limited"
    )[0]
    make_event(
        db,
        event_key="ev-reported",
        canonical_headline="New Co reportedly plans a new plant",
        confirmation_status=ConfirmationStatus.REPORTED,
        event_at=MONDAY_MORNING, event_type="new_plant", category="business_event",
        sentiment=Sentiment.POSITIVE, primary_security_id=newco,
        source_count=2, independent_source_count=2,
    )
    report = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )
    text = render_daybook(report)
    assert "[REPORTED]" in text
    # A confirmed line carries no tag.
    # The Daybook prints the summary where one exists, not the headline.
    confirmed_line = next(
        line for line in text.splitlines() if "multi-year contract" in line
    )
    assert "[" not in confirmed_line


def test_rumours_are_excluded_from_the_daybook_by_default(report):
    text = render_daybook(report, include_rumours=False)
    assert "stake sale" not in text
    assert "stake sale" in render_daybook(report, include_rumours=True)


def test_the_daybook_excludes_events_with_no_identified_security(db, settings, calendar, registry, seeded):
    """"NSE/BSE-listed companies only" means a resolved security."""
    make_event(
        db,
        event_key="ev-unknown",
        canonical_headline="Some Unlisted Firm: signs a large contract",
        confirmation_status=ConfirmationStatus.CONFIRMED,
        event_at=MONDAY_MORNING, event_type="major_contract",
        category="business_event", sentiment=Sentiment.POSITIVE,
        primary_security_id=None,
    )
    report = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )
    assert "Some Unlisted Firm" not in render_daybook(report)


def test_a_capped_daybook_is_not_all_positive_news(db, settings, calendar, registry, seeded):
    """Selection is by importance; sentiment ordering is for display only.

    Capping after sorting by sentiment produced a 50-line Daybook of 50
    positives and nothing else, which misrepresents the window badly.
    """
    securities = SecurityRepository(db)
    for index in range(12):
        security, _, _ = securities.upsert_from_exchange(
            isin=f"INE{index:03d}X01011", nse_symbol=f"POS{index}",
            company_name=f"Positive Company {index} Limited",
        )
        make_event(
            db,
            event_key=f"ev-pos-{index}",
            canonical_headline=f"Positive Company {index} wins an order",
            confirmation_status=ConfirmationStatus.CONFIRMED,
            event_at=MONDAY_MORNING, event_type="big_order",
            category="business_event", sentiment=Sentiment.POSITIVE,
            primary_security_id=security,
            financial_value=100 * 10_000_000.0,
        )

    report = PreMarketReportBuilder(db, settings, registry=registry).build(
        TRADING_DATE, calendar=calendar
    )
    capped = build_lines(report, max_stocks=5)
    assert len(capped) == 5
    # The Maruti recall is the single most important negative; with selection
    # by importance it is not crowded out by a pile of small positives.
    all_lines = build_lines(report)
    ranked = sorted(all_lines, key=lambda line: -line.importance)[:5]
    assert {line.company_name for line in capped} == {line.company_name for line in ranked}


def test_the_daybook_says_when_the_window_is_thin(report):
    """Never padded to hit a target."""
    text = render_daybook(report, target_min=25)
    assert "below the target" in text
    assert "Not padded" in text


# --------------------------------------------------------------------------- #
# markdown
# --------------------------------------------------------------------------- #

def test_markdown_has_the_required_layout(report):
    text = render_markdown(report)
    assert "# Pre-Market Report" in text
    assert "## 📌 HOT STOCKS" in text
    assert "## Sector → Stock → News" in text
    assert "### IT" in text
    assert "## Unofficial / Rumours" in text
    assert "## Key Risks" in text
    assert "## Source coverage" in text
    # Each item keeps its source and status.
    assert "- Source:" in text
    assert "- Status:" in text


def test_markdown_has_a_global_factors_section(report):
    """Section 15.1 lists it, and the two renderings must not disagree."""
    text = render_markdown(report)
    assert "## Global Factors" in text
    # Ordered as the spec lists them: global factors, then market context.
    assert text.index("## Global Factors") < text.index("## Market Context")
    assert "Sensex" in text


def test_markdown_keeps_the_global_heading_when_nothing_was_collected(
    db, settings, calendar, registry
):
    """An absent heading would read as "not part of this report"."""
    builder = PreMarketReportBuilder(db, settings, registry=registry)
    empty = builder.build(TRADING_DATE, calendar=calendar)
    assert not empty.global_factors

    text = render_markdown(empty)
    assert "## Global Factors" in text
    assert "No global-factor items were collected in this window." in text


def test_markdown_warns_about_an_incomplete_window(report):
    text = render_markdown(report)
    if not report.complete:
        assert "WINDOW INCOMPLETE" in text
        # Said once, not twice.
        assert text.count("WINDOW INCOMPLETE") == 1


def test_markdown_does_not_append_a_value_the_headline_contradicts(report):
    """The headline already says Rs 2,000 crore; the parsed value is not repeated."""
    text = render_markdown(report)
    line = next(l for l in text.splitlines() if "wins a Rs 2,000 crore deal" in l)
    assert line.count("Rs 2,000 crore") == 1


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

def test_a_generated_report_is_stored_with_its_coverage(db, settings, calendar, registry, seeded):
    service = PreMarketService(db, settings, registry=registry)
    generated = service.generate(
        TRADING_DATE, calendar=calendar, store=True, write_files=False
    )

    assert generated.report_id
    row = PreMarketReportRepository(db).latest(TRADING_DATE)
    assert row is not None
    assert row["daybook_text"].startswith(HEADING)
    assert "# Pre-Market Report" in row["report_markdown"]
    # The coverage travels with the report, so a stored report still shows the
    # gaps it was built with.
    assert row["coverage_json"]


def test_regenerating_adds_a_row_rather_than_replacing_one(db, settings, calendar, registry, seeded):
    service = PreMarketService(db, settings, registry=registry)
    first = service.generate(TRADING_DATE, calendar=calendar, write_files=False)
    second = service.generate(TRADING_DATE, calendar=calendar, write_files=False)

    assert first.report_id != second.report_id
    assert len(PreMarketReportRepository(db).for_date(TRADING_DATE)) == 2
