"""Text normalization for headlines and summaries.

Two separate jobs, and the distinction matters (spec section 14):

* :func:`clean_headline` fixes what is objectively broken - HTML entities,
  stray tags, collapsed whitespace, mojibake. This is what gets stored as the
  **original headline**, and it never changes the words.
* :func:`display_headline` may shorten and tidy for presentation. The original
  is never overwritten by it.

:func:`normalize_for_matching` produces the aggressively-stripped form used by
deduplication only; it is never shown to anyone.
"""

from __future__ import annotations

import html
import re
import unicodedata

#: Tags left in RSS descriptions.
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")

#: Digit-group separators inside a number: "1,250" and the Indian
#: "5,00,000" both normalise to a single token, because an order value is a
#: strong deduplication signal and must not split into "1" + "250".
_DIGIT_GROUP_RE = re.compile(r"(?<=\d)[,\s](?=\d{2,3}\b)")

#: Publisher suffixes RSS titles carry, e.g. "... - The Economic Times".
_OUTLET_SUFFIX_RE = re.compile(
    r"\s*[-|–—]\s*(?:"
    r"the\s+economic\s+times|economic\s+times|business\s+standard|mint|livemint|"
    r"the\s+hindu\s+businessline|businessline|financial\s+express|moneycontrol|"
    r"reuters|pti|ians|bloomberg|cnbc[\s-]*tv18|zee\s*business|ndtv\s*profit|"
    r"the\s+hindu|times\s+of\s+india|hindustan\s+times"
    r")\s*$",
    re.IGNORECASE,
)

#: Leading editorial labels: "Exclusive:", "Breaking:", "Just In |".
_LEAD_LABEL_RE = re.compile(
    r"^\s*(?:exclusive|breaking(?:\s+news)?|just\s+in|update|updated|live|alert|"
    r"watch|explained|big\s+news|market\s+watch|buzzing\s+stocks?)\s*[:|\-–]\s*",
    re.IGNORECASE,
)

#: Trailing "; here's why", "- all you need to know", "| Check details"
_TRAILING_FLUFF_RE = re.compile(
    r"\s*[;,|\-–]\s*(?:"
    r"here(?:'|’)?s\s+(?:why|what|how).*|"
    r"all\s+you\s+need\s+to\s+know|check\s+details?|details?\s+here|"
    r"know\s+more|read\s+more|full\s+list|explained|what\s+we\s+know"
    r")\s*\.?\s*$",
    re.IGNORECASE,
)

#: Common mojibake from feeds that declare the wrong encoding.
_MOJIBAKE = {
    "â‚¹": "₹",
    "â€™": "’",
    "â€˜": "‘",
    "â€œ": "“",
    "â€\x9d": "”",
    "â€“": "–",
    "â€”": "—",
    "â€¦": "…",
    "Â ": " ",
    "Ã—": "×",
}

#: Words with no discriminating power when matching two headlines.
_STOPWORDS = frozenset(
    """
    a an the and or but of in on at to for from by with as is are was were be been
    being it its this that these those will would shall should may might can could
    has have had do does did not no nor so than then there here after before during
    up down over under again further once about into through between out off
    says said say new
    """.split()
)


def strip_html(text: str | None) -> str:
    """Remove tags and unescape entities, leaving readable plain text.

    Stripping and unescaping alternate because feeds routinely double-escape:
    ``&lt;b&gt;`` unescapes to ``<b>``, which is only then a tag to remove.
    Three passes is plenty and bounds the work.
    """
    if not text:
        return ""
    current = text
    for _ in range(3):
        current = _SCRIPT_STYLE_RE.sub(" ", current)
        current = _TAG_RE.sub(" ", current)
        unescaped = html.unescape(current)
        if unescaped == current:
            break
        current = unescaped
    return _WHITESPACE_RE.sub(" ", current).strip()


def fix_mojibake(text: str) -> str:
    """Repair the usual UTF-8-read-as-Latin-1 damage."""
    if not text:
        return text
    for broken, fixed in _MOJIBAKE.items():
        if broken in text:
            text = text.replace(broken, fixed)
    return text


def clean_headline(text: str | None, *, max_length: int = 500) -> str:
    """Normalise a headline **without changing its words**.

    Safe to store as the original headline: it only strips tags, unescapes
    entities, repairs mojibake, normalises Unicode and collapses whitespace.
    """
    if not text:
        return ""
    cleaned = strip_html(text)
    cleaned = fix_mojibake(cleaned)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    # Normalise the various dashes and quotes news systems emit, so the same
    # headline from two feeds compares equal.
    cleaned = (
        cleaned.replace(" ", " ")
        .replace("‘", "'")
        .replace("’", "'")
        .replace("“", '"')
        .replace("”", '"')
    )
    # BSE escapes apostrophes by doubling them, so its feed carries
    # "Company''s History" and "Ahmedabad''s". No English text has a doubled
    # apostrophe, so this is unambiguously a source artefact rather than the
    # publisher's wording, and collapsing it does not change any word.
    cleaned = cleaned.replace("''", "'")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().strip("|-– ").strip()
    return cleaned[:max_length]


def strip_outlet_suffix(text: str) -> str:
    """Drop a trailing publisher name from an RSS title."""
    previous = None
    while previous != text:
        previous = text
        text = _OUTLET_SUFFIX_RE.sub("", text).strip()
    return text


def display_headline(
    text: str | None,
    *,
    max_length: int = 160,
    strip_outlet: bool = True,
    strip_labels: bool = True,
) -> str:
    """A tidied headline for presentation only.

    Removes the publisher suffix, leading editorial labels and trailing
    "here's why" fluff, then truncates on a word boundary. The stored original
    is untouched.
    """
    cleaned = clean_headline(text)
    if not cleaned:
        return ""

    if strip_outlet:
        cleaned = strip_outlet_suffix(cleaned)
    if strip_labels:
        previous = None
        while previous != cleaned:
            previous = cleaned
            cleaned = _LEAD_LABEL_RE.sub("", cleaned).strip()
        cleaned = _TRAILING_FLUFF_RE.sub("", cleaned).strip()

    cleaned = cleaned.strip(" ;,:|-–").strip()
    if not cleaned:
        # Everything was fluff; fall back to the real headline rather than
        # showing an empty line.
        return clean_headline(text)[:max_length]

    return truncate_words(cleaned, max_length)


def truncate_words(text: str, max_length: int) -> str:
    """Truncate at a word boundary, with an ellipsis when cut."""
    if len(text) <= max_length:
        return text
    cut = text[: max_length - 1]
    space = cut.rfind(" ")
    if space > max_length * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def clean_summary(text: str | None, *, max_length: int = 1000) -> str:
    """Plain-text summary, de-tagged and truncated at a sentence if possible."""
    cleaned = clean_headline(text, max_length=max_length * 2)
    if not cleaned:
        return ""
    if len(cleaned) <= max_length:
        return cleaned
    cut = cleaned[:max_length]
    for terminator in (". ", "! ", "? "):
        index = cut.rfind(terminator)
        if index > max_length * 0.5:
            return cut[: index + 1].strip()
    return truncate_words(cleaned, max_length)


def normalize_for_matching(text: str | None) -> str:
    """Aggressively normalised form used only for similarity comparison.

    Lowercased, punctuation removed, digits kept (they carry order values and
    percentages, which are strong matching signals). Never displayed.
    """
    if not text:
        return ""
    cleaned = clean_headline(text).lower()
    cleaned = strip_outlet_suffix(cleaned)
    # Join grouped digits first, so "rs 1,250 crore" and "rs 1250 crore" produce
    # the same token instead of "1" + "250".
    cleaned = _DIGIT_GROUP_RE.sub("", cleaned)
    cleaned = re.sub(r"[^a-z0-9%\s]+", " ", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def significant_tokens(text: str | None, *, min_length: int = 3) -> set[str]:
    """Content words from ``text``, for cheap overlap checks."""
    normalised = normalize_for_matching(text)
    return {
        token
        for token in normalised.split()
        if len(token) >= min_length and token not in _STOPWORDS
    }


def token_overlap(a: str | None, b: str | None) -> float:
    """Jaccard overlap of the significant tokens of two strings, 0.0-1.0."""
    tokens_a = significant_tokens(a)
    tokens_b = significant_tokens(b)
    if not tokens_a or not tokens_b:
        return 0.0
    intersection = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return intersection / union if union else 0.0


#: Words that start a headline but are never a company name.
_LEADING_NON_COMPANY = frozenset(
    """
    shares stock stocks market markets sensex nifty banknifty index indices
    government govt centre cabinet ministry budget rupee crude gold silver
    sebi rbi nse bse gst it fmcg auto pharma banks banking metal realty
    breaking exclusive update live watch explained buzzing top these this
    what why how when where after before amid despite global asian us
    """.split()
)


def primary_company_name(text: str | None) -> str | None:
    """The company a headline is *about*, as opposed to any it mentions.

    Market headlines lead with the subject: "Reliance bags Rs 500 crore order
    from NTPC" is about Reliance, not NTPC. Deduplication needs this because
    two different companies winning orders from the same customer share an
    entity name but are not the same event.

    A deliberately narrow heuristic - the leading capitalised phrase, skipping
    a common opener like "Shares of". Returns ``None`` when the subject cannot
    be identified, and callers must treat that as "unknown", not "no match".
    Phase 4 replaces this with resolution against the ISIN security master.
    """
    cleaned = clean_headline(text)
    if not cleaned:
        return None

    # Skip an opener such as "Shares of", "Stock of", "Buy", "Sell".
    cleaned = re.sub(
        r"^(?:shares?|stock|stocks|scrip)\s+of\s+", "", cleaned, flags=re.IGNORECASE
    )
    cleaned = _LEAD_LABEL_RE.sub("", cleaned).strip()

    match = re.match(
        r"([A-Z][A-Za-z&.\-]*(?:\s+(?:of\s+|&\s+)?[A-Z][A-Za-z&.\-]*){0,4})", cleaned
    )
    if not match:
        return None

    phrase = match.group(1).strip(" .&-")
    if len(phrase) < 3:
        return None
    if phrase.lower() in _LEADING_NON_COMPANY:
        return None

    # Trim a trailing verb that got swept up by the capitalised run.
    words = phrase.split()
    while words and words[-1].lower() in _TRAILING_NON_COMPANY:
        words.pop()
    phrase = " ".join(words)
    return phrase if len(phrase) >= 3 else None


#: Words that can end a capitalised run without being part of the name.
_TRAILING_NON_COMPANY = frozenset(
    """
    shares share stock stocks q1 q2 q3 q4 fy board results ltd limited
    """.split()
)


def same_company(a: str | None, b: str | None) -> bool | None:
    """Do two company names refer to the same company?

    ``None`` means "cannot tell" - either name is missing - which callers must
    treat as neutral rather than as a mismatch. Containment handles the common
    "Reliance" / "Reliance Industries" case; an abbreviation such as "KPIL" for
    "Kalpataru Projects International" cannot be resolved here and needs the
    Phase 4 alias table.
    """
    if not a or not b:
        return None
    left = a.lower().strip()
    right = b.lower().strip()
    if left == right:
        return True
    if len(left) >= 4 and len(right) >= 4 and (left in right or right in left):
        return True
    # Share a distinctive leading token ("Tata Motors" / "Tata Motors Finance").
    left_tokens = left.split()
    right_tokens = right.split()
    if left_tokens and right_tokens and left_tokens[0] == right_tokens[0]:
        if len(left_tokens[0]) >= 4:
            return True
    return False


def candidate_company_names(text: str | None) -> set[str]:
    """Capitalised phrases that might be company names.

    A deliberately crude heuristic used for a first-pass entity-overlap check
    in deduplication. Real resolution to an ISIN-keyed security happens in
    Phase 4 against the security master; this is not a substitute for it.
    """
    cleaned = clean_headline(text)
    if not cleaned:
        return set()

    out: set[str] = set()
    # Runs of capitalised words, optionally joined by "&" or "of".
    for match in re.finditer(
        r"\b([A-Z][A-Za-z&.\-]*(?:\s+(?:of\s+|&\s+)?[A-Z][A-Za-z&.\-]*){0,4})", cleaned
    ):
        phrase = match.group(1).strip(" .&-")
        # A single short word, or a sentence-initial capital, is noise.
        if len(phrase) < 4:
            continue
        if match.start() == 0 and " " not in phrase and phrase.lower() in _LEADING_NON_COMPANY:
            continue
        out.add(phrase)

    # All-caps tokens are usually tickers (RELIANCE, TCS, HDFCBANK).
    for match in re.finditer(r"\b([A-Z]{2,}(?:[&-][A-Z]+)*)\b", cleaned):
        token = match.group(1)
        if token not in {"AND", "THE", "FOR", "NEW", "IPO", "CEO", "CFO", "MD", "AGM", "EGM"}:
            out.add(token)

    return out


__all__ = [
    "strip_html",
    "fix_mojibake",
    "clean_headline",
    "strip_outlet_suffix",
    "display_headline",
    "truncate_words",
    "clean_summary",
    "normalize_for_matching",
    "significant_tokens",
    "token_overlap",
    "candidate_company_names",
    "primary_company_name",
    "same_company",
]
