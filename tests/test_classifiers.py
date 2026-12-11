"""Mood and discount-style classifiers: labels only, three attempts, then a safe default."""
from helpers import past_quote, replay, request, small_db
from quoting.classifiers import (classify_discount_style, classify_mood, mood_examples, mood_labels,
                                 select_discount_reference)


def test_mood_labels_need_two_examples_and_are_most_common_first(demo):
    db, _ = demo
    history = db.past_requests()
    assert mood_labels(history) == ["happy", "stressed", "neutral", "frustrated"]  # "excited" has one example
    examples = mood_examples(history, ["happy"])
    assert [r.request_id for r in examples] == ["H-01", "H-03"]


def test_mood_prompt_is_few_shot_and_lists_the_labels():
    db = small_db()
    llm = replay(classify_mood=["stressed"])
    result = classify_mood(llm, request("Need 500 sheets by Monday, urgent!"), db.past_requests())
    assert (result.label, result.attempts, result.used_default, result.rejected) == ("stressed", 1, False, [])
    prompt = llm.calls[0].prompt
    assert "happy, stressed" in prompt and "calm" not in prompt  # calm has one example
    assert "Need it by Monday, urgent." in prompt and "Mood: stressed" in prompt


def test_mood_answer_outside_the_list_is_retried_with_feedback():
    db = small_db()
    llm = replay(classify_mood=["Anxious.", "happy"])
    result = classify_mood(llm, request(), db.past_requests())
    assert (result.label, result.attempts, result.rejected) == ("happy", 2, ["anxious"])
    assert "'anxious' is not one of: happy, stressed" in llm.calls[1].prompt


def test_mood_falls_back_to_neutral_after_three_bad_answers():
    db = small_db()
    llm = replay(classify_mood=["angry", "sad", "furious"])
    result = classify_mood(llm, request(), db.past_requests())
    assert (result.label, result.attempts, result.used_default) == ("neutral", 3, True)
    assert result.rejected == ["angry", "sad", "furious"]


def test_discount_reference_is_the_largest_past_total_not_above_this_one():
    candidates = [past_quote(1, 4050), past_quote(2, 5270), past_quote(3, 9000), past_quote(4, 5270)]
    assert select_discount_reference(candidates, 5700).quote_id == 2   # ties go to the first in order
    assert select_discount_reference(candidates, 4050).quote_id == 1
    assert select_discount_reference(candidates, 4000) is None


def test_no_reference_means_no_discount_and_no_model_call():
    llm = replay(classify_discount=[])
    result = classify_discount_style(llm, "T-1", None)
    assert (result.label, result.attempts) == ("none", 0)
    assert llm.calls == []


def test_discount_label_is_validated_and_retried():
    llm = replay(classify_discount=["10% off", "percentage"])
    result = classify_discount_style(llm, "T-1", past_quote(1, 4050, "We applied a 10% discount."))
    assert (result.label, result.attempts, result.rejected) == ("percentage", 2, ["10% off"])
    assert "We applied a 10% discount." in llm.calls[0].prompt


def test_discount_falls_back_to_none_after_three_bad_answers():
    llm = replay(classify_discount=["big", "bigger", "biggest"])
    result = classify_discount_style(llm, "T-1", past_quote(1, 4050))
    assert (result.label, result.used_default) == ("none", True)
