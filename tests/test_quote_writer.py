"""Quote pricing and text: Python computes the totals, the model writes the words, a check ties them."""
from datetime import date

import pytest

from helpers import line, replay, request, small_db
from quoting.models import ParsedQuote
from quoting.pricing import DiscountStyle
from quoting.quote_writer import build_quote, check_quote_text, mentioned_amounts

# 600 copy paper at $0.06 + 100 cardstock at $0.20 = $56.00. The closest past discount quote
# not above $56.00 is P1 ($45.00, a 10% discount), so a percentage discount gives $50.40.
PARSED = ParsedQuote(lines=[line("Copy paper", 600, 6), line("Cardstock", 100, 20)],
                     delivery_date=date(2026, 2, 10), mood="happy")
GOOD = "600 sheets of copy paper and 100 cardstock come to $56.00. With 10% off, your total is $50.40."


def test_amounts_are_read_from_the_text():
    assert mentioned_amounts("From $1,045.00 down to $1,040 and $0.05.") == {104500, 104000, 5}


@pytest.mark.parametrize("text, problem", [
    ("", "empty"),
    ("**Quote** total $45.00, now $40.50", "markdown"),
    ("Your total is $45.00.", "total of $40.50"),
    ("Your total is $40.50.", "pre-discount total of $45.00"),
])
def test_check_quote_text_catches_bad_drafts(text, problem):
    assert problem in check_quote_text(text, 4500, 4050)


def test_check_quote_text_accepts_a_correct_draft():
    assert check_quote_text(GOOD, 5600, 5040) is None
    assert check_quote_text("Your total is $45.00.", 4500, 4500) is None


def test_quote_uses_the_discount_rule_and_the_closest_past_quote():
    db = small_db()
    llm = replay(classify_discount=["percentage"], write_quote=[GOOD])
    quote = build_quote(db, llm, request(), PARSED)
    assert (quote.base_total_cents, quote.final_total_cents) == (5600, 5040)
    assert quote.discount_style is DiscountStyle.PERCENTAGE
    assert quote.reference_quote_id == 1 and quote.text == GOOD
    discount_prompt, writer_prompt = (c.prompt for c in llm.calls)
    assert "With a 10% discount, your total is $45.00." in discount_prompt  # P1 is the reference
    assert "$50.40" in writer_prompt and "reduced by 10%" in writer_prompt
    assert "match the tone, not the math" in writer_prompt     # past quotes are style examples only
    assert "400 sheets of copy paper come to $24.00." in writer_prompt


def test_draft_with_the_wrong_total_is_rejected_and_rewritten():
    db = small_db()
    wrong = GOOD.replace("$50.40", "$51.40")
    llm = replay(classify_discount=["percentage"], write_quote=[wrong, GOOD])
    quote = build_quote(db, llm, request(), PARSED)
    assert quote.writer_attempts == 2 and quote.text == GOOD
    assert quote.rejected_drafts == ["the quote must state the total of $50.40"]
    assert "rejected: the quote must state the total of $50.40" in llm.calls[-1].prompt


def test_template_is_used_when_no_draft_passes():
    db = small_db()
    llm = replay(classify_discount=["percentage"], write_quote=["bad"] * 3)
    quote = build_quote(db, llm, request(), PARSED)
    assert quote.used_template and len(quote.rejected_drafts) == 3
    assert check_quote_text(quote.text, 5600, 5040) is None


def test_no_discount_is_mentioned_when_the_rule_changes_nothing():
    db = small_db()
    parsed = ParsedQuote(lines=[line("Copy paper", 1000, 6)], delivery_date=date(2026, 2, 10))  # $60.00
    llm = replay(classify_discount=["rounded_total"], write_quote=["Your total is $60.00."])
    quote = build_quote(db, llm, request(), parsed)
    assert quote.discount_style is DiscountStyle.NONE and quote.final_total_cents == 6000
    assert "discounted total" not in llm.calls[-1].prompt


def test_rejected_discount_labels_are_kept_for_the_log():
    db = small_db()
    llm = replay(classify_discount=["ten percent", "percentage"], write_quote=[GOOD])
    assert build_quote(db, llm, request(), PARSED).rejected_discount_labels == ["ten percent"]
