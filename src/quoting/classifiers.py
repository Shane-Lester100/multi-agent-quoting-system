"""Label classifiers: customer mood and discount style.

Both follow the same rule: the model may only answer with a label from a
fixed list. Anything else is rejected and asked again with feedback, and
after the last attempt a safe default is used instead of an unchecked answer.
"""
from __future__ import annotations

from collections import Counter
from typing import Optional, Sequence

from pydantic import BaseModel

from .llm import TASK_DISCOUNT, TASK_MOOD, LLMBackend
from .models import CustomerRequest, PastQuote, PastRequest
from .pricing import DiscountStyle

NEUTRAL_MOOD = "neutral"
DEFAULT_ATTEMPTS = 3


class LabelResult(BaseModel):
    label: str
    attempts: int
    used_default: bool
    rejected: list[str] = []  # answers outside the label list, in order


def _normalize(raw: str) -> str:
    return (raw or "").strip().strip("`'\".!").strip().lower()


def _ask_for_label(llm: LLMBackend, prompt: str, labels: Sequence[str], *, task: str,
                   request_id: str, default: str, max_attempts: int) -> LabelResult:
    rejected: list[str] = []
    for attempt in range(1, max_attempts + 1):
        answer = _normalize(llm.generate(prompt, task=task, request_id=request_id))
        if answer in labels:
            return LabelResult(label=answer, attempts=attempt, used_default=False, rejected=rejected)
        rejected.append(answer)
        prompt += (f"\n\n'{answer}' is not one of: {', '.join(labels)}. "
                   "Answer with one label from the list and nothing else.")
    return LabelResult(label=default, attempts=max_attempts, used_default=True, rejected=rejected)


# ----------------------------------------------------------------------- mood
def mood_labels(history: Sequence[PastRequest], min_examples: int = 2) -> list[str]:
    """Moods with at least `min_examples` labelled examples, most common first."""
    counts = Counter(r.mood.strip().lower() for r in history if r.mood.strip())
    return [mood for mood, n in counts.most_common() if n >= min_examples]


def mood_examples(history: Sequence[PastRequest], labels: Sequence[str],
                  per_label: int = 2) -> list[PastRequest]:
    """The first `per_label` labelled requests for each mood, as few-shot examples."""
    picked: list[PastRequest] = []
    for label in labels:
        picked += [r for r in history if r.mood.strip().lower() == label][:per_label]
    return picked


MOOD_PROMPT = """\
You classify the mood of a customer request for a paper supplier.
Answer with exactly one label from this list: {labels}
Return the label only, with no explanation.

Request to classify:
{job} | {order_size} | {event} | {text}

Labelled examples:
{examples}
"""


def classify_mood(llm: LLMBackend, request: CustomerRequest, history: Sequence[PastRequest],
                  max_attempts: int = DEFAULT_ATTEMPTS) -> LabelResult:
    labels = mood_labels(history)
    if not labels:
        return LabelResult(label=NEUTRAL_MOOD, attempts=0, used_default=True)
    examples = "\n\n".join(f"Event: {r.event}\nRequest: {r.request_text[:240]}\nMood: {r.mood}"
                           for r in mood_examples(history, labels))
    prompt = MOOD_PROMPT.format(labels=", ".join(labels), job=request.job,
                                order_size=request.order_size, event=request.event,
                                text=request.text.strip(), examples=examples)
    return _ask_for_label(llm, prompt, labels, task=TASK_MOOD, request_id=request.request_id,
                          default=NEUTRAL_MOOD, max_attempts=max_attempts)


# ------------------------------------------------------------- discount style
def select_discount_reference(candidates: Sequence[PastQuote],
                              base_total_cents: int) -> Optional[PastQuote]:
    """The most expensive past discount quote that does not exceed this quote's total.

    Ties go to the first candidate in search order.
    """
    eligible = [q for q in candidates if q.total_cents <= base_total_cents]
    if not eligible:
        return None
    best = max(q.total_cents for q in eligible)
    return next(q for q in eligible if q.total_cents == best)


DISCOUNT_PROMPT = """\
Classify the quote below as exactly one of these four types:
- percentage: a percent-off discount on the whole order or subtotal
- rounded_total: the final total is lowered or rounded to a cleaner number
- item_level: the price of one or more specific items or unit prices is lowered
- none: the quote does not clearly apply a discount
If more than one appears, return the type that most directly sets the final price.
Return only one of: percentage, rounded_total, item_level, none

Quote:
{quote_text}
"""


def classify_discount_style(llm: LLMBackend, request_id: str, reference: Optional[PastQuote],
                            max_attempts: int = DEFAULT_ATTEMPTS) -> LabelResult:
    """Pick a discount style by classifying a comparable past quote.

    No comparable quote means no discount, and so does a model that never
    answers with a valid label.
    """
    if reference is None:
        return LabelResult(label=DiscountStyle.NONE.value, attempts=0, used_default=True)
    prompt = DISCOUNT_PROMPT.format(quote_text=reference.quote_text.strip())
    return _ask_for_label(llm, prompt, [style.value for style in DiscountStyle], task=TASK_DISCOUNT,
                          request_id=request_id, default=DiscountStyle.NONE.value,
                          max_attempts=max_attempts)
