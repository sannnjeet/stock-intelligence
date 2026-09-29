"""What an ISIN's own structure says (ISO 6166).

An Indian ISIN is ``IN`` + an issuer-type letter (``E`` for companies) + a
four-character issuer code + a two-character security type + a two-character
serial + a check digit::

    INE098F01031
    ^^ ^^^^ ^^^^ ^
    |  |    | |  check digit
    |  |    | serial - a new one is allotted when the same shares are
    |  |    |          re-issued, typically after a split or face-value change
    |  |    security type - 01 is equity shares; 07 is debentures/bonds
    |  issuer (INE + 098F)
    country

These helpers read that structure and nothing more. They never decide on
their own that two securities are one; the caller combines them with the
symbol and name the exchange stated.
"""

from __future__ import annotations

#: The security-type code for equity shares in an ``INE`` ISIN.
EQUITY_SHARES = "01"

#: Codes seen in exchange filings, for reasons that name what was refused.
KNOWN_TYPES = {"01": "equity shares", "07": "debentures or bonds"}


def normalise(isin: str | None) -> str:
    return (isin or "").strip().upper()


def is_valid(isin: str | None) -> bool:
    """Format and ISO 6166 check digit.

    Rejects placeholders such as ``IN0000000000``, which NSE's announcement
    feed occasionally states when it has no ISIN for a filer.
    """
    value = normalise(isin)
    if (
        len(value) != 12
        or not value[:2].isalpha()
        or not value[2:11].isalnum()
        or not value[11].isdigit()
    ):
        return False
    digits = "".join(str(int(ch, 36)) for ch in value[:11])
    total = 0
    for position, ch in enumerate(reversed(digits)):
        n = int(ch)
        if position % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (10 - total % 10) % 10 == int(value[11])


def security_type(isin: str | None) -> str | None:
    """The two-character security type of an ``INE`` ISIN, else ``None``."""
    value = normalise(isin)
    return value[7:9] if value.startswith("INE") and len(value) == 12 else None


def describe_type(code: str | None) -> str:
    return KNOWN_TYPES.get(code or "", f"type {code}")


def same_issue_family(a: str | None, b: str | None) -> bool:
    """Same country, issuer and security type - differing at most in serial."""
    left, right = normalise(a), normalise(b)
    return len(left) == len(right) == 12 and left[:9] == right[:9]


def serial(isin: str | None) -> int | None:
    """The serial as a number, so an earlier allotment compares lower."""
    value = normalise(isin)
    if len(value) != 12:
        return None
    try:
        return int(value[9:11], 36)
    except ValueError:
        return None


__all__ = [
    "EQUITY_SHARES",
    "KNOWN_TYPES",
    "describe_type",
    "is_valid",
    "normalise",
    "same_issue_family",
    "security_type",
    "serial",
]
