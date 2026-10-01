"""Read a broker's call out of a news headline - or decide there is none.

Only headlines in a recognised shape, naming a recognised broker, become
calls; everything else is left alone (a headline about Jefferies' own
profits, or "6 Buy recommendations by Nuvama", is not one call on one
stock). The shapes:

* ``Buy Petronet LNG; target of Rs 362: Motilal Oswal`` (Moneycontrol's
  research-report summaries; also Sell / Accumulate / Reduce / Hold / Neutral)
* ``Nomura initiates coverage on Allied Blenders with Buy rating``
* ``JPMorgan downgrades Syrma SGS to Neutral`` / ``... upgrades ... to Buy``
* ``Great Eastern Shipping rises 3% as Nomura retains Buy``
* ``Goldman Sachs raises target price on Eternal to Rs 400``
* ``Motilal Oswal sees 54% upside in Time Technoplast`` and
  ``Aster DM Healthcare: Motilal Oswal sees 22% upside``

A call keeps the stock as written; :mod:`backend.brokers.board` matches it to
a listed security.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Canonical broker name -> the ways headlines write it (regex fragments).
BROKERS: dict[str, tuple[str, ...]] = {
    "Motilal Oswal": (r"motilal\s+oswal(?:\s+financial\s+services)?",),
    "Jefferies": (r"jefferies",),
    "Nomura": (r"nomura",),
    "Morgan Stanley": (r"morgan\s+stanley",),
    "CLSA": (r"clsa",),
    "Goldman Sachs": (r"goldman\s+sachs", r"goldman"),
    "JPMorgan": (r"j\.?\s?p\.?\s?morgan", r"jpmorgan"),
    "Kotak Institutional Equities": (r"kotak\s+institutional\s+equities", r"kotak\s+securities", r"kotak\s+equities"),
    "ICICI Securities": (r"icici\s+securities", r"i-sec"),
    "ICICI Direct": (r"icici\s*direct",),
    "HSBC": (r"hsbc(?:\s+global\s+research)?",),
    "Bernstein": (r"bernstein",),
    "Macquarie": (r"macquarie",),
    "Citi": (r"citi(?:group|\s+research)?",),
    "UBS": (r"ubs",),
    "BofA Securities": (r"bofa(?:\s+securities)?", r"bank\s+of\s+america"),
    "Emkay Global": (r"emkay(?:\s+global(?:\s+financial(?:\s+services)?)?)?",),
    "Nuvama": (r"nuvama(?:\s+institutional\s+equities|\s+wealth)?",),
    "Ambit Capital": (r"ambit(?:\s+capital)?",),
    "Axis Securities": (r"axis\s+securities", r"axis\s+capital"),
    "Sharekhan": (r"sharekhan",),
    "Prabhudas Lilladher": (r"prabhudas\s+lilladher",),
    "Anand Rathi": (r"anand\s+rathi(?:\s+share\s+and\s+stock\s+brokers)?",),
    "HDFC Securities": (r"hdfc\s+securities",),
    "Choice Broking": (r"choice\s+(?:broking|institutional\s+equities|equity\s+broking)",),
    "BOB Capital Markets": (r"bob\s+capital(?:\s+markets)?",),
    "Elara Capital": (r"elara(?:\s+capital|\s+securities)?",),
    "Systematix": (r"systematix(?:\s+institutional\s+equities|\s+group)?",),
    "Antique Stock Broking": (r"antique(?:\s+stock\s+broking)?",),
    "Investec": (r"investec",),
    "Geojit": (r"geojit(?:\s+financial\s+services|\s+investments)?",),
    "Centrum Broking": (r"centrum(?:\s+broking)?",),
    "Yes Securities": (r"yes\s+securities",),
    "IDBI Capital": (r"idbi\s+capital",),
    "Ventura Securities": (r"ventura(?:\s+securities)?",),
    "Nirmal Bang": (r"nirmal\s+bang(?:\s+institutional\s+equities)?",),
    "SBI Securities": (r"sbi\s+securities", r"sbicap\s+securities"),
    "InCred Equities": (r"incred(?:\s+equities|\s+capital)?",),
    "Dolat Capital": (r"dolat(?:\s+capital)?",),
    "Arihant Capital": (r"arihant\s+capital",),
    "LKP Securities": (r"lkp\s+securities",),
    "KR Choksey": (r"k\.?\s?r\.?\s+choksey",),
    "Angel One": (r"angel\s+one", r"angel\s+broking"),
    "Equirus": (r"equirus(?:\s+securities)?",),
    "DAM Capital": (r"dam\s+capital",),
    "PhillipCapital": (r"phillip\s*capital",),
    "Monarch Networth": (r"monarch\s+networth(?:\s+capital)?",),
    "B&K Securities": (r"b\s?&\s?k\s+securities", r"batlivala\s+(?:&|and)\s+karani"),
    "Daiwa": (r"daiwa(?:\s+capital\s+markets)?",),
    "Mizuho": (r"mizuho",),
    "Deutsche Bank": (r"deutsche\s+bank",),
    "Barclays": (r"barclays",),
    "BNP Paribas": (r"bnp\s+paribas",),
    "Avendus Spark": (r"avendus\s+spark", r"spark\s+capital"),
    "IIFL Capital": (r"iifl(?:\s+capital|\s+securities)?",),
    "Mirae Asset Sharekhan": (r"mirae\s+asset\s+sharekhan",),
    "PL Capital": (r"pl\s+capital",),
    "Bajaj Broking": (r"bajaj\s+broking",),
    "Religare Broking": (r"religare(?:\s+broking)?",),
    "Reliance Securities": (r"reliance\s+securities",),
}

_BROKER_FRAGMENTS = sorted(
    ((fragment, name) for name, fragments in BROKERS.items() for fragment in fragments),
    key=lambda pair: -len(pair[0]),
)
BROKER = r"(?P<broker>" + "|".join(f"(?:{fragment})" for fragment, _ in _BROKER_FRAGMENTS) + r")"

#: Rating words, and their canonical label and rank (higher = more positive).
RATINGS: dict[str, tuple[str, int]] = {
    "buy": ("BUY", 2), "strong buy": ("BUY", 2), "outperform": ("OUTPERFORM", 2), "overweight": ("OVERWEIGHT", 2),
    "accumulate": ("ACCUMULATE", 1), "add": ("ADD", 1),
    "hold": ("HOLD", 0), "neutral": ("NEUTRAL", 0), "equal-weight": ("NEUTRAL", 0), "equal weight": ("NEUTRAL", 0),
    "market perform": ("NEUTRAL", 0), "in-line": ("NEUTRAL", 0),
    "reduce": ("REDUCE", -1), "underperform": ("UNDERPERFORM", -2), "underweight": ("UNDERWEIGHT", -2),
    "sell": ("SELL", -2),
}
RATING = r"(?P<rating>strong\s+buy|buy|outperform|overweight|accumulate|add|hold|neutral|equal[\s-]weight|market\s+perform|in-line|reduce|underperform|underweight|sell)"
Q = r"['‘’\"“”]?"
PRICE = r"(?:rs\.?|₹|inr)\s*(?P<target>\d[\d,]*(?:\.\d+)?)"
STOCK = r"(?P<stock>[A-Z0-9][\w&.'’\- ]{1,60}?)"
_MOVES = (r"(?:shares?\s+|stock\s+)?(?:rises?|falls?|gains?|jumps?|slips?|surges?|dips?|declines?|climbs?|drops?|"
          r"tanks?|rall(?:y|ies)|soars?|plunges?|sheds?|edges?\s+(?:up|down|higher|lower)|trades?\s+(?:higher|lower)|"
          r"in\s+focus|up|down)\b")

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("research", re.compile(rf"^{RATING}\s+{STOCK}\s*;\s*target(?:\s+price)?\s+of\s+{PRICE}\s*:\s*{BROKER}\b", re.I)),
    ("initiate", re.compile(rf"^{BROKER}\s+initiates?\s+coverage\s+(?:on|of)\s+{STOCK}\s+with\s+(?:an?\s+)?{Q}{RATING}{Q}", re.I)),
    ("change", re.compile(rf"^{BROKER}\s+(?P<action>upgrades|downgrades)\s+{STOCK}\s+to\s+{Q}{RATING}{Q}", re.I)),
    ("maintain", re.compile(rf"^{STOCK}\s+{_MOVES}.*?\b(?:as|after|;|,)\s+{BROKER}\s+(?P<action>maintains|retains|reiterates|keeps|stays|remains|initiates\s+with|upgrades\s+to|downgrades\s+to)\s+{Q}{RATING}{Q}", re.I)),
    ("target", re.compile(rf"^{BROKER}\s+(?P<action>raises|hikes|lifts|ups|cuts|lowers|trims|slashes)\s+(?:the\s+)?target(?:\s+price)?\s+(?:on|of|for)\s+{STOCK}\s+to\s+{PRICE}", re.I)),
    ("upside", re.compile(rf"^{BROKER}\s+sees\s+(?:up\s+to\s+)?(?P<upside>\d+(?:\.\d+)?)\s*%\s+upside\s+in\s+{STOCK}(?:\s*[;,:]|\s+(?:despite|on|as|amid|after|with|from)\b|$)", re.I)),
    ("upside_after", re.compile(rf"^{STOCK}\s*:\s*{BROKER}\s+sees\s+(?:up\s+to\s+)?(?P<upside>\d+(?:\.\d+)?)\s*%\s+upside", re.I)),
)

#: Stock text that is not one stock: "all 3", "these 5 stocks", "this hospital
#: stock", and two names at once ("Suzlon to Premier Energies", "ITC Hotels vs Leela").
_NOT_ONE_STOCK = re.compile(
    r"\b(?:all|these|this|those|top|\d+)\b\s*(?:\d+\s*)?(?:stocks?|names?|picks?)?$|\bstocks\b|\bsector\b|"
    r"\bshares\b\s+of\s+\d|\s(?:to|vs\.?|versus)\s", re.I)
#: Small words that may sit inside a company name ("Mahindra and Mahindra").
_NAME_JOINERS = {"and", "of", "&", "the", "de", "da"}
_TRAILING = re.compile(r"(?:'s|’s|\s+shares?|\s+stock|\s+ltd\.?|\s+limited)$", re.I)


@dataclass(slots=True, frozen=True)
class Call:
    stock: str
    broker: str
    rating: str | None
    rank: int | None
    action: str        # initiate | upgrade | downgrade | maintain | target_raised | target_cut | call
    target: float | None
    upside_stated: float | None

    def to_dict(self) -> dict[str, object]:
        return {"stock": self.stock, "broker": self.broker, "rating": self.rating, "rank": self.rank,
                "action": self.action, "target": self.target, "upside_stated": self.upside_stated}


def broker_name(text: str) -> str | None:
    lowered = text.lower()
    for fragment, name in _BROKER_FRAGMENTS:
        if re.fullmatch(fragment, lowered.strip()):
            return name
    return None


def _leading_name(text: str) -> str:
    """The company name at the start of a phrase: its capitalised words, up to
    the first lowercase word ("Allied Blenders in high spirits" -> "Allied Blenders")."""
    words = text.split()
    kept: list[str] = []
    for i, word in enumerate(words):
        bare = word.strip("'‘’\"“”(),")
        if bare and (bare[0].isupper() or bare[0].isdigit() or bare in {"&", "-"}):
            kept.append(word)
        elif bare.lower() in _NAME_JOINERS and i + 1 < len(words) and words[i + 1][:1].isupper():
            kept.append(word)
        else:
            break
    return " ".join(kept)


def _clean_stock(text: str) -> str | None:
    stock = re.sub(r"\s+", " ", text.strip(" '‘’\"“”.,:;-"))
    stock = _TRAILING.sub("", stock).strip(" '‘’\"“”.,:;-")
    if len(stock) < 2 or _NOT_ONE_STOCK.search(stock) or broker_name(stock):
        return None
    return stock


def _number(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def parse(headline: str | None) -> Call | None:
    """The call in a headline, or None."""
    text = re.sub(r"\s+", " ", (headline or "").strip())
    if not text:
        return None
    for shape, pattern in PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        groups = match.groupdict()
        written = groups.get("stock") or ""
        if _NOT_ONE_STOCK.search(written):
            continue
        if shape in {"upside_after", "maintain"}:
            written = _leading_name(written)
        stock = _clean_stock(written)
        broker = broker_name(groups.get("broker") or "")
        if not stock or not broker:
            continue
        rating_word = re.sub(r"\s+", " ", (groups.get("rating") or "").lower()).replace("equal-weight", "equal weight")
        rating, rank = RATINGS.get(rating_word, (None, None))
        verb = (groups.get("action") or "").lower()
        if shape == "initiate":
            action = "initiate"
        elif shape == "change" or verb.startswith(("upgrades", "downgrades")):
            action = "upgrade" if verb.startswith("upgrade") else "downgrade"
        elif shape == "target":
            action = "target_raised" if verb in {"raises", "hikes", "lifts", "ups"} else "target_cut"
        elif shape == "maintain":
            action = "initiate" if verb.startswith("initiates") else "maintain"
        else:
            action = "call"
        return Call(stock=stock, broker=broker, rating=rating, rank=rank, action=action,
                    target=_number(groups.get("target")), upside_stated=_number(groups.get("upside")))
    return None


__all__ = ["BROKERS", "Call", "RATINGS", "broker_name", "parse"]
