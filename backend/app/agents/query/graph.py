"""Unified stateless 4-node Query Sub-Agent LangGraph subgraph."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agents.query.state import QueryState
from app.agents.query.strategies import (
    execute_or_generate_node,
    inspect_coverage_node,
    repair_if_needed_node,
    select_strategy_node,
)


@contextmanager
def _unified_query_scope(state: QueryState):
    from app.agents.graph.events import task_ref

    task = state.get("task") or {}
    token = task_ref.set(
        {
            "task_id": task.get("task_id", "query"),
            "batch_id": task.get("batch_id", 1),
            "role": "query",
            "attempt": int(task.get("attempt") or 1),
        }
    )
    try:
        yield
    finally:
        task_ref.reset(token)


async def _u_select(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    with _unified_query_scope(state):
        return await select_strategy_node(state, config)


async def _u_execute(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    with _unified_query_scope(state):
        return await execute_or_generate_node(state, config)


async def _u_repair(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    with _unified_query_scope(state):
        return await repair_if_needed_node(state, config)


def _u_inspect(state: QueryState, config: RunnableConfig) -> dict[str, Any]:
    with _unified_query_scope(state):
        return inspect_coverage_node(state, config)


def build_unified_query_graph():
    """Build the stateless 4-node unified Query Sub-Agent subgraph on `QueryState`."""
    graph = StateGraph(QueryState)
    graph.add_node("select_strategy", _u_select)
    graph.add_node("execute_or_generate", _u_execute)
    graph.add_node("repair_if_needed", _u_repair)
    graph.add_node("inspect_coverage", _u_inspect)
    graph.add_edge(START, "select_strategy")
    graph.add_edge("select_strategy", "execute_or_generate")
    graph.add_edge("execute_or_generate", "repair_if_needed")
    graph.add_edge("repair_if_needed", "inspect_coverage")
    graph.add_edge("inspect_coverage", END)
    return graph.compile(checkpointer=False, name="unified_query_agent")


def build_query_graph():
    """Backward-compatible alias returning the unified stateless Query Sub-Agent graph."""
    return build_unified_query_graph()


__all__ = [
    "build_query_graph",
    "build_unified_query_graph",
]
