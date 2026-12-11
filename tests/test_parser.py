"""The request parser: schema check, catalog check, date check, and retries with the error fed back."""
import json
from datetime import date

import pytest

from helpers import replay, request
from quoting.parser import DEFAULT_MAX_ATTEMPTS, parse_request

PRICES = {"White cardstock": 12, "Construction paper": 6, "Paper cups": 6}
REQ = request("I need 300 sheets of white cardstock and 200 sheets of construction paper by March 10, 2026.")


def answer(*items, delivery="2026-03-10", **extra) -> str:
    body = {"item_list": [{"original_item_name": o, "inventory_item_name": n, "quantity": q}
                          for o, n, q in items], "delivery_date": delivery, **extra}
    return json.dumps(body)


GOOD = answer(("white cardstock", "White cardstock", 300), ("construction paper", "Construction paper", 200))


def test_valid_answer_is_accepted_first_time():
    llm = replay(parse_request=[GOOD])
    outcome = parse_request(llm, REQ, PRICES)
    assert outcome.attempts == 1 and outcome.errors == []
    parsed = outcome.parsed
    assert [(l.item_name, l.quantity, l.unit_price_cents) for l in parsed.lines] == [
        ("White cardstock", 300, 12), ("Construction paper", 200, 6)]
    assert parsed.delivery_date == date(2026, 3, 10)
    assert parsed.unmatched == []


def test_prompt_lists_the_catalog_and_the_request():
    llm = replay(parse_request=[GOOD])
    parse_request(llm, REQ, PRICES)
    prompt = llm.calls[0].prompt
    assert "White cardstock, Construction paper, Paper cups" in prompt
    assert "received 2026-03-03" in prompt and "300 sheets of white cardstock" in prompt


@pytest.mark.parametrize("bad, feedback", [
    ("Sure! Here is the JSON: {}", "not valid JSON"),
    (answer(("white cardstock", "Cardstock", 300)), 'not in the catalog'),
    (answer(("white cardstock", "White cardstock", 300), delivery="2026-03-01"), "impossible delivery date"),
    ('{"item_list": [{"original_item_name": "white cardstock", "quantity": 300}], "delivery_date": "2026-03-10"}',
     "not valid JSON"),                                                     # inventory_item_name missing
    (answer(("white cardstock", "White cardstock", 300), notes="rush"), "not valid JSON"),  # extra key
    (answer(("white cardstock", "White cardstock", 0)), "not valid JSON"),  # zero quantity
    (answer(), "not valid JSON"),                                           # no items
])
def test_invalid_answer_is_retried_with_the_error_in_the_prompt(bad, feedback):
    llm = replay(parse_request=[bad, GOOD])
    outcome = parse_request(llm, REQ, PRICES)
    assert outcome.attempts == 2 and len(outcome.errors) == 1
    assert outcome.parsed is not None
    first, second = llm.calls
    assert feedback in second.prompt and feedback not in first.prompt
    assert second.prompt.startswith(first.prompt)


def test_catalog_error_names_the_bad_item():
    llm = replay(parse_request=[answer(("white cardstock", "Cardstock", 300)), GOOD])
    outcome = parse_request(llm, REQ, PRICES)
    assert outcome.errors == ['"Cardstock" (for "white cardstock") is not in the catalog']
    assert '"Cardstock" (for "white cardstock") is not in the catalog' in llm.calls[1].prompt


def test_only_the_latest_error_is_fed_back():
    bad_name = answer(("white cardstock", "Cardstock", 300))
    llm = replay(parse_request=["not json", bad_name, GOOD])
    parse_request(llm, REQ, PRICES)
    third = llm.calls[2].prompt
    assert "not in the catalog" in third and "not valid JSON" not in third


def test_gives_up_after_six_attempts_without_raising():
    llm = replay(parse_request=["not json"] * DEFAULT_MAX_ATTEMPTS)
    outcome = parse_request(llm, REQ, PRICES)
    assert DEFAULT_MAX_ATTEMPTS == 6
    assert outcome.parsed is None and outcome.attempts == 6 and len(outcome.errors) == 6
    assert llm.unused() == {}


def test_code_fenced_json_is_accepted():
    llm = replay(parse_request=[f"```json\n{GOOD}\n```"])
    assert parse_request(llm, REQ, PRICES).attempts == 1


def test_null_match_becomes_an_unmatched_line():
    llm = replay(parse_request=[answer(("white cardstock", "White cardstock", 300), ("balloons", None, 50))])
    parsed = parse_request(llm, REQ, PRICES).parsed
    assert [l.requested_as for l in parsed.unmatched] == ["balloons"]
    assert parsed.unmatched[0].unit_price_cents is None


def test_repeats_of_one_catalog_item_are_merged_into_one_line():
    llm = replay(parse_request=[answer(("white cardstock", "White cardstock", 300),
                                       ("A4 white cardstock", "White cardstock", 100))])
    parsed = parse_request(llm, REQ, PRICES).parsed
    assert [(l.item_name, l.quantity) for l in parsed.lines] == [("White cardstock", 400)]
    assert parsed.lines[0].requested_as == "white cardstock; A4 white cardstock"
