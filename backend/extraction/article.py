"""Article metadata and body extraction from an HTML page.

Used when a feed gives only a headline and a link, and the publication time or
the body is needed. Structured metadata is preferred over scraping, in this
order:

1. **JSON-LD** ``NewsArticle`` / ``Article`` - the most reliable, and what
   publishers maintain for search engines
2. **OpenGraph / article meta tags** (``article:published_time``)
3. **Generic meta tags** (``pubdate``, ``dc.date``, ``parsely-pub-date``)
4. **``<time datetime>``** elements
5. **Visible byline text** as a last resort

Nothing is guessed. If no publication time is found the result says so and the
caller keeps the item with an unknown timestamp rather than inventing one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.normalization.text import clean_headline, clean_summary, strip_html
from backend.normalization.timestamps import ParsedTimestamp, best_timestamp, parse_timestamp
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Meta tag names/properties that carry a publication time, best first.
_PUBLISHED_META = (
    "article:published_time",
    "article:published",
    "og:published_time",
    "published_time",
    "publishdate",
    "pubdate",
    "publish-date",
    "date",
    "dc.date",
    "dc.date.issued",
    "dcterms.created",
    "parsely-pub-date",
    "sailthru.date",
    "cxenseparse:recs:publishtime",
    "lastmod",
)

_MODIFIED_META = (
    "article:modified_time",
    "og:updated_time",
    "lastmodified",
    "dc.date.modified",
    "dcterms.modified",
    "revised",
)

_TITLE_META = ("og:title", "twitter:title", "parsely-title", "title")
_SUMMARY_META = ("og:description", "twitter:description", "description")
_SECTION_META = ("article:section", "parsely-section", "cxenseparse:recs:articlesection")

#: JSON-LD types that represent an article.
_ARTICLE_TYPES = {
    "newsarticle", "article", "reportagenewsarticle", "blogposting",
    "analysisnewsarticle", "backgroundnewsarticle", "opinionnewsarticle",
}

#: Elements whose text is never article body.
_STRIP_TAGS = (
    "script", "style", "noscript", "nav", "header", "footer", "aside", "form",
    "iframe", "figure", "figcaption", "button", "svg",
)

#: Class/id fragments that mark non-article furniture.
_JUNK_PATTERN = re.compile(
    r"(comment|share|social|related|recommend|trending|newsletter|subscribe|"
    r"advert|promo|sidebar|breadcrumb|tag-?list|author-?box|also-?read|"
    r"most-?read|popular|widget|paywall|disclaimer)",
    re.IGNORECASE,
)

#: Containers that usually hold the article body, best first.
_BODY_SELECTORS = (
    "div[itemprop='articleBody']",
    "div.articleBody",
    "div.article-body",
    "div.story-body",
    "div.storyContent",
    "div.article_content",
    "div.artText",
    "div.Normal",
    "section.article-body",
    "article",
    "main",
)


@dataclass(slots=True)
class ExtractedArticle:
    """What could be read off a page. Missing fields stay ``None``."""

    url: str | None = None
    canonical_url: str | None = None
    title: str | None = None
    summary: str | None = None
    body: str | None = None
    published: ParsedTimestamp | None = None
    modified: ParsedTimestamp | None = None
    section: str | None = None
    authors: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    #: Where the publication time came from, e.g. ``json-ld`` or ``meta:pubdate``.
    published_source: str | None = None
    #: Problems worth logging, e.g. "no publication time found on page".
    notes: list[str] = field(default_factory=list)

    @property
    def published_at(self) -> datetime | None:
        return self.published.value if self.published else None

    @property
    def published_precision(self) -> str:
        from backend.utils.timeutils import PRECISION_UNKNOWN

        return self.published.precision if self.published else PRECISION_UNKNOWN

    @property
    def has_published_time(self) -> bool:
        return bool(self.published and self.published.known)

    def to_metadata(self) -> dict[str, Any]:
        """Compact form stored in ``articles.raw_metadata_json``."""
        payload: dict[str, Any] = {}
        if self.canonical_url:
            payload["canonical_url"] = self.canonical_url
        if self.section:
            payload["section"] = self.section
        if self.authors:
            payload["authors"] = self.authors
        if self.keywords:
            payload["keywords"] = self.keywords
        if self.published_source:
            payload["published_source"] = self.published_source
        if self.modified and self.modified.known:
            from backend.utils.timeutils import to_db

            payload["modified_at"] = to_db(self.modified.value)
        if self.notes:
            payload["extraction_notes"] = self.notes
        return payload


def _soup(html_text: str):
    """Parse HTML with lxml, falling back to the stdlib parser."""
    from bs4 import BeautifulSoup

    for parser in ("lxml", "html.parser"):
        try:
            return BeautifulSoup(html_text, parser)
        except Exception:  # lxml missing or a malformed document
            continue
    return BeautifulSoup(html_text, "html.parser")


def _meta_content(soup, names: tuple[str, ...]) -> tuple[str | None, str | None]:
    """First matching meta tag's content, plus which name matched."""
    for name in names:
        for attr in ("property", "name", "itemprop"):
            tag = soup.find("meta", attrs={attr: re.compile(f"^{re.escape(name)}$", re.I)})
            if tag:
                content = (tag.get("content") or "").strip()
                if content:
                    return content, f"meta:{name}"
    return None, None


def _iter_json_ld(soup):
    """Yield every JSON-LD object on the page, flattening ``@graph``."""
    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            # Publishers ship malformed JSON-LD routinely; skip it quietly and
            # fall through to the meta tags.
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                if "@graph" in node:
                    stack.extend(
                        node["@graph"] if isinstance(node["@graph"], list) else [node["@graph"]]
                    )
                yield node


def _is_article_node(node: dict) -> bool:
    node_type = node.get("@type") or node.get("type")
    if isinstance(node_type, list):
        return any(str(t).lower() in _ARTICLE_TYPES for t in node_type)
    return str(node_type or "").lower() in _ARTICLE_TYPES


def _names_from(value: Any) -> list[str]:
    """Pull author names out of JSON-LD's several shapes."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        name = value.get("name")
        return [str(name).strip()] if name else []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_names_from(item))
        return out
    return []


def extract_article(
    html_text: str,
    *,
    url: str | None = None,
    now: datetime | None = None,
) -> ExtractedArticle:
    """Extract metadata and body text from an article page."""
    result = ExtractedArticle(url=url)
    if not html_text or not html_text.strip():
        result.notes.append("empty page")
        return result

    try:
        soup = _soup(html_text)
    except Exception as exc:
        logger.debug("could not parse HTML for %s: %s", url, exc)
        result.notes.append(f"html parse failed: {exc}")
        return result

    # --- 1. JSON-LD ------------------------------------------------------
    published_raw: Any = None
    modified_raw: Any = None
    for node in _iter_json_ld(soup):
        if not _is_article_node(node):
            continue
        published_raw = published_raw or node.get("datePublished") or node.get("dateCreated")
        modified_raw = modified_raw or node.get("dateModified")
        result.title = result.title or clean_headline(node.get("headline") or node.get("name"))
        result.summary = result.summary or clean_summary(node.get("description"))
        result.section = result.section or (node.get("articleSection") or None)
        result.authors = result.authors or _names_from(node.get("author"))
        keywords = node.get("keywords")
        if keywords and not result.keywords:
            result.keywords = (
                [k.strip() for k in keywords.split(",") if k.strip()]
                if isinstance(keywords, str)
                else [str(k).strip() for k in keywords if str(k).strip()]
            )
        if published_raw:
            result.published_source = "json-ld"
            break

    # --- 2/3. meta tags --------------------------------------------------
    if not published_raw:
        published_raw, source = _meta_content(soup, _PUBLISHED_META)
        if published_raw:
            result.published_source = source
    if not modified_raw:
        modified_raw, _ = _meta_content(soup, _MODIFIED_META)

    if not result.title:
        title, _ = _meta_content(soup, _TITLE_META)
        if not title and soup.title:
            title = soup.title.get_text()
        result.title = clean_headline(title)
    if not result.summary:
        summary, _ = _meta_content(soup, _SUMMARY_META)
        result.summary = clean_summary(summary)
    if not result.section:
        section, _ = _meta_content(soup, _SECTION_META)
        result.section = section

    canonical = soup.find("link", attrs={"rel": re.compile("^canonical$", re.I)})
    if canonical and canonical.get("href"):
        result.canonical_url = canonical["href"].strip()

    # --- 4. <time datetime> ----------------------------------------------
    if not published_raw:
        for tag in soup.find_all("time"):
            candidate = (tag.get("datetime") or tag.get("data-datetime") or "").strip()
            if not candidate:
                candidate = strip_html(tag.get_text())
            if candidate:
                parsed = parse_timestamp(candidate, now=now)
                if parsed.known:
                    result.published = parsed
                    result.published_source = "time-element"
                    break

    # --- 5. visible byline text ------------------------------------------
    if not published_raw and result.published is None:
        byline = _find_byline_date(soup)
        if byline:
            parsed = parse_timestamp(byline, now=now)
            if parsed.known:
                result.published = parsed
                result.published_source = "byline-text"

    if published_raw and result.published is None:
        result.published = best_timestamp(published_raw, now=now)
    if modified_raw:
        result.modified = best_timestamp(modified_raw, now=now)

    if result.published is None or not result.published.known:
        # Explicit, because the caller must keep the item with an unknown time
        # rather than substituting the fetch time.
        result.notes.append("no publication time found on page")

    result.body = extract_body(soup)
    if not result.body:
        result.notes.append("no article body found")

    return result


_BYLINE_PATTERN = re.compile(
    r"(?:updated|published|posted|last\s+updated)\s*[:\-]?\s*"
    r"([^\n|]{6,60}?(?:am|pm|ist|\d{4})[^\n|]{0,12})",
    re.IGNORECASE,
)


def _find_byline_date(soup) -> str | None:
    """Look for a date inside elements that look like a byline."""
    for tag in soup.find_all(
        ["div", "span", "p", "li"],
        attrs={"class": re.compile(r"(byline|date|time|publish|meta)", re.I)},
        limit=40,
    ):
        text = strip_html(tag.get_text())
        if not text or len(text) > 200:
            continue
        match = _BYLINE_PATTERN.search(text)
        if match:
            return match.group(1).strip()
        # A short element that is mostly a date.
        if len(text) <= 60 and re.search(r"\d{4}", text) and re.search(r"[A-Za-z]{3}", text):
            return text
    return None


def extract_body(soup, *, min_paragraph_length: int = 40, max_length: int = 20_000) -> str | None:
    """Extract readable body text.

    A deliberately simple readability pass: remove furniture, then take the
    candidate container with the most paragraph text. Good enough to give the
    classifier and the entity extractor something to work with; it is not a
    full readability implementation.
    """
    if soup is None:
        return None

    try:
        working = _soup(str(soup))
    except Exception:  # pragma: no cover
        working = soup

    for tag_name in _STRIP_TAGS:
        for tag in working.find_all(tag_name):
            tag.decompose()

    for tag in working.find_all(attrs={"class": _JUNK_PATTERN}):
        tag.decompose()
    for tag in working.find_all(attrs={"id": _JUNK_PATTERN}):
        tag.decompose()

    best_text = ""
    for selector in _BODY_SELECTORS:
        for container in working.select(selector):
            text = _paragraph_text(container, min_paragraph_length)
            if len(text) > len(best_text):
                best_text = text
        if len(best_text) > 400:
            break

    if len(best_text) < 200:
        fallback = _paragraph_text(working, min_paragraph_length)
        if len(fallback) > len(best_text):
            best_text = fallback

    best_text = best_text.strip()
    if not best_text:
        return None
    return best_text[:max_length]


def _paragraph_text(container, min_paragraph_length: int) -> str:
    """Join the container's paragraph-like text, dropping short fragments."""
    parts: list[str] = []
    for tag in container.find_all(["p", "h2", "h3", "li"]):
        text = strip_html(tag.get_text())
        if len(text) >= min_paragraph_length:
            parts.append(text)
    if parts:
        return "\n\n".join(parts)
    # Some pages put the body in bare divs with <br> separators.
    text = strip_html(container.get_text())
    return text if len(text) >= min_paragraph_length else ""


__all__ = ["ExtractedArticle", "extract_article", "extract_body"]
