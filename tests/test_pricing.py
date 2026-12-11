from decimal import Decimal

import pytest

from helpers import line
from quoting.pricing import DiscountStyle, apply_discount, base_total_cents, format_money, to_cents


@pytest.mark.parametrize("value, cents", [
    ("12.34", 1234), ("$1,000.50", 100050), (5, 500), (Decimal("0.07"), 7), (" 0.10 ", 10),
])
def test_to_cents(value, cents):
    assert to_cents(value) == cents


@pytest.mark.parametrize("value", ["0.005", "abc", ""])
def test_to_cents_rejects_bad_amounts(value):
    with pytest.raises(ValueError):
        to_cents(value)


@pytest.mark.parametrize("cents, text", [(123456, "$1,234.56"), (5, "$0.05"), (0, "$0.00"), (-250, "-$2.50")])
def test_format_money(cents, text):
    assert format_money(cents) == text


SCIENCE_FAIR = [line("White cardstock", 300, 12), line("Construction paper", 200, 6)]  # $36 + $12


@pytest.mark.parametrize("style, expected", [
    (DiscountStyle.PERCENTAGE, 4320),     # $48.00 less 10%
    (DiscountStyle.ROUNDED_TOTAL, 4000),  # down to the next lower $10
    (DiscountStyle.ITEM_LEVEL, 4440),     # 10% off the $36.00 line
    (DiscountStyle.NONE, 4800),
    ("percentage", 4320),                 # the label string works too
])
def test_discount_rules(style, expected):
    assert base_total_cents(SCIENCE_FAIR) == 4800
    assert apply_discount(SCIENCE_FAIR, style) == expected


def test_percentage_rounds_half_up_to_the_cent():
    lines = [line("Copy paper", 961, 5)]  # $48.05; 10% is 480.5 cents
    assert apply_discount(lines, DiscountStyle.PERCENTAGE) == 4805 - 481


def test_rounded_total_leaves_a_round_total_alone():
    assert apply_discount([line("Copy paper", 1200, 5)], DiscountStyle.ROUNDED_TOTAL) == 6000


def test_item_level_discounts_only_the_largest_line():
    lines = [line("Colored cardstock", 250, 14), line("Washi tape", 20, 110)]  # $35.00 and $22.00
    assert apply_discount(lines, DiscountStyle.ITEM_LEVEL) == 5700 - 350


def test_lines_need_a_price_before_they_are_quoted():
    with pytest.raises(ValueError):
        base_total_cents([line("Copy paper", 10, None)])


def test_unknown_style_is_rejected():
    with pytest.raises(ValueError):
        apply_discount(SCIENCE_FAIR, "half_off")
