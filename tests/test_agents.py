"""Tool routing: with the guard on, a tool runs only if it is the one the step needs."""
import pytest

from helpers import replay, request
from quoting.agents import Tool, ToolRoutingError, WorkerAgent
from quoting.models import SessionState, StepResult


def make_agent(llm, ran: list[str], check_choice: bool = True) -> WorkerAgent:
    def tool(name):
        def run(state):
            ran.append(name)
            return StepResult(ok=True, summary=name)
        return Tool(name, f"does {name}", run)
    return WorkerAgent("order", [tool("purchase_stock"), tool("record_sale")], llm, check_choice=check_choice)


def test_correct_choice_runs_the_tool():
    ran: list[str] = []
    state = SessionState(request=request())
    agent = make_agent(replay(route_order=["purchase_stock"]), ran)
    assert agent.run("Perform stock order.", "purchase_stock", state).summary == "purchase_stock"
    assert ran == ["purchase_stock"]
    assert state.tool_calls[0].accepted_tool == "purchase_stock" and state.events == []


def test_wrong_choice_is_rejected_and_asked_again_before_anything_runs():
    ran: list[str] = []
    state = SessionState(request=request())
    llm = replay(route_order=["record_sale", "purchase_stock"])
    make_agent(llm, ran).run("Perform stock order.", "purchase_stock", state)
    assert ran == ["purchase_stock"]                      # the sales tool never ran
    assert state.tool_calls[0].choices == ["record_sale", "purchase_stock"]
    assert "does not carry out this step" in state.events[0]
    assert "Rejected:" in llm.calls[1].prompt


def test_three_wrong_choices_raise_and_run_nothing():
    ran: list[str] = []
    state = SessionState(request=request())
    agent = make_agent(replay(route_order=["record_sale"] * 3), ran)
    with pytest.raises(ToolRoutingError):
        agent.run("Perform stock order.", "purchase_stock", state)
    assert ran == []


def test_legacy_mode_runs_any_of_the_agents_own_tools():
    ran: list[str] = []
    state = SessionState(request=request())
    agent = make_agent(replay(route_order=["record_sale"]), ran, check_choice=False)
    agent.run("Perform stock order.", "purchase_stock", state)
    assert ran == ["record_sale"]                         # what happened on the original request 17


def test_unknown_tool_names_are_rejected_in_both_modes():
    for check_choice in (True, False):
        ran: list[str] = []
        state = SessionState(request=request())
        agent = make_agent(replay(route_order=["delete_ledger", "purchase_stock"]), ran, check_choice)
        agent.run("Perform stock order.", "purchase_stock", state)
        assert ran == ["purchase_stock"]
        assert "is not one of its tools" in state.events[0]


def test_answers_are_trimmed_before_checking():
    ran: list[str] = []
    agent = make_agent(replay(route_order=["  `purchase_stock`.\n"]), ran)
    agent.run("Perform stock order.", "purchase_stock", SessionState(request=request()))
    assert ran == ["purchase_stock"]
