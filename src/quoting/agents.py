"""Worker agents and their tools.

Three workers, as in the original design:
  inventory agent  get_inventory_summary, evaluate_inventory
  quote agent      parse_quote_request, generate_quote
  order agent      purchase_stock, record_sale

A worker gets a short instruction from the orchestrator, asks the model which
of its tools to run, and runs that tool against the shared SessionState.

Two guards, both on by default:
  check_choice     The orchestrator knows which tool each step needs, so a
                   choice that does not match is rejected and the model is
                   asked again. Nothing runs until a valid tool is chosen.
  allow_backorder  Off by default: a sale that stock does not cover is refused
                   and nothing is written.
In the original run neither guard existed, and one "perform stock order" step
ran the sales tool instead, booking a sale for goods that were not in stock.
Legacy mode turns both guards off to reproduce that behaviour.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .classifiers import classify_mood
from .db import Database, InsufficientStockError
from .inventory import SupplierTerms, build_snapshot, plan_restock, review_stock
from .llm import LLMBackend, route_task
from .models import (InventoryReview, InventorySnapshot, ParseResult, QuoteResult, RestockResult,
                     SaleResult, SessionState, StepResult, ToolCallRecord)
from .parser import DEFAULT_MAX_ATTEMPTS, parse_request
from .pricing import format_money
from .quote_writer import build_quote


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    run: Callable[[SessionState], StepResult]


class ToolRoutingError(RuntimeError):
    """The model never chose the tool the step needs. Nothing was executed."""


ROUTING_PROMPT = """\
You are the {agent} agent. Choose the one tool that carries out the instruction.

Tools:
{tools}

Instruction: {instruction}

Reply with the tool name only.
"""


class WorkerAgent:
    """Asks the model to pick one of its tools for an instruction, then runs it."""

    def __init__(self, name: str, tools: list[Tool], llm: LLMBackend, *,
                 check_choice: bool = True, max_attempts: int = 3) -> None:
        self.name = name
        self.tools = {tool.name: tool for tool in tools}
        self.llm = llm
        self.check_choice = check_choice
        self.max_attempts = max_attempts

    def _validate_choice(self, choice: str, expected_tool: str) -> str | None:
        """Return a problem description, or None if the choice may run."""
        if choice not in self.tools:
            return f"'{choice}' is not one of its tools ({', '.join(self.tools)})"
        if self.check_choice and choice != expected_tool:
            return f"'{choice}' does not carry out this step (expected {expected_tool})"
        return None

    def plan(self, instruction: str, expected_tool: str, state: SessionState) -> Tool:
        """Ask the model for a tool and check it. Raises ToolRoutingError if it never fits."""
        record = ToolCallRecord(agent=self.name, instruction=instruction, expected_tool=expected_tool)
        state.tool_calls.append(record)
        listing = "\n".join(f"- {t.name}: {t.description}" for t in self.tools.values())
        prompt = ROUTING_PROMPT.format(agent=self.name, tools=listing, instruction=instruction)
        for _ in range(self.max_attempts):
            raw = self.llm.generate(prompt, task=route_task(self.name),
                                    request_id=state.request.request_id)
            choice = raw.strip().strip("`'\".").strip()
            record.choices.append(choice)
            problem = self._validate_choice(choice, expected_tool)
            if problem is None:
                record.accepted_tool = choice
                return self.tools[choice]
            state.events.append(f"{self.name} agent: tool choice rejected, {problem}; asked again")
            prompt += f"\n\nRejected: {problem}. Choose again."
        raise ToolRoutingError(
            f"{self.name} agent did not choose {expected_tool!r} in {self.max_attempts} attempts")

    def execute(self, tool: Tool, state: SessionState) -> StepResult:
        return tool.run(state)

    def run(self, instruction: str, expected_tool: str, state: SessionState) -> StepResult:
        return self.execute(self.plan(instruction, expected_tool, state), state)


class Toolbox:
    """The six tools. Each reads and writes the SessionState it is given."""

    def __init__(self, db: Database, llm: LLMBackend, supplier: SupplierTerms, *,
                 allow_backorder: bool = False, parse_attempts: int = DEFAULT_MAX_ATTEMPTS) -> None:
        self.db = db
        self.llm = llm
        self.supplier = supplier
        self.allow_backorder = allow_backorder
        self.parse_attempts = parse_attempts

    # ---------------------------------------------------------- inventory agent
    def get_inventory_summary(self, state: SessionState) -> InventorySnapshot:
        state.inventory = build_snapshot(self.db, state.request.request_date)
        return InventorySnapshot(ok=True, items=state.inventory,
                                 summary=f"{len(state.inventory)} catalog items")

    def evaluate_inventory(self, state: SessionState) -> InventoryReview:
        review = review_stock(self.db, state.parsed.lines, state.request.request_date)
        state.reviews.append(review)
        return review

    # -------------------------------------------------------------- quote agent
    def parse_quote_request(self, state: SessionState) -> ParseResult:
        prices = {item.item_name: item.unit_price_cents for item in state.inventory}
        outcome = parse_request(self.llm, state.request, prices, self.parse_attempts)
        for error in outcome.errors:
            state.events.append(f"parser: answer rejected, {error}; asked again with the error")
        if outcome.parsed is None:
            return ParseResult(ok=False, attempts=outcome.attempts, errors=outcome.errors,
                               summary="no valid parse")
        mood_attempts = 0
        if not outcome.parsed.unmatched:  # mood only shapes the quote text
            mood = classify_mood(self.llm, state.request, self.db.past_requests())
            outcome.parsed.mood = mood.label
            mood_attempts = mood.attempts
            for label in mood.rejected:
                state.events.append(f"mood classifier: label '{label}' is not in the list; asked again")
            if mood.used_default:
                state.events.append(f"mood classifier: no valid label, using '{mood.label}'")
        state.parsed = outcome.parsed
        return ParseResult(ok=True, parsed=outcome.parsed, attempts=outcome.attempts,
                           errors=outcome.errors, mood_attempts=mood_attempts,
                           summary=f"{len(outcome.parsed.lines)} lines")

    def generate_quote(self, state: SessionState) -> QuoteResult:
        quote = build_quote(self.db, self.llm, state.request, state.parsed)
        for label in quote.rejected_discount_labels:
            state.events.append(f"discount classifier: label '{label}' is not in the list; asked again")
        for problem in quote.rejected_drafts:
            state.events.append(f"quote writer: draft rejected, {problem}")
        if quote.used_template:
            state.events.append("quote writer: no draft passed, sent the plain template quote")
        state.quote = quote
        return QuoteResult(ok=True, quote=quote, summary=format_money(quote.final_total_cents))

    # -------------------------------------------------------------- order agent
    def purchase_stock(self, state: SessionState) -> RestockResult:
        day = state.request.request_date
        plan = plan_restock(state.parsed.lines, state.inventory, self.supplier,
                            self.db.cash_balance_cents(day), day, state.parsed.delivery_date)
        if not plan.feasible:
            reasons = []
            if not plan.can_deliver:
                reasons.append(f"supplier delivers {plan.total_quantity} units on "
                               f"{plan.supplier_delivery_date}, needed by {plan.needed_by}")
            if not plan.can_afford:
                reasons.append(f"restock costs {format_money(plan.cost_cents)}, "
                               f"cash is {format_money(plan.cash_cents)}")
            result = RestockResult(ok=False, plan=plan, summary="; ".join(reasons))
        else:
            ids = self.db.record_purchases(
                ((l.item_name, l.quantity, l.unit_price_cents) for l in plan.lines), day,
                request_id=state.request.request_id)
            result = RestockResult(ok=True, plan=plan, entry_ids=ids,
                                   summary=f"bought {plan.total_quantity} units for "
                                           f"{format_money(plan.cost_cents)}")
        state.restock = result
        return result

    def record_sale(self, state: SessionState) -> SaleResult:
        """Book every line at its catalog price (as the original did; see README)."""
        lines = [(l.item_name, l.quantity, l.unit_price_cents) for l in state.parsed.lines]
        try:
            ids = self.db.record_sales(lines, state.request.request_date,
                                       request_id=state.request.request_id,
                                       allow_backorder=self.allow_backorder)
        except InsufficientStockError as exc:
            result = SaleResult(ok=False, summary=str(exc))
        else:
            amount = sum(q * p for _, q, p in lines)
            result = SaleResult(ok=True, entry_ids=ids, amount_cents=amount,
                                summary=f"sold {len(lines)} lines for {format_money(amount)}")
        state.sale = result
        return result

    # ---------------------------------------------------------------- wiring
    TOOL_SPECS = {
        "inventory": [
            ("get_inventory_summary", "Return every catalog item with units on hand and its minimum stock level."),
            ("evaluate_inventory", "Check whether current stock covers each line of the parsed request."),
        ],
        "quote": [
            ("parse_quote_request", "Read the customer's request into catalog items, quantities, delivery date and mood."),
            ("generate_quote", "Price the parsed request, choose a discount and write the customer quote."),
        ],
        "order": [
            ("purchase_stock", "Buy the stock needed for this request if cash and supplier delivery dates allow."),
            ("record_sale", "Record the sale of every requested line."),
        ],
    }

    def tools_for(self, agent_name: str) -> list[Tool]:
        return [Tool(name, description, getattr(self, name))
                for name, description in self.TOOL_SPECS[agent_name]]
