"""LangGraph StateGraph assembly for P2 Intelligent Data QA supervisor (Owned by Role C)."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.graph.nodes.analyze import analyze_node
from app.agents.graph.nodes.clarify import clarify_gate_node, route_after_clarify
from app.agents.graph.nodes.execute_tools import execute_tools_node
from app.agents.graph.nodes.present import present_node
from app.agents.graph.nodes.route import route_after_route, route_node
from app.agents.graph.nodes.understand import understand_node
from app.agents.graph.nodes.verify import route_after_verify, verify_node
from app.agents.graph.state import TurnState
from app.agents.query.graph import build_query_graph
from app.agents.graph.dispatch import build_dispatch
from app.agents.graph.planning import after_plan, plan_node


def build_chat_graph(checkpointer: Any | None = None, *, version: str = "v2"):
    """Keep the old graph selectable while v2 schedules validated query and analysis graphs."""
    builder = StateGraph(TurnState)

    builder.add_node("understand", understand_node)
    builder.add_node("clarify_gate", clarify_gate_node)
    if version == "v1":
        builder.add_node("route", route_node)
        builder.add_node("execute_tools", execute_tools_node)
    else:
        builder.add_node("query_agent", build_query_graph())
        builder.add_node("plan_tasks", plan_node)
        builder.add_node("dispatch", build_dispatch())
        builder.add_conditional_edges("plan_tasks", after_plan, {
            "dispatch": "dispatch", "boundary": "present", "query_agent": "query_agent",
        })
        builder.add_edge("dispatch", END)
    builder.add_node("analyze", analyze_node)
    builder.add_node("verify", verify_node)
    builder.add_node("present", present_node)

    builder.add_edge(START, "understand")
    builder.add_edge("understand", "clarify_gate")
    builder.add_conditional_edges(
        "clarify_gate",
        route_after_clarify,
        {
            "clarify_gate": "clarify_gate",
            "route": "route" if version == "v1" else "plan_tasks",
        },
    )
    if version == "v1":
        builder.add_conditional_edges("route", route_after_route, {"execute_tools": "execute_tools", "present": "present"})
        builder.add_edge("execute_tools", "analyze")
    else:
        builder.add_conditional_edges("query_agent", route_after_route, {"execute_tools": "analyze", "present": "present"})
    builder.add_edge("analyze", "verify")
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {
            "execute_tools": "execute_tools" if version == "v1" else "query_agent",
            "present": "present",
        },
    )
    builder.add_edge("present", END)

    eff_checkpointer = checkpointer if checkpointer is not None else InMemorySaver()
    return builder.compile(checkpointer=eff_checkpointer)


__all__ = ["build_chat_graph"]
