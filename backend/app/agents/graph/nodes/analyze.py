"""Stage 5: Compute verifiable facts from returned rows and build ResultTable + ChartSpec."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import build_table_and_spec, sanitize_rows, sanitize_value
from app.agents.graph.events import emit_partial, emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.semantic.metrics import METRIC_REGISTRY


def _safe_num(v: Any) -> float | None:
    sv = sanitize_value(v)
    if isinstance(sv, (int, float)) and not isinstance(sv, bool):
        return float(sv)
    return None


def _compute_row_facts(rows: list[dict[str, Any]], metric_key: str | None) -> dict[str, Any]:
    if not rows:
        return {"row_count": 0}
    col_keys = list(rows[0].keys())
    target_col = metric_key if metric_key and metric_key in col_keys else None
    if target_col is None:
        for k in col_keys:
            if k not in ("slot", "target_slot", "date", "data_date", "target_date", "district", "street", "grid_id", "time_label"):
                if any(_safe_num(r.get(k)) is not None for r in rows):
                    target_col = k
                    break

    facts: dict[str, Any] = {
        "row_count": len(rows),
        "primary_metric": target_col,
    }
    if target_col is None:
        return facts

    nums = [_safe_num(r.get(target_col)) for r in rows]
    valid_nums = [n for n in nums if n is not None]
    if valid_nums:
        facts["min_value"] = min(valid_nums)
        facts["max_value"] = max(valid_nums)
        facts["avg_value"] = round(sum(valid_nums) / len(valid_nums), 4)
        if len(rows) == 1:
            facts["single_value"] = valid_nums[0]
        if "slot" in col_keys or "target_slot" in col_keys:
            slot_key = "slot" if "slot" in col_keys else "target_slot"
            paired = [
                (int(r[slot_key]), _safe_num(r.get(target_col)))
                for r in rows
                if r.get(slot_key) is not None and _safe_num(r.get(target_col)) is not None
            ]
            if paired:
                pk_slot, pk_val = max(paired, key=lambda x: x[1] or 0.0)
                facts["peak_slot"] = pk_slot
                facts["peak_value"] = pk_val
    return facts


async def analyze_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    route = str(state.get("route") or "")
    steps = list(state.get("steps") or [])

    if route == "boundary":
        empty_t, empty_s = build_table_and_spec([], title="请求边界说明", mark_hint="table")
        step_rec = emit_step("analyze", "skipped", elapsed_ms=(time.perf_counter() - t0) * 1000.0, detail="边界回复无需指标计算")
        return {
            "table": empty_t,
            "chart_spec": empty_s,
            "facts": {"row_count": 0},
            "steps": upsert_step(steps, step_rec),
        }

    # Playbook already built its table, chart_spec, and facts
    if route == "playbook":
        table = sanitize_value(state.get("table") or {})
        chart_spec = sanitize_value(state.get("chart_spec") or {})
        facts = sanitize_value(state.get("facts") or {})
        emit_partial(table=table, chart_spec=chart_spec, answer=state.get("answer"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step("analyze", "ok", elapsed_ms=elapsed_ms, detail=f"完成剧本结果规整（{int((table or {}).get('row_count') or 0)} 行）")
        return {
            "table": table,
            "chart_spec": chart_spec,
            "facts": facts,
            "steps": upsert_step(steps, step_rec),
        }

    rows = sanitize_rows(list(state.get("results") or []))
    slots = dict(state.get("slots") or {})
    compiled = dict(state.get("compiled_query") or {})
    query_specs = list(state.get("query_specs") or [])
    metric_key = slots.get("metric")
    if not metric_key and query_specs:
        ms = query_specs[0].get("metrics") or []
        if ms:
            metric_key = ms[0]

    mdef = METRIC_REGISTRY.get(metric_key) if metric_key else None
    unit = compiled.get("unit") or (mdef.unit if mdef else "")
    label = mdef.label if mdef else (metric_key or "查询结果")

    target_date = slots.get("data_date") or state.get("data_time")
    title_scope = (
        slots.get("grid_id")
        or (f"{slots.get('district') or ''}{slots.get('street') or ''}" if slots.get("street") else slots.get("district"))
        or "全市"
    )
    if route == "lookup":
        ltype = (state.get("lookup_params") or {}).get("lookup_type")
        if ltype == "grid_latest":
            title = f"网格 {slots.get('grid_id') or ''} 最新快照"
            unit = unit or "kW"
            mark_hint = "kpi" if len(rows) == 1 else "table"
        elif ltype == "street_daily":
            title = f"{title_scope} {target_date or ''} 日汇总"
            unit = unit or "kWh"
            mark_hint = "kpi" if len(rows) == 1 else "table"
        else:
            title = f"{title_scope} {target_date or ''} 15 分钟负荷曲线"
            unit = unit or "kW"
            mark_hint = "line"
    elif route == "realtime":
        title = f"{title_scope} 实时监控"
        unit = unit or "kW"
        mark_hint = None
    elif route == "forecast":
        query = (state.get("forecast_params") or {}).get("query")
        desc, metric_key, unit = {
            "overview": ("预测误差评估", "wape", "ratio"),
            "series": ("预测与实测负荷", "predicted_kw", "kW"),
            "rules": ("预测预警规则", "threshold", "ratio"),
        }.get(query, ("预测负荷与风险", "predicted_charge_load_kw", "kW"))
        title = f"{title_scope} {target_date or ''} {desc}"
        mark_hint = "line" if query == "series" and len(rows) > 1 else "table"
    else:
        title = f"{title_scope} {label}"
        mark_hint = None

    highlights: list[dict[str, Any]] = []
    if rows and target_date == "2026-09-07" and any("slot" in r for r in rows) and len(rows) > 1:
        highlights.append({"field": "slot", "from": 69, "to": 80, "label": "故障窗口 17:00-20:00"})

    table, chart_spec = build_table_and_spec(
        rows,
        title=title,
        unit=unit,
        mark_hint=mark_hint,
        x_field="slot" if route == "forecast" and mark_hint == "line" else None,
        y_field=metric_key if route == "forecast" else None,
        highlights=highlights,
    )

    row_facts = _compute_row_facts(rows, metric_key)
    merged_facts = sanitize_value({**dict(state.get("facts") or {}), **row_facts})

    emit_partial(table=table, chart_spec=chart_spec)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    step_rec = emit_step("analyze", "ok", elapsed_ms=elapsed_ms, detail=f"提取结构化表格与图表规格（{len(rows)} 行）")
    return {
        "results": rows,
        "facts": merged_facts,
        "table": table,
        "chart_spec": chart_spec,
        "steps": upsert_step(steps, step_rec),
    }


__all__ = ["analyze_node"]
