"""Stage 5: Compute verifiable facts from returned rows and build ResultTable + ChartSpec."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import build_table_and_spec, sanitize_rows, sanitize_value
from app.agents.graph.events import emit_partial, emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.semantic.metrics import METRIC_REGISTRY

_MARK_LABELS: dict[str, str] = {
    "bar_horizontal": "横向条形图",
    "bar": "柱状图",
    "line": "折线图",
    "area": "面积图",
    "kpi": "指标卡",
    "single": "指标卡",
    "pie": "饼图",
    "scatter": "散点图",
    "table": "数据表",
    "none": "无图表",
}

_TIME_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "slot",
        "target_slot",
        "p96",
        "date",
        "data_date",
        "target_date",
        "window_start",
        "window_end",
        "time_label",
    }
)

_SPATIAL_FINEST_ORDER: tuple[str, ...] = ("grid_id", "street", "district")

_EXPLICIT_DIMENSION_KEYS: frozenset[str] = frozenset(
    {"build_year", "year", "operator", "pile_type", "status", "v2g_capable", "swap_station", "big_grid_id"}
)

_OPEN_SQL_COLUMN_META: dict[str, dict[str, str]] = {
    "build_year": {"label": "建成年份", "unit": "", "role": "dimension"},
    "year": {"label": "年份", "unit": "", "role": "dimension"},
    "operator": {"label": "运营商", "unit": "", "role": "dimension"},
    "pile_type": {"label": "桩型", "unit": "", "role": "dimension"},
    "status": {"label": "状态", "unit": "", "role": "dimension"},
    "v2g_capable": {"label": "V2G 能力", "unit": "", "role": "dimension"},
    "total_power_kw": {"label": "总额定功率", "unit": "kW", "role": "measure"},
    "rated_power_kw": {"label": "额定功率", "unit": "kW", "role": "measure"},
    "device_count": {"label": "设备条数", "unit": "条", "role": "measure"},
    "station_count": {"label": "充电站数", "unit": "座", "role": "measure"},
}

_MEASURE_SUFFIXES: tuple[str, ...] = (
    "_kw",
    "_kwh",
    "_count",
    "_rate",
    "_ratio",
    "_score",
    "_share",
    "_pct",
)


def _is_dimension_column(key: str, rows: list[dict[str, Any]]) -> bool:
    if key in _EXPLICIT_DIMENSION_KEYS:
        return True
    if key in _TIME_FIELD_KEYS or key in METRIC_REGISTRY or key in ("lng", "lat", "numerator", "denominator", "metric_value"):
        return False
    if key.endswith(_MEASURE_SUFFIXES):
        return False
    sample_vals = [r.get(key) for r in rows if r.get(key) is not None]
    if sample_vals and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in sample_vals):
        return False
    return True


def _distinct_count(rows: list[dict[str, Any]], key: str) -> int:
    return len({r.get(key) for r in rows if r.get(key) is not None})


def _select_preferred_x_field(
    rows: list[dict[str, Any]],
    query_specs: list[dict[str, Any]],
) -> str | None:
    if len(rows) <= 1:
        return None
    col_keys = list(rows[0].keys())
    time_cols = [k for k in col_keys if k in _TIME_FIELD_KEYS]
    if any(_distinct_count(rows, k) > 1 for k in time_cols):
        return None

    dim_cols = [k for k in col_keys if _is_dimension_column(k, rows)]
    if not dim_cols:
        return None
    if len(dim_cols) == 1 and not time_cols:
        return None

    # Prefer the finest spatial grain that actually varies across rows (e.g. street over constant district)
    for spatial_key in _SPATIAL_FINEST_ORDER:
        if spatial_key in dim_cols and _distinct_count(rows, spatial_key) > 1:
            return spatial_key

    # Next prefer the finest explicit group_by dimension from QuerySpec that varies
    if query_specs:
        group_by = list(query_specs[0].get("group_by") or [])
        for gkey in reversed(group_by):
            if gkey in dim_cols and _distinct_count(rows, gkey) > 1:
                return str(gkey)

    # Otherwise choose the varying dimension with the highest cardinality (avoiding constant prefix dims)
    varying_dims = [k for k in dim_cols if _distinct_count(rows, k) > 1]
    if varying_dims:
        return max(varying_dims, key=lambda k: (_distinct_count(rows, k), dim_cols.index(k)))
    return None


def _chart_tags(chart_spec: dict[str, Any] | None, row_count: int) -> list[str]:
    spec = chart_spec or {}
    mark = str(spec.get("mark") or "table")
    tags = [_MARK_LABELS.get(mark, mark), f"{row_count} 行"]
    if spec.get("highlights"):
        tags.append("故障窗口标注")
    return tags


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
        step_rec = emit_step(
            "analyze",
            "skipped",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            detail="边界回复无需指标计算",
            title="特征提取与自动选图",
            tags=["边界说明", "无图表"],
        )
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
        row_count = int((table or {}).get("row_count") or 0)
        step_rec = emit_step(
            "analyze",
            "ok",
            elapsed_ms=elapsed_ms,
            detail=f"完成剧本结果规整（{row_count} 行）",
            title="特征提取与自动选图",
            tags=_chart_tags(chart_spec, row_count),
        )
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
        is_slot_ranking = (
            state.get("intent") == "ranking"
            and len(rows) > 1
            and "slot" in rows[0]
        )
        mark_hint = "bar_horizontal" if is_slot_ranking else None

    highlights: list[dict[str, Any]] = []
    if (
        rows
        and target_date == "2026-09-07"
        and any("slot" in r for r in rows)
        and len(rows) > 1
        and mark_hint != "bar_horizontal"
    ):
        highlights.append({"field": "slot", "from": 69, "to": 80, "label": "故障窗口 17:00-20:00"})

    preferred_x = _select_preferred_x_field(rows, query_specs)
    preferred_y: str | None = None
    if rows:
        row_keys = list(rows[0].keys())
        if preferred_x is None and len(row_keys) >= 2 and all(
            not _is_dimension_column(k, rows) and k not in _TIME_FIELD_KEYS for k in row_keys
        ):
            preferred_x = row_keys[0]
            preferred_y = row_keys[1]
        elif preferred_x is not None and len(row_keys) >= 2:
            measure_candidates = [k for k in row_keys if k != preferred_x and not _is_dimension_column(k, rows) and k not in _TIME_FIELD_KEYS]
            if measure_candidates:
                preferred_y = measure_candidates[0]

    extra_meta = (
        {k: _OPEN_SQL_COLUMN_META[k] for k in rows[0].keys() if k in _OPEN_SQL_COLUMN_META}
        if rows
        else None
    )
    table, chart_spec = build_table_and_spec(
        rows,
        title=title,
        unit=unit,
        mark_hint=mark_hint,
        x_field=("slot" if mark_hint == "line" else None) if route == "forecast" else preferred_x,
        y_field=metric_key if route == "forecast" else preferred_y,
        highlights=highlights,
        metric_meta=extra_meta or None,
    )

    row_facts = _compute_row_facts(rows, metric_key)
    merged_facts = sanitize_value({**dict(state.get("facts") or {}), **row_facts})

    emit_partial(table=table, chart_spec=chart_spec)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    step_rec = emit_step(
        "analyze",
        "ok",
        elapsed_ms=elapsed_ms,
        detail=f"提取结构化表格与图表规格（{len(rows)} 行）",
        title="特征提取与自动选图",
        tags=_chart_tags(chart_spec, len(rows)),
    )
    return {
        "results": rows,
        "facts": merged_facts,
        "table": table,
        "chart_spec": chart_spec,
        "steps": upsert_step(steps, step_rec),
    }


__all__ = ["analyze_node"]
