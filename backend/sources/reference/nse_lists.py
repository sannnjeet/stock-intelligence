"""NSE's published security-master files.

Three files, each confirmed reachable with a plain request:

``EQUITY_L.csv``
    Every listed equity: symbol, name, series, listing date, face value and
    **ISIN** - the canonical security key (spec section 13). 2,585 rows.

``ind_niftytotalmarket_list.csv`` (and the narrower index files)
    The only public NSE file that carries an ``Industry`` column, so it is the
    only honest source of sector classification. It covers 755 of the 2,585
    listed securities; the rest have **no published sector** and are left
    unset rather than guessed. The narrower files are still read, because they
    are what says a stock is in NIFTY 50 or NIFTY 500.

``fo_mktlots.csv``
    The F&O underlyings, which is what ``securities.in_fno`` means.

NSE's full four-level taxonomy (macro-economic sector -> sector -> industry ->
basic industry) is not published as a downloadable file. What these files give
is the top level, so that is what is stored, and ``config/sectors.yaml`` is
where the user refines it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from backend.sources.reference.base import ReferenceSource, ReferenceSyncResult
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

BASE_EQUITIES = "https://nsearchives.nseindia.com/content/equities/"
BASE_INDICES = "https://nsearchives.nseindia.com/content/indices/"

#: Index file -> the index name recorded in ``securities.index_membership_json``.
#: Ordered widest first, so the broadest file establishes the sector and the
#: narrower ones only add membership.
INDEX_FILES: tuple[tuple[str, str], ...] = (
    ("ind_niftytotalmarket_list.csv", "NIFTYTOTALMARKET"),
    ("ind_nifty500list.csv", "NIFTY500"),
    ("ind_niftymicrocap250_list.csv", "NIFTYMICROCAP250"),
    ("ind_niftysmallcap250list.csv", "NIFTYSMALLCAP250"),
    ("ind_niftynext50list.csv", "NIFTYNEXT50"),
    ("ind_nifty50list.csv", "NIFTY50"),
)


@dataclass(slots=True)
class SecurityRecord:
    """One security as the exchange publishes it.

    Everything here is stated by NSE. Fields it does not state stay ``None``;
    nothing is inferred, and in particular a security that no index file
    covers keeps ``industry = None`` rather than a plausible-looking guess.
    """

    isin: str | None
    nse_symbol: str | None
    company_name: str
    series: str | None = None
    face_value: float | None = None
    listed_on: date | None = None
    industry: str | None = None
    indices: list[str] = field(default_factory=list)
    in_fno: bool = False

    def identity(self) -> str | None:
        """The key this record is matched on: ISIN, else the symbol."""
        return self.isin or self.nse_symbol


def _to_float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def _to_date(value: str | None) -> date | None:
    """``"06-OCT-2008"`` -> a date. Anything else stays unknown."""
    text = (value or "").strip()
    if not text:
        return None
    # The SME file writes a two-digit year ("24-Sep-26"), the main-board file
    # a four-digit one ("06-OCT-2008"). Four-digit forms are tried first so a
    # full year is never read as a two-digit one.
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


class NseEquityList(ReferenceSource):
    """Every listed equity, keyed by ISIN."""

    name = "nse_equity_list"
    default_url = BASE_EQUITIES + "EQUITY_L.csv"
    required_columns = ("SYMBOL", "NAME OF COMPANY", "ISIN NUMBER")

    def records(self, rows: list[dict[str, str]]) -> list[SecurityRecord]:
        out: list[SecurityRecord] = []
        for row in rows:
            symbol = (row.get("SYMBOL") or "").strip().upper() or None
            name = (row.get("NAME OF COMPANY") or "").strip()
            isin = (row.get("ISIN NUMBER") or "").strip().upper() or None
            if not name or not (isin or symbol):
                continue
            out.append(
                SecurityRecord(
                    isin=isin,
                    nse_symbol=symbol,
                    company_name=name,
                    series=(row.get("SERIES") or "").strip().upper() or None,
                    face_value=_to_float(row.get("FACE VALUE")),
                    listed_on=_to_date(row.get("DATE OF LISTING")),
                )
            )
        return out


class NseSmeEquityList(NseEquityList):
    """The NSE Emerge (SME) platform's listed companies.

    A separate file from the main board's, and a necessary one: SME companies
    file announcements through the same feeds, so without this their filings
    resolve to nothing. 572 companies, each with an ISIN.

    Its header uses underscores where the main-board file uses spaces, which
    :meth:`ReferenceSource.parse_csv` normalises, so the parsing is shared.
    """

    name = "nse_sme_equity_list"
    default_url = (
        "https://nsearchives.nseindia.com/emerge/corporates/content/SME_EQUITY_L.csv"
    )


class NseIndexList(ReferenceSource):
    """One index constituent file: industry plus index membership."""

    name = "nse_index_list"
    required_columns = ("SYMBOL", "ISIN CODE")

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        self.index_name = str(self.config.get("index_name") or "").strip().upper()

    @classmethod
    def for_file(
        cls, filename: str, index_name: str, **config: Any
    ) -> "NseIndexList":
        return cls(
            {
                "name": f"nse_index_{index_name.lower()}",
                "url": BASE_INDICES + filename,
                "index_name": index_name,
                **config,
            }
        )

    def records(self, rows: list[dict[str, str]]) -> list[SecurityRecord]:
        out: list[SecurityRecord] = []
        for row in rows:
            symbol = (row.get("SYMBOL") or "").strip().upper() or None
            isin = (row.get("ISIN CODE") or "").strip().upper() or None
            name = (row.get("COMPANY NAME") or "").strip()
            if not (isin or symbol):
                continue
            industry = (row.get("INDUSTRY") or "").strip() or None
            out.append(
                SecurityRecord(
                    isin=isin,
                    nse_symbol=symbol,
                    company_name=name,
                    series=(row.get("SERIES") or "").strip().upper() or None,
                    industry=industry,
                    indices=[self.index_name] if self.index_name else [],
                )
            )
        return out


class NseFnoList(ReferenceSource):
    """The F&O underlyings, for ``securities.in_fno``.

    The file is a market-lot table whose first two columns are the underlying's
    long name and its symbol; the remaining columns are expiry lot sizes and
    are not read. Index underlyings (NIFTY, BANKNIFTY) are skipped - they are
    not securities in this system.
    """

    name = "nse_fno_list"
    default_url = BASE_EQUITIES.replace("/equities/", "/fo/") + "fo_mktlots.csv"
    required_columns = ("SYMBOL",)

    #: Index derivatives, which have no row in ``securities``.
    INDEX_UNDERLYINGS = frozenset(
        {
            "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50",
            "NIFTYIT", "NIFTYINFRA",
        }
    )

    def symbols(self, rows: list[dict[str, str]]) -> set[str]:
        found: set[str] = set()
        for row in rows:
            symbol = (row.get("SYMBOL") or "").strip().upper()
            if symbol and symbol not in self.INDEX_UNDERLYINGS:
                found.add(symbol)
        return found


__all__ = [
    "SecurityRecord",
    "NseEquityList",
    "NseSmeEquityList",
    "NseIndexList",
    "NseFnoList",
    "INDEX_FILES",
    "ReferenceSyncResult",
]
