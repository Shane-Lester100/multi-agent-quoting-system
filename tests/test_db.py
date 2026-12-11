"""The ledger: cash, stock and inventory value are computed from entries, never stored."""
import pytest

from helpers import small_db
from quoting.db import InsufficientStockError, UnknownItemError


def test_demo_opening_position(demo):
    db, business = demo
    snap = db.snapshot(business.opening_date)
    assert snap.cash_cents == 903_750            # $10,000.00 capital less $962.50 opening stock
    assert snap.inventory_value_cents == 96_250
    assert snap.total_assets_cents == business.opening_capital_cents == 1_000_000


def test_stock_is_computed_as_of_a_date(demo):
    db, _ = demo
    assert db.stock_level("Letter copy paper", "2026-03-01") == 0     # before opening day
    assert db.stock_level("Letter copy paper", "2026-03-02") == 4000
    db.record_sales([("Letter copy paper", 500, 3)], "2026-03-05", request_id="R")
    assert db.stock_level("Letter copy paper", "2026-03-04") == 4000
    assert db.stock_level("Letter copy paper", "2026-03-05") == 3500
    assert db.stock_levels("2026-03-05")["Letter copy paper"] == 3500


def test_purchases_move_cash_into_stock_and_skip_zero_lines():
    db = small_db()
    ids = db.record_purchases([("Copy paper", 400, 6), ("Cardstock", 0, 20)], "2026-02-01", request_id="R")
    assert len(ids) == 1
    snap = db.snapshot("2026-02-01")
    assert db.stock_level("Copy paper", "2026-02-01") == 1400
    assert snap.cash_cents == 100_000 - 6_000 - 4_000 - 2_400   # capital, opening stock, purchase
    assert snap.total_assets_cents == 100_000                    # bought at cost, so assets are unchanged


def test_sale_that_stock_does_not_cover_is_refused_and_nothing_is_written():
    db = small_db()
    before = db.ledger()
    with pytest.raises(InsufficientStockError, match="Cardstock: need 300, have 200"):
        db.record_sales([("Copy paper", 10, 6), ("Cardstock", 300, 20)], "2026-02-01", request_id="R")
    assert db.ledger() == before


def test_repeated_lines_are_checked_against_stock_together():
    db = small_db()
    with pytest.raises(InsufficientStockError):
        db.record_sales([("Cardstock", 150, 20), ("Cardstock", 150, 20)], "2026-02-01")


def test_backorder_sale_takes_stock_below_zero_in_legacy_mode():
    db = small_db()
    db.record_sales([("Cardstock", 300, 20)], "2026-02-01", allow_backorder=True)
    assert db.stock_level("Cardstock", "2026-02-01") == -100


def test_selling_unstocked_goods_on_backorder_creates_assets_from_nothing():
    """The mechanism behind the original run's request 17: cash rises, inventory value does not fall."""
    db = small_db()
    before = db.snapshot("2026-02-01")
    db.record_sales([("Paper cups", 1000, 9)], "2026-02-01", allow_backorder=True)
    after = db.snapshot("2026-02-01")
    assert after.cash_cents - before.cash_cents == 9_000
    assert after.inventory_value_cents == before.inventory_value_cents  # cups are bought to order, not valued
    assert after.total_assets_cents - before.total_assets_cents == 9_000


def test_unknown_items_are_rejected():
    db = small_db()
    with pytest.raises(UnknownItemError):
        db.record_purchases([("Glitter", 1, 100)], "2026-02-01")
    with pytest.raises(UnknownItemError):
        db.record_sales([("Glitter", 1, 100)], "2026-02-01", allow_backorder=True)


def test_ledger_can_be_filtered_by_request():
    db = small_db()
    db.record_purchases([("Paper cups", 10, 9)], "2026-02-01", request_id="R-9")
    entries = db.ledger("R-9")
    assert [(e.kind, e.item_name, e.quantity, e.amount_cents) for e in entries] == [
        ("purchase", "Paper cups", 10, 90)]


def test_quote_search_matches_every_term_in_request_or_quote_text(demo):
    db, _ = demo
    hits = db.search_quotes(["discount"], limit=25)
    assert [q.request_id for q in hits] == ["H-01", "H-03", "H-05", "H-06", "H-10"]
    assert [q.request_id for q in db.search_quotes(["discount", "wedding"])] == ["H-10"]
    assert len(db.search_quotes(["discount"], limit=2)) == 2
    assert db.search_quotes(["DISCOUNT"], limit=1)[0].request_id == "H-01"  # case-insensitive
