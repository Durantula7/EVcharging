"""Dual forecast risk operator: overload (>90% capacity) + queue (>80% piles).

Reuses `app.services.forecast.WarningThreshold` and `evaluate_grid_warning` so
thresholds and risk classification semantics never drift from P4 forecast rules.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify,
    safe_float,
    safe_int,
)
from app.agents.analysis.registry import BaseAnalysisOperator
from app.services.forecast import WarningThreshold, evaluate_grid_warning

_RISK_PRIORITY = {"overload": 0, "queue": 1, "normal": 2, "missing": 3}
_WARNING_LABELS = {"overload": "过载", "queue": "排队", "normal": "正常", "missing": "缺失"}


def _get_forecast_evidence(evidence_map: dict[str, Any]) -> dict[str, Any]:
    if "forecast" in evidence_map and isinstance(evidence_map["forecast"], dict):
        return evidence_map["forecast"]
    for ev in evidence_map.values():
        if isinstance(ev, dict) and ev.get("rows"):
            first = ev["rows"][0]
            if any(k in first for k in ("predicted_charge_load_kw", "predicted_kw", "overload_threshold", "target_slot")):
                return ev
    raise ValueError("缺少已发布的预测证据（forecast），无法评估预警风险。")


def _extract_pred_load(row: dict[str, Any]) -> float | None:
    for key in ("predicted_charge_load_kw", "predicted_kw", "charge_load"):
        if key in row:
            return safe_float(row.get(key))
    return None


def _extract_pred_veh(row: dict[str, Any]) -> float | None:
    for key in ("predicted_charging_veh_count", "pred_chg_veh", "predicted_veh_count"):
        if key in row:
            return safe_float(row.get(key))
    return None


def _extract_pile_count(row: dict[str, Any]) -> int | None:
    for key in ("pile_count", "pile_cnt"):
        if key in row:
            return safe_int(row.get(key))
    return None


def _resolve_thresholds(
    cells: list[dict[str, Any]],
    params: dict[str, Any],
) -> tuple[WarningThreshold, bool]:
    defaults = WarningThreshold()
    custom_used = False

    # --- Overload threshold ---
    overload_enabled_param = params.get("overload_enabled")
    overload_ratio_param = params.get("overload_ratio")
    if overload_ratio_param is None and params.get("overload_threshold") is not None:
        overload_ratio_param = params.get("overload_threshold")

    if overload_ratio_param is not None:
        custom_used = True
        overload_ratio = safe_float(overload_ratio_param)
        if overload_ratio is None or not 0 < overload_ratio <= 1:
            raise ValueError("过载阈值必须在 (0, 1] 范围内。")
        overload_enabled = True if overload_enabled_param is None else bool(overload_enabled_param)
    elif overload_enabled_param is False:
        custom_used = True
        overload_enabled = False
        overload_ratio = defaults.overload_ratio
    else:
        has_ov_key = any("overload_threshold" in r for r in cells)
        if has_ov_key:
            raw_vals = {r.get("overload_threshold") for r in cells}
            if len(raw_vals) != 1 or None in raw_vals:
                raise ValueError("过载规则未启用或阈值不一致。")
            ov = safe_float(next(iter(raw_vals)))
            if ov is None or not 0 < ov <= 1:
                raise ValueError("过载规则未启用或阈值不一致。")
            overload_ratio = ov
            overload_enabled = True
        else:
            raise ValueError("预测批次缺少实际过载阈值。")

    # --- Queue threshold ---
    has_queue_data = any(
        _extract_pred_veh(r) is not None and (_extract_pile_count(r) or 0) > 0
        for r in cells
    )
    queue_enabled_param = params.get("queue_enabled")
    queue_ratio_param = params.get("queue_ratio")
    if queue_ratio_param is None and params.get("queue_threshold") is not None:
        queue_ratio_param = params.get("queue_threshold")

    if queue_ratio_param is not None:
        custom_used = True
        queue_ratio = safe_float(queue_ratio_param)
        if queue_ratio is None or not 0 < queue_ratio <= 1:
            raise ValueError("排队阈值必须在 (0, 1] 范围内。")
        queue_enabled = True if queue_enabled_param is None else bool(queue_enabled_param)
    elif queue_enabled_param is not None:
        custom_used = True
        queue_enabled = bool(queue_enabled_param)
        queue_ratio = defaults.queue_ratio
        if queue_enabled:
            if not has_queue_data or not all(r.get("queue_threshold") is not None for r in cells):
                raise ValueError("缺少预测充电车数、桩数或实际排队阈值。")
            q_vals = {r["queue_threshold"] for r in cells}
            qv = safe_float(next(iter(q_vals))) if len(q_vals) == 1 else None
            if qv is None or not 0 < qv <= 1:
                raise ValueError("排队规则阈值缺失或不一致。")
            queue_ratio = qv
    else:
        has_q_key = any("queue_threshold" in r for r in cells)
        if has_q_key:
            q_raw = {r.get("queue_threshold") for r in cells}
            if q_raw == {None}:
                queue_enabled = False
                queue_ratio = defaults.queue_ratio
            elif len(q_raw) != 1 or None in q_raw:
                raise ValueError("排队规则阈值不一致。")
            else:
                qv = safe_float(next(iter(q_raw)))
                if qv is None or not 0 < qv <= 1:
                    raise ValueError("排队规则阈值无效。")
                queue_ratio = qv
                queue_enabled = has_queue_data
        else:
            queue_ratio = defaults.queue_ratio
            queue_enabled = False

    if not overload_enabled and not queue_enabled:
        raise ValueError("过载与排队预警规则均未启用。")

    return (
        WarningThreshold(
            overload_ratio=overload_ratio,
            queue_ratio=queue_ratio,
            overload_enabled=overload_enabled,
            queue_enabled=queue_enabled,
        ),
        custom_used,
    )


class ForecastRiskOperator(BaseAnalysisOperator):
    """Deterministic 1..4 slot overload + queue dual forecast risk operator."""

    op_id = "forecast_risk"
    title = "未来时段过载与排队双风控预警"
    description = (
        "复用 P4 预警规则 evaluate_grid_warning 同时评估过载风险（预测负荷 > 容量 × 阈值）"
        "与排队风险（预测充电车数 > 桩数 × 阈值），支持 1~4 时段与自定义阈值。"
    )

    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        forecast = _get_forecast_evidence(evidence_map)
        latest = evidence_map.get("latest")
        if latest and latest.get("scope") is not None and forecast.get("scope") is not None:
            if latest["scope"] != forecast["scope"]:
                raise ValueError("预测与实测的对象范围不一致。")

        allow_placeholder = bool(params.get("allow_placeholder", False))
        if not allow_placeholder and (
            forecast.get("mode") == "placeholder"
            or (forecast.get("coverage") or {}).get("placeholder")
        ):
            raise ValueError("当前仅有占位预测或替代基线，不能据此判定已发布的预警风险。")

        cells = list(forecast.get("rows") or [])
        if not cells:
            raise ValueError("预测证据为空，无法评估未来时段风险。")

        rule, custom_thresholds = _resolve_thresholds(cells, params)
        overload_only_rule = WarningThreshold(
            overload_ratio=rule.overload_ratio,
            queue_ratio=rule.queue_ratio,
            overload_enabled=rule.overload_enabled,
            queue_enabled=False,
        )
        queue_only_rule = WarningThreshold(
            overload_ratio=rule.overload_ratio,
            queue_ratio=rule.queue_ratio,
            overload_enabled=False,
            queue_enabled=rule.queue_enabled,
        )

        window = dict(forecast.get("window") or {})
        if latest:
            anchor = latest.get("window") or {}
            if (anchor.get("completed") is False or
                    window.get("origin_slot") is not None and anchor.get("slot") != window["origin_slot"] or
                    window.get("origin_date") and anchor.get("date") != window["origin_date"]):
                raise ValueError("预测批次与已完成窗口的时间锚点不一致。")
        raw_target_slots = window.get("target_slots")
        if raw_target_slots:
            target_slots = [int(s) for s in raw_target_slots]
        else:
            target_slots = sorted({
                int(s)
                for s in (safe_int(r.get("target_slot", r.get("slot"))) for r in cells)
                if s is not None
            })
        if not 1 <= len(target_slots) <= 4:
            raise ValueError("预测预警仅支持未来 1~4 个时段。")
        if any(not 1 <= s <= 96 for s in target_slots):
            raise ValueError("预测目标时段超出 1..96 合法范围。")
        target_slot_set = set(target_slots)

        seen_pairs: set[tuple[int, str]] = set()
        counts: dict[int, int] = defaultdict(int)
        overload_by_slot: dict[int, list[str]] = defaultdict(list)
        queue_by_slot: dict[int, list[str]] = defaultdict(list)
        dual_risk_cells: list[str] = []
        normal_count = 0
        rows_out: list[dict[str, Any]] = []

        for row in cells:
            slot = safe_int(row.get("target_slot", row.get("slot")))
            grid_id = str(row.get("grid_id") or "").strip()
            if slot is None or slot not in target_slot_set or not grid_id:
                raise ValueError("预测记录缺少有效时段或网格编号，或时段越界。")
            pair = (slot, grid_id)
            if pair in seen_pairs:
                raise ValueError("同一预测时段和网格存在重复记录。")
            seen_pairs.add(pair)

            pred_load = _extract_pred_load(row)
            capacity = safe_float(row.get("capacity_kw"))
            pred_veh = _extract_pred_veh(row)
            pile_cnt = _extract_pile_count(row)

            if rule.overload_enabled:
                if (
                    capacity is None
                    or not math.isfinite(capacity)
                    or capacity <= 0
                    or pred_load is None
                    or not math.isfinite(pred_load)
                    or pred_load < 0
                ):
                    raise ValueError("存在缺少有效预测功率或容量的网格，不能判断全范围风险。")
            if rule.queue_enabled:
                if (
                    pile_cnt is None
                    or pile_cnt <= 0
                    or pred_veh is None
                    or not math.isfinite(pred_veh)
                    or pred_veh < 0
                ):
                    raise ValueError("存在缺少有效预测充电车数或桩数的网格，不能判断全范围排队风险。")

            risk = evaluate_grid_warning(
                pred_load,
                capacity or 0.0,
                pred_veh,
                pile_cnt or 0,
                rule,
            )
            if risk == "missing":
                raise ValueError("预测关键字段缺失，无法判定全范围预警风险。")

            if risk == "overload":
                overload_by_slot[slot].append(grid_id)
                if rule.queue_enabled and evaluate_grid_warning(
                    None, 0.0, pred_veh, pile_cnt or 0, queue_only_rule
                ) == "queue":
                    dual_risk_cells.append(f"{slot}:{grid_id}")
            elif risk == "queue":
                queue_by_slot[slot].append(grid_id)
            else:
                normal_count += 1

            # Verify consistency with single-rule overload check when overload_enabled
            if rule.overload_enabled and risk == "overload":
                assert evaluate_grid_warning(
                    pred_load, capacity or 0.0, None, 0, overload_only_rule
                ) == "overload"

            counts[slot] += 1
            load_pct = (
                round(100.0 * pred_load / capacity, 2)
                if pred_load is not None and capacity and capacity > 0
                else None
            )
            queue_pct = (
                round(100.0 * pred_veh / pile_cnt, 2)
                if pred_veh is not None and pile_cnt and pile_cnt > 0
                else None
            )
            out_row: dict[str, Any] = {
                "slot": slot,
                "grid_id": grid_id,
                "predicted_charge_load_kw": round(pred_load, 4) if pred_load is not None else None,
                "capacity_kw": capacity,
                "load_pct": load_pct,
                "risk": risk,
                "warning": _WARNING_LABELS[risk],
            }
            if rule.queue_enabled or pred_veh is not None or pile_cnt is not None:
                out_row["predicted_charging_veh_count"] = (
                    round(pred_veh, 4) if pred_veh is not None else None
                )
                out_row["pile_count"] = pile_cnt
                out_row["queue_pct"] = queue_pct
            rows_out.append(out_row)

        coverage = dict(forecast.get("coverage") or {})
        grid_count = safe_int(coverage.get("grid_count"))
        if grid_count is None:
            grid_count = len({r["grid_id"] for r in rows_out})

        if any(counts[s] != grid_count for s in target_slots):
            raise ValueError("预测未完整覆盖所有目标时段的全部网格，无法判断全范围风险。")
        if latest and (latest.get("coverage") or {}).get("grid_count") is not None:
            latest_grid_count = safe_int(latest["coverage"]["grid_count"])
            if latest_grid_count is not None and grid_count != latest_grid_count:
                raise ValueError("预测与实测的网格覆盖不一致，无法判断全部网格的风险。")

        rows_out.sort(
            key=lambda r: (
                r["slot"],
                _RISK_PRIORITY.get(r["risk"], 9),
                -(r["load_pct"] if r["load_pct"] is not None else -1.0),
                -(r.get("queue_pct") if r.get("queue_pct") is not None else -1.0),
                r["grid_id"],
            )
        )

        overload_total = sum(len(ids) for ids in overload_by_slot.values())
        queue_total = sum(len(ids) for ids in queue_by_slot.values())
        slot_summary = [
            {
                "slot": s,
                "grid_count": counts[s],
                "overload_count": len(overload_by_slot[s]),
                "queue_count": len(queue_by_slot[s]),
            }
            for s in target_slots
        ]

        limitations: list[str] = []
        if not rule.queue_enabled:
            limitations.append(
                "当前预测证据未包含排队风控字段（预测充电车数/桩数）或排队规则未启用，仅评估过载风险。"
            )
        if dual_risk_cells:
            limitations.append(
                f"有 {len(dual_risk_cells)} 个网格时段同时触发过载与排队阈值，按 P4 优先级归类为过载风险。"
            )

        first_cell = cells[0]
        facts: dict[str, Any] = {
            "overload_count": overload_total,
            "queue_count": queue_total,
            "risk_count": overload_total + queue_total,
            "normal_count": normal_count,
            "grid_count": grid_count,
            "horizon": len(target_slots),
            "target_slots": target_slots,
            "overload_by_slot": {str(s): sorted(overload_by_slot[s]) for s in target_slots},
            "queue_by_slot": {str(s): sorted(queue_by_slot[s]) for s in target_slots},
            "dual_risk_cells": sorted(dual_risk_cells),
            "slots": slot_summary,
            "threshold": rule.overload_ratio,
            "overload_threshold": rule.overload_ratio,
            "queue_threshold": rule.queue_ratio if rule.queue_enabled else None,
            "overload_enabled": rule.overload_enabled,
            "queue_enabled": rule.queue_enabled,
            "custom_thresholds": custom_thresholds,
            "model": coverage.get("model") or first_cell.get("model_name") or "",
            "issued_at": coverage.get("issued_at") or first_cell.get("issued_at") or "",
            "batch_id": coverage.get("batch_id") or first_cell.get("batch_id") or "",
        }

        formula_parts = []
        if rule.overload_enabled:
            formula_parts.append(f"过载：预测负荷 > 额定容量 × {rule.overload_ratio:g}")
        if rule.queue_enabled:
            formula_parts.append(f"排队：预测充电车数 > 桩数 × {rule.queue_ratio:g}")

        return {
            "rows": rows_out,
            "facts": facts,
            "limitations": limitations,
            "unit": "%",
            "metric": "load_pct" if rule.overload_enabled else "queue_pct",
            "formula": "；".join(formula_parts),
            "certified": True,
            "chart_hint": {
                "mark": "table",
                "x": "grid_id",
                "y": "load_pct" if rule.overload_enabled else "queue_pct",
                "alternatives": ["bar_horizontal"],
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
        try:
            forecast = _get_forecast_evidence(evidence_map)
        except ValueError:
            return False

        cells = list(forecast.get("rows") or [])
        if len(rows) != len(cells):
            return False

        overload_enabled = bool(facts.get("overload_enabled", True))
        queue_enabled = bool(facts.get("queue_enabled", False))
        overload_ratio = safe_float(facts.get("overload_threshold", facts.get("threshold")))
        queue_ratio = safe_float(facts.get("queue_threshold")) if queue_enabled else 0.8
        if overload_ratio is None or not 0 < overload_ratio <= 1:
            return False
        if queue_enabled and (queue_ratio is None or not 0 < queue_ratio <= 1):
            return False
        if not overload_enabled and not queue_enabled:
            return False

        # If thresholds were NOT explicitly overridden by params, verify they match evidence cell rules
        if not bool(facts.get("custom_thresholds")):
            cell_ov = {r.get("overload_threshold") for r in cells if "overload_threshold" in r}
            if overload_enabled and cell_ov:
                if len(cell_ov) != 1 or None in cell_ov:
                    return False
                ev_ov = safe_float(next(iter(cell_ov)))
                if ev_ov is None or not math.isclose(ev_ov, overload_ratio, abs_tol=1e-6):
                    return False
            cell_q = {r.get("queue_threshold") for r in cells if "queue_threshold" in r and r.get("queue_threshold") is not None}
            if queue_enabled and cell_q:
                if len(cell_q) != 1:
                    return False
                ev_q = safe_float(next(iter(cell_q)))
                if ev_q is None or not math.isclose(ev_q, queue_ratio, abs_tol=1e-6):
                    return False

        rule = WarningThreshold(
            overload_ratio=overload_ratio,
            queue_ratio=queue_ratio if queue_ratio is not None else 0.8,
            overload_enabled=overload_enabled,
            queue_enabled=queue_enabled,
        )

        # Independent recomputation directly via evaluate_grid_warning
        latest = evidence_map.get("latest")
        if latest and (latest.get("coverage") or {}).get("grid_count") is not None:
            latest_gc = safe_int(latest["coverage"]["grid_count"])
            if latest_gc is not None and facts.get("grid_count") != latest_gc:
                return False

        expected_by_key: dict[tuple[int, str], tuple[str, float | None, float | None]] = {}
        ov_by_slot: dict[str, set[str]] = defaultdict(set)
        q_by_slot: dict[str, set[str]] = defaultdict(set)

        for cell in cells:
            slot = safe_int(cell.get("target_slot", cell.get("slot")))
            gid = str(cell.get("grid_id") or "").strip()
            if slot is None or not gid:
                return False
            pred_load = _extract_pred_load(cell)
            capacity = safe_float(cell.get("capacity_kw"))
            pred_veh = _extract_pred_veh(cell)
            pile_cnt = _extract_pile_count(cell)
            risk = evaluate_grid_warning(
                pred_load,
                capacity or 0.0,
                pred_veh,
                pile_cnt or 0,
                rule,
            )
            if risk == "missing":
                return False
            load_pct = (
                round(100.0 * pred_load / capacity, 2)
                if pred_load is not None and capacity and capacity > 0
                else None
            )
            queue_pct = (
                round(100.0 * pred_veh / pile_cnt, 2)
                if pred_veh is not None and pile_cnt and pile_cnt > 0
                else None
            )
            expected_by_key[(slot, gid)] = (risk, load_pct, queue_pct)
            if risk == "overload":
                ov_by_slot[str(slot)].add(gid)
            elif risk == "queue":
                q_by_slot[str(slot)].add(gid)

        if len(expected_by_key) != len(cells):
            return False

        expected_ov_total = sum(len(v) for v in ov_by_slot.values())
        expected_q_total = sum(len(v) for v in q_by_slot.values())
        if facts.get("overload_count") != expected_ov_total:
            return False
        if facts.get("queue_count") != expected_q_total:
            return False
        if facts.get("risk_count") != expected_ov_total + expected_q_total:
            return False

        actual_ov_by_slot = facts.get("overload_by_slot") or {}
        actual_q_by_slot = facts.get("queue_by_slot") or {}
        for slot_str in set(ov_by_slot.keys()) | set(actual_ov_by_slot.keys()):
            if set(actual_ov_by_slot.get(slot_str) or []) != ov_by_slot.get(slot_str, set()):
                return False
        for slot_str in set(q_by_slot.keys()) | set(actual_q_by_slot.keys()):
            if set(actual_q_by_slot.get(slot_str) or []) != q_by_slot.get(slot_str, set()):
                return False

        seen_rows: set[tuple[int, str]] = set()
        for r in rows:
            slot = safe_int(r.get("slot"))
            gid = str(r.get("grid_id") or "").strip()
            key = (slot, gid) if slot is not None else (-1, "")
            if key not in expected_by_key or key in seen_rows:
                return False
            seen_rows.add(key)
            exp_risk, exp_load_pct, exp_queue_pct = expected_by_key[key]
            if r.get("risk") != exp_risk:
                return False
            if r.get("warning") != _WARNING_LABELS[exp_risk]:
                return False
            if exp_load_pct is not None:
                al = safe_float(r.get("load_pct"))
                if al is None or not math.isclose(al, exp_load_pct, abs_tol=0.01):
                    return False
            if queue_enabled and exp_queue_pct is not None:
                aq = safe_float(r.get("queue_pct"))
                if aq is None or not math.isclose(aq, exp_queue_pct, abs_tol=0.01):
                    return False

        return len(seen_rows) == len(expected_by_key)
