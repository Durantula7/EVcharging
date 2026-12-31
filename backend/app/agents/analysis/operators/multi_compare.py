"""Summarize the single completed realtime window selected by the reader."""
from __future__ import annotations

from typing import Any

from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify, metric_label, metric_unit, safe_float, safe_int, slot_to_time_label,
)
from app.agents.analysis.registry import BaseAnalysisOperator


class MultiCompareOperator(BaseAnalysisOperator):
    # Retain the operator id used by stored v2 evidence.
    op_id = "multi_compare"
    title = "当前完整窗口实测"
    description = "汇总单个已完成窗口的实测值与覆盖情况。"

    def compute(self, evidence_map: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        if len(evidence_map) != 1 or params.get("mode", "current") != "current":
            raise ValueError("实时汇总只支持一个已完成窗口。")
        ev, = evidence_map.values()
        rows = ev.get("rows") or []
        if len(rows) != 1:
            raise ValueError("须提供单个窗口的一行实测数据。")
        row = rows[0]
        metric = params.get("metric") or ev.get("metric")
        unit = ev.get("unit") or params.get("unit") or metric_unit(metric)
        val = safe_float(row.get(metric))
        if val is None:
            raise ValueError(f"当前窗口缺少有效的 {metric} 数值。")

        win = dict(ev.get("window") or {})
        date_val = row.get("date") or win.get("date")
        slot_val = safe_int(row.get("slot") if row.get("slot") is not None else win.get("slot"))
        obs_cnt = safe_int((ev.get("coverage") or {}).get("observed_count", row.get("observed_count")))
        grid_cnt = safe_int(row.get("grid_count", (ev.get("coverage") or {}).get("grid_count")))

        out_row: dict[str, Any] = {}
        if date_val is not None:
            out_row["date"] = str(date_val)
        if slot_val is not None:
            out_row["slot"] = slot_val
            out_row["time_label"] = slot_to_time_label(slot_val)
        for dim in ("district", "street", "grid_id"):
            v = row.get(dim) or (ev.get("scope") or {}).get(dim)
            if v:
                out_row[dim] = v
        out_row[metric] = round(val, 4)
        if obs_cnt is not None:
            out_row["observed_count"] = obs_cnt
        if grid_cnt is not None:
            out_row["grid_count"] = grid_cnt
        for key in ("charge_load_kw", "veh_count", "charging_veh_count", "online_pile_count",
                    "observed_count", "observed_vehicle_count", "missing_power_count", "missing_vehicle_count", "stale"):
            if key in row and key != metric:
                out_row[key] = row[key]

        limitations: list[str] = []
        if obs_cnt is not None and grid_cnt is not None and obs_cnt < grid_cnt:
            limitations.append(
                f"当前窗口有效观测网格 {obs_cnt}/{grid_cnt} 个，存在部分网格缺测。"
            )
        if win.get("stale"):
            limitations.append("实时窗口状态已过期（stale），结果仅代表标注的历史已完成窗口。")

        facts: dict[str, Any] = {
            "mode": "current",
            **{k: win[k] for k in ("stream_state", "run_id", "stale", "window_kind") if k in win},
            "metric": metric,
            "unit": unit,
            "current_value": round(val, 4),
            "item_count": 1,
        }
        if metric == "charge_load_kw" or unit == "kW":
            facts["current_kw"] = round(val, 4)
        if date_val is not None:
            facts["date"] = str(date_val)
        if slot_val is not None:
            facts["slot"] = slot_val
        if obs_cnt is not None:
            facts["observed_count"] = obs_cnt
        if grid_cnt is not None:
            facts["grid_count"] = grid_cnt

        return {
            "rows": [out_row],
            "facts": facts,
            "limitations": limitations,
            "unit": unit,
            "metric": metric,
            "formula": f"单窗口实测 {metric_label(metric)}({metric}) 汇总",
            "certified": True,
            "chart_hint": {
                "mark": "kpi",
                "x": "slot" if slot_val is not None else "date",
                "y": metric,
                "alternatives": ["table"],
            },
        }

    def verify(self, finding: dict[str, Any], evidence_map: dict[str, Any]) -> bool:
        if not check_evidence_basics_for_verify(finding, evidence_map):
            return False
        facts = finding.get("facts") or {}
        try:
            expected = self.compute(evidence_map, {"mode": facts.get("mode"), "metric": finding.get("metric")})
        except (AttributeError, KeyError, TypeError, ArithmeticError, ValueError):
            return False
        return (finding["rows"] == expected["rows"] and isinstance(facts, dict)
                and all(facts.get(k) == value for k, value in expected["facts"].items()))
