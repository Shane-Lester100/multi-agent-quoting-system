"""The synthetic data in data/ is internally consistent."""
from helpers import DATA
from quoting.llm import TASK_DISCOUNT, TASK_MOOD, TASK_PARSE, TASK_QUOTE, route_task
from quoting.loaders import load_business, load_catalog, load_history, load_requests
from quoting.pricing import format_money


def test_catalog_has_stocked_and_bought_to_order_items():
    catalog = load_catalog(DATA / "catalog.csv")
    stocked = [item for item, _ in catalog if item.stocked]
    assert len(catalog) == 20 and len(stocked) == 10
    assert all(opening == 0 for item, opening in catalog if not item.stocked)
    assert len({item.item_name for item, _ in catalog}) == 20


def test_business_settings():
    business = load_business(DATA / "business.json")
    assert business.opening_capital_cents == 1_000_000
    assert [business.supplier.lead_time_days(n) for n in (200, 2000, 10000, 10001)] == [1, 3, 6, 10]


def test_every_past_quote_states_its_own_total():
    requests, quotes = load_history(DATA / "quote_history.csv")
    assert len(requests) == len(quotes) == 12
    for request_id, total_cents, text in quotes:
        assert format_money(total_cents) in text, request_id


def test_recorded_answers_belong_to_known_requests_and_tasks(demo_responses):
    request_ids = {r.request_id for r in load_requests(DATA / "requests.csv")}
    tasks = {TASK_PARSE, TASK_MOOD, TASK_DISCOUNT, TASK_QUOTE} | {route_task(a) for a in ("inventory", "quote", "order")}
    assert set(demo_responses) == request_ids
    for answers in demo_responses.values():
        assert set(answers) <= tasks
