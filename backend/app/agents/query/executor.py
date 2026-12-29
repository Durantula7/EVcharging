"""Run a single authorized read. Planning and repetition belong to the data agent."""

from __future__ import annotations

from typing import Any

from app.agents.query.state import QueryState
from app.agents.query.strategies import (
    execute_or_generate_node,
    inspect_coverage_node,
    repair_if_needed_node,
    select_strategy_node,
)


class QueryExecutor:
    async def ainvoke(self, state: QueryState, config: dict[str, Any]) -> QueryState:
        result: QueryState = {"task": state["task"], "turn_id": state.get("turn_id", "")}
        result.update(await select_strategy_node(result, config))
        result.update(await execute_or_generate_node(result, config))
        result.update(await repair_if_needed_node(result, config))
        result.update(inspect_coverage_node(result, config))
        return result
