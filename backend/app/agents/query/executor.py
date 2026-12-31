"""Execute a bound plan with independently authorized reads for each source."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.agents.query.reconcile import reconciliation_report
from app.agents.query.state import QueryState
from app.agents.query.strategies import (
    bind_route,
    execute_or_generate_node,
    inspect_coverage_node,
    prepare_read,
    repair_if_needed_node,
    select_strategy_node,
)


class QueryExecutor:
    async def ainvoke(self, state: QueryState, config: dict[str, Any]) -> QueryState:
        result: QueryState = {"task": state["task"], "turn_id": state.get("turn_id", "")}
        result.update(await select_strategy_node(result, config))
        return await self._execute(result, config)

    async def _execute(self, result, config):
        result.update(await execute_or_generate_node(result, config))
        result.update(await repair_if_needed_node(result, config))
        result.update(inspect_coverage_node(result, config))
        return result

    async def run_pair(self, state, config):
        """Compile once. Preserve filters, parameters, row cap and evidence per engine."""
        task = dict(state["task"], required_source="mysql", source_hint="mysql")
        base_id = str(task.get("task_id") or state.get("turn_id") or "pair")
        plan = dict(state, task=task)
        cfg = config["configurable"]
        plan.update(prepare_read(plan, cfg))
        if plan.get("strategy") != "semantic" or plan.get("error") or not plan.get("sql"):
            plan.update(error=plan.get("error") or "无法无损编译双库对账所需的标准查询。",
                        error_code="INVALID_TASK")
            failed = await self._execute(plan, config)
            failed["evidence"]["pair_id"] = base_id
            return [failed]
        results = []
        for engine in ("mysql", "hive"):
            target = deepcopy(plan)
            target["task"].update(task_id=base_id + "-" + engine, required_source=engine, source_hint=engine)
            target["semantic_summary"]["query_spec"]["source"] = engine
            bind_route(target, target["task"], cfg)
            result = await self._execute(target, config)
            result["evidence"]["pair_id"] = base_id
            results.append(result)
        return results


def reconciliation(evidence, coverage):
    """Compatibility wrapper returning the concise verdict and comparability flag."""
    report = reconciliation_report(evidence, coverage)
    return report["message"], bool(report["comparable"])
