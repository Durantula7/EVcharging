"""Issue only registered reads and share completed windows inside one turn."""
from __future__ import annotations

import asyncio
import math
import time
from copy import deepcopy
from typing import Any

from app.agents.query.executor import QueryExecutor
from app.agents.query.strategies import build_multi_day_history_sql
from app.agents.runtime.execution import DataRequest, new_id
from app.agents.semantic.dimensions import get_default_street_cache, normalize_district
from app.agents.tools import SQL_TOOL_NAME, resolve_sql_tool

Record = dict[str, Any]
REGION_KEYS = ("district", "street", "grid_id")


def location(scope: Record) -> dict[str, str]:
    region = {k: scope[k] for k in REGION_KEYS if scope.get(k)}
    if "district" in region:
        district = normalize_district(region["district"])
        if not district:
            raise ValueError("行政区不存在，请核实范围。")
        region["district"] = district
    if "street" in region:
        candidates = get_default_street_cache().get_districts(region["street"])
        if len(candidates) == 1:
            region.setdefault("district", candidates[0])
        if region.get("district") not in candidates:
            raise ValueError("街镇不存在、重名或与行政区不匹配，请核实区和街镇。")
    return region


class Reader:
    def __init__(self, request: DataRequest, refs: list[Record], cfg: Record):
        self.request = request
        self.cfg = cfg
        self.next_id = cfg.get("next_id", new_id)
        self.scope = location(request.scope.model_dump())
        self.refs = refs
        self.allowed = request.source.allowed()
        if request.references and not refs:
            raise ValueError("没有找到指定结果的可用证据，请确认引用。")
        for ev in refs:
            if (ev.get("status") != "ok" or not ev.get("rows") or not ev.get("evidence_id")
                    or ev.get("truncated") or ev.get("mode") == "placeholder"):
                raise ValueError("引用结果缺少已核验的数据。")
            if (ev.get("window") or {}).get("stale") or (ev.get("window") or {}).get("completed") is False:
                raise ValueError("引用窗口已过期或尚未完成。")
            scope = ev.get("scope") or {}
            if not self.scope and not request.scope.model_fields_set.intersection(REGION_KEYS):
                self.scope = scope
            if scope != self.scope:
                raise ValueError("引用的地区、街镇或网格与请求不一致。")
            source = ev.get("expected_source")
            if source and source not in self.allowed:
                raise ValueError("引用结果与指定来源限制不一致。")

    def reference(self, kind: str, **window) -> Record | None:
        candidates = {
            ev["evidence_id"]: ev for ev in self.refs
            if ev.get("kind") == kind and all(
                value is None or (ev.get("window") or {}).get(key) == value
                for key, value in window.items()
            )
        }
        if len(candidates) > 1:
            raise ValueError("存在多个匹配的引用，请明确要复用的结果。")
        return next(iter(candidates.values()), None)

    def engine(self, goal: str) -> str:
        if self.cfg.get("allow_reads") is False:
            raise ValueError("本轮不补查，现有结果不足以完成该项。")
        choices = {"latest": {"realtime"}, "forecast": {"forecast"}}.get(goal, {"hive", "mysql"})
        available = choices.intersection(self.allowed)
        if not available:
            raise ValueError("当前来源限制不能满足该业务动作，未更换来源。")
        return next(iter(available)) if len(available) == 1 else "auto"

    async def read(self, goal: str, *, window: Record | None = None, **conditions: Any) -> Record:
        engine = self.engine(goal)
        task = {
            "business": True, "task_id": self.next_id(), "goal": goal,
            "question": goal, "query_spec": self.scope, "extra_params": conditions,
            "source_hint": engine, "exclude_sources": self.request.source.exclude,
            "required_source": self.request.source.required, "preferred_source": self.request.source.preferred,
            "window_ref": window or {},
        }
        state = {"task": task, "turn_id": self.cfg["turn_id"]}
        try:
            result = await QueryExecutor().ainvoke(state, {"configurable": self.cfg})
            return {**result["evidence"], "kind": goal}
        except (TimeoutError, PermissionError, ValueError, RuntimeError) as exc:
            timed_out = isinstance(exc, TimeoutError)
            return {
                "kind": goal, "evidence_id": f"{self.cfg['turn_id']}.{task['task_id']}",
                "task_id": task["task_id"],
                "status": "timeout" if timed_out else "unavailable",
                "error": "业务读取超时。" if timed_out else "当前条件下数据不可用，无法核验该项。",
                "expected_source": engine, "scope": self.scope, "window": window or {}, "rows": [],
            }

    async def anchor(self, metric: str) -> Record:
        scope = self.request.scope
        latest = getattr(self.request, "window_mode", "auto") == "latest"
        previous = None if latest else self.reference("latest", date=scope.date, slot=scope.slot)
        if previous:
            return previous
        if self.refs and not latest:
            raise ValueError("所引用结果未包含符合要求的完整起报窗口，未取用新窗口。")
        self.engine("latest")
        cache = self.cfg.setdefault("window_cache", {})
        requested = None if latest else scope.slot
        day = None if latest else scope.date
        key = (self.cfg["turn_id"], tuple(sorted(self.scope.items())), metric, day, requested)
        # Concurrent calls await the same task. Failed reads are never reusable evidence.
        if key not in cache:
            cache[key] = asyncio.create_task(self.read(
                "latest", query="completed", metric=metric, date=day, slot=requested,
            ))
        pending = cache[key]
        try:
            ev = await pending
            if ev.get("status") == "ok":
                if ((scope.slot and ev["window"].get("slot") != scope.slot)
                        or (scope.date and ev["window"].get("date") != scope.date)):
                    from app.agents.analysis.operators._common import slot_to_time_label
                    actual_slot = ev["window"].get("slot")
                    actual_txt = (
                        f"{ev['window'].get('date', '')} {slot_to_time_label(int(actual_slot))}（第 {actual_slot} 段）".strip()
                        if actual_slot is not None else "未知时刻"
                    )
                    raise ValueError(f"最新完整实时窗口为 {actual_txt}，与指定时段不符，不能用历史表替代实时读数。")
                return deepcopy(ev)
            return ev
        finally:
            if (pending.cancelled() or pending.exception() or pending.result().get("status") != "ok"):
                if cache.get(key) is pending:
                    cache.pop(key, None)

    async def coverage_proof(self, history: Record, days: int) -> Record:
        """One aggregate proves set equality when daily observed counts coincide."""
        self.engine("coverage")
        window, metric = history["window"], history["metric"]
        base, spec = build_multi_day_history_sql(self.scope, window, days, False, metric)
        engine = history["expected_source"]
        if engine not in self.allowed or engine not in ("hive", "mysql"):
            raise ValueError("无法使用原汇总来源核实网格集合。")
        filters = ["p.`date` BETWEEN :start_date AND :end_date", "p.slot = :slot", spec.valid_expr]
        filters += [f"g.{key} = :{key}" for key in REGION_KEYS if key in self.scope]
        sql = (
            "SELECT COUNT(DISTINCT p.grid_id) AS union_count, COUNT(*) AS observed_total "
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id WHERE "
            + " AND ".join(filters) + " LIMIT 1"
        )
        settings = self.cfg.get("settings")
        cap = (
            max(1, min(60, int(getattr(settings, "hive_query_timeout_sec", 30) or 30)))
            if engine == "hive"
            else 10
        )
        deadline = self.cfg.get("deadline")
        remaining = max(1, int(math.ceil(deadline - time.monotonic()))) if isinstance(deadline, (int, float)) else cap
        sql_tool = resolve_sql_tool(self.cfg.get("tools") or {})
        if sql_tool is None:
            raise ValueError("当前未注册 SQL 查询工具，无法完成覆盖证明。")
        result = await sql_tool.aexecute({
            "engine": engine, "sql": sql, "params": base["params"], "limit": 1,
            "method": "template", "timeout_s": min(cap, remaining),
        })
        task_id = self.next_id()
        actual_engine = str(result.get("engine") or engine)
        trace = {
            "step": 1, "task_id": task_id, "tool": SQL_TOOL_NAME, "strategy": "template", "engine": actual_engine,
            "sql": result.get("sql", sql), "params": base["params"], "source": result.get("source"),
            "status": "ok" if result["status"] == "ok" else "failed",
            "elapsed_ms": result.get("elapsed_ms") or 0.0, "row_count": len(result.get("rows") or []),
            "summary": "核实各日有效网格并集大小与观测总数",
        }
        return {
            "kind": "coverage", "task_id": task_id, "evidence_id": f"{self.cfg['turn_id']}.{task_id}",
            "status": result["status"], "error": result.get("error", ""), "metric": metric,
            "rows": result.get("rows", []), "scope": self.scope, "window": window, "unit": "",
            "mode": result.get("mode"), "expected_source": actual_engine, "engine": actual_engine,
            "actual_source": result.get("source"),
            "sql": result.get("sql", sql), "params": base["params"], "method": "template",
            "coverage": {"days": days}, "certified": result["status"] == "ok",
            "trace": trace, "strategy": "template", "data_time": result.get("data_time"),
            "semantic": {"tables": ["dws_panel", "dim_grid"]},
        }
