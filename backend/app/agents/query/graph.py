"""LangGraph query agent. Compile or choose a registered tool, read, validate coverage."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agents.graph.events import emit_plan, task_ref
from app.agents.graph.nodes.execute_tools import execute_tools_node
from app.agents.graph.nodes.route import route_after_route, route_node
from app.agents.graph.state import TurnState
from app.agents.semantic.dimensions import STATIC_STREET_TO_DISTRICT


@contextmanager
def _query_scope(state):
    task = state.get("query_task") or {}
    token = task_ref.set({"task_id": task.get("task_id", "query"), "role": "query", "attempt": task.get("attempt", 1)})
    try:
        yield
    finally:
        task_ref.reset(token)


async def _select(state: TurnState, config: RunnableConfig):
    if state.get("query_task"):
        from app.agents.query.windows import prepare_read
        return prepare_read(state)
    with _query_scope(state):
        decision = await route_node(state, config)
        if decision.get("route") == "lookup":
            params = decision["lookup_params"]
            district = STATIC_STREET_TO_DISTRICT.get(params.get("street"))
            if district and params["district"] != district:
                return {"route": "boundary", "boundary_reason": "街道与行政区不匹配，请核实查询地区。"}
            if params["lookup_type"] == "grid_latest" and params["date"] != "2026-09-07":
                return {"route": "boundary", "boundary_reason": "网格点查仅提供最新快照，不能代替指定日期的历史记录。"}
        return decision


async def _read(state: TurnState, config: RunnableConfig):
    with _query_scope(state):
        if state.get("query_task"):
            from app.agents.query.windows import execute_read
            return await execute_read(state, config)
        return await execute_tools_node(state, config)


def _inspect(state: TurnState):
    if state.get("query_task"):
        from app.agents.query.windows import inspect_read
        return inspect_read(state)
    rows = list(state.get("results") or [])
    meta = dict(state.get("query_meta") or {})
    limits = []
    issue = ""
    scope = state.get("slots") or {}
    if meta.get("truncated") or len(rows) > 500:
        issue = "查询达到行数上限或结果被截断，请缩小范围后重试。"
    if rows and state.get("route") in ("semantic", "explore_sql") and all(
            all(v is None for v in row.values()) for row in rows):
        # SUM or AVG on an empty selection can return a single SQL NULL.
        rows = []
        limits.append("该范围没有有效测量值，未按零计算。")
    if state.get("route") in ("lookup", "semantic", "realtime", "forecast"):
        for row in rows:
            for key in ("district", "street", "grid_id"):
                if scope.get(key) and row.get(key) and scope[key] != row[key] and not scope.get("compare_districts"):
                    issue = "返回的地区或网格与请求不一致，已停止展示。"
    if scope.get("lock_entities") and rows and state.get("route") == "semantic":
        entities = (state.get("parent_snapshot") or {}).get("entities") or []
        fields = next((keys for keys in (("grid_id",), ("district", "street"), ("district",))
                       if entities and all(all(e.get(k) for k in keys) for e in entities)), ())
        positions = {tuple(e[k] for k in fields): i for i, e in enumerate(entities)}
        keys = [tuple(row.get(k) for k in fields) for row in rows]
        if not fields or not set(keys) <= positions.keys() or len(keys) != len(set(keys)):
            issue = "返回的实体与引用的排名对象不一致，已停止展示。"
        else:
            rows.sort(key=lambda r: positions[tuple(r[k] for k in fields)])
            if len(keys) < len(positions):
                limits.append(f"原有 {len(positions)} 个对象中只有 {len(keys)} 个有记录，未用其他对象替换。")
    lookup = state.get("lookup_params") or {}
    if rows and lookup:
        if any(r.get("date") and str(r["date"])[:10] != lookup.get("date") for r in rows):
            issue = "点查日期与请求不一致。"
        if lookup["lookup_type"] == "street_15min":
            by_slot = {r.get("slot"): r for r in rows}
            if len(by_slot) != len(rows) or not set(by_slot) <= set(range(1, 97)):
                issue = "街道曲线出现重复或无效时段，无法可靠汇总。"
            else:
                missing = [n for n in range(1, 97) if by_slot.get(n, {}).get("charge_load_kw") is None]
                partial = [n for n, r in by_slot.items() if r.get("missing_count") or r.get("missing_power")]
                meta["coverage"] = {"rows": len(rows), "时段数": len(rows), "图表时段数": 96,
                                    "无负荷记录的时段": missing, "部分网格缺测的时段": partial}
                if missing:
                    limits.append(f"有 {len(missing)} 个时段无负荷记录，已保留空值。")
                if len(missing) == 96:
                    issue = "全天负荷均缺测，无法计算日均或峰值。"
                if partial:
                    limits.append(f"第 {', '.join(map(str, sorted(partial)))} 段存在网格缺测，汇总仅含有效观测。")
                if not any("missing_count" in r or "missing_power" in r for r in rows):
                    limits.append("来源未提供网格缺测标记，时段齐全不代表网格观测完整。")
                if not issue:
                    rows = [by_slot.get(n, {"slot": n, "date": lookup["date"], "charge_load_kw": None})
                            for n in range(1, 97)]
    if state.get("stale"):
        limits.append("实时统计已过期，仅显示最后一次观测。")
    if state.get("placeholder"):
        limits.append("占位预测，不作为实际预警依据。")
    trace = state.get("trace") or []
    status = "failed" if issue or state.get("error") else ("ok" if rows else "empty")
    if trace and trace[-1].get("status") == "failed":
        status = "failed"
    plan = [{**item, "status": status if item.get("status") == "pending" else item["status"]}
            for item in state.get("plan") or []]
    if plan:
        emit_plan(plan)
    meta["limitations"] = limits
    update: dict[str, Any] = {"results": rows, "query_meta": meta, "plan": plan}
    if issue:
        meta["status"] = "insufficient"
        update.update(results=[], facts={}, table={}, chart_spec={}, link=None,
                      meta_status="unavailable", error={"code": "INVALID_RESULT", "message": issue})
    elif limits and state.get("meta_status") == "ok":
        update.update(meta_status="partial")
    return update


def build_query_graph():
    graph = StateGraph(TurnState)
    graph.add_node("select_tool", _select)
    graph.add_node("read", _read)
    graph.add_node("coverage", _inspect)
    graph.add_edge(START, "select_tool")
    graph.add_conditional_edges("select_tool", route_after_route, {"present": END, "execute_tools": "read"})
    graph.add_edge("read", "coverage")
    graph.add_edge("coverage", END)
    return graph.compile(checkpointer=False, name="query_agent")
