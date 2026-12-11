"""Deterministic orchestrator.

The control flow is ordinary Python, not a model decision:

  1. inventory agent  -> snapshot of every catalog item
  2. quote agent      -> parse the request (validated), then classify mood
       a line we do not sell             -> decline (not sold)
  3. inventory agent  -> does stock cover every line?
  4. if not: order agent buys stock (minimum levels, cash, supplier date),
     then the inventory agent checks again
       purchase refused or still short   -> decline (delivery date or cash)
  5. in parallel: quote agent writes the quote, order agent records the sale

guards=True (the default) turns on the tool-choice check and the stock check
on sales. guards=False is legacy mode: the original behaviour, kept so the
original run can be reproduced exactly.
"""
from __future__ import annotations

import asyncio
from typing import Iterable

from .agents import Toolbox, ToolRoutingError, WorkerAgent
from .db import Database
from .inventory import SupplierTerms
from .llm import LLMBackend
from .models import (CUSTOMER_MESSAGES, CustomerRequest, DeclineReason, InventoryReview, Outcome,
                     RestockResult, SessionState, Status, StepResult)

INVENTORY, QUOTE, ORDER = "inventory", "quote", "order"


class Orchestrator:
    def __init__(self, db: Database, llm: LLMBackend, supplier: SupplierTerms, *,
                 guards: bool = True) -> None:
        self.db = db
        self.guards = guards
        self.toolbox = Toolbox(db, llm, supplier, allow_backorder=not guards)
        self.inventory_agent = WorkerAgent(INVENTORY, self.toolbox.tools_for(INVENTORY), llm,
                                           check_choice=guards)
        self.quote_agent = WorkerAgent(QUOTE, self.toolbox.tools_for(QUOTE), llm, check_choice=guards)
        self.order_agent = WorkerAgent(ORDER, self.toolbox.tools_for(ORDER), llm, check_choice=guards)

    # ----------------------------------------------------------------- public
    def run(self, requests: Iterable[CustomerRequest]) -> list[Outcome]:
        """Handle requests one at a time in date order (ties keep their input order)."""
        return asyncio.run(self.run_async(requests))

    async def run_async(self, requests: Iterable[CustomerRequest]) -> list[Outcome]:
        outcomes = []
        for request in sorted(requests, key=lambda r: r.request_date):
            outcomes.append(await self.handle(request))
        return outcomes

    async def handle(self, request: CustomerRequest) -> Outcome:
        state = SessionState(request=request)
        try:
            return await self._handle(state)
        except ToolRoutingError as exc:
            return self._decline(state, DeclineReason.PROCESSING_ERROR, str(exc))

    # ---------------------------------------------------------------- private
    async def _handle(self, state: SessionState) -> Outcome:
        self.inventory_agent.run("Get inventory.", "get_inventory_summary", state)

        parse = self.quote_agent.run("Get quote details.", "parse_quote_request", state)
        if not parse.ok:
            return self._decline(state, DeclineReason.UNREADABLE_REQUEST,
                                 f"no valid parse in {self.toolbox.parse_attempts} attempts")
        if state.parsed.unmatched:
            missing = ", ".join(f"{l.requested_as} ({l.quantity})" for l in state.parsed.unmatched)
            return self._decline(state, DeclineReason.NOT_SOLD, f"not in the catalog: {missing}")

        review = self.inventory_agent.run("Evaluate inventory.", "evaluate_inventory", state)
        if not review.ok:
            restock = self.order_agent.run("Perform stock order.", "purchase_stock", state)
            recheck = self.inventory_agent.run("Evaluate inventory.", "evaluate_inventory", state)
            if not (restock.ok and recheck.ok):
                return self._decline_after_restock(state, restock, recheck)

        # Both tool choices are checked before either side effect starts.
        quote_tool = self.quote_agent.plan("Get quote response.", "generate_quote", state)
        sale_tool = self.order_agent.plan("Perform sales order.", "record_sale", state)
        _, sale_result = await asyncio.gather(
            asyncio.to_thread(self.quote_agent.execute, quote_tool, state),
            asyncio.to_thread(self.order_agent.execute, sale_tool, state),
        )
        if not sale_result.ok:
            return self._decline(state, DeclineReason.PROCESSING_ERROR,
                                 f"sale failed: {sale_result.summary}")
        if state.quote is None:  # legacy mode only: the quote step ran the wrong tool
            return self._decline(state, DeclineReason.PROCESSING_ERROR, "no quote was written")
        return self._finish(state, Status.QUOTED, None, state.quote.text)

    def _decline_after_restock(self, state: SessionState, restock: StepResult,
                               recheck: StepResult) -> Outcome:
        plan = restock.plan if isinstance(restock, RestockResult) else None
        if not restock.ok:
            cash_only = plan is not None and plan.can_deliver and not plan.can_afford
            reason = DeclineReason.INSUFFICIENT_CASH if cash_only else DeclineReason.DELIVERY_DATE
            return self._decline(state, reason, f"restock refused: {restock.summary}")
        short = (", ".join(f"{c.item_name} (need {c.requested}, have {c.in_stock})"
                           for c in recheck.checks if not c.sufficient)
                 if isinstance(recheck, InventoryReview) else recheck.summary)
        return self._decline(state, DeclineReason.DELIVERY_DATE,
                             f"still short after the order step: {short}")

    def _decline(self, state: SessionState, reason: DeclineReason, detail: str) -> Outcome:
        state.events.append(f"declined ({reason.value.replace('_', ' ')}): {detail}")
        return self._finish(state, Status.DECLINED, reason, CUSTOMER_MESSAGES[reason])

    def _finish(self, state: SessionState, status: Status, reason: DeclineReason | None,
                message: str) -> Outcome:
        snap = self.db.snapshot(state.request.request_date)
        return Outcome(request_id=state.request.request_id, request_date=state.request.request_date,
                       status=status, reason=reason, message=message,
                       quote=state.quote if status is Status.QUOTED else None,
                       cash_cents=snap.cash_cents, inventory_value_cents=snap.inventory_value_cents,
                       state=state)
