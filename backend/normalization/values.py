"""Financial value, percentage and unit normalization (spec section 13).

Indian financial text mixes scales and currencies freely:

    "Rs 1,250 crore"   "₹12.5 cr"    "Rs. 45 lakh"    "$150 million"
    "INR 2.3 bn"       "Rs 5,00,000" "up 7.08%"       "120 bps"

Everything is normalised to **rupees** so order values are comparable for
importance ranking and event matching. A foreign-currency amount is converted
only if the caller supplies a rate: this module never invents an FX rate, so
``$150 million`` stays recorded as USD with ``rupees=None`` rather than being
silently converted at a made-up rate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Indian and international scale words, as multipliers of the base unit.
SCALES: dict[str, float] = {
    "hundred": 1e2,
    "thousand": 1e3,
    "k": 1e3,
    "lakh": 1e5,
    "lac": 1e5,
    "lakhs": 1e5,
    "lacs": 1e5,
    "million": 1e6,
    "mn": 1e6,
    "mln": 1e6,
    "crore": 1e7,
    "crores": 1e7,
    "cr": 1e7,
    "billion": 1e9,
    "bn": 1e9,
    "trillion": 1e12,
    "tn": 1e12,
    "arab": 1e9,       # occasionally used in Hindi-language business media
}

# "m" and "b" are deliberately absent: they collide with the unit prefixes that
# fill market copy - MW, MT, bbl - and would read "91,000 MW of capacity" as
# ninety-one billion rupees. "k" is kept because the word-boundary requirement
# on the scale group stops it matching "km", "kg" or "kWh".

#: A currency figure with no scale word must be at least this large to count as
#: a transaction value rather than a share price or a paise figure. One lakh.
MIN_UNSCALED_AMOUNT = 100_000.0

#: Currency symbols and codes, normalised to an ISO-4217 code.
CURRENCIES: dict[str, str] = {
    "₹": "INR",
    "rs": "INR",
    "rs.": "INR",
    "inr": "INR",
    "rupees": "INR",
    "rupee": "INR",
    "$": "USD",
    "us$": "USD",
    "usd": "USD",
    "dollar": "USD",
    "dollars": "USD",
    "€": "EUR",
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "pound": "GBP",
    "¥": "JPY",
    "jpy": "JPY",
    "yen": "JPY",
}

_CURRENCY_TOKENS = "|".join(
    sorted((re.escape(k) for k in CURRENCIES), key=len, reverse=True)
)
_SCALE_TOKENS = "|".join(sorted(SCALES, key=len, reverse=True))

#: "Rs 1,250 crore", "₹12.5 cr", "$150 million", "1,250 crore rupees"
_AMOUNT_RE = re.compile(
    rf"""
    (?:(?P<currency_before>{_CURRENCY_TOKENS})\s*)?
    (?P<number>\d{{1,3}}(?:,\d{{2,3}})*(?:\.\d+)?|\d+(?:\.\d+)?)
    # A hyphen is as common as a space: "a Rs 2,000-crore order", "$450-mn deal".
    [\s\-\u2013]*
    (?:(?P<scale>{_SCALE_TOKENS})\b)?
    (?:\s*(?P<currency_after>{_CURRENCY_TOKENS})\b)?
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: "7.08%", "up 7%", "(-3.2 per cent)"
_PERCENT_RE = re.compile(
    r"(?P<sign>[+-]?)\s*(?P<number>\d+(?:\.\d+)?)\s*(?:%|per\s*cent|percent|pc\b)",
    re.IGNORECASE,
)

#: "120 bps", "25 basis points"
_BPS_RE = re.compile(
    r"(?P<sign>[+-]?)\s*(?P<number>\d+(?:\.\d+)?)\s*(?:bps|bp\b|basis\s*points?)",
    re.IGNORECASE,
)

#: Words that flip a value negative, for rating/order contexts.
_NEGATIVE_HINTS = re.compile(
    r"\b(?:down|fell|fall|declin\w*|drop\w*|loss|lower|cut|slump\w*|plunge\w*|de-?grow\w*)\b",
    re.IGNORECASE,
)
_POSITIVE_HINTS = re.compile(
    r"\b(?:up|rose|rise|gain\w*|jump\w*|surge\w*|higher|grew|grow\w*|climb\w*)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class MoneyValue:
    """A financial amount found in text.

    ``rupees`` is the normalised value used for ranking and matching. It is
    ``None`` for a non-INR amount unless an explicit FX rate was supplied -
    the system does not guess exchange rates.
    """

    #: The number as written, before the scale word is applied.
    number: float
    #: ISO currency code, or ``None`` when the text gave no currency.
    currency: str | None
    #: Scale multiplier that was applied (1e7 for crore).
    scale: float
    #: Amount in its own currency's base unit (rupees, dollars, ...).
    amount: float
    #: Amount in rupees, when it can be known without guessing.
    rupees: float | None
    #: The exact substring this came from.
    text: str

    @property
    def in_crore(self) -> float | None:
        return None if self.rupees is None else self.rupees / 1e7

    def describe(self) -> str:
        """Human-readable form used in report lines."""
        if self.rupees is not None:
            return format_inr(self.rupees)
        code = self.currency or ""
        return f"{code} {self.amount:,.0f}".strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "currency": self.currency,
            "scale": self.scale,
            "amount": self.amount,
            "rupees": self.rupees,
            "in_crore": self.in_crore,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class PercentValue:
    """A percentage or basis-point figure found in text."""

    value: float
    text: str
    #: True when the figure was written in basis points.
    from_bps: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "text": self.text, "from_bps": self.from_bps}


def _to_float(number_text: str) -> float | None:
    """Parse a written number, handling both grouping conventions.

    ``1,250`` and the Indian ``5,00,000`` both work, because separators are
    simply removed - there is no locale where a comma means a decimal point in
    Indian financial copy.
    """
    try:
        return float(number_text.replace(",", ""))
    except ValueError:
        return None


def parse_money(
    text: str,
    *,
    default_currency: str | None = "INR",
    fx_rates: dict[str, float] | None = None,
    min_unscaled: float = MIN_UNSCALED_AMOUNT,
) -> MoneyValue | None:
    """Parse the first financial amount in ``text``.

    ``default_currency`` is applied when the text has a scale word but no
    currency ("bags 1,200 crore order"), which in Indian market copy always
    means rupees. Pass ``None`` to leave it unknown instead.

    ``fx_rates`` maps a currency code to rupees per unit. Only currencies
    present there are converted; everything else keeps ``rupees=None``.
    """
    return next(iter(parse_all_money(
        text, default_currency=default_currency, fx_rates=fx_rates,
        min_unscaled=min_unscaled,
    )), None)


def parse_all_money(
    text: str,
    *,
    default_currency: str | None = "INR",
    fx_rates: dict[str, float] | None = None,
    min_unscaled: float = MIN_UNSCALED_AMOUNT,
) -> list[MoneyValue]:
    """Every financial amount in ``text``, in order of appearance."""
    if not text:
        return []

    out: list[MoneyValue] = []
    for match in _AMOUNT_RE.finditer(text):
        number = _to_float(match.group("number"))
        if number is None:
            continue

        scale_word = (match.group("scale") or "").lower()
        scale = SCALES.get(scale_word, 1.0)

        currency_token = (match.group("currency_before") or match.group("currency_after") or "")
        currency = CURRENCIES.get(currency_token.lower().rstrip("."))

        # A bare number with no currency and no scale is not a money amount -
        # it is a year, a quantity, a percentage's digits, anything.
        if currency is None and not scale_word:
            continue

        # A currency with no scale word ("Rs 6.25") is a price or a paise
        # figure, not a transaction value. Kept only above a threshold where it
        # can plausibly be an amount that matters.
        if not scale_word and number < min_unscaled:
            continue

        if currency is None:
            currency = default_currency

        amount = number * scale
        rupees: float | None
        if currency == "INR":
            rupees = amount
        elif currency and fx_rates and currency in fx_rates:
            rupees = amount * fx_rates[currency]
        else:
            # No rate supplied: record the amount, do not invent a conversion.
            rupees = None

        out.append(
            MoneyValue(
                number=number,
                currency=currency,
                scale=scale,
                amount=amount,
                rupees=rupees,
                text=match.group(0).strip(),
            )
        )
    return out


def largest_money(
    text: str,
    *,
    default_currency: str | None = "INR",
    fx_rates: dict[str, float] | None = None,
) -> MoneyValue | None:
    """The biggest rupee amount in ``text``.

    Headlines often carry several figures ("Rs 2,400 crore order, Rs 180 crore
    from exports"); the largest is the one importance ranking cares about.
    """
    values = [
        value
        for value in parse_all_money(
            text, default_currency=default_currency, fx_rates=fx_rates
        )
        if value.rupees is not None
    ]
    if not values:
        return None
    return max(values, key=lambda value: value.rupees or 0.0)


def parse_percent(text: str) -> PercentValue | None:
    """Parse the first percentage in ``text``.

    Direction words are respected: "down 3.2%" yields ``-3.2`` even without a
    minus sign, because that is what the sentence means.
    """
    return next(iter(parse_all_percent(text)), None)


def parse_all_percent(text: str) -> list[PercentValue]:
    """Every percentage and basis-point figure in ``text``."""
    if not text:
        return []

    out: list[PercentValue] = []

    for match in _PERCENT_RE.finditer(text):
        number = _to_float(match.group("number"))
        if number is None:
            continue
        out.append(
            PercentValue(
                value=_apply_direction(number, match.group("sign"), text, match.start()),
                text=match.group(0).strip(),
            )
        )

    for match in _BPS_RE.finditer(text):
        number = _to_float(match.group("number"))
        if number is None:
            continue
        out.append(
            PercentValue(
                value=_apply_direction(number / 100, match.group("sign"), text, match.start()),
                text=match.group(0).strip(),
                from_bps=True,
            )
        )

    return sorted(out, key=lambda value: text.find(value.text))


def _apply_direction(number: float, sign: str, text: str, position: int) -> float:
    """Sign a figure from an explicit sign, else from nearby direction words.

    The **nearest preceding** direction word wins. Scanning for "negative
    first" would read "fell 2.5% before it rose 4%" as two falls, because
    "fell" is still inside the window when the 4% is reached.
    """
    if sign == "-":
        return -number
    if sign == "+":
        return number

    window = text[max(0, position - 40):position]
    negative = _last_match_position(_NEGATIVE_HINTS, window)
    positive = _last_match_position(_POSITIVE_HINTS, window)

    if negative is None and positive is None:
        return number
    if positive is None:
        return -number
    if negative is None:
        return number
    return -number if negative > positive else number


def _last_match_position(pattern: re.Pattern[str], text: str) -> int | None:
    """Start index of the last match, or ``None``."""
    last: int | None = None
    for match in pattern.finditer(text):
        last = match.start()
    return last


def format_inr(rupees: float | None) -> str:
    """Format a rupee amount the way Indian market copy does.

    ``Rs 1,250 crore`` / ``Rs 45.5 lakh`` / ``Rs 12,500``.
    """
    if rupees is None:
        return "value unknown"
    magnitude = abs(rupees)
    sign = "-" if rupees < 0 else ""
    if magnitude >= 1e12:
        return f"{sign}Rs {magnitude / 1e12:,.2f} lakh crore".replace(".00", "")
    if magnitude >= 1e7:
        return f"{sign}Rs {magnitude / 1e7:,.2f} crore".replace(".00", "")
    if magnitude >= 1e5:
        return f"{sign}Rs {magnitude / 1e5:,.2f} lakh".replace(".00", "")
    return f"{sign}Rs {magnitude:,.0f}"


def values_overlap(a: float | None, b: float | None, *, tolerance: float = 0.05) -> bool:
    """Do two financial values plausibly describe the same figure?

    Used by deduplication: one outlet writes "Rs 1,250 crore" and another
    "Rs 1,200 crore" for the same order, so an exact match is too strict.
    ``tolerance`` is a fraction of the larger value.
    """
    if a is None or b is None:
        return False
    if a == b:
        return True
    larger = max(abs(a), abs(b))
    if larger == 0:
        return True
    return abs(a - b) / larger <= tolerance



#: An amount already written into a piece of text, in any of the forms Indian
#: market copy uses.
_STATED_AMOUNT_RE = re.compile(
    r"(?:\b(?:rs|inr|usd|eur|gbp)\b\.?\s*[\d,.]+|[\u20b9$\u20ac\u00a3]\s*[\d,.]+"
    r"|\b[\d,.]+\s*(?:crore|cr\b|lakh|million|mn\b|billion|bn\b))",
    re.IGNORECASE,
)


def text_states_amount(text: str | None) -> bool:
    """Does this text already quantify itself?

    Used before appending a parsed value to a headline. A long article often
    mentions several figures - an order note may give both a Rs 2,025 crore
    order and a Rs 13,219 crore order book - and the parser picks one of them.
    Printing that beside the publisher's own different figure reads as a
    correction of the publisher, so where the text already states an amount,
    the publisher's wording stands on its own.
    """
    return bool(_STATED_AMOUNT_RE.search(text or ""))

__all__ = [
    "text_states_amount",
    "SCALES",
    "CURRENCIES",
    "MIN_UNSCALED_AMOUNT",
    "MoneyValue",
    "PercentValue",
    "parse_money",
    "parse_all_money",
    "largest_money",
    "parse_percent",
    "parse_all_percent",
    "format_inr",
    "values_overlap",
]
