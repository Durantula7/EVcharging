"""Period-over-period & common-grid intersection comparison operator for ANY numeric metric."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify,
    metric_is_additive,
    metric_label,
    metric_unit,
    safe_float,
    safe_int,
    scope_label,
    windows_compatible,
)
from app.agents.analysis.registry import BaseAnalysisOperator


def _resolve_metric(evidence_map: dict[str, Any], params: dict[str, Any]) -> str:
    explicit = str(params.get("metric") or "").strip()
    if explicit:
        return explicit
    for key in ("history", "latest", "details"):
        ev = evidence_map.get(key)
        if isinstance(ev, dict) and str(ev.get("metric") or "").strip():
            return str(ev["metric"]).strip()
    return ""


def _resolve_unit(evidence_map: dict[str, Any], metric: str, params: dict[str, Any]) -> str:
    explicit = str(params.get("unit") or "").strip()
    units = {
        str(ev["unit"]).strip()
        for ev in evidence_map.values()
        if isinstance(ev, dict) and str(ev.get("unit") or "").strip()
    }
    if len(units) > 1:
        raise ValueError("证据的指标单位不一致。")
    if units:
        if explicit and explicit not in units:
            raise ValueError("请求单位与证据不一致。")
        return next(iter(units))
    if explicit:
        return explicit
    return metric_unit(metric)


def _check_scope_consistency(evidence_map: dict[str, Any]) -> dict[str, Any]:
    scopes = [
        ev["scope"]
        for ev in evidence_map.values()
        if isinstance(ev, dict) and ev.get("scope") is not None
    ]
    if scopes and any(s != scopes[0] for s in scopes[1:]):
        raise ValueError("证据的对象范围不一致。")
    return dict(scopes[0]) if scopes else {}


def _is_missing_row(row: dict[str, Any], metric: str) -> bool:
    if metric in ("veh_count", "charging_veh_count", "avg_veh_count", "avg_charging_veh_count"):
        if "missing_vehicle" in row and row["missing_vehicle"] is not None:
            return bool(row["missing_vehicle"])
    elif metric in ("pile_count", "capacity_kw"):
        if "missing_pile" in row and row["missing_pile"] is not None:
            return bool(row["missing_pile"])
    else:
        if "missing_power" in row and row["missing_power"] is not None:
            return bool(row["missing_power"])
    if "missing" in row and row["missing"] is not None:
        return bool(row["missing"])
    return False


def _extract_metric_value(row: dict[str, Any], metric: str) -> float | None:
    if metric in row:
        return safe_float(row.get(metric))
    # 15-min slot energy_kwh can be derived deterministically from charge_load_kw * 0.25
    if metric == "energy_kwh" and "charge_load_kw" in row:
        kw = safe_float(row.get("charge_load_kw"))
        return None if kw is None else kw * 0.25
    return None


def _compute_change_stats(values: list[float], *, metric: str, unit: str) -> dict[str, Any]:
    baseline = math.fsum(values[:-1]) / (len(values) - 1)
    current = values[-1]
    delta = current - baseline
    pct = None if baseline == 0 else round(100.0 * delta / baseline, 2)
    direction = (
        "持平"
        if math.isclose(current, baseline, rel_tol=1e-9, abs_tol=1e-9)
        else ("上升" if delta > 0 else "下降")
    )
    stats: dict[str, Any] = {
        "baseline_value": round(baseline, 4),
        "current_value": round(current, 4),
        "delta_value": round(delta, 4),
        "change_pct": pct,
        "direction": direction,
    }
    if metric == "charge_load_kw" or unit == "kW":
        stats["baseline_kw"] = stats["baseline_value"]
        stats["current_kw"] = stats["current_value"]
        stats["delta_kw"] = stats["delta_value"]
    return stats


def _aggregate_grid_values(
    grid_entries: dict[str, tuple[float, float | None, float | None]],
    grid_ids: set[str],
    metric: str,
    *,
    daily_target: float | None = None,
) -> float:
    """Aggregate selected grids for one day.

    Each entry is `(metric_val, charge_load_kw_or_none, capacity_kw_or_none)`.
    Additive metrics sum; ratio metrics use capacity-weighted ratio if capacity+load exist else mean.
    """
    if metric_is_additive(metric):
        return math.fsum(grid_entries[gid][0] for gid in grid_ids)

    # Non-additive ratio metric (e.g. load_ratio)
    if metric == "load_ratio":
        has_weights = all(
            grid_entries[gid][1] is not None
            and grid_entries[gid][2] is not None
            and (grid_entries[gid][2] or 0.0) > 0
            for gid in grid_ids
        )
        if has_weights:
            total_load = math.fsum(grid_entries[gid][1] or 0.0 for gid in grid_ids)
            total_cap = math.fsum(grid_entries[gid][2] or 0.0 for gid in grid_ids)
            weighted = total_load / total_cap if total_cap > 0 else 0.0
            if daily_target is None or math.isclose(weighted, daily_target, abs_tol=0.01):
                return weighted
        raise ValueError("缺少容量或负荷，不能复算容量加权负载率。")
    return math.fsum(grid_entries[gid][0] for gid in grid_ids) / len(grid_ids)


class PeriodCompareOperator(BaseAnalysisOperator):
    """Generalized period-over-period & common-grid intersection comparison operator."""

    op_id = "period_compare"
    title = "同期对比与共同样本复算"
    description = (
        "支持任意数值指标的同期/环比对比与共同网格交集复算，严格区分真实零值与缺测，"
        "并在缺少网格明细时返回结构化 need_data 补查请求。"
    )

    def check_requirements(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        common_only = bool(params.get("common_only") or params.get("goal") == "common")
        if not common_only:
            return None
        details = evidence_map.get("details")
        has_valid_details = (
            isinstance(details, dict)
            and details.get("status", "ok") == "ok"
            and bool(details.get("rows"))
        )
        if has_valid_details:
            return None

        anchor = evidence_map.get("latest") or evidence_map.get("history") or {}
        scope = dict(anchor.get("scope") or params.get("scope") or {})
        window = dict(anchor.get("window") or params.get("window") or {})
        metric = _resolve_metric(evidence_map, params)

        history = evidence_map.get("history") or {}
        history_rows = history.get("rows") or []
        days = safe_int(params.get("days"))
        if days is None or days <= 0:
            if len(history_rows) >= 2:
                days = len(history_rows) - 1
            else:
                cov_days = safe_int((history.get("coverage") or {}).get("days"))
                days = max(1, cov_days - 1) if cov_days and cov_days >= 2 else 5

        loc = scope_label(scope)
        date_str = str(window.get("date") or "")
        slot_val = window.get("slot")
        slot_part = f"第 {slot_val} 时段" if slot_val is not None else "同时段"
        mlabel = metric_label(metric)
        question = (
            f"补查 {loc} {date_str} {slot_part}及前 {days} 天同窗口各网格 {mlabel}({metric}) 有效记录明细"
        ).strip()
        return {
            "goal": "details",
            "scope": scope,
            "window": window,
            "days": int(days),
            "metric": metric,
            "question": question,
        }

    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        common_only = bool(params.get("common_only") or params.get("goal") == "common")
        if "history" not in evidence_map:
            raise ValueError("缺少历史同期证据（history），无法完成同期对比。")

        _check_scope_consistency(evidence_map)
        metric = _resolve_metric(evidence_map, params)
        if not metric or any(e.get("metric") and e["metric"] != metric for e in evidence_map.values()):
            raise ValueError("证据缺少明确指标，或与所需指标不一致。")
        unit = _resolve_unit(evidence_map, metric, params)

        latest = evidence_map.get("latest")
        history = evidence_map["history"]
        if latest and not windows_compatible(latest.get("window"), history.get("window")):
            raise ValueError("历史与实时窗口不一致。")

        raw_history_rows = list(history.get("rows") or [])
        if params.get("days") and len(raw_history_rows) != int(params["days"]) + 1:
            raise ValueError("历史同期覆盖天数与请求不一致。")
        if len(raw_history_rows) < 2:
            raise ValueError("目标时段或历史样本不足。")

        daily: list[dict[str, Any]] = []
        has_counts = True
        for row in sorted(raw_history_rows, key=lambda r: str(r.get("date", ""))):
            day_str = str(row.get("date") or "")
            if not day_str:
                raise ValueError("历史同期记录缺少日期字段。")
            val = _extract_metric_value(row, metric)
            if val is None or not math.isfinite(val) or val < 0:
                raise ValueError(f"同期指标 {metric} 数据异常或缺失。")
            item: dict[str, Any] = {"date": day_str, metric: val}
            obs = safe_int(row.get("observed_count"))
            gcnt = safe_int(row.get("grid_count"))
            if obs is not None and gcnt is not None:
                item["observed_count"] = obs
                item["grid_count"] = gcnt
            else:
                has_counts = False
            daily.append(item)

        if len({d["date"] for d in daily}) != len(daily):
            raise ValueError("历史同期汇总存在重复日期记录。")

        hist_win_date = (history.get("window") or {}).get("date")
        if hist_win_date and daily[-1]["date"] != str(hist_win_date):
            raise ValueError("目标时段或历史样本不足。")

        anchor = (latest.get("rows") or [None])[0] if latest else None
        if anchor is not None:
            anchor_val = _extract_metric_value(anchor, metric)
            if anchor_val is None or not math.isclose(daily[-1][metric], anchor_val, abs_tol=0.01):
                raise ValueError("目标日同期汇总与已完成窗口的实测值或覆盖网格数不一致，无法可靠比较。")
            if has_counts:
                a_obs = safe_int((latest.get("coverage") or {}).get("observed_count", anchor.get("observed_count")))
                a_gcnt = safe_int(anchor.get("grid_count"))
                if (a_obs is not None and daily[-1]["observed_count"] != a_obs) or (
                    a_gcnt is not None and daily[-1]["grid_count"] != a_gcnt
                ):
                    raise ValueError("目标日同期汇总与已完成窗口的实测值或覆盖网格数不一致，无法可靠比较。")

        observed_values = [d[metric] for d in daily]
        observed = _compute_change_stats(observed_values, metric=metric, unit=unit)
        counts = [d["observed_count"] for d in daily] if has_counts else []

        facts: dict[str, Any] = {
            "metric": metric,
            "unit": unit,
            "common_only": common_only,
            "days": len(daily) - 1,
            "observed_counts": counts,
            "same_keys": (False if len(set(counts)) > 1 else
                          True if (history.get("coverage") or {}).get("verified_same_keys") else None),
            "direction_diverged": False,
            **observed,
        }
        proof = evidence_map.get("coverage")
        if proof is not None:
            rows = proof.get("rows") or []
            if (len(rows) != 1 or not counts or len(set(counts)) != 1
                    or proof.get("metric") != metric or proof.get("mode") != history.get("mode")
                    or not windows_compatible(proof.get("window"), history.get("window"))
                    or (proof.get("coverage") or {}).get("days") != len(daily) - 1):
                raise ValueError("有效网格集合证明与原汇总口径不一致。")
            union = safe_int(rows[0].get("union_count"))
            total = safe_int(rows[0].get("observed_total"))
            if total != sum(counts) or union is None or not counts[0] <= union <= total:
                raise ValueError("网格并集大小或总观测数与原汇总不一致。")
            # All sets have cardinality n. Their union has size n iff every set is identical.
            facts["same_keys"] = union == counts[0]
            facts["union_count"] = union
        limitations: list[str] = []
        if has_counts and (len(set(counts)) > 1 or any(d["observed_count"] < d["grid_count"] for d in daily)):
            limitations.append("各日覆盖存在缺测，日合计的变化不能单独证明真实需求变化。")

        if common_only:
            details = evidence_map.get("details")
            if not details or not details.get("rows"):
                raise ValueError("缺少同一范围与窗口的网格级有效记录明细。")
            if not windows_compatible(details.get("window"), history.get("window")):
                raise ValueError("补查窗口与原对比窗口不一致。")

            grids: dict[str, dict[str, tuple[float, float | None, float | None]]] = defaultdict(dict)
            for row in details["rows"]:
                d_str = str(row.get("date") or "")
                gid = str(row.get("grid_id") or "")
                if not d_str or not gid:
                    raise ValueError("网格明细缺少日期或网格编号。")
                if _is_missing_row(row, metric):
                    continue
                val = _extract_metric_value(row, metric)
                if val is None:
                    continue
                if not math.isfinite(val) or val < 0 or gid in grids[d_str]:
                    raise ValueError(f"网格指标 {metric} 无效或重复。")
                load_v = safe_float(row.get("charge_load_kw"))
                cap_v = safe_float(row.get("capacity_kw"))
                grids[d_str][gid] = (val, load_v, cap_v)

            for d in daily:
                entries = grids[d["date"]]
                if not entries:
                    raise ValueError("明细无法复算各日观测值，当前证据不足以判断共同网格变化。")
                if has_counts and len(entries) != d["observed_count"]:
                    raise ValueError("明细无法复算各日观测值，当前证据不足以判断共同网格变化。")
                recomputed_day = _aggregate_grid_values(
                    entries, set(entries.keys()), metric, daily_target=d[metric]
                )
                if not math.isclose(recomputed_day, d[metric], abs_tol=0.01):
                    raise ValueError("明细无法复算各日观测值，当前证据不足以判断共同网格变化。")

            shared = set.intersection(*(set(grids[d["date"]].keys()) for d in daily))
            if not shared:
                raise ValueError("没有每天都有有效观测的共同网格。")
            same_keys = all(set(grids[d["date"]]) == shared for d in daily)
            if facts["same_keys"] is not None and facts["same_keys"] != same_keys:
                raise ValueError("明细与汇总的样本覆盖证明不一致。")
            facts["same_keys"] = same_keys

            common_values: list[float] = []
            for d in daily:
                agg_val = _aggregate_grid_values(grids[d["date"]], shared, metric)
                rounded_val = round(agg_val, 6)
                d[metric] = rounded_val
                d["common_count"] = len(shared)
                common_values.append(rounded_val)

            common_stats = _compute_change_stats(common_values, metric=metric, unit=unit)
            diverged = common_stats["direction"] != observed["direction"]
            facts.update(
                common_stats,
                common_count=len(shared),
                common_grid_ids=sorted(shared),
                observed_baseline_value=observed["baseline_value"],
                observed_current_value=observed["current_value"],
                observed_delta_value=observed["delta_value"],
                observed_change_pct=observed["change_pct"],
                observed_direction=observed["direction"],
                direction_diverged=diverged,
            )
            if diverged:
                if observed["direction"] == "下降":
                    limitations.append("两种口径的变化方向不同，样本范围会影响判断，不能据此断言真实需求下降。")
                else:
                    limitations.append(
                        f"两种口径的变化方向不同，样本范围会影响判断，不能据此断言真实需求{observed['direction']}。"
                    )

        if facts["change_pct"] is None:
            limitations.append("历史均值为零，变化率无定义，仅比较绝对差值。")

        formula = (
            f"按每日均有有效观测的共同网格交集计算各日 {metric_label(metric)}({metric}) 并与前 {facts['days']} 日同期均值比较（零值视为实测而非缺测）"
            if common_only
            else f"各日有效观测 {metric_label(metric)}({metric}) 与前 {facts['days']} 日同期均值比较（零值视为实测而非缺测）"
        )
        chart_hint = {
            "mark": "line",
            "x": "date",
            "y": metric,
            "highlights": [
                {
                    "field": metric,
                    "from": facts["baseline_value"],
                    "to": facts["baseline_value"],
                    "label": f"前 {facts['days']} 天同期均值",
                }
            ],
            "alternatives": ["bar", "table"],
        }
        return {
            "rows": daily,
            "facts": facts,
            "limitations": limitations,
            "unit": unit,
            "metric": metric,
            "formula": formula,
            "certified": True,
            "chart_hint": chart_hint,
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
        if "history" not in evidence_map:
            return False

        metric = str(finding.get("metric") or facts.get("metric") or _resolve_metric(evidence_map, {}))
        common_only = bool(facts.get("common_only"))
        try:
            recomputed = self.compute(
                evidence_map,
                {"metric": metric, "common_only": common_only},
            )
        except (KeyError, TypeError, ArithmeticError, ValueError):
            return False

        exp_rows = recomputed["rows"]
        exp_facts = recomputed["facts"]
        if len(rows) != len(exp_rows):
            return False
        for actual_row, exp_row in zip(rows, exp_rows):
            if actual_row.get("date") != exp_row["date"]:
                return False
            actual_v = safe_float(actual_row.get(metric))
            if actual_v is None or not math.isclose(actual_v, exp_row[metric], abs_tol=1e-3):
                return False
            if common_only and actual_row.get("common_count") != exp_row["common_count"]:
                return False

        for key in ("baseline_value", "current_value", "delta_value"):
            av = safe_float(facts.get(key))
            if av is None or not math.isclose(av, exp_facts[key], abs_tol=1e-3):
                return False
        if "baseline_kw" in exp_facts:
            for key in ("baseline_kw", "current_kw", "delta_kw"):
                if key in facts:
                    av = safe_float(facts.get(key))
                    if av is None or not math.isclose(av, exp_facts[key], abs_tol=1e-3):
                        return False

        if exp_facts["change_pct"] is None:
            if facts.get("change_pct") is not None:
                return False
        else:
            av = safe_float(facts.get("change_pct"))
            if av is None or not math.isclose(av, exp_facts["change_pct"], abs_tol=0.005001):
                return False

        if facts.get("direction") != exp_facts["direction"]:
            return False
        if facts.get("days") != exp_facts["days"]:
            return False
        if any(facts.get(k) != exp_facts.get(k) for k in ("same_keys", "union_count")):
            return False
        if exp_facts["observed_counts"] and facts.get("observed_counts") != exp_facts["observed_counts"]:
            return False
        if bool(facts.get("direction_diverged")) != bool(exp_facts["direction_diverged"]):
            return False

        if common_only:
            if facts.get("common_count") != exp_facts["common_count"]:
                return False
            if set(facts.get("common_grid_ids") or []) != set(exp_facts["common_grid_ids"]):
                return False
            if facts.get("observed_direction") != exp_facts["observed_direction"]:
                return False
            if exp_facts["observed_change_pct"] is None:
                if facts.get("observed_change_pct") is not None:
                    return False
            else:
                ov = safe_float(facts.get("observed_change_pct"))
                if ov is None or not math.isclose(ov, exp_facts["observed_change_pct"], abs_tol=0.005001):
                    return False
        return True
