"""Price a request and write the customer-facing quote.

Order of work:
  1. base total from catalog prices (deterministic)
  2. discount style from a comparable past quote (model picks a label)
  3. final total from the discount rule (deterministic)
  4. quote text in the style of past quotes (model writes)
  5. the text is checked against the computed totals before it is used
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Optional, Sequence

from .classifiers import classify_discount_style, select_discount_reference
from .db import Database
from .llm import TASK_QUOTE, LLMBackend
from .models import CustomerRequest, ParsedQuote, Quote
from .pricing import DISCOUNT_RULES, DiscountStyle, apply_discount, base_total_cents, format_money

DEFAULT_ATTEMPTS = 3
DISCOUNT_SEARCH_LIMIT = 25
STYLE_EXAMPLES_PER_ITEM = 2

QUOTE_PROMPT = """\
Role: you write customer quote responses for a paper supplier.

State each of these exactly once:
- Items, quantities and unit prices: {items}
- The quote total before any discount: {base}
{discount_block}
Context for tone (do not repeat it back): mood {mood}; job {job}; order size {order_size};
delivery date {delivery_date}; customer request: {request_text}

Rules:
- Plain text only. No markdown, no asterisks, no headings.
- Do not name the discount type.
- If no discount applies, do not mention discounts at all.

Style examples from past quotes. Their arithmetic may be wrong; match the tone, not the math.
{examples}
"""

DISCOUNT_BLOCK = """\
- The discounted total: {final}
- How the discount works: {rule}"""

_AMOUNT = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)")


def mentioned_amounts(text: str) -> set[int]:
    """Every dollar amount written in the text, in cents."""
    out = set()
    for raw in _AMOUNT.findall(text):
        value = Decimal(raw.replace(",", "")) * 100
        if value == value.to_integral_value():
            out.add(int(value))
    return out


def check_quote_text(text: str, base_cents: int, final_cents: int) -> Optional[str]:
    """Return a problem description, or None if the text can go to the customer.

    The model writes the words; the numbers come from Python. A draft must
    state the final total (and the pre-discount total when they differ), so a
    quote can never promise a price the system did not compute.
    """
    if not text or not text.strip():
        return "the quote is empty"
    if "*" in text or re.search(r"^\s*#", text, re.MULTILINE):
        return "the quote uses markdown; write plain text"
    amounts = mentioned_amounts(text)
    if final_cents not in amounts:
        return f"the quote must state the total of {format_money(final_cents)}"
    if final_cents != base_cents and base_cents not in amounts:
        return f"the quote must state the pre-discount total of {format_money(base_cents)}"
    return None


def template_quote(parsed: ParsedQuote, base_cents: int, final_cents: int) -> str:
    """Plain fallback used when the model's text never passes the check."""
    items = ", ".join(f"{l.quantity} x {l.item_name} at {format_money(l.unit_price_cents)} each"
                      for l in parsed.lines)
    text = f"Thank you for your request. Quote: {items}. Total {format_money(base_cents)}."
    if final_cents != base_cents:
        text += f" With your discount the total is {format_money(final_cents)}."
    return text + f" Delivery by {parsed.delivery_date.isoformat()}."


def style_examples(db: Database, item_names: Sequence[str]) -> str:
    seen, texts = set(), []
    for name in item_names:
        for quote in db.search_quotes([name], limit=STYLE_EXAMPLES_PER_ITEM):
            if quote.quote_id not in seen:
                seen.add(quote.quote_id)
                texts.append(quote.quote_text.strip())
    return "\n\n".join(texts) if texts else "(no past quotes for these items)"


def build_quote(db: Database, llm: LLMBackend, request: CustomerRequest, parsed: ParsedQuote,
                max_attempts: int = DEFAULT_ATTEMPTS) -> Quote:
    base = base_total_cents(parsed.lines)
    reference = select_discount_reference(db.search_quotes(["discount"], DISCOUNT_SEARCH_LIMIT), base)
    label = classify_discount_style(llm, request.request_id, reference)
    style = DiscountStyle(label.label)
    final = apply_discount(parsed.lines, style)
    if final == base:
        style = DiscountStyle.NONE  # e.g. rounding a total that is already a multiple of $10

    items = "; ".join(f"{l.item_name}, quantity {l.quantity}, unit price {format_money(l.unit_price_cents)}"
                      for l in parsed.lines)
    discount_block = (DISCOUNT_BLOCK.format(final=format_money(final), rule=DISCOUNT_RULES[style])
                      if style is not DiscountStyle.NONE else "")
    prompt = QUOTE_PROMPT.format(items=items, base=format_money(base), discount_block=discount_block,
                                 mood=parsed.mood or "unknown", job=request.job,
                                 order_size=request.order_size,
                                 delivery_date=parsed.delivery_date.isoformat(),
                                 request_text=request.text.strip(),
                                 examples=style_examples(db, [l.item_name for l in parsed.lines]))
    common = dict(request_id=request.request_id, base_total_cents=base, final_total_cents=final,
                  discount_style=style, reference_quote_id=reference.quote_id if reference else None,
                  rejected_discount_labels=label.rejected)
    rejected: list[str] = []
    for attempt in range(1, max_attempts + 1):
        text = llm.generate(prompt, task=TASK_QUOTE, request_id=request.request_id).strip()
        problem = check_quote_text(text, base, final)
        if problem is None:
            return Quote(**common, text=text, writer_attempts=attempt, rejected_drafts=rejected)
        rejected.append(problem)
        prompt += f"\n\nYour previous draft was rejected: {problem}. Write it again."
    return Quote(**common, text=template_quote(parsed, base, final), writer_attempts=max_attempts,
                 used_template=True, rejected_drafts=rejected)
