"""Execute a bound plan with independently authorized reads for each source."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.agents.guard import validate_sql_ast
from app.agents.query.reconcile import reconciliation_report
from app.agents.query.sql import translate_hive_bindings, transpile_sql
from app.agents.query.state import QueryState
from app.agents.query.strategies import (
    _inline_sql_params,
    bind_route,
    execute_or_generate_node,
    generate_model_sql,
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
        if plan.get("strategy") == "model_sql" and not plan.get("error"):
            return await self._run_model_sql_pair(plan, config, cfg, base_id)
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

    async def _run_model_sql_pair(self, plan, config, cfg, base_id):
        """Generate one canonical SQL, validate/translate per engine and execute both."""
        prepared = await generate_model_sql(plan, cfg, is_repair=False)
        if prepared.get("deferred") or prepared.get("error"):
            plan.update(error=prepared.get("error") or "模型未返回有效 SQL",
                        error_code=prepared.get("error_code") or "INVALID_TASK")
            failed = await self._execute(plan, config)
            failed["evidence"]["pair_id"] = base_id
            return [failed]
        tables = list(prepared.get("tables") or [])
        canonical = prepared["sql"]
        bindings = prepared["bindings"]
        max_rows = int(prepared["max_rows"])
        results = []
        for engine in ("mysql", "hive"):
            target = deepcopy(plan)
            target["task"].update(task_id=base_id + "-" + engine, required_source=engine, source_hint=engine)
            semantic = dict(target.get("semantic_summary") or {}, tables=tables, certified=False,
                            pair_kind="custom_sql")
            target["semantic_summary"] = semantic
            target["expected_source"] = engine
            if engine == "hive" and any(
                str(name).lower().startswith(("rt_", "ads_forecast")) for name in tables
            ):
                target.update(error="Hive 离线视图未提供实时或预测服务表，无法对账。",
                              error_code="INVALID_TASK")
            else:
                try:
                    # Preflight the deterministic dialect conversion; the
                    # canonical MySQL-dialect SQL (with the same bound AST and
                    # placeholders) is what each driver validates and executes.
                    translated = transpile_sql(canonical, engine)
                    engine_bindings = (translate_hive_bindings(canonical, bindings)
                                       if engine == "hive" else dict(bindings))
                except ValueError as exc:
                    target.update(error=f"无法无损转换为 {engine} 方言，无法完成跨库对账：{exc}。",
                                  error_code="INVALID_TASK")
                else:
                    guard = validate_sql_ast(canonical, max_limit=max_rows)
                    if not guard.allowed or not guard.rewritten_sql:
                        target.update(error=guard.reason or "SQL 未通过 6 关 AST 安全护栏校验",
                                      error_code="INVALID_TASK")
                    else:
                        bound = guard.rewritten_sql
                        target["params"] = {"sql": bound, "params": engine_bindings, "limit": max_rows,
                                            "engine": engine, "method": "model_sql"}
                        target.update(strategy="model_sql", sql_prepared=True, sql=bound,
                                      display_sql=_inline_sql_params(translated, engine_bindings),
                                      raw_sql=prepared["raw_sql"], model_binding=prepared.get("verified") or {},
                                      sql_bindings=engine_bindings)
            if not target.get("error"):
                bind_route(target, target["task"], cfg)
            result = await self._execute(target, config)
            result["evidence"]["pair_id"] = base_id
            results.append(result)
        return results


def reconciliation(evidence, coverage):
    """Compatibility wrapper returning the concise verdict and comparability flag."""
    report = reconciliation_report(evidence, coverage)
    return report["message"], bool(report["comparable"])
