"""The official record: announcements, corporate actions and status (Phase 3).

These cover the parts where getting it wrong is silent rather than loud - a
filing stored twice, a schedule dropped at insert time, a broadcast time
erased by a later fetch. Each of those shipped broken once and is pinned here.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.database.repositories.announcements import (
    AnnouncementRepository,
    CorporateActionRepository,
    _content_key,
)
from backend.database.repositories.sources import SourceRepository
from backend.models.enums import ConfirmationStatus
from backend.utils.timeutils import IST, TimeWindow, to_db


@pytest.fixture
def sources(db):
    """Two NSE feeds: the API and the RSS mirror of it."""
    repo = SourceRepository(db)
    ids = {}
    for name, tier in (
        ("nse_api", "official_exchange"),
        ("nse_rss", "official_exchange"),
        ("some_paper", "credible_news"),
    ):
        ids[name] = repo.register(
            name=name,
            adapter=name,
            source_group="exchange",
            tier=tier,
            backfill_capability="recent_items_only",
        )
    return ids


FILED = datetime(2026, 9, 24, 19, 40, 12, tzinfo=IST)
RECEIVED = datetime(2026, 9, 24, 19, 40, 11, tzinfo=IST)
SUBJECT = "Arihant Superstructures Limited has informed the Exchange about change in Management"


def store_api(repo, sources, **overrides):
    payload = dict(
        source_id=sources["nse_api"],
        exchange="NSE",
        subject=SUBJECT,
        external_id="nse:106792205",
        category="Change in Management",
        exchange_received_at=RECEIVED,
        exchange_disseminated_at=FILED,
        announcement_at=RECEIVED,
        raw_metadata={
            "company_name": "Arihant Superstructures Limited",
            "symbol": "ARIHANTSUP",
            "isin": "INE643K01018",
        },
    )
    payload.update(overrides)
    return repo.store(**payload)


def store_rss(repo, sources, **overrides):
    payload = dict(
        source_id=sources["nse_rss"],
        exchange="NSE",
        subject=SUBJECT,
        external_id="nse-rss-9911",
        category="Change in Management",
        announcement_at=FILED,
        attachment_url="https://nsearchives.nseindia.com/corporate/ARIHANTSUP_1.pdf",
        raw_metadata={"company_name": "Arihant Superstructures Limited"},
        mirror_source_ids=[sources["nse_api"]],
    )
    payload.update(overrides)
    return repo.store(**payload)


# --------------------------------------------------------------------------- #
# mirrored feeds
# --------------------------------------------------------------------------- #

def test_a_mirror_feed_does_not_double_the_official_record(db, sources):
    """NSE serves the same filing from its API and its RSS file.

    Keying only on ``(exchange, external_id)`` stored both, which overstated
    the record by 825 filings on the first real collection.
    """
    repo = AnnouncementRepository(db)
    api_id = store_api(repo, sources)
    rss_id = store_rss(repo, sources)

    assert rss_id == api_id
    assert db.count("announcements") == 1


def test_the_mirror_fills_gaps_without_overwriting_the_primary(db, sources):
    """The fuller record stands; the mirror may only add what was missing."""
    repo = AnnouncementRepository(db)
    api_id = store_api(repo, sources, attachment_url=None)
    store_rss(repo, sources)

    row = repo.get(api_id)
    # Contributed by the mirror, which had it.
    assert row["attachment_url"].endswith("ARIHANTSUP_1.pdf")
    # Held by the primary, and untouched: the mirror states neither.
    assert row["exchange_received_at"] == to_db(RECEIVED)
    assert row["exchange_disseminated_at"] == to_db(FILED)
    assert row["external_id"] == "nse:106792205"


def test_the_merge_works_whichever_feed_arrives_first(db, sources):
    """Fetching is concurrent, so the result cannot depend on the order."""
    repo = AnnouncementRepository(db)
    rss_id = store_rss(repo, sources)
    api_id = store_api(repo, sources, mirror_source_ids=[sources["nse_rss"]])

    assert api_id == rss_id
    assert db.count("announcements") == 1


def test_a_mirror_filing_with_no_twin_is_still_stored(db, sources):
    """The RSS file is more current than the API's paged window.

    Dropping what it carries alone would lose the most recent filings, which
    is the opposite of what the mirror is for.
    """
    repo = AnnouncementRepository(db)
    store_api(repo, sources)
    store_rss(
        repo,
        sources,
        subject="Some Other Company Limited has informed the Exchange about something else",
        external_id="nse-rss-9912",
        raw_metadata={"company_name": "Some Other Company Limited"},
    )
    assert db.count("announcements") == 2


def test_two_separate_filings_from_one_feed_are_never_merged(db, sources):
    """NSE files two Prime Focus Regulation 30 outcomes 39 seconds apart.

    They share a company, a subject and a minute, so a content key alone
    would collapse them. Only a declared mirror may merge, and never within
    one feed.
    """
    repo = AnnouncementRepository(db)
    first = store_api(repo, sources, external_id="nse:1", exchange_disseminated_at=FILED)
    second = store_api(
        repo,
        sources,
        external_id="nse:2",
        exchange_disseminated_at=FILED + timedelta(seconds=39),
    )
    assert first != second
    assert db.count("announcements") == 2


def test_content_key_ignores_case_and_company_suffix():
    """The two NSE feeds spell the same company differently."""
    assert _content_key("NSE", "Arfin India Limited", "Dividend", FILED) == _content_key(
        "NSE", "Arfin India Ltd", "Dividend", FILED
    )
    assert _content_key("NSE", "Arfin India Ltd", "Dividend", FILED) != _content_key(
        "NSE", "Different Company Ltd", "Dividend", FILED
    )


# --------------------------------------------------------------------------- #
# corporate actions
# --------------------------------------------------------------------------- #

def test_a_corporate_action_stores_without_a_resolved_security(db, sources):
    """``security_id`` is nullable until Phase 4 builds the security master.

    It was ``NOT NULL``, so every corporate action collected was rejected at
    insert time and the whole published schedule was lost quietly.
    """
    repo = CorporateActionRepository(db)
    action_id = repo.store(
        security_id=None,
        action_type="dividend",
        source_id=sources["nse_api"],
        purpose="Dividend - Rs 2.50 Per Share",
        ex_date="2026-09-24",
        record_date="2026-09-24",
        amount_per_share=2.5,
        currency="INR",
        company_name="Engineers India Limited",
        symbol="ENGINERSIN",
        isin="INE510A01010",
        status="announced",
    )
    row = repo.get(action_id)
    assert row["security_id"] is None
    assert row["company_name"] == "Engineers India Limited"
    assert row["isin"] == "INE510A01010"


def test_one_action_from_two_feeds_is_stored_once(db, sources):
    """The API states a symbol and ISIN; the RSS feed states neither.

    Keying on the ISIN split them in two, so identity comes from the company
    name, which is the only field both feeds actually give.
    """
    repo = CorporateActionRepository(db)
    from_api = repo.store(
        security_id=None, action_type="dividend", source_id=sources["nse_api"],
        purpose="Dividend - Rs 2.50 Per Share", ex_date="2026-09-24",
        record_date="2026-09-24", amount_per_share=2.5,
        company_name="Engineers India Limited", symbol="ENGINERSIN",
        isin="INE510A01010",
    )
    from_rss = repo.store(
        security_id=None, action_type="dividend", source_id=sources["nse_rss"],
        purpose="DIVIDEND - RS 2.50 PER SHARE", ex_date="2026-09-24",
        record_date="2026-09-24", amount_per_share=2.5,
        company_name="Engineers India Ltd",
        announced_at=FILED,
    )
    assert from_api == from_rss
    assert db.count("corporate_actions") == 1


def test_a_feed_that_omits_the_broadcast_time_does_not_erase_it(db, sources):
    """NSE's API returns ``caBroadcastDate: null`` for an action its RSS dates.

    Whichever arrives second must not blank what the other established, or
    the merged record loses the only time anyone published.
    """
    repo = CorporateActionRepository(db)
    common = dict(
        security_id=None, action_type="dividend", ex_date="2026-09-24",
        record_date="2026-09-24", amount_per_share=2.5,
        company_name="Engineers India Limited",
    )
    repo.store(source_id=sources["nse_rss"], announced_at=FILED, **common)
    action_id = repo.store(
        source_id=sources["nse_api"], announced_at=None, symbol="ENGINERSIN", **common
    )

    row = repo.get(action_id)
    assert row["announced_at"] == to_db(FILED)
    assert row["symbol"] == "ENGINERSIN"


def test_actions_of_different_companies_are_not_merged(db, sources):
    """Two dividends can share an amount and an ex-date without being one."""
    repo = CorporateActionRepository(db)
    common = dict(
        security_id=None, action_type="dividend", source_id=sources["nse_api"],
        ex_date="2026-09-23", amount_per_share=0.5, purpose="Dividend - Re 0.50 Per Share",
    )
    a = repo.store(company_name="Themis Medicare Limited", **common)
    b = repo.store(company_name="Sigachi Industries Limited", **common)
    assert a != b
    assert db.count("corporate_actions") == 2


# --------------------------------------------------------------------------- #
# queries the report and the dashboard rely on
# --------------------------------------------------------------------------- #

def test_filings_are_windowed_on_when_they_became_public(db, sources):
    """Dissemination is when the filing entered the public record."""
    repo = AnnouncementRepository(db)
    store_api(repo, sources)
    store_api(
        repo,
        sources,
        external_id="nse:older",
        exchange_received_at=RECEIVED - timedelta(days=2),
        exchange_disseminated_at=FILED - timedelta(days=2),
    )

    window = TimeWindow(FILED - timedelta(hours=1), FILED + timedelta(hours=1))
    rows = repo.in_window(window)
    assert len(rows) == 1
    assert rows[0]["external_id"] == "nse:106792205"


def test_dissemination_lag_reports_only_real_gaps(db, sources):
    """Equal times mean the exchange published on receipt, which is not a lag."""
    repo = AnnouncementRepository(db)
    store_api(repo, sources)
    store_api(
        repo,
        sources,
        external_id="nse:nolag",
        exchange_received_at=FILED,
        exchange_disseminated_at=FILED,
    )

    lags = repo.dissemination_lag()
    assert len(lags) == 1
    assert lags[0]["lag_seconds"] == 1


def test_stats_count_each_exchange(db, sources):
    repo = AnnouncementRepository(db)
    store_api(repo, sources)
    repo.store(
        source_id=sources["nse_api"], exchange="BSE", subject="A BSE filing",
        external_id="bse:1", exchange_disseminated_at=FILED,
    )
    stats = repo.stats()
    assert stats["total"] == 2
    assert stats["nse"] == 1
    assert stats["bse"] == 1


def test_a_clarification_is_flagged_and_retrievable(db, sources):
    repo = AnnouncementRepository(db)
    repo.store(
        source_id=sources["nse_api"],
        exchange="NSE",
        subject=(
            "Canarys Automations Limited has informed the Exchange about "
            "Rumour Verification - Regulation 30(11)"
        ),
        external_id="nse:clar",
        category="Rumour Verification - Regulation 30(11)",
        exchange_disseminated_at=FILED,
        is_clarification=True,
    )
    rows = repo.clarifications()
    assert len(rows) == 1
    # Nothing to link to: the report it answers was never collected. That is
    # reported as unlinked rather than hidden.
    assert rows[0]["parent_event_id"] is None
