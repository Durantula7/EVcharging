"""Automatic chart selector, ResultTable/ChartSpec builder, legacy chart adapter, and P1 link generator (Role C)."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Literal

from app.agents.semantic.metrics import METRIC_REGISTRY
from app.schemas.chat import ChatChartType

ChartType = Literal["single", "bar_horizontal", "line", "table"]

_TIME_FIELDS: frozenset[str] = frozenset(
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

_COMMON_COLUMN_META: dict[str, tuple[str, str, str]] = {
    "slot": ("时段", "", "time"),
    "target_slot": ("目标时段", "", "time"),
    "time_label": ("时间", "", "time"),
    "date": ("日期", "", "time"),
    "data_date": ("日期", "", "time"),
    "target_date": ("目标日期", "", "time"),
    "window_start": ("窗口开始", "", "time"),
    "window_end": ("窗口结束", "", "time"),
    "district": ("行政区", "", "dimension"),
    "street": ("街道", "", "dimension"),
    "grid_id": ("网格ID", "", "dimension"),
    "group_rank": ("组内名次", "", "dimension"),
    "build_year": ("建成年份", "", "dimension"),
    "operator": ("运营商", "", "dimension"),
    "station_id": ("场站ID", "", "dimension"),
    "pile_type": ("桩型", "", "dimension"),
    "status": ("状态", "", "dimension"),
    "total_power_kw": ("总额定功率", "kW", "measure"),
    "device_count": ("设备数", "台", "measure"),
    "series": ("序列", "", "dimension"),
    "metric_key": ("口径指标", "", "dimension"),
    "group_key": ("桩型分组", "", "dimension"),
    "risk": ("风险等级", "", "dimension"),
    "source_table": ("来源表", "", "dimension"),
    "note": ("备注", "", "dimension"),
    "actual_kw": ("实际负荷", "kW", "measure"),
    "baseline_kw": ("基线负荷", "kW", "measure"),
    "wape": ("加权绝对百分比误差", "ratio", "measure"),
    "baseline_wape": ("同段均值基线 WAPE", "ratio", "measure"),
    "mae_kw": ("平均绝对误差", "kW", "measure"),
    "rmse_kw": ("均方根误差", "kW", "measure"),
    "missing_count": ("缺测网格数", "个", "measure"),
    "quality": ("数据质量", "", "dimension"),
    "placeholder": ("占位数据", "", "dimension"),
    "online_pile_count": ("在线充电桩数", "根", "measure"),
    "observed_vehicle_count": ("车侧有效网格", "个", "measure"),
    "stale": ("是否断流", "", "dimension"),
    "valid_count": ("有效配对网格", "个", "measure"),
    "expected_count": ("应测网格", "个", "measure"),
    "observed_count": ("网侧有效网格", "个", "measure"),
    "prediction_only_count": ("仅预测网格", "个", "measure"),
    "prediction_only_kw": ("未配对预测负荷", "kW", "measure"),
    "absolute_error_kw": ("绝对误差", "kW", "measure"),
    "paired_predicted_kw": ("配对预测负荷", "kW", "measure"),
    "paired_actual_kw": ("配对实测负荷", "kW", "measure"),
    "paired_kw": ("配对预测负荷", "kW", "measure"),
    "full_total_kw": ("全量预测负荷", "kW", "measure"),
    "forecast_total_kw": ("全量预测负荷", "kW", "measure"),
    "relative_error": ("相对误差", "ratio", "measure"),
    "experiment": ("预测模式", "", "dimension"),
    "model_name": ("预测模型", "", "dimension"),
    "batch_id": ("发布批次", "", "dimension"),
    "lower_kw": ("误差带下界", "kW", "measure"),
    "upper_kw": ("误差带上界", "kW", "measure"),
    "threshold": ("规则阈值", "ratio", "measure"),
    "rule_id": ("规则编号", "", "dimension"),
    "overload_threshold": ("过载阈值", "ratio", "measure"),
    "queue_threshold": ("排队阈值", "ratio", "measure"),
    "issued_at": ("发布时间", "", "time"),
    "error_kw": ("预测减实测", "kW", "measure"),
    "baseline_load_kw": ("基线负荷", "kW", "measure"),
    "predicted_kw": ("预测负荷", "kW", "measure"),
    "predicted_charge_load_kw": ("预测负荷", "kW", "measure"),
    "predicted_charging_veh_count": ("预测充电车数", "辆", "measure"),
    "actual_window_load_kw": ("实际窗口负荷", "kW", "measure"),
    "baseline_window_load_kw": ("基线窗口负荷", "kW", "measure"),
    "deviation_kw": ("负荷偏差", "kW", "measure"),
    "deviation_pct": ("偏差比例", "ratio", "measure"),
    "delta_kw": ("实时-离线差值", "kW", "measure"),
    "delta_pct": ("差值比例", "ratio", "measure"),
    "missing_power_count": ("网侧缺测数", "条", "measure"),
    "missing_vehicle_count": ("车侧缺测数", "条", "measure"),
    "missing_pile_count": ("桩侧缺测数", "条", "measure"),
    "total_count": ("总记录数", "条", "measure"),
    "total_grid_slots": ("网格时段数", "条", "measure"),
    "high_gap_grid_count": ("高缺口网格数", "个", "measure"),
    "avg_gap_score": ("平均缺口得分", "score", "measure"),
    "numerator": ("分子", "", "measure"),
    "denominator": ("分母", "", "measure"),
    "metric_value": ("指标值", "ratio", "measure"),
    "demand_score": ("需求得分", "score", "measure"),
    "supply_score": ("供给得分", "score", "measure"),
    "pressure_score": ("压力得分", "score", "measure"),
    "lng": ("经度", "", "measure"),
    "lat": ("纬度", "", "measure"),
}


def slot_to_time_label(slot: int) -> str:
    """Convert 1-based slot (1..96) to HH:MM label (`1 -> 00:00`, `73 -> 18:00`)."""
    clamped = max(1, min(96, int(slot)))
    minutes = (clamped - 1) * 15
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def sanitize_value(value: Any) -> Any:
    """Convert NaN/Inf floats and Decimals into JSON-safe values (`None` for non-finite)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_value(v) for v in value]
    return value


def sanitize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sanitize every cell across a list of row dicts, eliminating any NaN/Inf."""
    return [{k: sanitize_value(v) for k, v in row.items()} for row in rows]


def select_chart_type(rows: list[dict[str, Any]]) -> ChartType:
    """Select chart type deterministically from result table shape."""
    if not rows:
        return "table"
    cols = list(rows[0].keys())
    if len(rows) == 1 and len(cols) <= 2:
        return "single"
    if any(c in ("slot", "p96", "data_date") for c in cols):
        return "line"
    if len(cols) == 2 and len(rows) <= 15:
        return "bar_horizontal"
    return "table"


def build_dashboard_link(
    *,
    focus: str | None = None,
    street: str | None = None,
    slot: int | None = None,
    grid: str | None = None,
) -> dict[str, Any]:
    """Build P2 -> P1 URL linkage payload (`/?focus=&street=&slot=&grid=`)."""
    link: dict[str, Any] = {}
    if focus:
        link["focus"] = focus
    if street:
        link["street"] = street
    if slot is not None:
        link["slot"] = slot
    if grid:
        link["grid"] = grid
    return link


def _infer_column_meta(
    key: str,
    rows: list[dict[str, Any]],
    *,
    default_unit: str = "",
    metric_meta: dict[str, dict[str, str]] | None = None,
) -> dict[str, str]:
    if metric_meta and key in metric_meta:
        custom = metric_meta[key]
        return {
            "key": key,
            "label": str(custom.get("label") or key),
            "unit": str(custom.get("unit") if custom.get("unit") is not None else default_unit),
            "role": str(custom.get("role") or "measure"),
        }

    if key in _COMMON_COLUMN_META:
        label, unit, role = _COMMON_COLUMN_META[key]
        return {"key": key, "label": label, "unit": unit, "role": role}

    if key in METRIC_REGISTRY:
        m = METRIC_REGISTRY[key]
        return {"key": key, "label": m.label, "unit": m.unit, "role": "measure"}

    if key in _TIME_FIELDS:
        return {"key": key, "label": key, "unit": "", "role": "time"}

    sample_vals = [r.get(key) for r in rows if r.get(key) is not None]
    is_numeric = bool(sample_vals) and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in sample_vals
    )
    if is_numeric or key.endswith(("_kw", "_kwh", "_count", "_rate", "_ratio", "_score", "_share")):
        return {"key": key, "label": key, "unit": default_unit, "role": "measure"}

    return {"key": key, "label": key, "unit": "", "role": "dimension"}


def _normalize_highlights(highlights: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in highlights or []:
        if not isinstance(item, dict):
            continue
        from_val = item.get("from", item.get("from_"))
        out.append(
            {
                "field": str(item.get("field") or "slot"),
                "from": sanitize_value(from_val),
                "to": sanitize_value(item.get("to")),
                "label": str(item.get("label") or ""),
            }
        )
    return out


def build_table_and_spec(
    rows: list[dict[str, Any]],
    *,
    title: str,
    unit: str = "",
    mark_hint: str | None = None,
    x_field: str | None = None,
    y_field: str | None = None,
    color_field: str | None = None,
    highlights: list[dict[str, Any]] | None = None,
    alternatives: list[str] | None = None,
    metric_meta: dict[str, dict[str, str]] | None = None,
    sort: str | None = None,
    top_n: int | None = None,
    truncated: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build `ResultTable`-compatible dict and `ChartSpec`-compatible dict with zero NaN/Inf."""
    clean_rows = sanitize_rows(rows)

    col_keys: list[str] = []
    seen_keys: set[str] = set()
    for row in clean_rows:
        for k in row.keys():
            if k not in seen_keys:
                seen_keys.add(k)
                col_keys.append(k)

    columns = [
        _infer_column_meta(k, clean_rows, default_unit=unit, metric_meta=metric_meta)
        for k in col_keys
    ]

    time_cols = [c["key"] for c in columns if c["role"] == "time"]
    dim_cols = [c["key"] for c in columns if c["role"] == "dimension"]
    measure_cols = [c["key"] for c in columns if c["role"] == "measure"]

    eff_x = x_field if x_field in time_cols or x_field in dim_cols else None
    if eff_x is None:
        if time_cols:
            eff_x = "slot" if "slot" in time_cols else time_cols[0]
        elif dim_cols:
            eff_x = dim_cols[0]

    eff_y = y_field
    if eff_y is None:
        if measure_cols:
            eff_y = measure_cols[0]
        elif len(col_keys) >= 2:
            eff_y = col_keys[1] if col_keys[0] == eff_x else col_keys[0]
        elif col_keys:
            eff_y = col_keys[0]

    if eff_x == eff_y:
        eff_x = None

    eff_mark = mark_hint
    if eff_mark is None:
        if not clean_rows:
            eff_mark = "table"
        elif len(clean_rows) == 1 and len(measure_cols) <= 1 and len(time_cols) + len(dim_cols) <= 1:
            eff_mark = "kpi"
        elif eff_x in time_cols:
            eff_mark = "line"
        elif dim_cols and len(measure_cols) >= 2 and len(clean_rows) >= 2:
            eff_mark = "table"
        elif dim_cols and measure_cols and len(clean_rows) <= 15:
            eff_mark = "bar_horizontal"
        else:
            eff_mark = "table"

    eff_unit = unit
    if not eff_unit and eff_y:
        for col in columns:
            if col["key"] == eff_y and col["unit"]:
                eff_unit = col["unit"]
                break

    encoding: dict[str, Any] = {"x": eff_x}
    if eff_y:
        encoding["y"] = eff_y
    if color_field:
        encoding["color"] = color_field

    if alternatives is not None:
        eff_alternatives = list(alternatives)
    else:
        eff_alternatives = _default_alternatives(
            eff_mark,
            is_time=eff_x in time_cols if eff_x else False,
            row_count=len(clean_rows),
            measure_count=len(measure_cols),
        )

    table_dict: dict[str, Any] = {
        "columns": columns,
        "rows": clean_rows,
        "row_count": len(clean_rows),
        "truncated": bool(truncated or len(clean_rows) >= 500),
    }

    chart_spec_dict: dict[str, Any] = {
        "mark": eff_mark,
        "encoding": encoding,
        "sort": sort,
        "top_n": top_n,
        "unit": eff_unit,
        "title": title,
        "highlights": _normalize_highlights(highlights),
        "alternatives": eff_alternatives,
    }
    return table_dict, chart_spec_dict


def _default_alternatives(
    mark: str,
    *,
    is_time: bool,
    row_count: int,
    measure_count: int,
) -> list[str]:
    if row_count == 0:
        return []
    if mark == "kpi":
        return ["table"]
    if is_time:
        candidates = ["line", "area", "bar", "table"]
        if measure_count >= 2:
            candidates.insert(3, "scatter")
    else:
        candidates = ["bar_horizontal", "bar", "table"]
        if row_count <= 8:
            candidates.insert(2, "pie")
        if measure_count >= 2:
            candidates.insert(2, "scatter")
    return [c for c in candidates if c != mark]


def legacy_chart(
    table: dict[str, Any] | None,
    chart_spec: dict[str, Any] | None,
) -> tuple[ChatChartType, dict[str, Any] | None]:
    """Derive exact §10.6 `(chart_type, chart)` payload from `ResultTable` + `ChartSpec`."""
    if not table or not chart_spec:
        return "none", None

    rows = sanitize_rows(list(table.get("rows") or []))
    if not rows:
        return "none", None

    mark = str(chart_spec.get("mark") or "table").lower()
    if mark == "none":
        return "none", None

    title = str(chart_spec.get("title") or "")
    unit = str(chart_spec.get("unit") or "")
    encoding = dict(chart_spec.get("encoding") or {})
    columns = list(table.get("columns") or [])
    col_keys = [str(c.get("key")) for c in columns if c.get("key")] or list(rows[0].keys())

    x_field = encoding.get("x")
    y_field = encoding.get("y")
    color_field = encoding.get("color")

    if not y_field:
        measure_keys = [c["key"] for c in columns if c.get("role") == "measure"]
        y_field = measure_keys[0] if measure_keys else (col_keys[1] if len(col_keys) > 1 else col_keys[0])
    if not x_field:
        x_field = col_keys[0]

    # Single KPI card
    if mark in ("kpi", "single"):
        first = rows[0]
        label_val = first.get(x_field) if x_field != y_field and first.get(x_field) is not None else title
        if first.get("date") and first.get("slot") is not None:
            try:
                label_val = f"{first['date']} {slot_to_time_label(int(first['slot']))}"
            except (TypeError, ValueError):
                pass
        elif x_field in ("slot", "target_slot") and isinstance(first.get(x_field), (int, float)):
            try:
                label_val = slot_to_time_label(int(first[x_field]))
            except (TypeError, ValueError):
                pass
        return "single", {
            "title": title,
            "unit": unit,
            "rows": [
                {
                    "label": str(label_val),
                    "value": sanitize_value(first.get(y_field)),
                }
            ],
        }

    # Time-series line (supports both single-series and multi-series via color_field or extra measures)
    is_time_x = x_field in _TIME_FIELDS or any(
        c.get("key") == x_field and c.get("role") == "time" for c in columns
    )
    if mark in ("line", "area") or (mark == "bar" and is_time_x):
        return "line", _build_legacy_line_payload(
            rows=rows,
            columns=columns,
            title=title,
            unit=unit,
            x_field=x_field,
            y_field=y_field,
            color_field=color_field,
        )

    # Bar / horizontal bar (and small pie mapped to bar_horizontal for legacy §10.6 compatibility)
    if mark in ("bar_horizontal", "bar") or (mark == "pie" and len(rows) <= 15):
        legacy_rows = []
        for idx, row in enumerate(rows):
            raw_x = row.get(x_field)
            if x_field in ("slot", "target_slot") and raw_x is not None:
                try:
                    raw_x = slot_to_time_label(int(raw_x))
                    if row.get("date"):
                        raw_x = f"{row['date']} {raw_x}"
                except (TypeError, ValueError):
                    pass
            if raw_x is None:
                raw_x = f"项{idx + 1}"
            legacy_rows.append(
                {
                    "label": str(raw_x),
                    "value": sanitize_value(row.get(y_field)),
                }
            )
        return "bar_horizontal", {
            "title": title,
            "unit": unit,
            "rows": legacy_rows,
        }

    # Table (covers mark=="table", "scatter", large tables)
    legacy_cols = [
        {
            "key": str(c.get("key") or ""),
            "label": str(c.get("label") or c.get("key") or ""),
            "unit": str(c.get("unit") or ""),
        }
        for c in columns
    ]
    return "table", {
        "title": title,
        "unit": unit,
        "columns": legacy_cols,
        "rows": rows,
    }


def _build_legacy_line_payload(
    *,
    rows: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    title: str,
    unit: str,
    x_field: str,
    y_field: str,
    color_field: str | None,
) -> dict[str, Any]:
    if color_field and any(color_field in r for r in rows):
        # Long-format multi-series -> pivot by x_field while preserving order
        x_order: list[Any] = []
        grouped: dict[Any, dict[str, Any]] = {}
        series_names: list[str] = []
        time_labels: dict[Any, str] = {}

        for r in rows:
            xv = r.get(x_field)
            sv = str(r.get(color_field) or "默认")
            yv = sanitize_value(r.get(y_field))
            if xv not in grouped:
                grouped[xv] = {}
                x_order.append(xv)
            if sv not in series_names:
                series_names.append(sv)
            grouped[xv][sv] = yv
            if r.get("time_label"):
                time_labels[xv] = str(r["time_label"])

        primary_series = series_names[0] if series_names else ""
        points: list[dict[str, Any]] = []
        for xv in x_order:
            t_label = time_labels.get(xv) or (
                slot_to_time_label(int(xv))
                if x_field in ("slot", "target_slot") and isinstance(xv, (int, float))
                else str(xv)
            )
            pt: dict[str, Any] = {
                "slot": int(xv) if x_field in ("slot", "target_slot") and xv is not None else xv,
                "time_label": t_label,
                "value": grouped[xv].get(primary_series),
                "series": dict(grouped[xv]),
            }
            points.append(pt)

        series_list = [
            {
                "name": sname,
                "points": [
                    {
                        "slot": pt["slot"],
                        "time_label": pt["time_label"],
                        "value": grouped[xv].get(sname),
                    }
                    for xv, pt in zip(x_order, points)
                ],
            }
            for sname in series_names
        ]
        return {
            "title": title,
            "unit": unit,
            "points": points,
            "series": series_list,
        }

    # Single-series or wide-format multi-measure line
    measure_keys = [
        str(c["key"])
        for c in columns
        if c.get("role") == "measure" and c.get("key") not in ("slot", "target_slot")
    ]
    points = []
    for r in rows:
        xv = r.get(x_field)
        t_label = str(r["time_label"]) if r.get("time_label") else (
            slot_to_time_label(int(xv))
            if x_field in ("slot", "target_slot") and isinstance(xv, (int, float))
            else str(xv)
        )
        pt = {
            "slot": int(xv) if x_field in ("slot", "target_slot") and xv is not None else xv,
            "time_label": t_label,
            "value": sanitize_value(r.get(y_field)),
        }
        for mk in measure_keys:
            if mk != y_field and mk in r:
                pt[mk] = sanitize_value(r.get(mk))
        points.append(pt)

    payload: dict[str, Any] = {
        "title": title,
        "unit": unit,
        "points": points,
    }
    if len(measure_keys) > 1:
        col_label_map = {str(c.get("key")): str(c.get("label") or c.get("key")) for c in columns}
        payload["series"] = [
            {
                "name": col_label_map.get(mk, mk),
                "key": mk,
                "points": [
                    {
                        "slot": pt["slot"],
                        "time_label": pt["time_label"],
                        "value": sanitize_value(r.get(mk)),
                    }
                    for r, pt in zip(rows, points)
                ],
            }
            for mk in measure_keys
        ]
    return payload


__all__ = [
    "ChartType",
    "build_dashboard_link",
    "build_table_and_spec",
    "legacy_chart",
    "sanitize_rows",
    "sanitize_value",
    "select_chart_type",
    "slot_to_time_label",
]
