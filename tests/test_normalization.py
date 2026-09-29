"""Value and text normalization tests (spec section 13).

Covers the bugs that live data exposed:

* "91,000 MW of capacity" must not become ninety-one billion rupees
* "Rs 1,250 crore" and "Rs 1250 crore" must produce the same matching token
* the original headline must survive cleaning unchanged in its wording
"""

from __future__ import annotations

import pytest

from backend.normalization.text import (
    candidate_company_names,
    clean_headline,
    clean_summary,
    display_headline,
    normalize_for_matching,
    significant_tokens,
    strip_html,
    strip_outlet_suffix,
    token_overlap,
    truncate_words,
)
from backend.normalization.values import (
    MIN_UNSCALED_AMOUNT,
    SCALES,
    format_inr,
    largest_money,
    parse_all_money,
    parse_all_percent,
    parse_money,
    parse_percent,
    values_overlap,
)


# --------------------------------------------------------------------------- #
# money
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "text,rupees",
    [
        ("Rs 1,250 crore order", 1.25e10),
        ("₹12.5 cr", 1.25e8),
        ("Rs. 45 lakh", 4.5e6),
        ("INR 2.3 bn", 2.3e9),
        ("Rs 5,00,000", 5.0e5),
        ("bags 1,200 crore order from Railways", 1.2e10),
        ("a Rs 2,000-crore order from NHAI", 2.0e10),
        ("Rs 13,219 cr FY27 inflow", 1.3219e11),
    ],
)
def test_parses_rupee_amounts(text, rupees):
    value = largest_money(text)
    assert value is not None, text
    assert value.rupees == pytest.approx(rupees)


@pytest.mark.parametrize(
    "text",
    [
        "capacity at 91,000 MW",
        "output of 12 MT",
        "450 km network",
        "5 kWh battery",
        "launched in 2025",
        "up 7.08%",
        "target price Rs 1,250",
    ],
)
def test_does_not_invent_amounts_from_units_or_prices(text):
    """Unit prefixes and share prices are not transaction values.

    "m" and "b" are excluded as scale words precisely because MW/MT/bbl are
    everywhere in market copy, and a bare "Rs 1,250" is a price.
    """
    assert largest_money(text) is None, text


def test_single_letter_scales_are_absent():
    assert "m" not in SCALES
    assert "b" not in SCALES
    # "k" is safe because the scale group requires a word boundary.
    assert "k" in SCALES


def test_unscaled_amount_needs_to_be_large_enough():
    assert parse_money("Rs 6.25") is None
    assert parse_money(f"Rs {int(MIN_UNSCALED_AMOUNT):,}") is not None


def test_foreign_currency_is_not_converted_without_a_rate():
    """Inventing an FX rate would fabricate a number."""
    value = parse_money("$150 million contract")
    assert value is not None
    assert value.currency == "USD"
    assert value.amount == pytest.approx(1.5e8)
    assert value.rupees is None
    assert largest_money("$150 million contract") is None


def test_foreign_currency_converts_with_an_explicit_rate():
    value = parse_money("$150 million contract", fx_rates={"USD": 83.0})
    assert value.rupees == pytest.approx(1.5e8 * 83.0)


def test_hyphenated_scale_is_parsed():
    value = parse_money("EIL bags over $450-mn contract")
    assert value is not None
    assert value.currency == "USD"
    assert value.amount == pytest.approx(4.5e8)


def test_largest_amount_wins_for_ranking():
    text = "wins order worth Rs 2,400 crore; Rs 180 crore from exports"
    assert largest_money(text).rupees == pytest.approx(2.4e10)


def test_all_amounts_are_returned_in_order():
    values = parse_all_money("Rs 2,025 cr now, Rs 13,219 cr for the year")
    assert [v.rupees for v in values] == [pytest.approx(2.025e10), pytest.approx(1.3219e11)]


@pytest.mark.parametrize(
    "rupees,formatted",
    [
        (12_500, "Rs 12,500"),
        (4_550_000, "Rs 45.50 lakh"),
        (1.25e10, "Rs 1,250 crore"),
        (1.25e12, "Rs 1.25 lakh crore"),
        (None, "value unknown"),
    ],
)
def test_format_inr(rupees, formatted):
    assert format_inr(rupees) == formatted


def test_values_overlap_tolerates_rounding_between_outlets():
    """One outlet writes 1,250 crore and another 1,200 crore for one order."""
    assert values_overlap(1.25e10, 1.2e10)
    assert not values_overlap(1.25e10, 0.9e10)
    assert not values_overlap(None, 1.2e10)


# --------------------------------------------------------------------------- #
# percentages
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "text,value",
    [
        ("up 7.08%", 7.08),
        ("down 3.2 per cent", -3.2),
        ("fell 2.5%", -2.5),
        ("-1.8%", -1.8),
        ("+4%", 4.0),
        ("rose 120 bps", 1.2),
        ("25 basis points", 0.25),
    ],
)
def test_parses_percentages_with_direction(text, value):
    parsed = parse_percent(text)
    assert parsed is not None, text
    assert parsed.value == pytest.approx(value)


def test_direction_words_only_look_backwards():
    """A later "rose" must not flip an earlier "fell"."""
    values = [p.value for p in parse_all_percent("fell 2.5% before it rose 4%")]
    assert values[0] < 0
    assert values[1] > 0


# --------------------------------------------------------------------------- #
# text: the original headline is sacred
# --------------------------------------------------------------------------- #

def test_clean_headline_does_not_change_the_words():
    original = "Reliance Industries bags Rs 1,250 crore order"
    assert clean_headline(original) == original


def test_clean_headline_strips_double_escaped_html():
    """Feeds routinely double-escape, leaving literal tags after one unescape."""
    assert clean_headline("&lt;b&gt;HDFC Bank&lt;/b&gt; Q2 results") == "HDFC Bank Q2 results"


def test_clean_headline_repairs_mojibake():
    """UTF-8 read as cp1252 turns the rupee sign into three characters.

    Built from code points rather than literals so the test data cannot be
    corrupted by an editor or an encoding round-trip.
    """
    rupee = chr(0x20B9)                                    # the real sign
    mangled = chr(0x00E2) + chr(0x201A) + chr(0x00B9)      # its cp1252 misread
    assert f"{rupee}450" in clean_headline(f"new terminal worth {mangled}450 crore")


def test_clean_headline_collapses_whitespace():
    assert clean_headline("  Tata   Motors   sales    rise  ") == "Tata Motors sales rise"


def test_strip_html_removes_scripts_and_tags():
    html = "<p>Real text here</p><script>var x = 1;</script>"
    assert strip_html(html) == "Real text here"


def test_display_headline_is_separate_from_the_original():
    original = "Exclusive: TCS wins major deal; here's why the stock jumped"
    assert display_headline(original) == "TCS wins major deal"
    # The original is untouched by producing a display version.
    assert clean_headline(original) == original


@pytest.mark.parametrize(
    "raw,display",
    [
        (
            "Reliance Industries bags Rs 1,250 crore order - The Economic Times",
            "Reliance Industries bags Rs 1,250 crore order",
        ),
        ("Breaking News | Infosys announces buyback - all you need to know", "Infosys announces buyback"),
        ("Just In: SEBI penalises firm | Check details", "SEBI penalises firm"),
        ("Reliance bags order - here's what it means for the stock", "Reliance bags order"),
    ],
)
def test_display_headline_strips_furniture(raw, display):
    assert display_headline(raw) == display


def test_display_headline_never_returns_empty():
    """If everything looks like fluff, the real headline is still shown."""
    assert display_headline("Breaking:") != ""


def test_outlet_suffix_stripping():
    assert strip_outlet_suffix("Some headline - Business Standard") == "Some headline"
    assert strip_outlet_suffix("Some headline") == "Some headline"


def test_truncate_words_breaks_on_a_word():
    result = truncate_words("one two three four five six seven", 20)
    assert len(result) <= 20
    assert not result.rstrip("…").endswith(" ")


def test_clean_summary_prefers_a_sentence_boundary():
    text = "First sentence here. Second sentence follows. Third one trails off"
    assert clean_summary(text, max_length=50) == (
        "First sentence here. Second sentence follows."
    )


def test_clean_summary_falls_back_to_word_truncation():
    """When cutting at the nearest sentence end would waste most of the budget."""
    text = "First sentence here. Second sentence follows. Third one trails off"
    result = clean_summary(text, max_length=40)
    assert len(result) <= 40
    assert result.startswith("First sentence here. Second")


# --------------------------------------------------------------------------- #
# matching form
# --------------------------------------------------------------------------- #

def test_grouped_digits_become_one_token():
    """Otherwise "1,250" splits into "1" + "250" and stops matching "1250"."""
    assert normalize_for_matching("Rs 1,250 crore") == "rs 1250 crore"
    assert normalize_for_matching("Rs 5,00,000") == "rs 500000"


def test_matching_form_makes_two_outlets_comparable():
    a = "Reliance bags Rs 1,250 crore order from NTPC"
    b = "RIL wins Rs 1250 crore contract from NTPC - Mint"
    assert "1250" in normalize_for_matching(a)
    assert "1250" in normalize_for_matching(b)
    assert token_overlap(a, b) > 0.25


def test_matching_form_is_never_displayed():
    """It is lossy on purpose - lowercased, punctuation gone."""
    assert normalize_for_matching("HDFC Bank's Q2: net profit up 18%") == (
        "hdfc bank s q2 net profit up 18%"
    )


def test_significant_tokens_drop_stopwords():
    tokens = significant_tokens("The company said it will acquire the unit")
    assert "the" not in tokens
    assert "acquire" in tokens


def test_candidate_company_names_finds_the_leading_company():
    names = candidate_company_names("Reliance bags Rs 1,250 crore order from NTPC")
    assert "NTPC" in names
    assert any("Reliance" in name for name in names)


def test_candidate_company_names_skips_common_openers():
    """"Shares of X" must not make "Shares" a company."""
    names = candidate_company_names("Shares of Tata Motors rise after Q2 results")
    assert not any(name.lower().startswith("shares") and " " not in name for name in names)


def test_candidate_company_names_of_nothing():
    assert candidate_company_names("") == set()
    assert candidate_company_names(None) == set()
