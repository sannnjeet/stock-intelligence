"""Deterministic checks on what the local model writes.

The model proposes; these decide. Each check is simple enough to be sure
of, and each targets one way a language model misleads:

* :func:`unsupported_numbers` - a figure the sources never stated. The spec
  forbids inventing prices, values or timestamps, and an invented number is
  the commonest hallucination in a financial summary.
* :func:`unsupported_words` - for a shortened headline, any content word not
  in the original. Shortening may only remove.
* :func:`introduced_causal_phrases` - "due to", "driven by"... that the
  sources did not use. The project never claims causation.
* :func:`quote_found` - a quotation that is not actually in the text.
* :func:`distinctive_tokens` - the words that tell one candidate company
  from the others, so a quote can be checked for naming the one chosen.
"""

from __future__ import annotations

import re
from typing import Iterable

from backend.database.repositories.securities import alias_key

#: Phrases that assert a cause. The same list the investigation tests hold
#: every conclusion to.
CAUSAL_PHRASES: tuple[str, ...] = (
    "caused", "causing", "because of", "due to", "led to", "resulted in",
    "as a result of", "driven by", "triggered by", "on the back of",
    "thanks to", "owing to",
)

#: Words a shortened headline may use without the original containing them.
_FUNCTION_WORDS = frozenset(
    """
    a an the of in on at to for from by with and or as is are was were be been
    its it this that these those has have had will would into over under after
    before about per via than vs
    """.split()
)

_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD_RE = re.compile(r"[a-z][a-z0-9&'-]*")


def _numbers(text: str) -> set[str]:
    out = set()
    for match in _NUMBER_RE.findall(text or ""):
        value = match.replace(",", "").rstrip(".")
        if "." in value:
            value = value.rstrip("0").rstrip(".")
        out.add(value.lstrip("0") or "0")
    return out


def unsupported_numbers(generated: str, sources: Iterable[str]) -> set[str]:
    """Numbers in ``generated`` that appear in none of ``sources``.

    "Rs 2,000 crore" and "Rs 2000 crore" agree; "Rs 2,500 crore" does not.
    """
    known: set[str] = set()
    for text in sources:
        known |= _numbers(text)
    return _numbers(generated) - known


def _words(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def unsupported_words(generated: str, original: str) -> set[str]:
    """Content words in ``generated`` that ``original`` does not contain.

    Plural/singular and simple verb forms are allowed to differ, so
    "orders" / "order" and "wins" / "win" count as the same word.
    """
    have = set(_words(original))
    stems = {w.rstrip("s") for w in have}
    missing = set()
    for word in _words(generated):
        if word in _FUNCTION_WORDS or word in have or word.rstrip("s") in stems:
            continue
        missing.add(word)
    return missing


def introduced_causal_phrases(generated: str, sources: Iterable[str]) -> list[str]:
    """Causal phrases the output uses and none of the sources did."""
    source_text = " ".join(sources).lower()
    lowered = (generated or "").lower()
    return [
        phrase for phrase in CAUSAL_PHRASES
        if phrase in lowered and phrase not in source_text
    ]


def _squash(text: str) -> str:
    return " ".join((text or "").lower().split())


def quote_found(quote: str | None, text: str) -> bool:
    """Is ``quote`` really in ``text`` (case and spacing aside)?"""
    needle = _squash(quote or "")
    return len(needle) >= 3 and needle in _squash(text)


def distinctive_tokens(name: str, symbol: str | None, others: Iterable[tuple[str, str | None]]) -> set[str]:
    """Words naming this company that none of the other candidates share.

    "Kalpataru Projects International" against "Kalpataru Limited" gives
    {"projects", "international"}: a quote containing either names the first
    one. A candidate with no distinctive word can never be verified by a
    quote - it stays unresolved rather than being chosen on the model's say.
    """
    def tokens(n: str, s: str | None) -> set[str]:
        out = set(alias_key(n).split())
        if s:
            out.add(s.lower())
        return {t for t in out if len(t) >= 3}

    mine = tokens(name, symbol)
    for other_name, other_symbol in others:
        mine -= tokens(other_name, other_symbol)
    return mine


def quote_names(quote: str, tokens: set[str]) -> bool:
    words = set(_words(quote))
    return bool(words & tokens)


__all__ = [
    "CAUSAL_PHRASES",
    "distinctive_tokens",
    "introduced_causal_phrases",
    "quote_found",
    "quote_names",
    "unsupported_numbers",
    "unsupported_words",
]
