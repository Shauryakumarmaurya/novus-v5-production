"""Deterministic grounding checks: verbatim quotes and traceable figures."""
import json

import pytest

from core.grounding import (
    extract_numbers,
    quote_in_text,
    unsupported_numbers,
    verify_citations,
)

SOURCE = (
    "In constant currency terms, our growth was 50 basis points QoQ and 2.8% YoY. "
    "Our operating margin for the quarter was 25.2%, an expansion of 70 basis points "
    "sequentially. We had a TCV of $9.6 billion in Q2 \u2014 our highest in six quarters."
)


@pytest.mark.parametrize("quote", [
    "our operating margin for the quarter was 25.2%",
    "OUR OPERATING   MARGIN for the quarter WAS 25.2%",
    "We had a TCV of $9.6 billion in Q2 - our highest in six quarters",
    "In constant currency terms, our growth ... an expansion of 70 basis points",
])
def test_quote_in_text_accepts(quote):
    assert quote_in_text(quote, SOURCE)


@pytest.mark.parametrize("quote", [
    "operating margin expanded to 26%",            # paraphrase
    "margin",                                      # too short
    "growth ... 25.2% ... six",                    # fragments too short to verify
    "our highest in six quarters ... In constant currency terms",  # out of order
])
def test_quote_in_text_rejects(quote):
    assert not quote_in_text(quote, SOURCE)


def test_extract_numbers_skips_fiscal_labels_and_scales_money():
    nums = {n.raw: n for n in extract_numbers("FY26 Q2 revenue ₹2.55 lakh crore, margin 25.2%, 70 bps, 3.1x, chunk_p5_0")}
    assert set(nums) == {"₹2.55 lakh crore", "25.2%", "70 bps", "3.1x"}
    assert nums["₹2.55 lakh crore"].rupees == pytest.approx(2.55e12)
    assert nums["70 bps"].dimension == "pct" and nums["70 bps"].value == pytest.approx(0.7)


def test_unsupported_numbers_traces_to_tool_outputs():
    tool_outputs = [
        json.dumps({"Mar 2026": {"Sales": 255324.0, "OPM %": 26.0}}),
        json.dumps([{"passage": SOURCE, "chunk_id": "c1"}]),
    ]
    answer = (
        "### Snapshot for FY26\n"
        "1. Revenue was ₹2.55 lakh crore [Profit & Loss, Mar 2026] with OPM of 26%.\n"
        "2. Q2 operating margin was 25.2% (+70 bps QoQ); TCV $9.6 billion.\n"
        "3. Net margin expanded to 31.5% in 2026."
    )
    missing, checked = unsupported_numbers(answer, tool_outputs)
    assert missing == ["31.5%"]
    assert checked == 6


def test_json_escapes_do_not_hide_numbers():
    out = json.dumps([{"passage": "interim dividends of Rs.\n79.00 per share; outflow of\n11,216 crore"}])
    assert "\\n79.00" in out
    missing, checked = unsupported_numbers("Rs. 79.00 per share, ₹11,216 crore outflow", [out])
    assert missing == [] and checked == 2
    # ₹ extracted as 'H' from annual-report fonts.
    assert unsupported_numbers("interim dividend of Rs. 96.00", ["an amount of H96.00 per equity share"])[0] == []


def test_basis_point_spellings():
    source = ["there is a 260-basis point that has been made up; contraction close to 400 basis point"]
    missing, checked = unsupported_numbers("~260bps recouped; gross margin -400 bps; 2.6% offset", source)
    assert missing == [] and checked == 3
    assert unsupported_numbers("margin up 70 bps", ["Sales 70"])[0] == ["70 bps"]


def test_unsupported_numbers_rounding_and_dimension():
    missing, _ = unsupported_numbers("Margin about 11.8% and 12%", ["11.84"])
    assert missing == []
    # A rupee amount never supports a percentage.
    missing, _ = unsupported_numbers("ROE was 450%", ["Sales ₹450 crore"])
    assert missing == ["450%"]


def test_verify_citations():
    texts = {"c1": SOURCE}
    out = verify_citations(
        [
            {"chunk_id": "c1", "quote": "our operating margin for the quarter was 25.2%"},
            {"chunk_id": "c1", "quote": "margin rose to a record 30%"},
            {"chunk_id": "c1"},
            {"chunk_id": "ghost", "quote": "anything at all goes here"},
            "not-a-dict",
        ],
        texts.get,
    )
    assert [c["verified"] for c in out] == [True, False, None, False]
