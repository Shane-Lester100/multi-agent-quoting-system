"""Turn a free-text request into order lines, with validation and retry.

The model's answer must pass three checks before anything downstream sees it:
  1. It is JSON that matches ParsedRequestSchema: every item has the three
     fields (inventory_item_name may be null but must be present), quantities
     are positive whole numbers, the date is real, there is at least one item.
  2. Every inventory_item_name is an exact catalog name, or null.
  3. The delivery date is not before the date the request arrived.
If a check fails, the specific error is appended to the prompt and the model
tries again, up to `max_attempts` times. If it never passes, the caller gets
a failed ParseOutcome instead of an exception, and the request is declined.
"""
from __future__ import annotations

import re
from datetime import date
from typing import NamedTuple, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .llm import TASK_PARSE, LLMBackend
from .models import CustomerRequest, OrderLine, ParsedQuote

DEFAULT_MAX_ATTEMPTS = 6


class ParsedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    original_item_name: str = Field(min_length=1)
    inventory_item_name: Optional[str]  # required; null means "we do not sell this"
    quantity: int = Field(gt=0)


class ParsedRequestSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_list: list[ParsedItem] = Field(min_length=1)
    delivery_date: date


PROMPT_TEMPLATE = """\
Role: you match a customer's quote request to the items in our catalog.

Rules:
- Return only valid JSON in the format below. No explanation, no markdown.
- For each requested item give original_item_name (the customer's wording, without
  quantities or unit words), inventory_item_name and quantity (a positive whole number).
- inventory_item_name must be copied exactly from the catalog list, or be null.
- Use null only when no catalog item is a reasonable match. Never invent a name.
- If the customer adds descriptors (size, color, finish, weight, "recycled", "high quality")
  to a product we carry, match the product. Example: "A3 glossy paper" matches a glossy
  paper item. Keep size labels such as A3 or A4 in original_item_name.
- If several catalog items fit, choose the single closest one.
- delivery_date is the date the customer needs the order, as YYYY-MM-DD.

Format:
{{"item_list": [{{"original_item_name": "string", "inventory_item_name": "string or null", "quantity": 1}}],
 "delivery_date": "YYYY-MM-DD"}}

Example:
Catalog: Kraft paper roll, Paper cups
Request (received 2026-01-05): Please send 4 rolls of brown kraft paper and 300 coffee mugs by January 9, 2026.
Output: {{"item_list": [{{"original_item_name": "brown kraft paper", "inventory_item_name": "Kraft paper roll", "quantity": 4}},
 {{"original_item_name": "coffee mugs", "inventory_item_name": null, "quantity": 300}}], "delivery_date": "2026-01-09"}}

Catalog:
{catalog}

Request (received {request_date}):
{request_text}
"""

SCHEMA_FEEDBACK = """
Your previous answer was not valid JSON for the required format. Fix it.
Validation error:
{error}
"""

INVENTORY_FEEDBACK = """
Your previous answer used names that are not in the catalog. Copy names exactly from the
catalog list, or use null if nothing matches.
Problems:
{error}
"""

DATE_FEEDBACK = """
Your previous answer had an impossible delivery date.
Problem:
{error}
"""

_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


class Check(NamedTuple):
    """The result of validating one model answer."""
    parsed: Optional[ParsedRequestSchema]
    feedback: str = ""   # prompt addition for the next attempt, with the full error
    summary: str = ""    # one line for the event log


def build_prompt(request: CustomerRequest, catalog_names: Sequence[str]) -> str:
    return PROMPT_TEMPLATE.format(catalog=", ".join(catalog_names),
                                  request_date=request.request_date.isoformat(),
                                  request_text=request.text.strip())


def _summarize(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(part) for part in first.get("loc", ()))
    return f"{first['msg']}" + (f" (at {where})" if where else "")


def check_response(raw: str, catalog_names: Sequence[str], request_date: date) -> Check:
    """Validate one model answer against the schema, the catalog and the request date."""
    match = _FENCE.match(raw or "")
    text = match.group(1) if match else (raw or "")
    try:
        parsed = ParsedRequestSchema.model_validate_json(text)
    except ValidationError as exc:
        return Check(None, SCHEMA_FEEDBACK.format(error=exc), _summarize(exc))
    known = set(catalog_names)
    bad = [f'"{i.inventory_item_name}" (for "{i.original_item_name}") is not in the catalog'
           for i in parsed.item_list
           if i.inventory_item_name is not None and i.inventory_item_name not in known]
    if bad:
        return Check(None, INVENTORY_FEEDBACK.format(error="\n".join(bad)), "; ".join(bad))
    if parsed.delivery_date < request_date:
        problem = f"delivery_date {parsed.delivery_date} is before the request date {request_date}"
        return Check(None, DATE_FEEDBACK.format(error=problem), problem)
    return Check(parsed)


def to_order_lines(parsed: ParsedRequestSchema, prices: dict[str, int]) -> list[OrderLine]:
    """Convert validated items to order lines, merging repeats of the same catalog item.

    Merging matters for the stock check: two lines for the same item must be
    checked against stock together, not one at a time.
    """
    lines: list[OrderLine] = []
    by_name: dict[str, OrderLine] = {}
    for item in parsed.item_list:
        name = item.inventory_item_name
        if name is not None and name in by_name:
            existing = by_name[name]
            existing.quantity += item.quantity
            existing.requested_as = f"{existing.requested_as}; {item.original_item_name}"
            continue
        line = OrderLine(requested_as=item.original_item_name, item_name=name,
                         quantity=item.quantity,
                         unit_price_cents=prices.get(name) if name is not None else None)
        lines.append(line)
        if name is not None:
            by_name[name] = line
    return lines


class ParseOutcome(BaseModel):
    parsed: Optional[ParsedQuote] = None
    attempts: int
    errors: list[str] = []  # one-line summary per rejected answer, in order


def parse_request(llm: LLMBackend, request: CustomerRequest, prices: dict[str, int],
                  max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> ParseOutcome:
    """Ask the model to parse the request until the answer validates or attempts run out.

    Each retry sends the original prompt plus the error from the previous answer.
    """
    catalog_names = list(prices)
    base_prompt = build_prompt(request, catalog_names)
    feedback = ""
    errors: list[str] = []
    for attempt in range(1, max_attempts + 1):
        raw = llm.generate(base_prompt + feedback, task=TASK_PARSE, request_id=request.request_id)
        check = check_response(raw, catalog_names, request.request_date)
        if check.parsed is not None:
            return ParseOutcome(parsed=ParsedQuote(lines=to_order_lines(check.parsed, prices),
                                                   delivery_date=check.parsed.delivery_date),
                                attempts=attempt, errors=errors)
        errors.append(check.summary)
        feedback = check.feedback
    return ParseOutcome(parsed=None, attempts=max_attempts, errors=errors)
