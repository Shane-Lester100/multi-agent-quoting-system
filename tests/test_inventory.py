"""Restocking within minimum stock levels, cash and supplier delivery dates."""
from datetime import date

import pytest

from helpers import line, small_db
from quoting.inventory import SupplierTerms, build_snapshot, plan_restock, review_stock

SUPPLIER = SupplierTerms(((200, 1), (2000, 3), (10000, 6)), 10)
MONDAY = date(2026, 3, 2)


@pytest.mark.parametrize("units, days", [(1, 1), (200, 1), (201, 3), (2000, 3), (2001, 6), (10001, 10)])
def test_lead_time_grows_with_order_size(units, days):
    assert SUPPLIER.lead_time_days(units) == days
    assert (SUPPLIER.delivery_date(MONDAY, units) - MONDAY).days == days


def test_lead_time_tiers_must_ascend():
    with pytest.raises(ValueError):
        SupplierTerms(((2000, 3), (200, 1)), 10)


def test_snapshot_lists_every_catalog_item_and_never_shows_negative_stock():
    db = small_db()
    db.record_sales([("Cardstock", 300, 20)], "2026-02-01", allow_backorder=True)
    snap = {i.item_name: i for i in build_snapshot(db, date(2026, 2, 1))}
    assert set(snap) == {"Copy paper", "Cardstock", "Paper cups"}
    assert snap["Cardstock"].current_stock == 0          # -100 in the ledger
    assert snap["Paper cups"].min_stock_level == 0       # bought to order
    assert snap["Copy paper"].min_stock_level == 100


def test_review_flags_each_short_line():
    db = small_db()
    review = review_stock(db, [line("Copy paper", 900, 6), line("Cardstock", 250, 20)], date(2026, 2, 1))
    assert not review.ok
    assert [(c.item_name, c.sufficient) for c in review.checks] == [("Copy paper", True), ("Cardstock", False)]


def test_restock_keeps_stock_at_or_above_the_minimum_after_the_sale():
    db = small_db()
    snapshot = build_snapshot(db, date(2026, 2, 1))
    lines = [line("Copy paper", 950, 6), line("Cardstock", 100, 20), line("Paper cups", 300, 9)]
    plan = plan_restock(lines, snapshot, SUPPLIER, cash_cents=100_000, order_date=date(2026, 2, 1),
                        needed_by=date(2026, 2, 10))
    # requested + minimum - on hand, never below zero
    assert [(l.item_name, l.quantity) for l in plan.lines] == [
        ("Copy paper", 950 + 100 - 1000), ("Cardstock", 0), ("Paper cups", 300)]
    assert plan.total_quantity == 350
    assert plan.cost_cents == 50 * 6 + 300 * 9
    assert plan.supplier_delivery_date == date(2026, 2, 4)  # 350 units: 3 days
    assert plan.feasible


def test_restock_is_refused_when_the_supplier_is_too_slow():
    db = small_db()
    plan = plan_restock([line("Paper cups", 300, 9)], build_snapshot(db, date(2026, 2, 1)), SUPPLIER,
                        cash_cents=100_000, order_date=date(2026, 2, 1), needed_by=date(2026, 2, 3))
    assert plan.supplier_delivery_date == date(2026, 2, 4)
    assert not plan.can_deliver and plan.can_afford and not plan.feasible


def test_restock_is_refused_when_cash_is_short():
    db = small_db()
    plan = plan_restock([line("Paper cups", 300, 9)], build_snapshot(db, date(2026, 2, 1)), SUPPLIER,
                        cash_cents=2_000, order_date=date(2026, 2, 1), needed_by=date(2026, 2, 10))
    assert plan.cost_cents == 2_700
    assert plan.can_deliver and not plan.can_afford and not plan.feasible
