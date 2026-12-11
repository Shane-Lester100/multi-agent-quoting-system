"""End to end: the deterministic orchestrator driving the three agents."""
import json
import threading
from datetime import date

import pytest

from helpers import DATA, REPLAY_FILE, small_db
from quoting import (DeclineReason, InsufficientStockError, Orchestrator, ReplayLLM, Status,
                     SupplierTerms, load_requests)
from quoting.models import CustomerRequest

SUPPLIER = SupplierTerms(((200, 1), (2000, 3)), 6)
DAY = date(2026, 2, 2)

EXPECTED_DEMO = {  # request: (status, reason, base cents, final cents)
    "REQ-001": (Status.QUOTED, None, 4800, 4320),
    "REQ-002": (Status.QUOTED, None, 10250, 10000),
    "REQ-003": (Status.DECLINED, DeclineReason.NOT_SOLD, None, None),
    "REQ-004": (Status.DECLINED, DeclineReason.DELIVERY_DATE, None, None),
    "REQ-005": (Status.QUOTED, None, 5700, 5350),
    "REQ-006": (Status.QUOTED, None, 17500, 17500),
    "REQ-007": (Status.DECLINED, DeclineReason.DELIVERY_DATE, None, None),
    "REQ-008": (Status.DECLINED, DeclineReason.NOT_SOLD, None, None),
}


def run_demo_data(guards: bool):
    from quoting import Database, seed_database
    db = Database()
    business = seed_database(db, DATA)
    llm = ReplayLLM.from_file(REPLAY_FILE)
    outcomes = Orchestrator(db, llm, business.supplier, guards=guards).run(load_requests(DATA / "requests.csv"))
    return db, llm, {o.request_id: o for o in outcomes}


def test_demo_with_guards_on():
    db, llm, outcomes = run_demo_data(guards=True)
    for rid, (status, reason, base, final) in EXPECTED_DEMO.items():
        o = outcomes[rid]
        assert (o.status, o.reason) == (status, reason), rid
        if status is Status.QUOTED:
            assert (o.quote.base_total_cents, o.quote.final_total_cents) == (base, final), rid
    closing = db.snapshot(date(2026, 3, 12))
    assert (closing.cash_cents, closing.inventory_value_cents) == (931_550, 68_450)
    assert closing.total_assets_cents == 1_000_000      # sales are booked at cost: no margin
    assert llm.unused() == {}                            # every recorded answer was needed


def test_declined_requests_never_book_a_sale_with_guards_on():
    db, _, outcomes = run_demo_data(guards=True)
    for rid, o in outcomes.items():
        sales = [e for e in db.ledger(rid) if e.kind == "sale"]
        assert bool(sales) == (o.status is Status.QUOTED), rid


def test_guard_turns_the_wrong_tool_into_a_retry_and_buys_stock_first():
    db, _, outcomes = run_demo_data(guards=True)
    o = outcomes["REQ-005"]
    stock_step = next(t for t in o.state.tool_calls if t.expected_tool == "purchase_stock")
    assert stock_step.choices == ["record_sale", "purchase_stock"]
    assert [(e.kind, e.item_name, e.quantity) for e in db.ledger("REQ-005")] == [
        ("purchase", "Washi tape", 20), ("sale", "Colored cardstock", 250), ("sale", "Washi tape", 20)]


def test_legacy_mode_reproduces_the_phantom_sale():
    db, llm, outcomes = run_demo_data(guards=False)
    o = outcomes["REQ-005"]
    assert (o.status, o.reason) == (Status.DECLINED, DeclineReason.DELIVERY_DATE)
    sales = [e for e in db.ledger("REQ-005") if e.kind == "sale"]
    assert sum(e.amount_cents for e in sales) == 5_700   # booked although the customer was turned away
    assert db.stock_level("Washi tape", "2026-03-09") == -20
    closing = db.snapshot(date(2026, 3, 12))
    assert (closing.cash_cents, closing.inventory_value_cents) == (933_750, 68_450)
    assert closing.total_assets_cents == 1_002_200       # $22.00 of assets from nothing
    assert sum(len(v) for v in llm.unused().values()) == 5  # retries and the skipped quote step


def test_requests_run_in_date_order():
    from quoting import Database, seed_database
    db = Database()
    business = seed_database(db, DATA)
    requests = list(reversed(load_requests(DATA / "requests.csv")))
    outcomes = Orchestrator(db, ReplayLLM.from_file(REPLAY_FILE), business.supplier).run(requests)
    assert [o.request_id for o in outcomes] == sorted(EXPECTED_DEMO)


def test_not_sold_stops_before_the_mood_and_inventory_steps():
    _, llm, _ = run_demo_data(guards=True)
    assert [c.task for c in llm.calls if c.request_id == "REQ-003"] == [
        "route:inventory", "route:quote", "parse_request"]


# ------------------------------------------------------------- small scenarios
def cups_request(quantity: int = 300) -> CustomerRequest:
    return CustomerRequest(request_id="T-1", request_date=DAY, job="caterer",
                           text=f"Please send {quantity} paper cups by February 12, 2026.")


def parse_answer(name: str = "Paper cups", quantity: int = 300) -> str:
    return json.dumps({"item_list": [{"original_item_name": name.lower(), "inventory_item_name": name,
                                      "quantity": quantity}], "delivery_date": "2026-02-12"})


def test_restock_beyond_cash_is_declined_without_writing_anything():
    db = small_db(cash_cents=11_000)                    # $10.00 left after the opening stock
    llm = ReplayLLM({"T-1": {
        "route:inventory": ["get_inventory_summary", "evaluate_inventory", "evaluate_inventory"],
        "route:quote": ["parse_quote_request"], "parse_request": [parse_answer()],
        "classify_mood": ["happy"], "route:order": ["purchase_stock"]}})
    [o] = Orchestrator(db, llm, SUPPLIER).run([cups_request()])
    assert (o.status, o.reason) == (Status.DECLINED, DeclineReason.INSUFFICIENT_CASH)
    assert "restock costs $27.00, cash is $10.00" in o.state.events[-1]
    assert db.ledger("T-1") == [] and llm.unused() == {}


def test_unreadable_request_is_declined_after_six_parse_attempts():
    db = small_db()
    llm = ReplayLLM({"T-1": {"route:inventory": ["get_inventory_summary"],
                             "route:quote": ["parse_quote_request"], "parse_request": ["no idea"] * 6}})
    [o] = Orchestrator(db, llm, SUPPLIER).run([cups_request()])
    assert (o.status, o.reason) == (Status.DECLINED, DeclineReason.UNREADABLE_REQUEST)
    assert sum("parser: answer rejected" in e for e in o.state.events) == 6
    assert db.ledger("T-1") == [] and llm.unused() == {}


def test_routing_failure_is_declined_and_nothing_runs():
    db = small_db()
    llm = ReplayLLM({"T-1": {"route:inventory": ["evaluate_inventory"] * 3}})
    [o] = Orchestrator(db, llm, SUPPLIER).run([cups_request()])
    assert (o.status, o.reason) == (Status.DECLINED, DeclineReason.PROCESSING_ERROR)
    assert o.state.inventory == [] and db.ledger("T-1") == []


def paper_request() -> CustomerRequest:
    return CustomerRequest(request_id="T-1", request_date=DAY, job="teacher",
                           text="Please send 100 sheets of copy paper by February 12, 2026.")


IN_STOCK_ANSWERS = {"T-1": {
    "route:inventory": ["get_inventory_summary", "evaluate_inventory"],
    "route:quote": ["parse_quote_request", "generate_quote"], "route:order": ["record_sale"],
    "parse_request": [parse_answer("Copy paper", 100)], "classify_mood": ["happy"],
    "write_quote": ["100 sheets of copy paper come to $6.00. Your total is $6.00."]}}


def test_quote_and_sale_run_in_parallel():
    """Each side waits at a barrier for the other; run one after the other, this would time out."""
    barrier = threading.Barrier(2, timeout=10)
    db = small_db()
    record_sales = db.record_sales

    def sale_waits_for_quote(*args, **kwargs):
        barrier.wait()
        return record_sales(*args, **kwargs)

    class QuoteWaitsForSale(ReplayLLM):
        def generate(self, prompt, *, task, request_id):
            if task == "write_quote":
                barrier.wait()
            return super().generate(prompt, task=task, request_id=request_id)

    db.record_sales = sale_waits_for_quote
    llm = QuoteWaitsForSale(IN_STOCK_ANSWERS)
    [o] = Orchestrator(db, llm, SUPPLIER).run([paper_request()])
    assert o.status is Status.QUOTED and o.quote.final_total_cents == 600
    assert [e.kind for e in db.ledger("T-1")] == ["sale"]


def test_failed_sale_means_no_quote_goes_out():
    db = small_db()

    def refuse(*args, **kwargs):
        raise InsufficientStockError("sale refused, stock too low")

    db.record_sales = refuse
    [o] = Orchestrator(db, ReplayLLM(IN_STOCK_ANSWERS), SUPPLIER).run([paper_request()])
    assert (o.status, o.reason) == (Status.DECLINED, DeclineReason.PROCESSING_ERROR)
    assert o.quote is None and "Sorry" in o.message


@pytest.mark.parametrize("guards", [True, False])
def test_guards_flag_reaches_every_agent_and_the_toolbox(guards):
    orch = Orchestrator(small_db(), ReplayLLM(IN_STOCK_ANSWERS), SUPPLIER, guards=guards)
    agents = (orch.inventory_agent, orch.quote_agent, orch.order_agent)
    assert all(a.check_choice is guards for a in agents)
    assert orch.toolbox.allow_backorder is (not guards)
