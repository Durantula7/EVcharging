"""Single unified LangGraph StateGraph for the Main Agent (v1 removed completely)."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.graph.dispatch import build_dispatch
from app.agents.graph.nodes.clarify import clarify_gate_node, route_after_clarify
from app.agents.graph.nodes.understand import main_plan_node
from app.agents.graph.report import present_direct_node, verify_and_present_node
from app.agents.graph.state import TurnState


def build_chat_graph(checkpointer: Any | None = None):
    """Build the unified single-pipeline Main Agent graph:

    `START -> main_plan -> clarify_gate -> (direct: present_direct | execute: dispatch -> main_plan | verify_and_present) -> END`
    """
    builder = StateGraph(TurnState)

    builder.add_node("main_plan", main_plan_node)
    builder.add_node("clarify_gate", clarify_gate_node)
    builder.add_node("present_direct", present_direct_node)
    builder.add_node("dispatch", build_dispatch())
    builder.add_node("verify_and_present", verify_and_present_node)

    builder.add_edge(START, "main_plan")
    builder.add_edge("main_plan", "clarify_gate")
    builder.add_conditional_edges(
        "clarify_gate",
        route_after_clarify,
        {
            "clarify_gate": "clarify_gate",
            "present_direct": "present_direct",
            "dispatch": "dispatch",
        },
    )
    builder.add_edge("present_direct", END)
    builder.add_conditional_edges(
        "dispatch",
        lambda state: "verify_and_present" if state.get("return_direct") else "main_plan",
        ["verify_and_present", "main_plan"],
    )
    builder.add_edge("verify_and_present", END)

    eff_checkpointer = checkpointer if checkpointer is not None else InMemorySaver()
    return builder.compile(checkpointer=eff_checkpointer)


__all__ = ["build_chat_graph"]
