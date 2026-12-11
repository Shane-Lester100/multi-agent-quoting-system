"""Pydantic models: catalog rows, the shared session state and tool results.

The orchestrator owns one SessionState per customer request and passes it to
every tool. Agents never hand each other serialized strings; they read and
write typed fields on the state.
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from .pricing import DiscountStyle, line_total_cents


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------
class CatalogItem(BaseModel):
    item_name: str
    category: str
    unit_price_cents: int = Field(gt=0)
    stocked: bool  # stocked items are held in inventory and valued; others are bought to order
    min_stock_level: int = Field(default=0, ge=0)


class PastRequest(BaseModel):
    request_id: str
    job: str = ""
    order_size: str = ""
    event: str = ""
    mood: str = ""
    request_text: str


class PastQuote(BaseModel):
    quote_id: int
    request_id: str
    total_cents: int
    quote_text: str
    request_text: str = ""


class LedgerEntry(BaseModel):
    entry_id: int
    entry_date: date
    kind: str  # capital | purchase | sale
    item_name: Optional[str] = None
    quantity: int = 0
    amount_cents: int
    request_id: Optional[str] = None


class FinancialSnapshot(BaseModel):
    as_of: date
    cash_cents: int
    inventory_value_cents: int

    @property
    def total_assets_cents(self) -> int:
        return self.cash_cents + self.inventory_value_cents


# ---------------------------------------------------------------------------
# A request and what the parser makes of it
# ---------------------------------------------------------------------------
class CustomerRequest(BaseModel):
    request_id: str
    request_date: date
    job: str = ""
    order_size: str = ""
    event: str = ""
    text: str


class OrderLine(BaseModel):
    requested_as: str                  # the customer's wording
    item_name: Optional[str] = None    # catalog name; None means we do not sell it
    quantity: int = Field(gt=0)
    unit_price_cents: Optional[int] = None

    @property
    def line_total_cents(self) -> int:
        return line_total_cents(self.quantity, self.unit_price_cents or 0)


class ParsedQuote(BaseModel):
    lines: list[OrderLine]
    delivery_date: date
    mood: Optional[str] = None

    @property
    def unmatched(self) -> list[OrderLine]:
        return [line for line in self.lines if line.item_name is None]


class InventoryItem(BaseModel):
    """One row of the inventory snapshot the agents work from."""
    item_name: str
    unit_price_cents: int
    current_stock: int = Field(ge=0)
    min_stock_level: int = Field(ge=0)


# ---------------------------------------------------------------------------
# Tool results. Every tool returns a StepResult so the orchestrator can check
# `ok` without caring which tool ran.
# ---------------------------------------------------------------------------
class StepResult(BaseModel):
    ok: bool
    summary: str = ""


class InventorySnapshot(StepResult):
    items: list[InventoryItem] = []


class ParseResult(StepResult):
    parsed: Optional[ParsedQuote] = None
    attempts: int = 0
    errors: list[str] = []
    mood_attempts: int = 0


class StockCheck(BaseModel):
    item_name: str
    requested: int
    in_stock: int

    @property
    def sufficient(self) -> bool:
        return self.in_stock >= self.requested


class InventoryReview(StepResult):
    checks: list[StockCheck] = []


class RestockLine(BaseModel):
    item_name: str
    quantity: int = Field(ge=0)
    unit_price_cents: int


class RestockPlan(BaseModel):
    lines: list[RestockLine]
    total_quantity: int
    cost_cents: int
    order_date: date
    supplier_delivery_date: date
    needed_by: date
    cash_cents: int

    @property
    def can_deliver(self) -> bool:
        return self.supplier_delivery_date <= self.needed_by

    @property
    def can_afford(self) -> bool:
        return self.cash_cents >= self.cost_cents

    @property
    def feasible(self) -> bool:
        return self.can_deliver and self.can_afford


class RestockResult(StepResult):
    plan: Optional[RestockPlan] = None
    entry_ids: list[int] = []


class SaleResult(StepResult):
    entry_ids: list[int] = []
    amount_cents: int = 0


class Quote(BaseModel):
    request_id: str
    base_total_cents: int
    final_total_cents: int
    discount_style: DiscountStyle
    reference_quote_id: Optional[int] = None
    text: str
    writer_attempts: int = 0
    used_template: bool = False
    rejected_discount_labels: list[str] = []  # labels outside the list, in order
    rejected_drafts: list[str] = []           # why each rejected draft failed, in order


class QuoteResult(StepResult):
    quote: Optional[Quote] = None


# ---------------------------------------------------------------------------
# Session state and the final outcome
# ---------------------------------------------------------------------------
class ToolCallRecord(BaseModel):
    agent: str
    instruction: str
    expected_tool: str
    choices: list[str] = []          # every tool name the model proposed, in order
    accepted_tool: Optional[str] = None


class SessionState(BaseModel):
    request: CustomerRequest
    inventory: list[InventoryItem] = []
    parsed: Optional[ParsedQuote] = None
    reviews: list[InventoryReview] = []
    restock: Optional[RestockResult] = None
    sale: Optional[SaleResult] = None
    quote: Optional[Quote] = None
    tool_calls: list[ToolCallRecord] = []
    events: list[str] = []           # validation failures and retries, in order


class Status(str, Enum):
    QUOTED = "quoted"
    DECLINED = "declined"


class DeclineReason(str, Enum):
    NOT_SOLD = "not_sold"
    DELIVERY_DATE = "delivery_date"
    INSUFFICIENT_CASH = "insufficient_cash"
    UNREADABLE_REQUEST = "unreadable_request"
    PROCESSING_ERROR = "processing_error"


CUSTOMER_MESSAGES: dict[DeclineReason, str] = {
    DeclineReason.NOT_SOLD:
        "Order can not be fulfilled: We do not sell the items being requested. Have a nice day!",
    DeclineReason.DELIVERY_DATE:
        "Sorry, we could not fulfill your order by the requested delivery date. Have a great day!",
    DeclineReason.INSUFFICIENT_CASH:
        "Sorry, we cannot take on this order right now. Have a great day!",
    DeclineReason.UNREADABLE_REQUEST:
        "Sorry, we could not read the items in your request. Please list each item "
        "with a quantity and the date you need it.",
    DeclineReason.PROCESSING_ERROR:
        "Sorry, we could not process your request right now. Please try again later.",
}


class Outcome(BaseModel):
    request_id: str
    request_date: date
    status: Status
    reason: Optional[DeclineReason] = None
    message: str
    quote: Optional[Quote] = None
    cash_cents: int
    inventory_value_cents: int
    state: SessionState
