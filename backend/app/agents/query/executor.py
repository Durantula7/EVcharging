"""Execute a bound plan with independently authorized reads for each source."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any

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
        plan = dict(state, task=task)
        cfg = config["configurable"]
        plan.update(prepare_read(plan, cfg))
        if plan.get("strategy") != "semantic" or plan.get("error") or not plan.get("sql"):
            plan.update(error=plan.get("error") or "无法无损编译双库对账所需的标准查询。",
                        error_code="INVALID_TASK")
            return [await self._execute(plan, config)]
        results = []
        for engine in ("mysql", "hive"):
            target = deepcopy(plan)
            target["task"].update(task_id=task["task_id"] + "-" + engine, required_source=engine, source_hint=engine)
            target["semantic_summary"]["query_spec"]["source"] = engine
            bind_route(target, target["task"], cfg)
            results.append(await self._execute(target, config))
        return results


def reconciliation(evidence, coverage):
    """Report equality only for matching, verified upstream snapshots."""
    if len(evidence) != 2 or {ev.get("engine") for ev in evidence} != {"mysql", "hive"}:
        return "未取得两库独立执行的结果，无法完成对账。", False
    by_source = {ev["engine"]: ev for ev in evidence}
    left, right = by_source["mysql"], by_source["hive"]
    tables = set((left.get("semantic") or {}).get("tables", []))
    for ev in evidence:
        if (ev.get("status") not in ("ok", "empty") or not ev.get("certified")
                or ev.get("truncated") or ev["coverage"].get("truncated") or ev["mode"] != "real"
                or ev.get("expected_source") != ev["engine"]):
            return "两库未同时取得完整的真实查询结果，无法判定是否一致。", False
    reads = {(ev.get("trace") or {}).get("read_id") for ev in evidence}
    if None in reads or len(reads) != 2:
        return "缺少两次独立的读取记录，无法判定是否一致。", False
    if (not tables or tables != set((right.get("semantic") or {}).get("tables", []))
            or any(left.get(k) != right.get(k) for k in ("scope", "window", "unit", "metric"))):
        return "两库口径未对齐，无法判定是否一致。", False
    for ev in evidence:
        window = {k: ev["window"].get(k) for k in ("date", "date_range")}
        window["grid_id"] = (ev.get("scope") or {}).get("grid_id")
        for table in tables:
            if coverage.status(ev["engine"], table, **window) != "verified":
                return "仅列两库观察值，缺少已验证的同批次覆盖证明。", False
    batches = {t: coverage.batch("mysql", t) for t in tables}
    if any(not batch or coverage.batch("hive", t) != batch for t, batch in batches.items()):
        return "数据批次不同或未知，仅列两库观察值。", False
    # A multiset of complete records includes the dimension keys, NULL positions
    # and multiplicity. Database order is not a join key. Do not round amounts.
    def records(ev):
        return Counter(tuple(sorted(row.items())) for row in ev["rows"])

    identical = records(left) == records(right)
    for ev in evidence:
        ev["coverage"]["comparison_batches"] = batches
        ev["coverage"]["comparison_equal"] = identical
    if len(left["rows"]) != len(right["rows"]):
        return "同批次对账发现两库行数不同。", True
    return ("同批次对账，两库返回记录一致。" if identical else "同批次对账发现记录差异，详见两张结果表。"), True
