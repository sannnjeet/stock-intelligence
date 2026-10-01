"""Commodity news: which collected stories are about commodities, and which kind.

A story from an ordinary news feed belongs here when its *headline* names a
commodity or its market - a passing word in the summary (a tanker in a rescue
story, LNG in an investment plan) is not enough. Everything from a commodity
feed (sources named ``commodity_*``) belongs here, placed by its headline and
summary. Groups:

* **Precious metals** - gold, silver, bullion, platinum;
* **Energy** - crude, Brent/WTI, OPEC, natural gas/LNG, fuel prices;
* **Base metals** - copper, aluminium, zinc, nickel, lead, iron ore, steel prices;
* **Agri** - cotton, sugar, wheat, rice, edible oils, spices, coffee, sowing, monsoon;
* **Other** - MCX or "commodities" in general.

Bare "oil" is not enough (Oil India, edible-oil companies); "oil prices",
"crude" and the like are.
"""

from __future__ import annotations

import re

COMMODITY_SOURCE_PREFIX = "commodity_"

FAMILIES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("precious", "Gold & Silver", re.compile(
        r"\b(?:gold|silver|bullion|platinum|palladium|precious\s+metals?|yellow\s+metal)\b", re.I)),
    ("energy", "Energy", re.compile(
        r"\b(?:crude|brent|wti|opec\+?|natural\s+gas|lng|oil\s+(?:prices?|output|supply|supplies|demand|imports?|"
        r"exports?|futures|markets?|production|reserves?|at|hits?|tops?|near|above|below|falls?|rises?|jumps?|"
        r"slumps?|surges?|climbs?|drops?|gains?|rall(?:y|ies)|steadies|extends)|gasoline|diesel|petrol|"
        r"fuel\s+prices?|refin(?:ery|eries|ers|ing)\s+margins?|barrels?)\b", re.I)),
    ("base", "Base Metals", re.compile(
        r"\b(?:copper|alumin(?:i)?um|zinc|nickel|lead\s+prices?|tin\s+prices?|iron\s+ore|steel\s+prices?|"
        r"base\s+metals?|lme)\b", re.I)),
    ("agri", "Agri", re.compile(
        r"\b(?:cotton|sugar|wheat|rice|soy(?:bean|abean|a|oil|meal)?s?|palm\s+oil|edible\s+oils?|sunflower\s+oil|"
        r"mustard|chana|guar|jeera|turmeric|cardamom|pepper|coffee|cocoa|rubber|maize|pulses|kharif|rabi|"
        r"sowing|monsoon|ncdex|mentha|onion\s+prices?|agri(?:cultural)?\s+commodit(?:y|ies)|food\s+prices?)\b", re.I)),
)
GENERAL = re.compile(r"\b(?:mcx|commodit(?:y|ies))\b", re.I)
FAMILY_IDS = tuple(family_id for family_id, _, _ in FAMILIES) + ("other",)
FAMILY_TITLES = {family_id: title for family_id, title, _ in FAMILIES} | {"other": "Other"}


def classify(headline: str | None, summary: str | None = None, source: str | None = None) -> list[str]:
    """The commodity groups a story belongs to; [] when it is not about commodities."""
    commodity_feed = (source or "").startswith(COMMODITY_SOURCE_PREFIX)
    text = f"{headline or ''} {summary or ''}" if commodity_feed else (headline or "")
    found = [family_id for family_id, _, pattern in FAMILIES if pattern.search(text)]
    if found:
        return found
    if commodity_feed or GENERAL.search(headline or ""):
        return ["other"]
    return []


__all__ = ["COMMODITY_SOURCE_PREFIX", "FAMILIES", "FAMILY_IDS", "FAMILY_TITLES", "classify"]
