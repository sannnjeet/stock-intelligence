"""Regulatory citations are not events.

Indian listed-company filings cite the regulation they are filed under, and
the citation names the regulator: "Regulation 30 of SEBI (Listing Obligations
and Disclosure Requirements) Regulations, 2015", "pursuant to SEBI
(Prohibition of Insider Trading) Regulations, 2015". A keyword classifier that
reads those words as news about SEBI types a trading-window closure as a SEBI
action - which is what happened to 2,356 stored events before Phase 9.

This removes the citation span before keywords are matched. What remains is
what the filing is *about*: "SEBI imposes a penalty" still contains "SEBI";
"the Trading Window shall be closed pursuant to SEBI (PIT) Regulations" no
longer does.
"""

from __future__ import annotations

import re

#: "Regulations, 2015" / "Rules 2018" - the act word and optional year.
_ACT = r"(?:regulations?|rules?)(?:\s*,?\s*(?:19|20)\d{2})?"

#: An optional "Regulation 30(4) and 33 of the" lead-in, so what is left
#: behind does not read as a regulation-themed event either.
_LEAD_IN = (
    r"(?:\b(?:regulations?|reg\.|clauses?|rules?|sections?)\s*"
    r"\d+[a-z]?(?:\s*\(\s*\w+\s*\))*"
    r"(?:\s*(?:,|and|&|/)\s*\d+[a-z]?(?:\s*\(\s*\w+\s*\))*)*"
    r"\s+(?:of\s+)?(?:the\s+)?)?"
)

_REGULATOR = r"(?:\bSEBI\b|\bsecurities\s+and\s+exchange\s+board\s+of\s+india\b)"

_CITATION = re.compile(
    _LEAD_IN
    + _REGULATOR
    + r"\s*(?:"
    # SEBI (Listing Obligations and Disclosure Requirements) Regulations, 2015
    # - the act word is required after a closed bracket, so "Securities and
    # Exchange Board of India (SEBI) imposes..." keeps its actor.
    + r"\([^()]{2,160}\)\s*,?\s*" + _ACT
    # ...or a bracket the exchange truncated: "SEBI (Prohibition of Insider Tr"
    + r"|\([^()]{2,160}$"
    # SEBI Listing Regulations / SEBI LODR Regulations / SEBI PIT Regulations
    + r"|(?:listing|lodr|pit|sast|icdr|takeover)\s+" + _ACT
    # SEBI (LODR) / SEBI LODR, with no act word after it
    + r"|\(?\s*(?:lodr|pit|sast|icdr)\s*\)?(?![a-z])"
    + r")",
    re.IGNORECASE,
)

#: A circular reference number: "SEBI/HO/CFD/CMD1/CIR/P/2019/140".
_CIRCULAR_REFERENCE = re.compile(
    r"\bSEBI\s+circular\s+(?:no\.?|number|ref(?:erence)?\.?)?\s*[:\-]?\s*"
    r"SEBI\s*/\s*[\w][\w/\-.]*"
    r"|\bSEBI\s*/\s*[A-Z0-9][\w/\-.]*",
    re.IGNORECASE,
)


def strip_regulatory_citations(text: str | None) -> str:
    """``text`` with regulation citations replaced by a space.

    A space rather than nothing, so the words either side stay separate.
    """
    if not text:
        return text or ""
    text = _CIRCULAR_REFERENCE.sub(" ", text)
    return _CITATION.sub(" ", text)


__all__ = ["strip_regulatory_citations"]
