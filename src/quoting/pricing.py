"""Money helpers and discount math.

All amounts are integer cents so that ledger totals are exact. The discount
rules are deterministic: a language model may pick which style to use, but it
never does the arithmetic.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import Enum
from typing import Iterable, Protocol


class DiscountStyle(str, Enum):
    PERCENTAGE = "percentage"        # 10% off the order total
    ROUNDED_TOTAL = "rounded_total"  # total rounded down to the next lower $10
    ITEM_LEVEL = "item_level"        # 10% off the most expensive line
    NONE = "none"


# Plain-language rules handed to the quote writer when a discount applies.
DISCOUNT_RULES: dict[DiscountStyle, str] = {
    DiscountStyle.PERCENTAGE: (
        "The order total is reduced by 10%. Example: a $100.00 order becomes $90.00."
    ),
    DiscountStyle.ROUNDED_TOTAL: (
        "The order total is rounded down to the next lower multiple of $10. "
        "Example: $64.00 becomes $60.00, and $10,006.74 becomes $10,000.00."
    ),
    DiscountStyle.ITEM_LEVEL: (
        "The most expensive line is reduced by 10%. Example: in a $120.00 order whose "
        "largest line is $100.00, that line becomes $90.00 and the order becomes $110.00."
    ),
    DiscountStyle.NONE: "No discount applies.",
}


class PricedLine(Protocol):
    quantity: int
    unit_price_cents: int | None


def to_cents(value: str | int | float | Decimal) -> int:
    """Convert a dollar amount to integer cents. Rejects fractions of a cent."""
    try:
        amount = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except InvalidOperation as exc:
        raise ValueError(f"not a dollar amount: {value!r}") from exc
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"amount has fractions of a cent: {value!r}")
    return int(cents)


def format_money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    dollars, rem = divmod(abs(int(cents)), 100)
    return f"{sign}${dollars:,}.{rem:02d}"


def line_total_cents(quantity: int, unit_price_cents: int) -> int:
    return int(quantity) * int(unit_price_cents)


def base_total_cents(lines: Iterable[PricedLine]) -> int:
    total = 0
    for line in lines:
        if line.unit_price_cents is None:
            raise ValueError("every line needs a unit price before it can be quoted")
        total += line_total_cents(line.quantity, line.unit_price_cents)
    return total


def _ten_percent(cents: int) -> int:
    """10% of an amount in cents, rounded half up to the cent."""
    return int((Decimal(cents) / 10).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def apply_discount(lines: list[PricedLine], style: DiscountStyle | str) -> int:
    """Return the final total in cents after applying one discount style."""
    style = DiscountStyle(style)
    base = base_total_cents(lines)
    if style is DiscountStyle.PERCENTAGE:
        return base - _ten_percent(base)
    if style is DiscountStyle.ROUNDED_TOTAL:
        return (base // 1000) * 1000
    if style is DiscountStyle.ITEM_LEVEL:
        largest = max(line_total_cents(l.quantity, l.unit_price_cents) for l in lines)
        return base - _ten_percent(largest)
    return base
