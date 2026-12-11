"""Inventory snapshot, stock checks and restock planning.

This is the deterministic half of the inventory and order agents. Given a
parsed request it answers three questions with plain arithmetic:
  1. What is on hand today? (snapshot)
  2. Does stock cover every line? (review)
  3. If not, what must be bought so that stock stays at or above each item's
     minimum level after the sale, can the supplier deliver it in time, and
     is there cash to pay for it? (restock plan)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Sequence

from .db import Database
from .models import InventoryItem, InventoryReview, OrderLine, RestockLine, RestockPlan, StockCheck


@dataclass(frozen=True)
class SupplierTerms:
    """Supplier lead times by order size.

    lead_time_tiers holds (max_units, days) pairs in ascending order of
    max_units. Orders larger than the last tier take max_lead_time_days.
    """

    lead_time_tiers: tuple[tuple[int, int], ...]
    max_lead_time_days: int

    def __post_init__(self) -> None:
        limits = [limit for limit, _ in self.lead_time_tiers]
        if limits != sorted(limits) or len(set(limits)) != len(limits):
            raise ValueError("lead_time_tiers must be in strictly ascending order of max_units")

    def lead_time_days(self, units: int) -> int:
        for max_units, days in self.lead_time_tiers:
            if units <= max_units:
                return days
        return self.max_lead_time_days

    def delivery_date(self, order_date: date, units: int) -> date:
        return order_date + timedelta(days=self.lead_time_days(units))


def build_snapshot(db: Database, as_of: date) -> list[InventoryItem]:
    """Every catalog item with units on hand (never below zero) and its minimum level."""
    levels = db.stock_levels(as_of)
    return [
        InventoryItem(
            item_name=item.item_name,
            unit_price_cents=item.unit_price_cents,
            current_stock=max(0, levels.get(item.item_name, 0)),
            min_stock_level=item.min_stock_level if item.stocked else 0,
        )
        for item in db.catalog()
    ]


def review_stock(db: Database, lines: Iterable[OrderLine], as_of: date) -> InventoryReview:
    checks = [StockCheck(item_name=line.item_name, requested=line.quantity,
                         in_stock=db.stock_level(line.item_name, as_of)) for line in lines]
    ok = all(check.sufficient for check in checks)
    summary = "; ".join(
        f"{'ok' if c.sufficient else 'short'}: {c.item_name} requested {c.requested}, in stock {c.in_stock}"
        for c in checks)
    return InventoryReview(ok=ok, summary=summary, checks=checks)


def plan_restock(lines: Sequence[OrderLine], snapshot: Sequence[InventoryItem],
                 supplier: SupplierTerms, cash_cents: int, order_date: date,
                 needed_by: date) -> RestockPlan:
    """Units to buy per line: requested + minimum level - on hand, never negative."""
    by_name = {item.item_name: item for item in snapshot}
    restock_lines = []
    for line in lines:
        item = by_name[line.item_name]
        quantity = max(0, line.quantity + item.min_stock_level - item.current_stock)
        restock_lines.append(RestockLine(item_name=line.item_name, quantity=quantity,
                                         unit_price_cents=item.unit_price_cents))
    total_units = sum(l.quantity for l in restock_lines)
    return RestockPlan(
        lines=restock_lines,
        total_quantity=total_units,
        cost_cents=sum(l.quantity * l.unit_price_cents for l in restock_lines),
        order_date=order_date,
        supplier_delivery_date=supplier.delivery_date(order_date, total_units),
        needed_by=needed_by,
        cash_cents=cash_cents,
    )
