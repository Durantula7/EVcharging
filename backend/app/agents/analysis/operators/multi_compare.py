"""Generic cross-district / cross-street / cross-slot / current-window comparison operator."""
from __future__ import annotations

import math
from typing import Any

from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify,
    detect_metric_from_rows,
    metric_is_additive,
    metric_label,
    metric_unit,
    safe_float,
    safe_int,
    scope_label,
    slot_to_time_label,
)
from app.agents.analysis.registry import BaseAnalysisOperator

_DIM_CANDIDATES: tuple[str, ...] = (
    "district",
    "street",
    "grid_id",
    "slot",
    "date",
    "data_date",
    "operator",
    "pile_type",
    "group_key",
    "series",
    "label",
)
_TIME_DIMS: frozenset[str] = frozenset({"slot", "date", "data_date"})


def _resolve_metric_and_unit(
    evidence_map: dict[str, Any],
    params: dict[str, Any],
) -> tuple[str, str]:
    units = {
        str(ev["unit"]).strip()
        for ev in evidence_map.values()
        if isinstance(ev, dict) and str(ev.get("unit") or "").strip()
    }
    if len(units) > 1:
        raise ValueError("待比较证据的单位不一致，不能直接横向比较。")

    explicit_metric = str(params.get("metric") or "").strip()
    if not explicit_metric:
        ev_metrics = [
            str(ev["metric"]).strip()
            for ev in evidence_map.values()
            if isinstance(ev, dict) and str(ev.get("metric") or "").strip()
        ]
        if ev_metrics:
            explicit_metric = ev_metrics[0]

    all_rows: list[dict[str, Any]] = []
    for ev in evidence_map.values():
        if isinstance(ev, dict) and ev.get("rows"):
            all_rows.extend(ev["rows"])

    metric = detect_metric_from_rows(all_rows, preferred=explicit_metric or None)
    if not metric:
        raise ValueError("无法识别待比较的数值指标。")

    unit = next(iter(units)) if units else str(params.get("unit") or metric_unit(metric))
    return metric, unit


def _detect_dimension(
    evidence_map: dict[str, Any],
    all_rows: list[dict[str, Any]],
    params: dict[str, Any],
) -> str:
    explicit_dim = str(params.get("group_by") or params.get("dimension") or "").strip()
    if explicit_dim:
        return explicit_dim
    # Check if rows carry a distinguishing dimension column
    for dim in _DIM_CANDIDATES:
        vals = [r.get(dim) for r in all_rows if r.get(dim) is not None and r.get(dim) != ""]
        if len(vals) == len(all_rows) and len({str(v) for v in vals}) > 1:
            return dim
    # If multiple evidence entries each represent a scope/window, synthesize from scope or window
    if len(evidence_map) >= 2:
        scopes = [scope_label(ev.get("scope")) for ev in evidence_map.values() if isinstance(ev, dict)]
        if len(set(scopes)) == len(scopes) and len(scopes) > 1:
            return "scope"
        slots = [
            (ev.get("window") or {}).get("slot")
            for ev in evidence_map.values()
            if isinstance(ev, dict)
        ]
        if all(s is not None for s in slots) and len(set(slots)) > 1:
            return "slot"
    # Fallback to first present dimension column
    for dim in _DIM_CANDIDATES:
        if any(r.get(dim) is not None and r.get(dim) != "" for r in all_rows):
            return dim
    return "item"


def _extract_item_label(
    row: dict[str, Any],
    ev_key: str,
    ev: dict[str, Any],
    dimension: str,
    index: int,
) -> Any:
    if dimension in row and row[dimension] is not None and row[dimension] != "":
        return row[dimension]
    if dimension == "scope":
        lbl = scope_label(ev.get("scope"))
        if lbl != "全市" or not ev_key:
            return lbl
        return ev_key
    if dimension == "slot":
        win_slot = (ev.get("window") or {}).get("slot")
        if win_slot is not None:
            return win_slot
    scope = ev.get("scope") or {}
    for k in ("grid_id", "street", "district"):
        if scope.get(k):
            return scope[k]
    win = ev.get("window") or {}
    if win.get("date") and win.get("slot") is not None:
        return f"{win['date']} slot {win['slot']}"
    return ev_key or f"项{index + 1}"


class MultiCompareOperator(BaseAnalysisOperator):
    """Generic cross-district / cross-street / cross-slot / single current-window comparison operator."""

    op_id = "multi_compare"
    title = "多对象横向对比与单窗汇总"
    description = (
        "支持跨行政区、跨街道、跨时段或多组证据的横向差值、倍数、占比、排名与极值计算，"
        "同时支持单个已完成窗口（current）的实测值汇总。"
    )

    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if not evidence_map:
            raise ValueError("缺少可用于对比或汇总的证据。")

        metric, unit = _resolve_metric_and_unit(evidence_map, params)
        mode_param = str(params.get("mode") or params.get("goal") or "").strip().lower()

        # Collect all rows paired with their source evidence
        paired_rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for ev_key, ev in evidence_map.items():
            if not isinstance(ev, dict):
                continue
            for r in ev.get("rows") or []:
                paired_rows.append((ev_key, ev, r))

        if not paired_rows:
            raise ValueError("证据结果为空，无法完成对比或汇总。")

        is_current = mode_param == "current" or (
            len(paired_rows) == 1 and mode_param != "compare"
        )
        if is_current:
            return self._compute_current(paired_rows[0], metric=metric, unit=unit)

        return self._compute_multi(
            evidence_map,
            paired_rows,
            metric=metric,
            unit=unit,
            params=params,
        )

    def _compute_current(
        self,
        entry: tuple[str, dict[str, Any], dict[str, Any]],
        *,
        metric: str,
        unit: str,
    ) -> dict[str, Any]:
        _ev_key, ev, row = entry
        val = safe_float(row.get(metric))
        if val is None or not math.isfinite(val):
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

    def _compute_multi(
        self,
        evidence_map: dict[str, Any],
        paired_rows: list[tuple[str, dict[str, Any], dict[str, Any]]],
        *,
        metric: str,
        unit: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        all_raw_rows = [r for _, _, r in paired_rows]
        dimension = _detect_dimension(evidence_map, all_raw_rows, params)
        additive = metric_is_additive(metric)

        items: list[dict[str, Any]] = []
        for idx, (ev_key, ev, r) in enumerate(paired_rows):
            val = safe_float(r.get(metric))
            if val is None or not math.isfinite(val):
                raise ValueError(f"待比较记录中存在缺失或无效的 {metric} 数值。")
            lbl = _extract_item_label(r, ev_key, ev, dimension, idx)
            entry: dict[str, Any] = {
                dimension: lbl,
                "_label_str": str(lbl),
                "_value": val,
            }
            if dimension == "slot":
                s_int = safe_int(lbl)
                if s_int is not None and 1 <= s_int <= 96:
                    entry["slot"] = s_int
                    entry["time_label"] = slot_to_time_label(s_int)
            items.append(entry)

        if len(items) < 2:
            raise ValueError("横向对比至少需要 2 条有效记录。")

        # Compute ranking by value descending (tie-break by label string ascending)
        rank_order = sorted(
            range(len(items)),
            key=lambda i: (-items[i]["_value"], items[i]["_label_str"]),
        )
        ranks: dict[int, int] = {orig_i: rank_pos for rank_pos, orig_i in enumerate(rank_order, start=1)}

        values = [it["_value"] for it in items]
        max_idx = rank_order[0]
        min_idx = rank_order[-1]
        max_val = items[max_idx]["_value"]
        min_val = items[min_idx]["_value"]
        mean_val = math.fsum(values) / len(values)
        can_share = additive and all(v >= 0 for v in values)
        total_val = math.fsum(values) if additive else None

        # Output row ordering: chronological for time dimensions unless explicitly sorted by value
        sort_mode = str(params.get("sort") or ("time" if dimension in _TIME_DIMS else "value")).lower()
        if sort_mode == "time" and dimension in _TIME_DIMS:
            display_indices = sorted(
                range(len(items)),
                key=lambda i: (
                    safe_int(items[i][dimension]) if dimension == "slot" and safe_int(items[i][dimension]) is not None else items[i]["_label_str"]
                ),
            )
        else:
            display_indices = rank_order

        out_rows: list[dict[str, Any]] = []
        for idx in display_indices:
            it = items[idx]
            val = it["_value"]
            share_pct = (
                round(100.0 * val / total_val, 2)
                if can_share and total_val is not None and total_val > 0
                else None
            )
            ratio_to_leader = (
                round(val / max_val, 4) if max_val != 0 else None
            )
            row_dict: dict[str, Any] = {
                "rank": ranks[idx],
                dimension: it[dimension],
            }
            if "time_label" in it:
                row_dict["time_label"] = it["time_label"]
            row_dict[metric] = round(val, 4)
            row_dict["diff_from_leader"] = round(val - max_val, 4)
            row_dict["ratio_to_leader"] = ratio_to_leader
            if can_share:
                row_dict["share_pct"] = share_pct
            out_rows.append(row_dict)

        spread = round(max_val - min_val, 4)
        max_to_min_ratio = round(max_val / min_val, 4) if min_val > 0 else None
        limitations: list[str] = []
        if not additive:
            limitations.append(
                f"{metric_label(metric)}({metric}) 为非可加比率/得分指标，不计算总量与占比，仅对比均值、差值与排名。"
            )
        if min_val <= 0:
            limitations.append("最小值小于等于零，极值倍数（最大值÷最小值）无定义，仅展示绝对差值。")

        facts: dict[str, Any] = {
            "mode": "compare",
            "dimension": dimension,
            "sort": sort_mode,
            "metric": metric,
            "unit": unit,
            "additive": additive,
            "item_count": len(out_rows),
            "total": round(total_val, 4) if total_val is not None else None,
            "mean": round(mean_val, 4),
            "max_item": {"label": items[max_idx]["_label_str"], "value": round(max_val, 4)},
            "min_item": {"label": items[min_idx]["_label_str"], "value": round(min_val, 4)},
            "spread": spread,
            "max_to_min_ratio": max_to_min_ratio,
        }
        if len(items) == 2:
            v0, v1 = items[0]["_value"], items[1]["_value"]
            facts["pairwise"] = {
                "first_label": items[0]["_label_str"],
                "first_value": round(v0, 4),
                "second_label": items[1]["_label_str"],
                "second_value": round(v1, 4),
                "diff": round(v0 - v1, 4),
                "ratio": round(v0 / v1, 4) if v1 > 0 else None,
                "diff_pct": round(100.0 * (v0 - v1) / v1, 2) if v1 != 0 else None,
            }

        if dimension in _TIME_DIMS and sort_mode == "time":
            mark = "line"
            alternatives = ["bar", "table"]
        elif len(out_rows) <= 15:
            mark = "bar_horizontal"
            alternatives = ["bar", "pie", "table"] if can_share and len(out_rows) <= 8 else ["bar", "table"]
        else:
            mark = "table"
            alternatives = ["bar_horizontal"]

        formula = (
            f"按 {dimension} 对比 {metric_label(metric)}({metric}) 的排名、极差、极值倍数与占比"
            if can_share
            else f"按 {dimension} 对比 {metric_label(metric)}({metric}) 的排名、极差与均值"
        )
        return {
            "rows": out_rows,
            "facts": facts,
            "limitations": limitations,
            "unit": unit,
            "metric": metric,
            "formula": formula,
            "certified": True,
            "chart_hint": {
                "mark": mark,
                "x": dimension,
                "y": metric,
                "sort": "desc" if sort_mode != "time" else None,
                "alternatives": alternatives,
            },
        }

    def verify(
        self,
        finding: dict[str, Any],
        evidence_map: dict[str, Any],
    ) -> bool:
        if not check_evidence_basics_for_verify(finding, evidence_map):
            return False
        rows = finding.get("rows")
        facts = finding.get("facts")
        if not isinstance(rows, list) or not rows or not isinstance(facts, dict):
            return False

        params: dict[str, Any] = {
            "mode": facts.get("mode", ""),
            "metric": finding.get("metric") or facts.get("metric") or "",
        }
        if facts.get("dimension"):
            params["dimension"] = facts["dimension"]
        if facts.get("sort"):
            params["sort"] = facts["sort"]

        try:
            expected = self.compute(evidence_map, params)
        except (KeyError, TypeError, ArithmeticError, ValueError):
            return False

        exp_rows = expected["rows"]
        exp_facts = expected["facts"]
        metric = expected["metric"]

        if len(rows) != len(exp_rows):
            return False
        if facts.get("mode") != exp_facts["mode"]:
            return False
        if facts.get("item_count") != exp_facts["item_count"]:
            return False

        if exp_facts["mode"] == "current":
            av = safe_float(facts.get("current_value"))
            if av is None or not math.isclose(av, exp_facts["current_value"], abs_tol=1e-3):
                return False
            if "current_kw" in exp_facts and "current_kw" in facts:
                akw = safe_float(facts.get("current_kw"))
                if akw is None or not math.isclose(akw, exp_facts["current_kw"], abs_tol=1e-3):
                    return False
            row_v = safe_float(rows[0].get(metric))
            if row_v is None or not math.isclose(row_v, exp_rows[0][metric], abs_tol=1e-3):
                return False
            return True

        # Multi-item verification
        for k in ("total", "mean", "spread", "max_to_min_ratio"):
            ev = exp_facts[k]
            av = facts.get(k)
            if ev is None:
                if av is not None:
                    return False
            else:
                af = safe_float(av)
                if af is None or not math.isclose(af, float(ev), abs_tol=1e-3):
                    return False

        for k in ("max_item", "min_item"):
            ai = facts.get(k) or {}
            ei = exp_facts[k]
            if ai.get("label") != ei["label"]:
                return False
            af = safe_float(ai.get("value"))
            if af is None or not math.isclose(af, ei["value"], abs_tol=1e-3):
                return False

        if "pairwise" in exp_facts:
            ap = facts.get("pairwise") or {}
            ep = exp_facts["pairwise"]
            for k in ("first_label", "second_label"):
                if ap.get(k) != ep[k]:
                    return False
            for k in ("first_value", "second_value", "diff", "ratio", "diff_pct"):
                ev = ep[k]
                av = ap.get(k)
                if ev is None:
                    if av is not None:
                        return False
                else:
                    af = safe_float(av)
                    if af is None or not math.isclose(af, float(ev), abs_tol=1e-2):
                        return False

        dim = exp_facts["dimension"]
        for ar, er in zip(rows, exp_rows):
            if ar.get("rank") != er["rank"] or ar.get(dim) != er[dim]:
                return False
            for num_k in (metric, "diff_from_leader", "ratio_to_leader", "share_pct"):
                if num_k in er:
                    ev = er[num_k]
                    av = ar.get(num_k)
                    if ev is None:
                        if av is not None:
                            return False
                    else:
                        af = safe_float(av)
                        if af is None or not math.isclose(af, float(ev), abs_tol=1e-2):
                            return False
        return True
