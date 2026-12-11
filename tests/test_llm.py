"""Model backends. Replay is what the demo and tests use; live mode is checked only up to the key."""
import pytest

from helpers import REPLAY_FILE
from quoting import MissingAPIKeyError, ReplayExhaustedError, ReplayLLM, SmolagentsLLM


def test_replay_serves_answers_in_order_per_request_and_task():
    llm = ReplayLLM({"A": {"t": ["one", "two"], "u": ["x"]}, "B": {"t": ["three"]}})
    assert llm.generate("p1", task="t", request_id="A") == "one"
    assert llm.generate("p2", task="t", request_id="B") == "three"
    assert llm.generate("p3", task="t", request_id="A") == "two"
    assert [(c.request_id, c.task, c.prompt) for c in llm.calls] == [("A", "t", "p1"), ("B", "t", "p2"),
                                                                     ("A", "t", "p3")]
    assert llm.unused() == {("A", "u"): ["x"]}


def test_replay_raises_when_asked_for_an_unrecorded_answer():
    llm = ReplayLLM({"A": {"t": ["one"]}})
    llm.generate("p", task="t", request_id="A")
    with pytest.raises(ReplayExhaustedError):
        llm.generate("p", task="t", request_id="A")
    with pytest.raises(ReplayExhaustedError):
        llm.generate("p", task="t", request_id="unknown")


def test_demo_recording_loads():
    llm = ReplayLLM.from_file(REPLAY_FILE)
    assert len(llm.unused()) > 0 and llm.calls == []


@pytest.mark.parametrize("environ", [{}, {"OPENAI_API_KEY": ""}, {"OPENAI_API_KEY": "   "}])
def test_live_mode_needs_a_key_from_the_environment(environ):
    with pytest.raises(MissingAPIKeyError, match="OPENAI_API_KEY"):
        SmolagentsLLM.from_env(environ)
