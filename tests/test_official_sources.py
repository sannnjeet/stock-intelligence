"""Exchange, regulator and company-filing adapters (Phase 3).

Driven from fixture payloads rather than the network, so the suite stays
offline and deterministic. The live check is a separate command:
``python run.py --check-sources``.

The payloads below are trimmed copies of what NSE and BSE actually served,
including their quirks - NSE's null ``caBroadcastDate``, its two distinct
timestamps, and BSE's scrip code packed into the feed title.
"""

from __future__ import annotations

import json

import pytest

from backend.models.enums import BackfillCapability, ConfirmationStatus, SourceTier
from backend.sources.base import SourceUnavailable
from backend.sources.bse.announcements import BseAnnouncements
from backend.sources.nse.announcements import (
    MAX_API_DAYS,
    NseAnnouncementsApi,
    NseAnnouncementsRss,
)
from backend.sources.nse.corporate_actions import (
    NseCorporateActionsApi,
    classify_purpose,
)
from backend.sources.official import (
    event_type_for_category,
    looks_like_clarification,
    looks_like_denial,
)
from backend.sources.http import HttpResponse
from backend.utils.timeutils import IST, TimeWindow, now_utc, to_ist

# --------------------------------------------------------------------------- #
# payloads
# --------------------------------------------------------------------------- #

NSE_API = json.dumps(
    [
        {
            "symbol": "ARIHANTSUP",
            "sm_name": "Arihant Superstructures Limited",
            "sm_isin": "INE643K01018",
            "desc": "Change in Management",
            "attchmntText": (
                "Arihant Superstructures Limited has informed the Exchange "
                "about change in Management"
            ),
            "attchmntFile": "https://nsearchives.nseindia.com/corporate/ARIHANTSUP_1.pdf",
            # NSE received it one second before it published it.
            "an_dt": "24-Sep-2026 19:40:11",
            "exchdisstime": "24-Sep-2026 19:40:12",
            "smIndustry": "Realty",
            "seq_id": "106792205",
        },
        {
            "symbol": "WHIRLPOOL",
            "sm_name": "Whirlpool of India Limited",
            "sm_isin": "INE716A01013",
            "desc": "News Verification",
            "attchmntText": (
                "The Exchange has sought clarification from Whirlpool of India "
                "Limited with respect to recent news"
            ),
            "an_dt": "24-Sep-2026 10:15:00",
            "exchdisstime": "24-Sep-2026 10:15:00",
            "seq_id": "106790001",
        },
    ]
)

NSE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Arihant Superstructures Limited</title>
  <description>Arihant Superstructures Limited has informed the Exchange about change in Management |SUBJECT: Change in Management</description>
  <link>https://nsearchives.nseindia.com/corporate/ARIHANTSUP_1.pdf</link>
  <guid>nse-rss-9911</guid>
  <pubDate>Thu, 24 Sep 2026 19:40:12 +0530</pubDate>
</item>
</channel></rss>
"""

BSE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Nalin Lease Finance Ltd (531212)</title>
  <description>Intimation of Trading Window Closure for the quarter ended September 2026.</description>
  <link>https://www.bseindia.com/xml-data/corpfiling/AttachLive/abc-123.pdf</link>
  <pubDate>Thu, 24 Sep 2026 19:38:00 +0530</pubDate>
</item>
</channel></rss>
"""

NSE_CORPORATE_ACTIONS = json.dumps(
    [
        {
            "symbol": "ENGINERSIN",
            "comp": "Engineers India Limited",
            "isin": "INE510A01010",
            "subject": "Dividend - Rs 2.50 Per Share",
            "exDate": "24-Sep-2026",
            "recDate": "24-Sep-2026",
            "series": "EQ",
            "faceVal": "5",
            # NSE returns this as null on the live endpoint.
            "caBroadcastDate": None,
        }
    ]
)


def response(text: str, *, status: int = 200) -> HttpResponse:
    return HttpResponse(
        url="https://example.test/feed",
        status_code=status,
        text=text,
        content=text.encode("utf-8"),
        headers={},
    )


def source(cls, **config):
    return cls({"name": cls.__name__.lower(), "url": "https://example.test/feed", **config})


# --------------------------------------------------------------------------- #
# NSE announcements API
# --------------------------------------------------------------------------- #

def test_nse_api_keeps_receipt_and_dissemination_apart():
    """Spec section 2: both exchange timestamps are preserved, not merged.

    A move that began between the two is a different thing from one that
    followed publication, so collapsing them would destroy the distinction.
    """
    adapter = source(NseAnnouncementsApi)
    items = [adapter.normalize(row) for row in adapter.parse(response(NSE_API))]
    filing = items[0]

    assert to_ist(filing.exchange_received_at).strftime("%H:%M:%S") == "19:40:11"
    assert to_ist(filing.exchange_disseminated_at).strftime("%H:%M:%S") == "19:40:12"
    assert filing.exchange_received_at < filing.exchange_disseminated_at


def test_nse_api_carries_the_security_identity():
    adapter = source(NseAnnouncementsApi)
    filing = adapter.normalize(adapter.parse(response(NSE_API))[0])
    payload = filing.raw_metadata["announcement"]

    assert payload["symbol"] == "ARIHANTSUP"
    assert payload["isin"] == "INE643K01018"
    assert payload["company_name"] == "Arihant Superstructures Limited"


def test_nse_api_is_the_only_source_that_can_fill_a_whole_window():
    """It accepts from_date/to_date, which is what makes complete coverage possible."""
    adapter = source(NseAnnouncementsApi)
    assert adapter.backfill_capability is BackfillCapability.DATE_RANGE
    assert adapter.tier is SourceTier.OFFICIAL_EXCHANGE
    assert adapter.default_status is ConfirmationStatus.CONFIRMED

    short = TimeWindow(now_utc().replace(hour=0), now_utc())
    assert adapter.supports_window(short)


def test_nse_api_refuses_to_guess_when_html_comes_back():
    """An exchange declining automated access is unavailable, not empty.

    Reporting zero items would look like "no filings today", which is the
    failure the spec is most concerned about.
    """
    adapter = source(NseAnnouncementsApi)
    with pytest.raises(SourceUnavailable):
        adapter.parse(response("<!doctype html><html><body>Access Denied</body></html>"))


def test_nse_api_window_longer_than_the_endpoint_allows_is_rejected():
    from datetime import timedelta

    adapter = source(NseAnnouncementsApi)
    long_window = TimeWindow(
        now_utc() - timedelta(days=MAX_API_DAYS + 5), now_utc()
    )
    assert not adapter.supports_window(long_window)


# --------------------------------------------------------------------------- #
# NSE announcements RSS
# --------------------------------------------------------------------------- #

def test_nse_rss_does_not_claim_a_dissemination_time_it_was_not_given():
    """The feed carries one timestamp and does not say which it is.

    It is recorded as the announcement time; inventing a dissemination time
    would make the receipt-to-publication gap meaningless.
    """
    adapter = source(NseAnnouncementsRss)
    filing = adapter.normalize(adapter.parse(response(NSE_RSS))[0])

    assert filing.announcement_at is not None
    assert filing.exchange_disseminated_at is None
    assert filing.exchange_received_at is None


def test_nse_rss_splits_the_subject_suffix_out_of_the_body():
    adapter = source(NseAnnouncementsRss)
    filing = adapter.normalize(adapter.parse(response(NSE_RSS))[0])
    payload = filing.raw_metadata["announcement"]

    assert payload["category"] == "Change in Management"
    assert "SUBJECT:" not in payload["subject"]


def test_nse_rss_is_declared_a_mirror_of_the_api(registry):
    """Both feeds carry the same filings, so one of them must defer."""
    assert registry.spec("nse_announcements_rss").mirror_of == "nse_announcements"
    assert registry.spec("nse_announcements").mirror_of is None


# --------------------------------------------------------------------------- #
# BSE
# --------------------------------------------------------------------------- #

def test_bse_pulls_the_scrip_code_out_of_the_feed_title():
    adapter = source(BseAnnouncements)
    filing = adapter.normalize(adapter.parse(response(BSE_XML))[0])
    payload = filing.raw_metadata["announcement"]

    assert payload["bse_code"] == "531212"
    assert payload["company_name"] == "Nalin Lease Finance Ltd"
    assert "(531212)" not in payload["company_name"]


def test_bse_records_its_single_timestamp_as_dissemination():
    """BSE publishes when it publishes; the receipt time is simply not stated."""
    adapter = source(BseAnnouncements)
    filing = adapter.normalize(adapter.parse(response(BSE_XML))[0])

    assert filing.exchange_disseminated_at is not None
    assert filing.exchange_received_at is None


def test_bse_spa_shell_is_reported_unavailable():
    adapter = source(BseAnnouncements)
    with pytest.raises(SourceUnavailable):
        adapter.parse(response('<!DOCTYPE html><html><app-root></app-root></html>'))


# --------------------------------------------------------------------------- #
# corporate actions
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "purpose, expected",
    [
        ("Dividend - Rs 2.50 Per Share", "dividend"),
        ("Interim Dividend - Re 0.12 Per Share", "dividend"),
        ("BONUS 1:1", "bonus_issue"),
        ("DEMERGER", "demerger"),
    ],
)
def test_corporate_action_purposes_classify(purpose, expected):
    event_type = classify_purpose(purpose)
    assert event_type is not None and event_type.value == expected


def test_corporate_action_reads_the_amount_and_keeps_the_schedule():
    adapter = source(NseCorporateActionsApi)
    item = adapter.normalize(adapter.parse(response(NSE_CORPORATE_ACTIONS))[0])
    action = item.raw_metadata["corporate_action"]

    assert action["action_type"] == "dividend"
    assert action["amount_per_share"] == 2.5
    assert action["ex_date"] == "2026-09-24"
    assert action["face_value"] == 5.0


def test_corporate_action_with_no_broadcast_date_stays_undated():
    """NSE returns ``caBroadcastDate: null``.

    Borrowing the ex-date - which is in the future - would be inventing a
    publication time, so the action is undated and says why.
    """
    adapter = source(NseCorporateActionsApi)
    item = adapter.normalize(adapter.parse(response(NSE_CORPORATE_ACTIONS))[0])

    assert item.best_time is None
    assert not item.has_known_time
    assert "caBroadcastDate" in item.raw_metadata["published_problem"]
    # The schedule itself is still complete.
    assert item.raw_metadata["corporate_action"]["ex_date"] == "2026-09-24"


# --------------------------------------------------------------------------- #
# clarifications, denials and the exchange's own category
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "text",
    [
        "Canarys Automations Limited has informed the Exchange about Rumour Verification - Regulation 30(11)",
        "The Exchange has sought clarification from Whirlpool of India Limited with respect to recent news",
        "Significant movement in price has been observed in INDO-MIM Limited",
        "Significant increase in volume has been observed in Scoda Tubes Limited",
        "Reply to Clarification- Financial results",
    ],
)
def test_clarification_filings_are_recognised(text):
    """These are how a reported item gets resolved, so missing one is costly.

    The Regulation 30(11) wording in particular contains no form of the word
    "clarification", and was not detected at all before it was added.
    """
    assert looks_like_clarification(text)


@pytest.mark.parametrize(
    "text",
    [
        "Intimation regarding Closure of Trading Window",
        "Declaration of NAV",
        "Outcome of Board Meeting",
    ],
)
def test_routine_filings_are_not_clarifications(text):
    assert not looks_like_clarification(text)


def test_denial_wording_is_recognised():
    assert looks_like_denial("The Company denies the news report as factually incorrect")
    assert looks_like_denial("There is no such proposal under consideration")
    assert not looks_like_denial("The Company confirms the acquisition")


@pytest.mark.parametrize(
    "category, expected",
    [
        ("Outcome of Board Meeting", "board_meeting"),
        ("Board Meeting Intimation", "board_meeting"),
        ("Credit Rating- Revision", "credit_rating_change"),
        ("Change in Directors/KMP/SMP/Auditor/RTA", "management_change"),
        ("Bagging/Receiving of orders/contracts  (Sub-para 4-Para B)", "big_order"),
        ("Corporate Insolvency Resolution Process", "insolvency_nclt"),
        ("Rumour Verification - Regulation 30(11)", "clarification_reply"),
        ("News Verification", "clarification_request"),
        ("Price movement", "clarification_request"),
        ("Spurt in Volume", "clarification_request"),
    ],
)
def test_exchange_category_supplies_an_event_type(category, expected):
    """The exchange's own SEBI LODR label beats guessing from the subject.

    A subject like "X has informed the Exchange about Rumour Verification"
    contains none of the words the keyword catalogue looks for.
    """
    assert event_type_for_category(category) == expected


@pytest.mark.parametrize(
    "category",
    [
        "Trading Window",
        "Trading Window-XBRL",
        "Declaration of NAV",
        "Copy of Newspaper Publication",
        "General Updates",
        "",
        None,
    ],
)
def test_procedural_categories_get_no_event_type(category):
    """A trading-window closure is not a market event.

    Giving it one would invent an event, which matters more than the coverage
    it would add.
    """
    assert event_type_for_category(category) is None
