"""Article extraction tests.

Structured metadata is preferred over scraping, and a page with no publication
time must say so rather than have one invented for it.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from backend.extraction.article import extract_article, extract_body
from backend.utils.timeutils import IST, PRECISION_DAY, PRECISION_UNKNOWN, to_ist

JSON_LD_PAGE = """
<html><head>
<title>Reliance bags Rs 1,250 crore order | Example News</title>
<link rel="canonical" href="https://example.test/news/reliance-order"/>
<meta property="og:title" content="Reliance bags Rs 1,250 crore order"/>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"NewsArticle",
 "headline":"Reliance bags Rs 1,250 crore order",
 "datePublished":"2025-08-12T18:42:13+05:30",
 "dateModified":"2025-08-12T19:05:00+05:30",
 "description":"The order will be executed over 24 months.",
 "articleSection":"Markets",
 "author":[{"@type":"Person","name":"Staff Reporter"}],
 "keywords":"reliance,orders,capex"}
</script>
</head><body>
<nav>Home Markets Companies</nav>
<div class="article-body">
<p>Reliance Industries said on Tuesday it had received an order worth Rs 1,250 crore from a state-run utility.</p>
<p>The order will be executed over a period of twenty four months, the company said in an exchange filing.</p>
<div class="also-read"><p>Also read: a different story that must not appear in the body</p></div>
</div>
<div class="comments"><p>This is a reader comment that must be stripped from the body.</p></div>
</body></html>
"""

META_PAGE = """
<html><head>
<meta name="pubdate" content="12 Aug 2025, 06:42 PM IST"/>
<meta name="title" content="TCS wins multi-year deal"/>
<meta name="description" content="Deal value not disclosed."/>
</head><body><article>
<p>Tata Consultancy Services has won a multi-year deal from a European bank, the company said.</p>
<p>The value of the contract was not disclosed by either party in the announcement.</p>
</article></body></html>
"""

TIME_ELEMENT_PAGE = """
<html><head><title>Infosys announces buyback</title></head><body>
<div class="byline">By Our Correspondent</div>
<time datetime="2025-08-12T09:15:00+05:30">Aug 12, 2025</time>
<div class="story-body">
<p>Infosys said its board had approved a share buyback proposal at a meeting held on Tuesday morning.</p>
</div></body></html>
"""

BYLINE_PAGE = """
<html><head><title>HDFC Bank Q2 results</title></head><body>
<div class="publish-date">Updated: 12 Aug 2025, 06:42 PM IST</div>
<div class="Normal">
<p>HDFC Bank reported a rise in net profit for the quarter ended June, helped by higher net interest income.</p>
</div></body></html>
"""

NO_DATE_PAGE = """
<html><head><title>Some market commentary</title></head><body>
<main><p>The market was broadly higher through the session with gains led by index heavyweights.</p></main>
</body></html>
"""

DATE_ONLY_PAGE = """
<html><head>
<title>Board meeting intimation</title>
<meta name="dc.date" content="2025-08-12"/>
</head><body><article>
<p>The company has intimated the exchange of a board meeting to be held later this month.</p>
</article></body></html>
"""


def test_json_ld_is_preferred():
    article = extract_article(JSON_LD_PAGE, url="https://example.test/x")
    assert article.published_source == "json-ld"
    assert to_ist(article.published_at) == datetime(2025, 8, 12, 18, 42, 13, tzinfo=IST)
    assert article.title == "Reliance bags Rs 1,250 crore order"
    assert article.section == "Markets"
    assert article.authors == ["Staff Reporter"]
    assert article.keywords == ["reliance", "orders", "capex"]
    assert article.canonical_url == "https://example.test/news/reliance-order"
    assert to_ist(article.modified.value) == datetime(2025, 8, 12, 19, 5, tzinfo=IST)


def test_body_excludes_navigation_comments_and_related_links():
    article = extract_article(JSON_LD_PAGE)
    body = article.body or ""
    assert "received an order worth Rs 1,250 crore" in body
    assert "Also read" not in body
    assert "reader comment" not in body
    assert "Home Markets Companies" not in body


@pytest.mark.parametrize(
    "page,source,expected_hour",
    [
        (META_PAGE, "meta:pubdate", 18),
        (TIME_ELEMENT_PAGE, "time-element", 9),
        (BYLINE_PAGE, "byline-text", 18),
    ],
)
def test_falls_back_through_the_metadata_sources(page, source, expected_hour):
    article = extract_article(page)
    assert article.published_source == source
    assert to_ist(article.published_at).hour == expected_hour


def test_page_with_no_date_says_so():
    """The caller must keep the item with an unknown time, not the fetch time."""
    article = extract_article(NO_DATE_PAGE)
    assert article.published_at is None
    assert not article.has_published_time
    assert article.published_precision == PRECISION_UNKNOWN
    assert "no publication time found on page" in article.notes


def test_date_only_page_keeps_day_precision():
    article = extract_article(DATE_ONLY_PAGE)
    assert article.published_at is not None
    assert article.published_precision == PRECISION_DAY
    assert to_ist(article.published_at).date() == date(2025, 8, 12)


def test_empty_and_broken_pages_do_not_raise():
    assert extract_article("").notes == ["empty page"]
    assert extract_article("   ").published_at is None
    # Not HTML at all: no crash, just nothing found.
    assert extract_article("{not html}").published_at is None


def test_malformed_json_ld_falls_through_to_meta():
    page = """
    <html><head>
    <script type="application/ld+json">{ this is not valid json </script>
    <meta name="pubdate" content="12 Aug 2025, 06:42 PM IST"/>
    <meta name="title" content="Still readable"/>
    </head><body><article><p>Body text long enough to be extracted as content.</p></article></body></html>
    """
    article = extract_article(page)
    assert article.published_source == "meta:pubdate"
    assert article.title == "Still readable"


def test_metadata_payload_is_compact():
    payload = extract_article(JSON_LD_PAGE).to_metadata()
    assert payload["published_source"] == "json-ld"
    assert payload["section"] == "Markets"
    assert "modified_at" in payload
    # Nothing empty is stored.
    assert all(value for value in payload.values())


def test_extract_body_returns_none_when_there_is_nothing():
    from bs4 import BeautifulSoup

    assert extract_body(BeautifulSoup("<html><body></body></html>", "html.parser")) is None


def test_no_date_page_still_yields_a_body():
    """A missing timestamp must not discard the content."""
    article = extract_article(NO_DATE_PAGE)
    assert article.body
    assert "broadly higher" in article.body
