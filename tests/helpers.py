"""Small builders shared by the tests."""
from __future__ import annotations

from datetime import date
from pathlib import Path

from quoting import Database, ReplayLLM
from quoting.models import CatalogItem, CustomerRequest, OrderLine, PastQuote, PastRequest

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
REPLAY_FILE = DATA / "replay" / "demo_responses.json"


def request(text: str = "Please send 100 sheets of white cardstock by March 10, 2026.",
            request_id: str = "T-1", day: date = date(2026, 3, 3), **extra) -> CustomerRequest:
    return CustomerRequest(request_id=request_id, request_date=day, text=text, **extra)


def line(item_name: str | None, quantity: int, unit_price_cents: int | None) -> OrderLine:
    return OrderLine(requested_as=(item_name or "something we do not sell").lower(),
                     item_name=item_name, quantity=quantity, unit_price_cents=unit_price_cents)


def replay(request_id: str = "T-1", **tasks: list[str]) -> ReplayLLM:
    """A ReplayLLM for one request; keyword names are task names (use route_x for route:x)."""
    return ReplayLLM({request_id: {name.replace("route_", "route:"): answers
                                   for name, answers in tasks.items()}})


def small_db(cash_cents: int = 100_000, stock: dict[str, int] | None = None) -> Database:
    """Three items: two stocked, one bought to order, with a small quote history."""
    db = Database()
    db.add_catalog_items([
        CatalogItem(item_name="Copy paper", category="paper", unit_price_cents=6, stocked=True,
                    min_stock_level=100),
        CatalogItem(item_name="Cardstock", category="card", unit_price_cents=20, stocked=True,
                    min_stock_level=50),
        CatalogItem(item_name="Paper cups", category="party", unit_price_cents=9, stocked=False),
    ])
    db.record_capital(cash_cents, "2026-01-01")
    stock = {"Copy paper": 1000, "Cardstock": 200} if stock is None else stock
    db.record_purchases([(name, qty, {"Copy paper": 6, "Cardstock": 20}[name])
                         for name, qty in stock.items()], "2026-01-01", request_id="opening-stock")
    db.add_history(
        [PastRequest(request_id="P1", mood="happy", request_text="School order, thank you!"),
         PastRequest(request_id="P2", mood="happy", request_text="Lovely service last time."),
         PastRequest(request_id="P3", mood="stressed", request_text="Need it by Monday, urgent."),
         PastRequest(request_id="P4", mood="stressed", request_text="Running late, please hurry."),
         PastRequest(request_id="P5", mood="calm", request_text="No rush on this one.")],
        [("P1", 4500, "500 sheets of copy paper and 100 cardstock come to $50.00. "
                      "With a 10% discount, your total is $45.00."),
         ("P2", 2400, "400 sheets of copy paper come to $24.00."),
         ("P3", 9000, "We applied a discount by rounding $93.50 down to $90.00."),
         ("P4", 1800, "300 sheets of copy paper, $18.00, delivered Monday."),
         ("P5", 30000, "A large order: $300.00, no discount this time.")])
    return db


def past_quote(quote_id: int, total_cents: int, text: str = "quote") -> PastQuote:
    return PastQuote(quote_id=quote_id, request_id=f"P{quote_id}", total_cents=total_cents,
                     quote_text=text)
