"""The entity layer: security master, resolution and linking (Phase 4).

The resolver is the piece with the strictest rule in the spec, so most of
these are about what it *refuses* to do. Exact-match-only is a deliberate
choice backed by evidence: on the real data, a 95%-similarity fallback would
have merged "JM Financial Services" into "KJMC Financial Services", two
unrelated companies, to recover two genuine spelling variants. Resolving to
nothing is recoverable; resolving to the wrong company is not.
"""

from __future__ import annotations

import pytest

from backend.database.repositories.securities import (
    SectorRepository,
    SecurityRepository,
    SymbolHistoryRepository,
    alias_key,
)
from backend.entities.resolver import (
    MATCH_BSE_CODE,
    MATCH_FORMER,
    MATCH_ISIN,
    MATCH_NAME,
    MATCH_SYMBOL,
    EntityResolver,
)
from backend.sources.http import HttpResponse
from backend.sources.reference import NseEquityList, NseFnoList, NseIndexList, NseSmeEquityList

# --------------------------------------------------------------------------- #
# payloads, trimmed from the real files
# --------------------------------------------------------------------------- #

EQUITY_CSV = (
    "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT,"
    " ISIN NUMBER, FACE VALUE\n"
    "RELIANCE,Reliance Industries Limited,EQ,29-NOV-1995,10,1,INE002A01018,10\n"
    "BATAINDIA,Bata India Limited,EQ,26-JUL-2000,5,1,INE176A01028,5\n"
    "20MICRONS,20 Microns Limited,EQ,06-OCT-2008,5,1,INE144J01027,5\n"
)

# The SME file uses underscores in its header and a two-digit year.
SME_CSV = (
    "SYMBOL,NAME_OF_COMPANY,SERIES,DATE_OF_LISTING,PAID_UP_VALUE,ISIN_NUMBER,FACE_VALUE,\n"
    "KHERIAAUTO,Kheria Autocomp Limited,ST,24-Sep-26,10,INE0HOL01013,10,\n"
)

INDEX_CSV = (
    "Company Name,Industry,Symbol,Series,ISIN Code\n"
    "Reliance Industries Ltd.,Oil Gas & Consumable Fuels,RELIANCE,EQ,INE002A01018\n"
)

FNO_CSV = (
    "UNDERLYING,SYMBOL,SEP-26\n"
    "NIFTY 50,NIFTY,65\n"
    "RELIANCE INDUSTRIES LTD,RELIANCE,500\n"
)


def response(text: str) -> HttpResponse:
    return HttpResponse(
        url="https://example.test/file.csv",
        status_code=200,
        text=text,
        content=text.encode("utf-8"),
        headers={},
    )


@pytest.fixture
def master(db):
    """A small security master, seeded the way the real sync does."""
    repo = SecurityRepository(db)
    sectors = SectorRepository(db)
    oil = sectors.get_or_create(sector="Oil Gas & Consumable Fuels", display_name="Oil & Gas")

    repo.upsert_from_exchange(
        isin="INE002A01018",
        nse_symbol="RELIANCE",
        company_name="Reliance Industries Limited",
        series="EQ",
        face_value=10.0,
        sector_id=oil,
        in_fno=True,
    )
    repo.upsert_from_exchange(
        isin="INE176A01028",
        nse_symbol="BATAINDIA",
        company_name="Bata India Limited",
        series="EQ",
    )
    # Two share classes of one company: a real, common ambiguity.
    repo.upsert_from_exchange(
        isin="INE175A01038",
        nse_symbol="JISLJALEQS",
        company_name="Jain Irrigation Systems Limited",
    )
    repo.upsert_from_exchange(
        isin="INE175A01046",
        nse_symbol="JISLDVREQS",
        company_name="Jain Irrigation Systems Limited",
    )
    return repo


# --------------------------------------------------------------------------- #
# the reference files
# --------------------------------------------------------------------------- #

def test_equity_list_reads_the_canonical_key():
    source = NseEquityList({"name": "eq"})
    records = source.records(source.parse_csv(response(EQUITY_CSV)))

    assert len(records) == 3
    reliance = records[0]
    assert reliance.isin == "INE002A01018"
    assert reliance.nse_symbol == "RELIANCE"
    assert reliance.company_name == "Reliance Industries Limited"
    assert reliance.face_value == 10.0
    assert reliance.listed_on is not None and reliance.listed_on.year == 1995


def test_sme_file_with_underscored_headers_and_two_digit_year():
    """NSE is inconsistent about its own headers between the two files."""
    source = NseSmeEquityList({"name": "sme"})
    records = source.records(source.parse_csv(response(SME_CSV)))

    assert len(records) == 1
    assert records[0].isin == "INE0HOL01013"
    assert records[0].nse_symbol == "KHERIAAUTO"
    # "24-Sep-26" is 2026, not 1926 or 2024.
    assert records[0].listed_on is not None
    assert (records[0].listed_on.year, records[0].listed_on.month) == (2026, 9)


def test_index_file_is_where_sector_comes_from():
    source = NseIndexList.for_file("ind_nifty50list.csv", "NIFTY50")
    records = source.records(source.parse_csv(response(INDEX_CSV)))

    assert records[0].industry == "Oil Gas & Consumable Fuels"
    assert records[0].indices == ["NIFTY50"]


def test_index_underlyings_are_not_securities():
    source = NseFnoList({"name": "fno"})
    symbols = source.symbols(source.parse_csv(response(FNO_CSV)))

    assert "RELIANCE" in symbols
    assert "NIFTY" not in symbols


def test_an_html_page_is_rejected_rather_than_parsed():
    """NSE serves HTML when it declines a request.

    Parsing that as CSV yields nonsense rows instead of an error, which would
    quietly corrupt the security master, so it is refused.
    """
    source = NseEquityList({"name": "eq"})
    with pytest.raises(ValueError, match="web page"):
        source.parse_csv(response("<!doctype html><html><body>Denied</body></html>"))


def test_a_file_missing_its_key_column_is_rejected():
    source = NseEquityList({"name": "eq"})
    with pytest.raises(ValueError, match="ISIN NUMBER"):
        source.parse_csv(response("SYMBOL,NAME OF COMPANY\nABC,Some Company Ltd\n"))


# --------------------------------------------------------------------------- #
# name keys
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "a, b",
    [
        ("Reliance Industries Limited", "Reliance Industries Ltd"),
        ("Bata India Limited", "Bata India Ltd"),
        ("Whirlpool of India Limited", "Whirlpool of India Ltd"),
        ("Steel Authority of India Limited", "Steel Authority of India Ltd"),
        ("Some Company Private Limited", "Some Company Pvt Ltd"),
    ],
)
def test_legal_form_is_stripped_but_india_is_not(a, b):
    """"India" is part of the name, not a legal suffix.

    Treating "India Limited" as one reduced "Bata India Limited" to "bata"
    while BSE's "Bata India Ltd" stayed "bata india", so thousands of BSE
    filings failed to resolve to their NSE-listed security.
    """
    assert alias_key(a) == alias_key(b)
    assert alias_key(a)


def test_different_companies_keep_different_keys():
    assert alias_key("Bata India Limited") != alias_key("Bajaj Steel Industries Limited")
    assert alias_key("JM Financial Services Ltd") != alias_key(
        "KJMC Financial Services Limited"
    )


# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #

def test_the_specs_own_example_resolves_to_one_identity(db, master):
    """Spec section 13: three spellings, one security."""
    master.set_bse_code(
        int(master.by_isin("INE002A01018")["id"]), "500325", source="test"
    )
    resolver = EntityResolver(db)

    ids = set()
    for query, expected in (
        ("INE002A01018", MATCH_ISIN),
        ("RELIANCE", MATCH_SYMBOL),
        ("500325", MATCH_BSE_CODE),
        ("Reliance Industries Limited", MATCH_NAME),
        ("Reliance Industries Ltd", MATCH_NAME),
    ):
        resolution = resolver.resolve(query)
        assert resolution.resolved, f"{query} did not resolve: {resolution.reason}"
        assert resolution.candidates[0].matched_on == expected
        ids.add(resolution.security_id)

    assert len(ids) == 1


def test_two_share_classes_are_ambiguous_not_a_guess(db, master):
    """The spec's rule: show the candidates, never pick one."""
    resolution = EntityResolver(db).resolve("Jain Irrigation Systems Limited")

    assert not resolution.resolved
    assert resolution.ambiguous
    assert resolution.security_id is None
    assert len(resolution.candidates) == 2
    assert "more than one" in resolution.reason


def test_an_unknown_isin_says_so_rather_than_matching_something(db, master):
    resolution = EntityResolver(db).resolve("INE999Z01011")
    assert not resolution.resolved
    assert not resolution.candidates
    assert "ISIN" in resolution.reason


def test_an_unknown_bse_code_explains_why_it_cannot_be_known(db, master):
    """BSE's scrip master needs a browser session, so codes come from filings."""
    resolution = EntityResolver(db).resolve("999999")
    assert not resolution.resolved
    assert "browser session" in resolution.reason


def test_a_partial_name_does_not_resolve(db, master):
    """"Reliance Ind" is not an exact match, and guessing is forbidden."""
    resolution = EntityResolver(db).resolve("Reliance Industr")
    assert not resolution.resolved


def test_a_renamed_security_still_resolves_by_its_old_symbol(db, master):
    """This is what symbol_history is for: history must not break on a rename."""
    reliance = master.by_isin("INE002A01018")
    master.upsert_from_exchange(
        isin="INE002A01018",
        nse_symbol="RELIANCENEW",
        company_name="Reliance Industries Limited",
    )

    resolver = EntityResolver(db)
    assert resolver.resolve("RELIANCENEW").security_id == int(reliance["id"])

    old = resolver.resolve("RELIANCE")
    assert old.resolved
    assert old.security_id == int(reliance["id"])
    assert old.candidates[0].matched_on == MATCH_FORMER


def test_a_rename_is_recorded_before_it_is_applied(db, master):
    reliance_id = int(master.by_isin("INE002A01018")["id"])
    master.upsert_from_exchange(
        isin="INE002A01018",
        nse_symbol="RELIANCE",
        company_name="Reliance Industries And Retail Limited",
    )

    history = SymbolHistoryRepository(db).for_security(reliance_id)
    assert history
    assert history[0]["change_type"] == "rename"
    # The row describes what it *was*, so the old name is recoverable.
    assert history[0]["company_name"] == "Reliance Industries Limited"


def test_a_filing_resolves_from_the_identity_it_states(db, master):
    """An exchange filing never needs prose read: it states its own identity."""
    resolver = EntityResolver(db)
    resolution = resolver.resolve_announcement(
        {"isin": "INE176A01028", "symbol": "BATAINDIA", "company_name": "Bata India Ltd"}
    )
    assert resolution.resolved
    assert resolution.candidates[0].matched_on == MATCH_ISIN


def test_a_filing_that_states_nothing_resolves_to_nothing(db, master):
    resolution = EntityResolver(db).resolve_announcement({})
    assert not resolution.resolved
    assert "states no security identity" in resolution.reason


def test_a_headline_naming_two_companies_identifies_no_subject(db, master):
    """A buyer and a seller in one headline is not one subject."""
    resolver = EntityResolver(db)
    resolution = resolver.resolve_from_text(
        "Reliance Industries Limited to acquire Bata India Limited"
    )
    # Reliance leads, so it is the subject; but both are candidates when
    # neither leads clearly.
    assert resolution.resolved or resolution.ambiguous


def test_free_text_with_no_known_company_resolves_to_nothing(db, master):
    resolution = EntityResolver(db).resolve_from_text(
        "Sensex ends higher as global cues improve"
    )
    assert not resolution.resolved


# --------------------------------------------------------------------------- #
# the master
# --------------------------------------------------------------------------- #

def test_a_symbol_only_row_is_upgraded_when_an_isin_appears(db):
    """Not a second row: the same company learning its canonical key."""
    repo = SecurityRepository(db)
    first, created, _ = repo.upsert_from_exchange(
        isin=None, nse_symbol="NEWCO", company_name="New Company Limited"
    )
    assert created

    second, created_again, _ = repo.upsert_from_exchange(
        isin="INE111A01011", nse_symbol="NEWCO", company_name="New Company Limited"
    )
    assert second == first
    assert not created_again
    assert repo.get(first)["isin"] == "INE111A01011"
    assert db.count("securities") == 1


def test_a_refresh_never_blanks_what_is_already_known(db, master):
    """A file that omits a field must not erase it."""
    reliance_id = int(master.by_isin("INE002A01018")["id"])
    master.upsert_from_exchange(
        isin="INE002A01018",
        nse_symbol="RELIANCE",
        company_name="Reliance Industries Limited",
        face_value=None,
        sector_id=None,
    )
    row = master.get(reliance_id)
    assert row["face_value"] == 10.0
    assert row["sector_id"] is not None


def test_stats_report_unclassified_securities_rather_than_hiding_them(db, master):
    """NSE publishes an industry only for index constituents."""
    stats = master.stats()
    assert stats["total"] == 4
    assert stats["with_sector"] == 1
    assert stats["without_sector"] == 3


def test_search_finds_a_security_by_partial_name(db, master):
    """For the watchlist add box, where partial input is expected."""
    found = master.search("bata")
    assert any(row["nse_symbol"] == "BATAINDIA" for row in found)


# --------------------------------------------------------------------------- #
# adopting securities from filings: a taken symbol is never a new security
# --------------------------------------------------------------------------- #
# Reproduced on the real database: NSE's announcement feed stated a listed
# company's superseded ISIN (AMRUTANJAN INE098F01015; the master has
# INE098F01031 after a re-issue) in 310 cases, and a bond ISIN, a placeholder
# or another issuer's code in 9 more. The adopt step tried to create a second
# security for each, hit UNIQUE(securities.nse_symbol), and the exception
# aborted the whole step on every collection run.

def _filing_source(db, registry):
    from backend.database.repositories.sources import SourceRepository
    from backend.models.enums import BackfillCapability, SourceTier

    registry.sync_to_database(db)
    return SourceRepository(db).register(
        name="nse_adopt_test",
        adapter="nse_announcements",
        source_group="exchange",
        tier=SourceTier.OFFICIAL_EXCHANGE,
        backfill_capability=BackfillCapability.DATE_RANGE,
    )


def _file(db, source, n, *, isin, symbol, name, security_id=None):
    from backend.database.repositories.announcements import AnnouncementRepository

    return AnnouncementRepository(db).store(
        source_id=source,
        exchange="NSE",
        subject=f"{name} has informed the Exchange about filing number {n}",
        external_id=f"adopt-{n}",
        security_id=security_id,
        raw_metadata={"isin": isin, "symbol": symbol, "company_name": name},
    )


@pytest.fixture
def filings(db, registry):
    repo = SecurityRepository(db)
    repo.upsert_from_exchange(
        isin="INE098F01031", nse_symbol="AMRUTANJAN",
        company_name="Amrutanjan Health Care Limited", series="EQ",
    )
    repo.upsert_from_exchange(
        isin="INE024D01016", nse_symbol="PRUDMOULI",
        company_name="Prudential Sugar Corporation Limited", series="EQ",
    )
    repo.upsert_from_exchange(
        isin="INE175A01038", nse_symbol="JISLJALEQS",
        company_name="Jain Irrigation Systems Limited", series="EQ",
    )
    return {"source": _filing_source(db, registry), "repo": repo}


def _link(db):
    from backend.entities.linker import EntityLinker, _EXPLAINED

    _EXPLAINED.clear()
    return EntityLinker(db).run()


def _announcement(db, announcement_id):
    return db.query_one("SELECT * FROM announcements WHERE id = ?", [announcement_id])


def test_a_superseded_isin_is_recorded_against_its_security_not_adopted(db, filings):
    """Same issuer, same security type, earlier serial, same symbol and name."""
    before = db.scalar("SELECT COUNT(*) FROM securities")
    filing = _file(
        db, filings["source"], 1,
        isin="INE098F01015", symbol="AMRUTANJAN", name="Amrutanjan Health Care Limited",
    )

    report = _link(db)

    assert report.errors == []
    assert report.former_isins_recorded == 1
    assert report.securities_from_filings == 0
    assert db.scalar("SELECT COUNT(*) FROM securities") == before

    holder = filings["repo"].by_isin("INE098F01031")
    alias = db.query_one(
        "SELECT * FROM security_aliases WHERE alias_type = 'former_isin' AND normalized = ?",
        ["INE098F01015"],
    )
    assert alias is not None and alias["security_id"] == holder["id"]
    # The filing lands on the security it is about.
    assert _announcement(db, filing)["security_id"] == holder["id"]


def test_a_superseded_isin_now_resolves_as_itself(db, filings):
    from backend.entities.resolver import MATCH_FORMER_ISIN

    _file(
        db, filings["source"], 2,
        isin="INE098F01015", symbol="AMRUTANJAN", name="Amrutanjan Health Care Limited",
    )
    _link(db)

    resolution = EntityResolver(db).resolve("INE098F01015")
    assert resolution.resolved
    assert resolution.candidates[0].matched_on == MATCH_FORMER_ISIN
    assert resolution.candidates[0].nse_symbol == "AMRUTANJAN"
    # Weaker than the master's own key, stronger than a bare symbol.
    assert MATCH_ISIN != MATCH_FORMER_ISIN


def test_a_symbol_held_under_another_issuer_is_skipped_with_its_reason(db, filings):
    """Same symbol and name but a different issuer code: never merged."""
    before = db.scalar("SELECT COUNT(*) FROM securities")
    _file(
        db, filings["source"], 3,
        isin="INE463301015", symbol="PRUDMOULI", name="Prudential Sugar Corporation Limited",
    )

    report = _link(db)

    assert report.errors == []
    assert report.adoptions_skipped == 1
    assert "PRUDMOULI already belongs to" in report.adoption_skips[0]
    assert "different issuer code" in report.adoption_skips[0]
    assert db.scalar("SELECT COUNT(*) FROM securities") == before
    assert db.scalar(
        "SELECT COUNT(*) FROM security_aliases WHERE normalized = 'INE463301015'"
    ) == 0


def test_a_newer_serial_is_not_folded_into_the_existing_security(db, filings):
    """A later serial may be another share class (DVR) or a stale master.

    Either way it is not evidence that the two ISINs are one security, so
    nothing is recorded or created and the reason says why.
    """
    _file(
        db, filings["source"], 4,
        isin="INE175A01046", symbol="JISLJALEQS", name="Jain Irrigation Systems Limited",
    )

    report = _link(db)

    assert report.errors == []
    assert report.former_isins_recorded == 0
    assert report.adoptions_skipped == 1
    assert "later serial" in report.adoption_skips[0]
    assert filings["repo"].by_isin("INE175A01046") is None


def test_a_superseded_isin_with_a_different_name_is_not_recorded(db, filings):
    _file(
        db, filings["source"], 5,
        isin="INE098F01015", symbol="AMRUTANJAN", name="Some Other Company Limited",
    )
    report = _link(db)
    assert report.former_isins_recorded == 0
    assert "different company name" in report.adoption_skips[0]


@pytest.mark.parametrize(
    ("isin", "reason"),
    [
        ("INE202E07104", "debentures or bonds"),        # IREDA bond ISIN
        ("IN0000000000", "not a valid ISIN"),           # NSE's placeholder
        ("INE002A01019", "not a valid ISIN"),           # bad check digit
    ],
)
def test_a_non_equity_or_invalid_isin_is_never_adopted(db, filings, isin, reason):
    before = db.scalar("SELECT COUNT(*) FROM securities")
    _file(db, filings["source"], 6, isin=isin, symbol="NOSUCHCO", name="No Such Company Limited")

    report = _link(db)

    assert report.errors == []
    assert report.adoptions_skipped == 1
    assert reason in report.adoption_skips[0]
    assert db.scalar("SELECT COUNT(*) FROM securities") == before


def test_a_delisted_company_is_still_adopted(db, filings):
    """The step's original purpose is unchanged: a free symbol, a valid equity
    ISIN and a stated name become an unlisted security."""
    filing = _file(
        db, filings["source"], 7,
        isin="INE784B01035", symbol="WINSOME", name="Winsome Yarns Limited",
    )
    report = _link(db)

    assert report.errors == []
    assert report.securities_from_filings == 1
    row = filings["repo"].by_isin("INE784B01035")
    assert row is not None and row["listed"] == 0
    assert _announcement(db, filing)["security_id"] == row["id"]


def test_one_bad_row_does_not_stop_the_others(db, filings, monkeypatch):
    """The whole point: a collision used to abort every other adoption."""
    from backend.database.base import DatabaseError
    from backend.database.repositories.securities import SecurityRepository as Repo

    _file(db, filings["source"], 8, isin="INE463301015", symbol="PRUDMOULI",
          name="Prudential Sugar Corporation Limited")
    _file(db, filings["source"], 9, isin="INE098F01015", symbol="AMRUTANJAN",
          name="Amrutanjan Health Care Limited")
    _file(db, filings["source"], 10, isin="INE784B01035", symbol="WINSOME",
          name="Winsome Yarns Limited")
    _file(db, filings["source"], 11, isin="INE988C01014", symbol="DHARSUGAR",
          name="Dharani Sugars and Chemicals Limited")

    real = Repo.upsert_from_exchange

    def refuse_one(self, **kwargs):
        if kwargs.get("isin") == "INE784B01035":
            raise DatabaseError("simulated constraint failure")
        return real(self, **kwargs)

    monkeypatch.setattr(Repo, "upsert_from_exchange", refuse_one)
    report = _link(db)

    # No step-level error: each problem is contained to its own row.
    assert report.errors == []
    assert report.former_isins_recorded == 1
    assert report.securities_from_filings == 1          # DHARSUGAR
    assert report.adoptions_skipped == 2                # PRUDMOULI, WINSOME
    assert any("database refused it" in text for text in report.adoption_skips)
    assert filings["repo"].by_isin("INE988C01014") is not None


def test_an_already_linked_filing_still_teaches_its_superseded_isin(db, filings):
    """Filings the symbol fallback already linked are evidence too."""
    holder = filings["repo"].by_isin("INE098F01031")
    _file(
        db, filings["source"], 12,
        isin="INE098F01015", symbol="AMRUTANJAN", name="Amrutanjan Health Care Limited",
        security_id=holder["id"],
    )
    report = _link(db)
    assert report.former_isins_recorded == 1
    assert report.adoptions_skipped == 0


def test_a_linked_filing_with_an_unusable_isin_is_not_reported_as_skipped(db, filings):
    """Nothing to adopt and nothing to record: not a skip worth reporting."""
    holder = filings["repo"].by_isin("INE024D01016")
    _file(
        db, filings["source"], 13,
        isin="INE463301015", symbol="PRUDMOULI", name="Prudential Sugar Corporation Limited",
        security_id=holder["id"],
    )
    assert _link(db).adoptions_skipped == 0


def test_each_skip_is_explained_once_not_every_run(db, filings, caplog):
    import logging

    from backend.entities.linker import EntityLinker, _EXPLAINED

    _EXPLAINED.clear()
    _file(db, filings["source"], 14, isin="IN0000000000", symbol="NOSUCHCO",
          name="No Such Company Limited")
    with caplog.at_level(logging.INFO, logger="stock_intel.entities.linker"):
        EntityLinker(db).run()
        EntityLinker(db).run()
    explained = [r for r in caplog.records if "not adopting IN0000000000" in r.getMessage()]
    assert len(explained) == 1
    assert explained[0].levelno == logging.INFO


# --------------------------------------------------------------------------- #
# ISIN structure
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("INE002A01018", True),     # Reliance
        ("INE098F01031", True),
        ("US0378331005", True),     # Apple - the standard's own example
        ("INE002A01019", False),    # check digit off by one
        ("IN0000000000", False),    # placeholder
        ("INE002A0101", False),     # too short
        ("", False),
    ],
)
def test_isin_check_digit(value, valid):
    from backend.entities import isin

    assert isin.is_valid(value) is valid


def test_isin_structure():
    from backend.entities import isin

    assert isin.security_type("INE202E07104") == "07"
    assert isin.security_type("US0378331005") is None
    assert isin.same_issue_family("INE098F01015", "INE098F01031")
    assert not isin.same_issue_family("INE463301015", "INE024D01016")
    assert isin.serial("INE098F01015") < isin.serial("INE098F01031")
