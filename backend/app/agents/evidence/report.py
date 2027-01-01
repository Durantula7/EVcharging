"""Unified Main Agent verification, output building, fact checking, and direct presentation."""

from __future__ import annotations

from datetime import date
from app.agents.formatting import display_decimal
import math
import re
from typing import Any


from app.agents.analysis.operators.curve_diagnostics import curve_reading, curve_summary
from app.agents.chart import build_table_and_spec, legacy_chart, sanitize_value, slot_to_time_label
from app.agents.evidence.verify import (
    sanitize_and_check_rows,
    verify_analysis_finding,
)

from app.agents.lexicon import VALID_DATE_MAX
from app.agents.semantic.dsl import describe_bounds
from app.agents.query.errors import display_error as _display_error
from app.agents.semantic.metrics import METRIC_REGISTRY, TIME_ADDITIVE
from app.schemas.chat import ChatOutput, Evidence
from app.agents.evidence.provenance import annotate

_ANALYSIS_COLUMN_META: dict[str, dict[str, str]] = {
    "charge_load_kw": {"label": "观测负荷", "unit": "kW", "role": "measure"},
    "delta_kw": {"label": "较上时段", "unit": "kW", "role": "measure"},
    "baseline_load_kw": {"label": "同期均值", "unit": "kW", "role": "measure"},
    "gap_kw": {"label": "较同期", "unit": "kW", "role": "measure"},
    "observed_count": {"label": "有效网格", "unit": "个", "role": "measure"},
    "common_count": {"label": "共同网格", "unit": "个", "role": "measure"},
    "grid_count": {"label": "范围网格", "unit": "个", "role": "measure"},
    "missing_count": {"label": "缺测网格", "unit": "个", "role": "measure"},
    "load_pct": {"label": "预测负载率", "unit": "%", "role": "measure"},
    "queue_pct": {"label": "预测排队率", "unit": "%", "role": "measure"},
    "warning": {"label": "风险判断", "unit": "", "role": "dimension"},
    "risk": {"label": "风险等级", "unit": "", "role": "dimension"},
    "predicted_charge_load_kw": {"label": "预测功率", "unit": "kW", "role": "measure"},
    "predicted_charging_veh_count": {"label": "预测充电车", "unit": "辆", "role": "measure"},
    "pile_count": {"label": "充电桩数", "unit": "根", "role": "measure"},
    "rank": {"label": "排名", "unit": "", "role": "dimension"},
    "diff_from_leader": {"label": "距首位差值", "unit": "", "role": "measure"},
    "ratio_to_leader": {"label": "占首位比", "unit": "", "role": "measure"},
    "share_pct": {"label": "占比", "unit": "%", "role": "measure"},
    "missing_rate_pct": {"label": "缺测率", "unit": "%", "role": "measure"},
}

def _format_value(val: Any, unit: str) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if unit in ("ratio", "%"):
        return f"{display_decimal(val, percent=unit == 'ratio'):.2f}%"
    integer = unit != "kWh" and abs(num - round(num)) < 1e-6
    number = f"{int(round(num)):,}" if integer else f"{display_decimal(val):,.2f}"
    return f"{number} {unit}".rstrip()


def _as_dict(val: Any) -> dict[str, Any]:
    return dict(val) if isinstance(val, dict) else {}


def _build_lightweight_evidence(ev_dict: dict[str, Any], *, rows_ref: str = "") -> Evidence:
    """Convert internal server EvidenceRecord (with raw rows) to lightweight public Evidence (ZERO raw rows)."""
    return Evidence(
        evidence_id=str(ev_dict.get("evidence_id") or "ev"),
        task_id=str(ev_dict.get("task_id") or "query"),
        expected_source=str(ev_dict.get("expected_source") or "mysql"),
        actual_source=str(ev_dict.get("actual_source") or "未执行"),
        mode=str(ev_dict.get("mode") or "real"),  # type: ignore[arg-type]
        scope=_as_dict(ev_dict.get("scope")),
        window=_as_dict(ev_dict.get("window")),
        coverage={**_as_dict(ev_dict.get("coverage")), **{
            k: v for k, v in _as_dict(ev_dict.get("semantic")).items()
            if k in ("population_scope", "population_note")
        }},
        unit=str(ev_dict.get("unit") or ""),
        metric=str(ev_dict.get("metric") or ""),
        strategy=str(ev_dict.get("strategy") or ""),
        certified=bool(ev_dict.get("certified", True)),
        question=str(ev_dict.get("question") or ""),
        engine=str(ev_dict.get("engine")) if ev_dict.get("engine") else None,
        rows_ref=rows_ref,
        error=_display_error(ev_dict.get("error"), ev_dict.get("error_code") or ""),
        route=(dict(ev_dict["route"]) if isinstance(ev_dict.get("route"), dict) else None),
    )


def _describe_analysis(
    operator_id: str,
    facts: dict[str, Any],
    window: dict[str, Any],
    scope: dict[str, Any],
    unit: str,
    metric: str,
) -> str:
    name = scope.get("grid_id") or (
        f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street") else scope.get("district")
    ) or "全市"
    mlabel = METRIC_REGISTRY[metric].label if metric in METRIC_REGISTRY else metric

    if operator_id == "curve_diagnostics":
        return f"{name} {curve_summary(facts)}"

    if operator_id == "period_compare":
        start = slot_to_time_label(int(window["slot"])) if window.get("slot") else ""
        prefix = f"{name} {window.get('date', '')} {start}".strip()
        common_only = bool(facts.get("common_only"))
        sample = f"固定 {facts.get('common_count')} 个共同网格" if common_only else "按各日有记录的网格合计"
        cur_txt = _format_value(facts.get("current_value"), unit)
        base_txt = _format_value(facts.get("baseline_value"), unit)
        pct = facts.get("change_pct")
        if pct is None:
            delta_v = float(facts.get("delta_value") or 0.0)
            relative = f"相差 {display_decimal(delta_v):+,.2f} {unit}，基线为零，无法计算变化率".strip()
        elif facts.get("direction") == "持平":
            relative = "持平"
        else:
            relative = f"{facts.get('direction')} {display_decimal(abs(float(pct))):.2f}%"
        text = f"{prefix}，{sample}，{mlabel}为 {cur_txt}，比前 {facts.get('days')} 天同期均值 {base_txt} {relative}。"
        if common_only and facts.get("direction_diverged"):
            text += "与按各日观测汇总的方向不同，不能据此认定真实需求变化。"
        elif not common_only and facts.get("same_keys") is True:
            text += "各日有效网格集合已核实一致，无需另取明细。"
        elif not common_only and facts.get("same_keys") is False:
            text += ("各日有效网格数不同，缺测可能影响对比。" if len(set(facts.get("observed_counts") or [])) > 1
                     else "各日有效网格数量相同，但网格集合不同，样本变化可能影响对比。")
        elif not common_only:
            text += "尚未核实各日有效网格集合是否一致。"
        return text

    if operator_id == "forecast_risk":
        start = slot_to_time_label(int(window["slot"])) if window.get("slot") else ""
        prefix = f"{name} {window.get('date', '')} {start}".strip()
        horizon = int(facts.get("horizon") or window.get("horizon") or 1)
        period = f"第 {window.get('slot')} 段" if horizon == 1 else f"起的 {horizon} 个时段"
        unit_obj = "个网格" if horizon == 1 else "个网格时段（网格 × 时段）"
        text = f"{prefix} {period}覆盖 {facts.get('grid_count')} 个网格"
        if facts.get("overload_enabled"):
            ov_th = float(facts["overload_threshold"]) * 100
            text += f"，预计有 {facts['overload_count']} {unit_obj}超过容量阈值（{ov_th:g}%）"
        else:
            text += "，过载规则未启用，无法判断过载风险"
        if facts.get("queue_enabled"):
            q_cnt = facts.get("queue_trigger_count", facts["queue_count"])
            q_th = float(facts["queue_threshold"]) * 100
            text += f"，{q_cnt} {unit_obj}触发排队预警（{q_th:g}%）"
        if facts.get("batch_id"):
            text += f"（预测批次 {facts['batch_id']}，起报时段 {window.get('origin_slot', '未提供')}）"
        if not facts.get("queue_enabled"):
            text += "。未提供完整的排队字段或规则，无法判断排队风险"
        text += "。"
        if facts.get("dual_risk_cells"):
            text += f"其中 {len(facts['dual_risk_cells'])} 个网格时段同时触发过载与排队阈值。"
        return text

    if operator_id == "fault_missing":
        fw = facts.get("fault_window") or [69, 80]
        when = facts.get("fault_window_time") or "17:00-19:45"
        parts = [f"{name} {facts.get('date', '')} {when}（第 {fw[0]} 至 {fw[1]} 段）".strip()]
        actual_avg = facts.get("actual_window_avg_kw")
        baseline_avg = facts.get("baseline_window_avg_kw")
        dev_kw = facts.get("window_deviation_kw")
        dev_pct = facts.get("window_deviation_pct")
        if actual_avg is not None and baseline_avg is not None:
            dev_kw = float(dev_kw or 0.0)
            pct_s = f"（{display_decimal(dev_pct):+.2f}%）" if dev_pct is not None else ""
            baseline = (f"{facts['baseline_start']} 至 {facts['baseline_end']} 同期"
                        if facts.get("baseline_start") else "基准期")
            parts.append(
                f"观测平均负荷为 {display_decimal(actual_avg):,.2f} kW，"
                f"{baseline}均值为 {display_decimal(baseline_avg):,.2f} kW，偏差 {display_decimal(dev_kw):+,.2f} kW{pct_s}。"
            )
            # Direct attribution when the same-grid attribution facts are available.
            adj_dev = facts.get("adjusted_deviation_kw")
            adj_pct = facts.get("adjusted_deviation_pct")
            fill_avg = facts.get("missing_fill_avg_kw")
            explained = facts.get("missing_explained_gap_pct")
            if adj_dev is not None:
                adj_txt = (f"调整后偏差 {display_decimal(adj_dev):+,.2f} kW"
                           + (f"（{display_decimal(adj_pct):+.2f}%）" if adj_pct is not None else ""))
                if dev_kw < 0:
                    if float(adj_dev) >= 0:
                        conclusion = (
                            f"偏低主要来自网侧缺测造成的观测缺口：按基准期同网格同时段均值回补缺测后，"
                            f"{adj_txt}，有效网格未显示同步下降。"
                        )
                    elif explained is not None and float(explained) >= 50:
                        conclusion = (
                            f"偏低由缺测与有效网格实际下降共同造成：缺测估计解释约 {display_decimal(explained):.0f}% "
                            f"的观测降幅，{adj_txt}。"
                        )
                    elif explained is not None and float(explained) >= 20:
                        conclusion = (
                            f"有效网格实际下降是偏低主因，缺测进一步放大观测缺口：缺测估计解释约 "
                            f"{display_decimal(explained):.0f}%，{adj_txt}。"
                        )
                    else:
                        conclusion = (
                            f"偏低主要来自有效网格实际负荷下降，缺测影响有限（平均每时段约 "
                            f"{display_decimal(fill_avg or 0.0):,.2f} kW），{adj_txt}。"
                        )
                    parts.append(conclusion)
                elif dev_kw > 0 and float(adj_dev) < 0:
                    parts.append(
                        f"观测偏高但回补缺测后转为偏低（{adj_txt}），目标日缺测掩盖了部分下降。"
                    )
        if facts.get("fault_window_missing_power") is not None:
            miss_n = int(facts["fault_window_missing_power"])
            piled_pct = facts.get("piled_missing_rate_pct")
            full_pct = facts.get("full_grid_missing_rate_pct")
            rate_desc = []
            if piled_pct is not None:
                rate_desc.append(f"有桩网格缺测率 {display_decimal(piled_pct):.2f}%")
            if full_pct is not None:
                rate_desc.append(f"按有桩缺测数除以全量网格时点数 {display_decimal(full_pct):.2f}%")
            observed = facts.get("full_observed_missing_rate_pct")
            if observed is not None:
                rate_desc.append(f"全量网格实际缺测率 {display_decimal(observed):.2f}%")
            extra = f"（{'，'.join(rate_desc)}）" if rate_desc else ""
            parts.append(f"窗口内网侧累计缺测 {miss_n:,} 条{extra}。")
            base_miss_avg = facts.get("baseline_missing_power_avg")
            base_miss_rate = facts.get("baseline_missing_rate_pct")
            if base_miss_avg is not None:
                relation = "，目标日缺测明显高于基准期" if miss_n > float(base_miss_avg) else ""
                rate_txt = (f"、缺测率 {display_decimal(base_miss_rate):.2f}%" if base_miss_rate is not None else "")
                parts.append(
                    f"基准期日均缺测 {display_decimal(base_miss_avg):,.1f} 条{rate_txt}{relation}。"
                )
            fill_avg = facts.get("missing_fill_avg_kw")
            fill_cells = facts.get("missing_fill_cells")
            coverage = facts.get("missing_fill_coverage_pct")
            adj_target = facts.get("adjusted_target_avg_kw")
            comp_base = facts.get("comparable_baseline_avg_kw")
            if fill_avg is not None and adj_target is not None and comp_base is not None:
                cover_txt = (
                    f"，覆盖 {int(fill_cells):,} 个缺测网格-时段"
                    f"（占缺测单元 {display_decimal(coverage):.1f}%）"
                    if fill_cells is not None and coverage is not None else ""
                )
                parts.append(
                    f"按基准期同网格同时段均值回补缺测，平均每时段影响约 {display_decimal(fill_avg):,.2f} kW{cover_txt}；"
                    f"可比基准均值（按网格有效日平均）为 {display_decimal(comp_base):,.2f} kW，回补后目标均值为 "
                    f"{display_decimal(adj_target):,.2f} kW。"
                )
            common_cells = facts.get("common_cell_count")
            common_dev = facts.get("common_deviation_kw")
            common_pct = facts.get("common_deviation_pct")
            if common_cells and common_dev is not None:
                common_dev = float(common_dev)
                common_pct_s = (f"（{display_decimal(common_pct):+.2f}%）" if common_pct is not None else "")
                parts.append(
                    f"在目标日与基准期均完整观测的 {int(common_cells):,} 个网格-时段（同口径）上，"
                    f"目标均值 {display_decimal(facts.get('common_target_avg_kw')):,.2f} kW，"
                    f"基准均值 {display_decimal(facts.get('common_baseline_avg_kw')):,.2f} kW，"
                    f"偏差 {display_decimal(common_dev):+,.2f} kW{common_pct_s}。"
                )
            if facts.get("adjusted_deviation_kw") is not None and miss_n:
                parts.append("回补值为基于基准期网格均值的估算，不能替代真实需求判断。")
        if facts.get("dual_capacity"):
            dc = facts["dual_capacity"]
            parts.append(
                f"额定容量双口径：全量桩 {display_decimal(dc['all_capacity_kw']):,.2f} kW，正常桩 {display_decimal(dc['normal_capacity_kw']):,.2f} kW，相差 {display_decimal(dc['capacity_diff_pct']):.2f}%。"
            )
        contributors = facts.get("contributor_ranking") or []
        contributor_level = facts.get("contributor_level")
        if contributors and contributors[0].get("missing_power_count"):
            label = {"street": "街道", "grid": "网格"}.get(str(contributor_level), "行政区")
            top = [
                f"{d['district']}({d['missing_power_count']:,} 条)"
                for d in contributors[:3] if d.get("missing_power_count")
            ]
            if top:
                parts.append(f"缺测最集中的{label}：{'、'.join(top)}。")
        if (not any(scope.get(k) for k in ("district", "street", "grid_id"))
                and facts.get("district_ranking") and facts["district_ranking"][0]["missing_power_count"]):
            top_d = [f"{d['district']}({d['missing_power_count']:,} 条)" for d in facts["district_ranking"][:3] if d["missing_power_count"]]
            parts.append(f"缺测较多的行政区：{'、'.join(top_d)}。")
        return "".join(parts)

    if operator_id == "supply_gap":
        if facts.get("method") == "energy" and facts.get("top_energy_kwh") is not None:
            return (f"按电量初筛有桩网格，首位为 {facts['top_grid']}，"
                    f"{display_decimal(facts['top_energy_kwh']):,.2f} kWh。仅按电量排序，不能据此判定扩容需求。")
        parts = ["榜单内的供需缺口与空闲桩诊断结果："]
        if facts.get("top_grid") and facts.get("top_gap_score") is not None:
            parts.append(
                f"缺口得分最高的候选网格为 {facts.get('top_district', '')}{facts.get('top_street', '')} {facts['top_grid']}（得分 {display_decimal(facts['top_gap_score']):.2f}），共识别 {facts.get('high_gap_count', 0)} 个高缺口网格。"
            )
        if facts.get("district_summary"):
            ds = [
                f"{d['district']}({d['high_gap_grid_count']} 个)"
                for d in facts["district_summary"][:3]
                if d.get("district")
            ]
            if ds:
                parts.append(f"高缺口网格集中分布于：{'、'.join(ds)}。")
        if facts.get("idle_candidates"):
            ic = facts["idle_candidates"][0]
            parts.append(
                f"有桩闲置候选首位为 {ic['grid_id']}（{ic.get('district', '')}{ic.get('street', '')}，闲置得分 {display_decimal(ic['idle_score']):.2f}，{ic['pile_count']} 根桩）。"
            )
        return "".join(parts)

    if facts.get("mode") == "current":
        start = slot_to_time_label(int(window["slot"])) if window.get("slot") else ""
        prefix = f"{name} {window.get('date', '')} {start}".strip()
        return f"{prefix} 已完成窗口的实测{mlabel}为 {_format_value(facts.get('current_value'), unit)}。"

    return ""


def _describe_series(name, date_txt, interval, rows, metric, label, unit, facts, slot_window=None) -> str:
    """Describe the measured slots without adding power or averaging ratios across time."""
    valid = [r for r in rows if isinstance(r.get(metric), (int, float))]
    if not valid:
        return "查询时段没有有效观测。"
    prefix = f"{name} " + (f"{interval[0]} 至 {interval[1]} " if interval else date_txt)
    if slot_window:
        prefix += f"{slot_to_time_label(slot_window[0])}–{slot_to_time_label(slot_window[1])} "
    full = len(valid) == 96 and not interval and {r["slot"] for r in valid} == set(range(1, 97))
    count = "全天共 96 段" if full else f"共 {len(valid)} 条有效观测"
    text = f"{prefix}{label}{count}"
    if any(r.get("missing_count") for r in rows) or len(valid) < len(rows):
        text += "，存在缺测，仅按有效观测统计"
    if full and metric in TIME_ADDITIVE:
        facts["total"] = math.fsum(r[metric] for r in valid)
        text += f"，各时段合计 {_format_value(facts['total'], unit)}"
        if metric != "energy_kwh":
            text += "（按时段累计，未跨时段去重）"
    if len({r[metric] for r in valid}) == 1:
        return text + f"，各时段均为 {_format_value(valid[0][metric], unit)}。"
    for key, term, pick in (("peak", "最高", max), ("min", "最低", min)):
        value = pick(r[metric] for r in valid)
        tied = [r for r in valid if r[metric] == value]
        r = tied[0]
        facts.update({key + "_value": value, key + "_slot": r["slot"], key + "_count": len(tied)})
        when = (str(r.get("date", "")) + " " if interval else "") + slot_to_time_label(int(r["slot"]))
        if len(tied) > 1:
            when += f" 等 {len(tied)} 个时段并列"
        text += f"，{term}为 {_format_value(value, unit)}（{when}）"
    return text + "。"


def _describe_query_output(
    task: dict[str, Any],
    ev: dict[str, Any],
    rows: list[dict[str, Any]],
    table: dict[str, Any],
    chart_spec: dict[str, Any],
    facts: dict[str, Any],
) -> str:
    goal = str(task.get("goal") or "")
    scope = _as_dict(ev.get("scope"))
    window = _as_dict(ev.get("window"))
    unit = str(chart_spec.get("unit") or ev.get("unit") or "")
    name = scope.get("grid_id") or (
        f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street") else scope.get("district")
    ) or "全市"
    date_txt = f"{window['date']} " if window.get("date") else ""
    slot_txt = f"slot {window['slot']}（{slot_to_time_label(int(window['slot']))}）" if window.get("slot") else ""

    if not slot_txt and window.get("slot_window"):
        start_slot, end_slot = window["slot_window"]
        slot_txt = f"{slot_to_time_label(int(start_slot))}–{slot_to_time_label(int(end_slot))}"
    conditions = (ev.get("semantic") or {}).get("query_spec") or task.get("query_spec") or {}
    if goal == "curve" and facts.get("curve") and conditions.get("intent") != "time":
        obs = sum(r.get("charge_load_kw") is not None for r in rows)
        pk_slot = facts.get("peak_slot")
        pk_val = facts.get("peak_value")
        avg_val = facts.get("avg_value")
        pk_desc = (
            f"，峰值出现在 slot {pk_slot}（{slot_to_time_label(int(pk_slot))}，{_format_value(pk_val, 'kW')}）"
            if pk_slot is not None and pk_val is not None
            else ""
        )
        avg_label = "平均负荷" if facts.get("complete_coverage") else "有效观测的平均负荷"
        avg_desc = f"，{avg_label} {_format_value(avg_val, 'kW')}" if avg_val is not None else ""
        cnt_desc = f"共 {len(rows)} 段" if obs == len(rows) else f"共 {len(rows)} 段（其中 {obs} 段有效）"
        coverage_note = "部分时段存在网格缺测。" if facts.get("partial_slot_count") else ""
        return f"{name} {date_txt}全天充电负荷曲线{cnt_desc}{avg_desc}{pk_desc}。{coverage_note}"

    if goal == "grid_latest":
        r = rows[0]
        return (
            f"网格 {r.get('grid_id')}（{r.get('district', '')}{r.get('street', '')}）最新日均负荷为 "
            f"{_format_value(r.get('avg_charge_load_kw'), 'kW')}，负载率 {_format_value(r.get('load_ratio'), 'ratio')}。"
        )

    if goal == "street_daily":
        r = rows[0]
        return f"{name} {date_txt}日充电量为 {_format_value(r.get('energy_kwh'), 'kWh')}。"

    if str(ev.get("expected_source") or "") == "forecast":
        first = rows[0]
        if "rule_id" in first:
            names = {"F-OVERLOAD": "过载", "F-QUEUE": "排队"}
            return "当前预测预警规则为" + "、".join(
                f"{names.get(r.get('rule_id'), r.get('rule_id'))} {_format_value(r.get('threshold'), 'ratio')}"
                f"（{'启用' if r.get('enabled', True) else '停用'}）"
                for r in rows
            ) + "。"
        if "wape" in first:
            base_wape = first.get("baseline_wape")
            base_part = f"同段均值基线 WAPE 为 {_format_value(base_wape, 'ratio')}。" if base_wape is not None else ""
            return (
                f"{name} {date_txt}预测评估指标：有效样本 {_format_value(first.get('valid_count'), '条')}，"
                f"WAPE {_format_value(first.get('wape'), 'ratio')}，"
                f"MAE {_format_value(first.get('mae_kw'), 'kW')}，"
                f"RMSE {_format_value(first.get('rmse_kw'), 'kW')}。{base_part}"
            )
        if any("predicted_kw" in r or "predicted_charge_load_kw" in r for r in rows):
            pairs = [r for r in rows if r.get("error_kw") is not None]
            if len(rows) == 1:
                sl = first.get("slot") or first.get("target_slot")
                t_lbl = slot_to_time_label(int(sl)) if sl is not None else ""
                pred = first.get("predicted_kw", first.get("predicted_charge_load_kw"))
                experiment = first.get("experiment") or window.get("experiment")
                method = "15 分钟滚动预测" if experiment == "rolling" else "整日盲测预测" if experiment == "blind" else ""
                detail = f"{name} {date_txt}{t_lbl} {method}"
                valid, total = first.get("valid_count"), first.get("expected_count")
                full = first.get("forecast_total_kw")
                if valid == 0:
                    value = full if full is not None else pred
                    return (f"{detail}，全量预测总量 {_format_value(value, 'kW')}。"
                            "没有可配对的实测网格，无法计算预测偏差。")
                if valid is not None and total:
                    detail += f"，配对网格小计（{valid:,}/{total:,} 个网格），"
                detail += f"预测负荷 {_format_value(pred, 'kW')}"
                if pairs:
                    delta = display_decimal(first["error_kw"])
                    detail += f"，实测 {_format_value(first['actual_kw'], 'kW')}，预测减实测为 {delta:+,.2f} kW"
                    if delta:
                        detail += "（预测偏高）" if delta > 0 else "（预测偏低）"
                if full is not None and (valid != total or full != pred):
                    detail += f"。全量预测总量 {_format_value(full, 'kW')}"
                if valid is not None and total and valid < total:
                    detail += "。全量预测与配对实测的网格范围不同，不能直接比较"
                return detail + "。"
            if pairs:
                worst = max(pairs, key=lambda r: abs(float(r["error_kw"])))
                mean_err = sum(abs(float(r["error_kw"])) for r in pairs) / len(pairs)
                w_slot = worst.get("slot") or worst.get("target_slot")
                w_lbl = slot_to_time_label(int(w_slot)) if w_slot is not None else ""
                return (
                    f"{name} {date_txt}预测与实测对比：{len(pairs)} 个有效时段的平均绝对误差为 {display_decimal(mean_err):,.2f} kW，"
                    f"最大偏差出现在 {w_lbl}，预测减实测为 {display_decimal(float(worst['error_kw'])):+,.2f} kW。"
                )
        return f"{name} {date_txt}共查询到 {len(rows)} 条预测记录。"

    if str(ev.get("expected_source") or "") == "realtime":
        first = rows[0]
        if "rule_id" in first:
            return "当前实时告警规则共 " + f"{len(rows)} 条。"
        val = first.get("charge_load_kw")
        if val is not None:
            stale_note = "（实时流已过期/回放状态）" if window.get("stale") or first.get("stale") else ""
            return f"{name} {date_txt}{slot_txt}实时充电负荷为 {_format_value(val, 'kW')}{stale_note}。"
        return f"{name} 共查询到 {len(rows)} 条实时记录。"

    cols = list(table.get("columns") or [])
    primary_metric = facts.get("primary_metric")
    metric_label = primary_metric or "指标"
    for c in cols:
        if c.get("key") == primary_metric:
            metric_label = str(c.get("label") or primary_metric)
            unit = unit or str(c.get("unit") or "")
            break

    interval = window.get("date_range") or conditions.get("date_range")
    if partitions := conditions.get("partition_by"):
        key = partitions[0]
        label = "每天" if key == "date" else "各区"
        order = "最低" if conditions.get("direction") == "ASC" else "最高"
        n = conditions["top_n"]
        period = " 至 ".join(interval) if interval else date_txt.strip()
        entity = "网格" if "grid_id" in rows[0] else "街镇" if "street" in rows[0] else "行政区"
        groups = {}
        for row in rows:
            place = row.get("grid_id") or ((row.get("district", "") if key != "district" else "") + row.get("street", ""))
            reading = _format_value(row[primary_metric], unit)
            groups.setdefault(row[key], []).append(f"{row['group_rank']}. {place} {reading}")
        facts["partition_by"] = partitions
        summary = f"{name} {period}，{label}{metric_label}{order}的 {n} 个{entity}，共返回 {len(rows)} 条。"
        return "\n".join([summary, *(f"{k}　{'、'.join(items)}" for k, items in groups.items())])
    if primary_metric and rows[0].get("slot") is not None and conditions.get("intent") == "ranking":
        direction = "最低" if conditions.get("direction") == "ASC" else "最高"
        if interval and not date_txt:
            date_txt = f"{interval[0]} 至 {interval[1]} "
        labels = [
            f"{(str(r['date']) + ' ') if r.get('date') else ''}{slot_to_time_label(int(r['slot']))}"
            f"（第 {int(r['slot'])} 段）{_format_value(r.get(primary_metric), unit)}"
            for r in rows
        ]
        facts.update(direction=direction, extreme_slot=rows[0]["slot"], extreme_value=rows[0].get(primary_metric))
        if rows[0].get("date"):
            facts["extreme_date"] = str(rows[0]["date"])[:10]
        if len(rows) == 1:
            count = (ev.get("coverage") or {}).get("tie_count") or 1
            tie = f"共 {count} 个时段并列，显示其中一个。" if count > 1 else ""
            return f"{name} {date_txt}{metric_label}{direction}的时段为 {labels[0]}。{tie}"
        return f"{date_txt}{name}{metric_label}{direction}的 {len(rows)} 个时段依次为{'、'.join(labels)}。"
    if primary_metric and rows[0].get("slot") is not None and (interval or conditions.get("group_by") == ["slot"] or goal == "curve"):
        return _describe_series(name, date_txt, interval, rows, primary_metric, metric_label, unit, facts,
                                window.get("slot_window") or conditions.get("slot_window"))
    if interval and not rows[0].get("date"):
        date_txt = f"{interval[0]} 至 {interval[1]} "
    if primary_metric and interval and rows[0].get("date") and rows[0].get("slot") is None:
        valid = [r for r in rows if isinstance(r.get(primary_metric), (int, float))]
        if not valid:
            return "没有找到相关数据。"
        q_text = task.get("question", "")
        both_extrema = len(valid) >= 2 and (
            ("最高" in q_text and "最低" in q_text) or ("最多" in q_text and "最少" in q_text)
        )
        low = conditions.get("direction") == "ASC" or "最低" in q_text
        best = (min if low else max)(valid, key=lambda r: r[primary_metric])
        days = (date.fromisoformat(interval[1]) - date.fromisoformat(interval[0])).days + 1
        missing_dates = (ev.get("coverage") or {}).get("missing_dates")
        missing = len(missing_dates) if missing_dates is not None else days - len(valid)
        details = "、".join(f"{r['date']} {_format_value(r[primary_metric], unit)}" for r in valid)
        caveat = f"区间缺少 {missing} 天，仅按已观测日期统计，" if missing else ""
        if both_extrema:
            high_row = max(valid, key=lambda r: r[primary_metric])
            low_row = min(valid, key=lambda r: r[primary_metric])
            facts.update(
                extreme_date=high_row["date"], extreme_value=high_row[primary_metric],
                max_date=high_row["date"], max_value=high_row[primary_metric],
                min_date=low_row["date"], min_value=low_row[primary_metric],
                direction="最高与最低", missing_days=missing,
            )
            return (
                f"{name}{metric_label}分别为 {details}，{caveat}"
                f"{high_row['date']} 最高（{_format_value(high_row[primary_metric], unit)}），"
                f"{low_row['date']} 最低（{_format_value(low_row[primary_metric], unit)}）。"
            )
        facts.update(extreme_date=best["date"], extreme_value=best[primary_metric],
                     direction="最低" if low else "最高", missing_days=missing)
        if len(valid) == 1:
            return f"{caveat}{name}{metric_label}{facts['direction']}的是 {best['date']}，为 {_format_value(best[primary_metric], unit)}。"
        return f"{name}{metric_label}分别为 {details}，{caveat}{best['date']} {facts['direction']}。"
    if len(rows) == 1 and primary_metric and not conditions.get("top_n", 0):

        val_str = _format_value(rows[0].get(primary_metric), unit)
        dim_parts = [
            str(rows[0][k]) + (" 年建成的充电桩" if k == "build_year" else "")
            for k in ("district", "street", "grid_id", "date", "build_year", "operator")
            if rows[0].get(k) is not None and k != primary_metric
        ]
        subj = " ".join(dim_parts) if dim_parts else f"{name} {date_txt}{slot_txt}".strip()
        if dim_parts and not rows[0].get("date") and primary_metric not in ("pile_count", "piled_grid_count", "grid_count"):
            subj = f"{subj} {date_txt}{slot_txt}".strip()
        if rows[0].get("date") and not any(rows[0].get(k) for k in ("district", "street", "grid_id")):
            subj = f"{name} {subj}"
        if rows[0].get("date") and rows[0].get("slot"):
            point = int(rows[0]["slot"])
            subj += f" {slot_to_time_label(point)}（第 {point} 段）"
            if primary_metric == "peak_load_kw":
                facts.update(extreme_slot=point, extreme_date=rows[0]["date"])
        rank = (ev.get("semantic") or {}).get("ranked_by") or {}
        if (rank.get("field") == primary_metric and rank.get("limit") == 1
                and rank.get("direction") in ("DESC", "ASC") and dim_parts):
            word = "最高" if rank["direction"] == "DESC" else "最低"
            facts.update(direction=word, ranked_first=True)
            return f"按{metric_label}排序，{subj}{word}，为 {val_str}。"
        if primary_metric == "veh_count" and not window.get("slot"):
            return f"{subj}各时段车流量合计 {val_str}（未跨时段去重）。"
        if (conditions.get("intent") == "filter" and conditions.get("threshold") is not None
                and conditions.get("op") and conditions.get("count_of") == "grid_id"):
            f_metric = METRIC_REGISTRY.get(str(conditions.get("metric") or ""))
            f_label = f_metric.label if f_metric else str(conditions.get("metric") or "")
            f_unit = f_metric.unit if f_metric else ""
            bounds = conditions.get("bounds") or [(conditions["op"], conditions["threshold"])]
            return f"{subj} {f_label}{describe_bounds(bounds, f_unit)} 的{metric_label}为 {val_str}。"
        return f"{subj}的{metric_label}为 {val_str}。"

    if primary_metric:
        spec_x = (chart_spec.get("encoding") or {}).get("x")
        if len(rows) == 96 and spec_x == "slot" and facts.get("peak_slot") is not None:
            return (
                f"{name} {date_txt}{metric_label}共 96 段，"
                f"峰值为 {_format_value(facts.get('peak_value'), unit)}，"
                f"出现在 {slot_to_time_label(int(facts['peak_slot']))}。"
            )
        dim_key = spec_x if spec_x and spec_x != primary_metric else next(
            (c["key"] for c in cols if c.get("role") in ("dimension", "time") and c.get("key") != primary_metric),
            None,
        )
        if dim_key:
            if len(rows) > 20:
                return f"{name} {date_txt}{metric_label}共 {len(rows)} 条，详见数据表。"
            items = []
            for r in rows:
                label = r.get("street") or r.get(dim_key)
                if r.get("street") and r.get("district"):
                    label = r["district"] + r["street"]
                items.append(f"{label}（{_format_value(r.get(primary_metric), unit)}）")
            sem = ev.get("semantic") or {}
            rank = sem.get("ranked_by") or {}
            if (sem.get("include_ties") and (ev.get("coverage") or {}).get("tie_count") == len(rows) > 1
                    and rank.get("field") == primary_metric and rank.get("limit") == 1
                    and rank.get("direction") in ("ASC", "DESC")):
                direction = "最低" if rank["direction"] == "ASC" else "最高"
                dimension = next((c.get("label") for c in cols if c["key"] == dim_key), None) or dim_key
                facts.update(direction=direction, tie_count=len(rows), tie_dimension=dim_key)
                return f"{date_txt}{slot_txt}按{dimension}统计，{metric_label}并列{direction}的是{'、'.join(items)}。"
            n = conditions.get("top_n")
            if n == 1 and len(items) == 1 and conditions.get("intent") == "ranking":
                direction = "最低" if conditions.get("direction") == "ASC" else "最高"
                facts.update(direction=direction, ranked_first=True)
                return f"{date_txt}{slot_txt}{metric_label}{direction}的是{items[0]}。"
            short = f"仅返回 {len(rows)} 项，不足 {n} 项。" if n and len(rows) < n else ""
            if short:
                facts["shortfall"] = n - len(rows)
            return f"{date_txt}{slot_txt}{metric_label}依次为{'、'.join(items)}。{short}"

    return f"查询完成，共返回 {len(rows)} 条记录。"


def _build_query_link(
    ev: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not rows:
        return None
    src = str(ev.get("expected_source") or "mysql")
    page = "realtime" if src == "realtime" else ("forecast" if src == "forecast" else "history")
    scope = _as_dict(ev.get("scope"))
    window = _as_dict(ev.get("window"))
    fact_map = facts or {}
    first = rows[0]

    focus = scope.get("district") or first.get("district")
    street = scope.get("street") or first.get("street")
    grid_id = scope.get("grid_id") or first.get("grid_id")
    if fact_map.get("extreme_slot") is not None:
        slot = fact_map.get("extreme_slot")
    elif window.get("slot") is not None:
        slot = window.get("slot")
    elif len(rows) == 96:
        slot = 0
    else:
        slot = first.get("slot") or first.get("target_slot")
    date_val = (
        fact_map.get("extreme_date")
        or window.get("date")
        or first.get("date")
        or first.get("target_date")
        or VALID_DATE_MAX
    )
    if page == "forecast":
        metric = "predicted_charge_load_kw"
    else:
        metric = ev.get("metric") or "charge_load_kw"

    return {
        "page": page,
        "date": str(date_val)[:10] if date_val else None,
        "focus": str(focus) if focus else None,
        "street": str(street) if street else None,
        "grid_id": str(grid_id) if grid_id else None,
        "slot": int(slot) if isinstance(slot, (int, float)) and 0 <= int(slot) <= 96 else None,
        "metric": str(metric) if metric else None,
    }


_MAP_DAILY_METRICS = frozenset({
    "energy_kwh", "avg_charge_load_kw", "load_ratio",
    "avg_veh_count", "avg_charging_veh_count", "pile_count",
})
_MAP_RANGE_METRICS = frozenset({"energy_kwh", "load_ratio"})
_MAP_SLOT_METRICS = frozenset({
    "charge_load_kw", "load_ratio", "veh_count", "charging_veh_count",
    "station_load_kw", "pv_gen_kw",
})


def _build_map_spec(
    *,
    ev: dict[str, Any],
    conditions: dict[str, Any],
    window: dict[str, Any],
    rows: list[dict[str, Any]],
    query_method: str,
    metric_hint: str = "",
    facts: dict[str, Any] | None = None,
    goal: str = "",
) -> dict[str, Any] | None:
    """Return an explicit map payload whenever an exact semantic-match heatmap layer exists."""
    row_dicts = [r for r in rows if isinstance(r, dict)]
    if not row_dicts or query_method not in ("semantic", "template", "tool_lookup"):
        return None
    fact_map = facts or {}
    scope = _as_dict(ev.get("scope"))
    expected_source = str(ev.get("expected_source") or "")

    # Threshold counts / filtered grid counts cannot be faithfully shown as an unfiltered heatmap.
    intent = str(conditions.get("intent") or "")
    if intent == "filter" or any(conditions.get(k) is not None for k in ("threshold", "op", "count_of")):
        return None

    # The forecast heatmap API requires a single target slot (1–96).
    if expected_source == "forecast":
        if len(row_dicts) != 1:
            return None
        first = row_dicts[0]
        if "rule_id" in first or "wape" in first:
            return None
        if not any("predicted_kw" in r or "predicted_charge_load_kw" in r for r in row_dicts):
            return None
        date_raw = window.get("date") or first.get("date") or first.get("target_date")
        date_val = str(date_raw or "").strip()[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_val):
            return None
        slot_raw = (
            window.get("slot")
            if window.get("slot") is not None
            else (
                fact_map.get("peak_slot")
                if fact_map.get("peak_slot") is not None
                else (first.get("slot") or first.get("target_slot"))
            )
        )
        try:
            slot = int(slot_raw) if slot_raw is not None else 0
        except (TypeError, ValueError):
            return None
        if not 1 <= slot <= 96:
            return None
        return {
            "page": "forecast",
            "date": date_val,
            "slot": slot,
            "metric": "predicted_charge_load_kw",
            "mode": "grid",
            "focus": str(scope.get("district") or "") or None,
            "street": str(scope.get("street") or "") or None,
            "grid_id": str(scope.get("grid_id") or "") or None,
        }

    # Realtime lookup with a concrete slot & charge_load_kw maps onto the exact same slot heatmap.
    if expected_source == "realtime":
        first = row_dicts[0]
        if "rule_id" in first or first.get("charge_load_kw") is None:
            return None
        date_val = str(window.get("date") or first.get("date") or "").strip()[:10]
        slot_raw = window.get("slot") if window.get("slot") is not None else first.get("slot")
        try:
            slot = int(slot_raw) if slot_raw is not None else 0
        except (TypeError, ValueError):
            return None
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_val) or not 1 <= slot <= 96:
            return None
        return {
            "page": "history",
            "date": date_val,
            "slot": slot,
            "metric": "charge_load_kw",
            "mode": "grid",
            "focus": str(scope.get("district") or "") or None,
            "street": str(scope.get("street") or "") or None,
            "grid_id": str(scope.get("grid_id") or "") or None,
        }

    grouped = conditions.get("group_by") or []
    if isinstance(grouped, str):
        grouped = [grouped]
    # Some parsers retain a constant district in GROUP BY. A fixed scope
    # does not turn a single regional indicator into a spatial distribution.
    has_spatial_group = any(k in ("district", "street", "grid_id") and not scope.get(k) for k in grouped)
    if not has_spatial_group and (window.get("date_range") or conditions.get("date_range")):
        if len(row_dicts) == 1 and not row_dicts[0].get("slot") and not scope.get("grid_id"):
            return None
    # A temporal result alone is not a spatial result. Explicit grid/street point
    # queries and geospatial rankings keep their map. Do not invent a ratio layer.
    if not has_spatial_group and not any(scope.get(k) or row_dicts[0].get(k)
                                         for k in ("district", "street", "grid_id")):
        return None
    if not has_spatial_group and conditions.get("metric") == "load_ratio" and not scope.get("grid_id"):
        return None

    # Resolve target slot: explicit window/condition slot > extreme_slot > curve/series peak_slot > daily (0).
    slot_raw = window.get("slot") if window.get("slot") is not None else conditions.get("slot")
    if slot_raw is None and fact_map.get("extreme_slot") is not None:
        slot_raw = fact_map.get("extreme_slot")
    if slot_raw is None and (goal == "curve" or "slot" in row_dicts[0]):
        if fact_map.get("peak_slot") is not None:
            slot_raw = fact_map.get("peak_slot")
        elif len(row_dicts) == 1 and row_dicts[0].get("slot") is not None:
            slot_raw = row_dicts[0].get("slot")
    try:
        slot = int(slot_raw) if slot_raw is not None else 0
    except (TypeError, ValueError):
        return None
    if slot != 0 and not 1 <= slot <= 96:
        return None

    metric = str(conditions.get("metric") or metric_hint or ev.get("metric") or "")
    raw_range = window.get("date_range") or conditions.get("date_range")
    date_range: list[str] | None = None

    if slot > 0:
        # Slot-level heatmap is single-day exact (date, slot, metric).
        if metric not in _MAP_SLOT_METRICS:
            return None
        date_val = (
            fact_map.get("extreme_date")
            or window.get("date")
            or conditions.get("date")
            or (row_dicts[0].get("date") if row_dicts[0].get("date") else None)
        )
        if not date_val:
            dates = {
                str(r.get("date"))[:10] for r in row_dicts
                if isinstance(r.get("date"), str) and r.get("date")
            }
            if len(dates) == 1:
                date_val = next(iter(dates))
        if not isinstance(date_val, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_val.strip()[:10]):
            return None
        date_val = date_val.strip()[:10]
    else:
        # Daily (slot=0) heatmap: single day or multi-day interval (restricted to energy_kwh / load_ratio).
        if raw_range is not None:
            if not isinstance(raw_range, (list, tuple)) or len(raw_range) != 2:
                return None
            start, end = (str(part).strip()[:10] for part in raw_range)
            if (
                not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end)
                or start > end
            ):
                return None
            if fact_map.get("extreme_date") and not has_spatial_group:
                # Multi-day date series winner ("哪天充电量最高") -> map that exact winning day.
                if metric not in _MAP_DAILY_METRICS:
                    return None
                date_val = str(fact_map["extreme_date"])[:10]
            else:
                if metric not in _MAP_RANGE_METRICS:
                    return None
                date_range = [start, end]
                date_val = end
        else:
            if metric not in _MAP_DAILY_METRICS:
                return None
            date_val = window.get("date") or conditions.get("date")
            if not date_val:
                dates = {
                    str(r.get("date"))[:10] for r in row_dicts
                    if isinstance(r.get("date"), str) and r.get("date")
                }
                if len(dates) == 1:
                    date_val = next(iter(dates))
            if not date_val and metric == "pile_count":
                # Static citywide/district pile_count is identical across snapshot dates.
                date_val = VALID_DATE_MAX
            if not isinstance(date_val, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_val.strip()[:10]):
                return None
            date_val = date_val.strip()[:10]

    scope_grid = str(scope.get("grid_id") or "")
    scope_district = str(scope.get("district") or "")
    scope_street = str(scope.get("street") or "")
    districts = {str(r.get("district")) for r in row_dicts if r.get("district")}
    streets = {
        (str(r.get("district") or ""), str(r.get("street")))
        for r in row_dicts if r.get("street")
    }
    focus = scope_district or None
    if not focus and len(districts) == 1:
        focus = next(iter(districts))
    if not focus and len(row_dicts) == 1 and row_dicts[0].get("district") and has_spatial_group:
        focus = str(row_dicts[0]["district"])
    street = scope_street or (
        next(iter(streets))[1] if len(streets) == 1 and not has_spatial_group else None
    )
    grid_id = scope_grid or (
        str(row_dicts[0].get("grid_id"))
        if len(row_dicts) == 1 and row_dicts[0].get("grid_id") else None
    )
    spec: dict[str, Any] = {
        "page": "history",
        "date": date_val,
        "slot": slot,
        "metric": metric,
        "mode": "grid",
        "focus": focus,
        "street": street,
        "grid_id": grid_id,
    }
    if date_range:
        spec["date_range"] = date_range
    return spec


def _build_analysis_map_spec(
    op_id: str,
    facts: dict[str, Any],
    window: dict[str, Any],
    scope: dict[str, Any],
    metric: str = "",
) -> dict[str, Any] | None:
    """Emit map_spec for Branch A whenever the underlying map layer matches the operator metric."""
    date_val = str(window.get("date") or facts.get("date") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_val):
        return None
    if op_id == "forecast_risk":
        horizon = int(facts.get("horizon") or window.get("horizon") or 1)
        slot_raw = window.get("slot")
        if horizon != 1 or slot_raw is None:
            return None
        try:
            slot = int(slot_raw)
        except (TypeError, ValueError):
            return None
        if not 1 <= slot <= 96:
            return None
        return {
            "page": "forecast",
            "date": date_val,
            "slot": slot,
            "metric": "predicted_charge_load_kw",
            "mode": "grid",
            "focus": scope.get("district"),
            "street": scope.get("street"),
            "grid_id": scope.get("grid_id"),
        }
    if op_id == "supply_gap" and facts.get("method") == "energy":
        return {
            "page": "history",
            "date": date_val,
            "slot": 0,
            "metric": "energy_kwh",
            "mode": "grid",
            "focus": facts.get("top_district") or scope.get("district"),
            "street": facts.get("top_street") or scope.get("street"),
            "grid_id": facts.get("top_grid") or scope.get("grid_id"),
        }
    if op_id in ("multi_compare", "period_compare"):
        slot_raw = window.get("slot")
        eff_metric = metric or "charge_load_kw"
        if slot_raw is None or eff_metric not in _MAP_SLOT_METRICS:
            return None
        try:
            slot = int(slot_raw)
        except (TypeError, ValueError):
            return None
        if not 1 <= slot <= 96:
            return None
        return {
            "page": "history",
            "date": date_val,
            "slot": slot,
            "metric": eff_metric,
            "mode": "grid",
            "focus": scope.get("district"),
            "street": scope.get("street"),
            "grid_id": scope.get("grid_id"),
        }
    if op_id == "curve_diagnostics":
        slot_raw = facts.get("peak_slot") or facts.get("drop_slot") or facts.get("rise_slot")
        if slot_raw is None:
            return None
        try:
            slot = int(slot_raw)
        except (TypeError, ValueError):
            return None
        if not 1 <= slot <= 96:
            return None
        return {
            "page": "history",
            "date": date_val,
            "slot": slot,
            "metric": "charge_load_kw",
            "mode": "grid",
            "focus": scope.get("district"),
            "street": scope.get("street"),
            "grid_id": scope.get("grid_id"),
        }
    if op_id == "fault_missing":
        fw = facts.get("fault_window")
        if not isinstance(fw, (list, tuple)) or not fw:
            return None
        try:
            slot = int(fw[0])
        except (TypeError, ValueError):
            return None
        if not 1 <= slot <= 96:
            return None
        top_d = (facts.get("district_ranking") or [{}])[0].get("district")
        return {
            "page": "history",
            "date": date_val,
            "slot": slot,
            "metric": "charge_load_kw",
            "mode": "grid",
            "focus": top_d or scope.get("district"),
            "street": scope.get("street"),
            "grid_id": scope.get("grid_id"),
        }
    return None


def _curve_facts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply the same zero/missing rules as a later calculation on the saved evidence."""
    values, missing, partial = {}, [], []
    flags_known = True
    for row in rows:
        slot = row["slot"]
        value, gaps = curve_reading(row)
        if value is None:
            row["charge_load_kw"] = None
            missing.append(slot)
            continue
        values[slot] = value
        if gaps is None:
            flags_known = False
        elif gaps:
            partial.append(slot)
    if not values:
        raise ValueError("全天负荷均缺测，无法计算日均或峰值。")
    peak, low = max(values, key=values.get), min(values, key=values.get)
    return {
        "curve": True, "valid_slots": len(values),
        "avg_value": round(math.fsum(values.values()) / len(values), 4),
        "peak_slot": peak, "peak_value": round(values[peak], 4),
        "min_slot": low, "min_value": round(values[low], 4),
        "missing_slot_count": len(missing), "missing_slots": sorted(missing)[:8],
        "partial_slot_count": len(partial) if flags_known else None, "partial_slots": sorted(partial)[:8],
        "complete_coverage": flags_known and not missing and not partial,
    }


def verify_and_build_output(task, *, finding, relevant_evidence, offline=False):
    card = _build_output(task, finding=finding, relevant_evidence=relevant_evidence, offline=offline)
    card = annotate(card, relevant_evidence)
    query = (card.get("semantic") or {}).get("query_spec") or {}
    if query.get("partition_by") and card["status"] in ("ok", "empty"):
        coverage = card["evidence"][0]["coverage"]
        short = coverage.get("short_groups", {})
        card["facts"].update(group_counts=coverage.get("group_counts", {}), short_groups=short)
        gaps = []
        if short:
            names = "、".join(f"{key}（{n} 项）" for key, n in short.items())
            gaps.append(f"以下分组有效结果不足 {query['top_n']} 项，{names}。")
        if card["table"]["truncated"]:
            gaps.append("结果已截断，不能确认各组名次完整。")
        if card["status"] == "empty":
            card["status"] = "insufficient"
        elif gaps:
            card["status"] = "partial"
        card["limitations"].extend(gaps)
        card["answer"] = "\n".join([card["answer"], *gaps])
    return card


def _query_method_for_evidence(ev: dict[str, Any]) -> str:
    """Keep the generation path explicit: model SQL vs rule/template SQL vs HBase/tools."""
    strategy = str(ev.get("strategy") or "semantic")
    traces = ev.get("traces") if isinstance(ev.get("traces"), list) else []
    trace = ev.get("trace") if isinstance(ev.get("trace"), dict) else {}
    tools = {
        str(item.get("tool") or "")
        for item in [*traces, trace]
        if isinstance(item, dict) and item.get("tool")
    }
    if strategy == "model_sql":
        return "model_sql"
    if strategy == "semantic":
        return "semantic"
    if strategy == "fallback":
        return "fallback"
    if "hbase_lookup" in tools:
        return "tool_lookup"
    if tools & {"realtime_stats", "forecast_lookup"} or strategy == "lookup":
        return "lookup"
    if strategy == "template":
        return "template"
    return "template"


def _build_output(
    task: dict[str, Any],
    *,
    finding: dict[str, Any] | None,
    relevant_evidence: dict[str, Any],
    offline: bool = False,
) -> dict[str, Any]:
    """Unified acceptance & ChatOutput builder for BOTH query outputs and analysis outputs."""
    result_id = str(task.get("result_id") or task.get("task_id") or "main")
    title = str(task.get("title") or task.get("summary") or "查询结果")
    is_analysis = task.get("role") == "analysis" and finding is not None

    ev_list = [e for e in relevant_evidence.values() if isinstance(e, dict)]
    light_evidence = [_build_lightweight_evidence(e, rows_ref=f"{result_id}.table") for e in ev_list]
    sources = [
        {
            "name": str(e.get("actual_source") or "cpw_app"),
            "source_type": str(e.get("expected_source") or "mysql"),
            "mode": str(e.get("mode") or "real"),
            "data_time": e.get("data_time"),
        }
        for e in ev_list
        if e.get("actual_source") and e.get("actual_source") != "未执行"
    ]
    traces = []
    for e in ev_list:
        ev_engine = str(e.get("engine")) if e.get("engine") else None
        for t in (e.get("traces") or [e.get("trace")]):
            if isinstance(t, dict):
                td = dict(t)
                if not td.get("engine") and ev_engine:
                    td["engine"] = ev_engine
                traces.append(td)
    for index, trace in enumerate(traces, 1):
        trace["step"] = index
    sql = next((t.get("sql") for t in reversed(traces) if t.get("sql")), None)

    limitations: list[str] = []
    for e in ev_list:
        for lim in e.get("limitations") or []:
            if lim and lim not in limitations:
                limitations.append(str(lim))
    if light_evidence and all(e.mode == "mock" for e in light_evidence):
        limitations.append("本项使用本地样例数据。")
    if offline:
        note = "模型未参与本项解读，使用已校验的规则/算子模板。"
        if note not in limitations:
            limitations.append(note)
    if any(e.mode == "replay" for e in light_evidence):
        limitations.append("使用业务时间回放，不代表当前实况。")
    if any(e.mode == "mock" for e in light_evidence) and any(
        e.mode != "mock" and e.actual_source != "未执行" for e in light_evidence
    ):
        limitations.append("本项混用了样例与已接入来源，仅供联调，不能用于实况判断。")

    # ------------------------------------------------------------------
    # Branch A: Business calculation
    # ------------------------------------------------------------------
    if is_analysis:
        assert finding is not None
        op_id = str(finding.get("operator_id") or task.get("operator_id") or "auto")
        status = str(finding.get("status") or "insufficient")
        for lim in finding.get("limitations") or []:
            if lim and lim not in limitations:
                limitations.append(str(lim))

        ref_ev = (
            relevant_evidence.get("forecast")
            or relevant_evidence.get("latest")
            or relevant_evidence.get("history")
            or (ev_list[0] if ev_list else {})
        )
        if op_id == "curve_diagnostics" and (finding.get("facts") or {}).get("date"):
            target = finding["facts"]["date"]
            ref_ev = next((e for e in ev_list if (e.get("window") or {}).get("date") == target), ref_ev)
        scope = _as_dict(ref_ev.get("scope")) or _as_dict(_as_dict(task.get("inputs")).get("scope"))
        window = _as_dict(ref_ev.get("window"))
        if op_id == "curve_diagnostics" and (finding.get("facts") or {}).get("date"):
            f = finding["facts"]
            window = {"date": f["date"]}
            if f.get("slot_from") and f.get("slot_to"):
                window["slot_window"] = [f["slot_from"], f["slot_to"]]
        if op_id == "forecast_risk" and not relevant_evidence.get("forecast"):
            window = {}

        if status != "ok":
            err_msg = _display_error(finding.get("error")) or "证据不足，未能完成分析。"
            if op_id == "forecast_risk" and "超时" in err_msg and any(
                e.get("expected_source") == "forecast" and e.get("status") != "ok" for e in ev_list
            ):
                err_msg = "预测查询超时，暂时无法判断后续时段的风险。"
            elif op_id == "period_compare" and (task.get("params") or {}).get("common_only") and "超时" in err_msg:
                err_msg = "查询超时，未能核实共同网格口径的变化。"
            checks = [{"name": "scope_window_coverage", "passed": False, "detail": err_msg}]
            return ChatOutput(
                result_id=result_id,
                title=title,
                status=status if status in ("empty", "unavailable", "out_of_range", "timeout", "unverified",
                                            "unsupported", "rejected") else "insufficient",  # type: ignore[arg-type]
                query_method="analysis",
                answer=err_msg,
                window=window,
                table=None,
                chart_spec=None,
                chart_type="none",
                chart=None,
                link=None,
                sql=sql,
                semantic=None,
                checks=checks,
                sources=sources,
                trace=traces,
                evidence_ids=[e.evidence_id for e in light_evidence],
                evidence=light_evidence,
                facts={},
                limitations=limitations,
                follow_up_questions=[],
            ).model_dump()

        # Sanitize rows + independent operator verification
        clean_rows, checks, rows_ok = sanitize_and_check_rows(list(finding.get("rows") or []))
        verified_ok, verify_detail = verify_analysis_finding(op_id, finding, relevant_evidence)
        checks.append({"name": "operator_recomputed", "passed": verified_ok, "detail": verify_detail})

        if not (rows_ok and verified_ok) or not clean_rows:
            err_msg = "发现与源记录无法相互验证，暂不展示结论。" if not verified_ok else "数据未通过时段或数值核验，暂不展示结论。"
            return ChatOutput(
                result_id=result_id,
                title=title,
                status="insufficient",
                query_method="analysis",
                answer=err_msg,
                window=window,
                table=None,
                chart_spec=None,
                chart_type="none",
                chart=None,
                link=None,
                sql=sql,
                semantic=None,
                checks=checks,
                sources=sources,
                trace=traces,
                evidence_ids=[e.evidence_id for e in light_evidence],
                evidence=light_evidence,
                facts={},
                limitations=limitations,
                follow_up_questions=[],
            ).model_dump()

        facts = sanitize_value(_as_dict(finding.get("facts")))
        unit = str(finding.get("unit") or "")
        metric = str(finding.get("metric") or "")
        chart_hint = _as_dict(finding.get("chart_hint"))
        is_fault = op_id == "fault_missing"

        # Special rich dual-curve chart for fault_window when actual + baseline curves exist
        display_rows = clean_rows
        color_field = None
        if (
            is_fault
            and relevant_evidence.get("actual")
            and relevant_evidence.get("baseline")
            and relevant_evidence["actual"].get("rows")
            and relevant_evidence["baseline"].get("rows")
        ):
            act_map = {int(r["slot"]): r.get("charge_load_kw") for r in relevant_evidence["actual"]["rows"] if r.get("slot")}
            base_map = {int(r["slot"]): r.get("baseline_load_kw") for r in relevant_evidence["baseline"]["rows"] if r.get("slot")}
            dual_rows = []
            for s in sorted(set(act_map) | set(base_map)):
                tl = slot_to_time_label(s)
                if s in act_map:
                    dual_rows.append({"slot": s, "time_label": tl, "series": "实际负荷", "charge_load_kw": act_map[s]})
                if s in base_map:
                    dual_rows.append({"slot": s, "time_label": tl, "series": "基线负荷", "charge_load_kw": base_map[s]})
            display_rows = dual_rows
            color_field = "series"
            chart_hint = {
                "mark": "line",
                "x": "slot",
                "y": "charge_load_kw",
                "highlights": [{"field": "slot", "from": facts["fault_window"][0],
                                "to": facts["fault_window"][1], "label": facts["fault_window_time"]}],
                "alternatives": ["area", "bar", "table"],
            }
            unit = "kW"
            metric = "charge_load_kw"
            window = {"date": facts["date"], "slot_window": facts["fault_window"]}

        table, spec = build_table_and_spec(
            display_rows,
            title=title,
            unit=unit,
            metric_meta=_ANALYSIS_COLUMN_META,
            mark_hint=chart_hint.get("mark"),
            x_field=chart_hint.get("x"),
            y_field=chart_hint.get("y"),
            color_field=color_field,
            highlights=chart_hint.get("highlights"),
            alternatives=chart_hint.get("alternatives"),
            sort=chart_hint.get("sort"),
        )
        chart_type, legacy_c = legacy_chart(table, spec)
        answer = _describe_analysis(op_id, facts, window, scope, unit, metric)
        if op_id == "supply_gap" and metric == "gap_score":
            ranked = [f"{r['grid_id']}（{display_decimal(r['gap_score']):.2f}）" for r in table["rows"][:10]
                      if r.get("grid_id") and isinstance(r.get("gap_score"), (int, float))]
            if ranked:
                answer += "按缺口得分排序为" + "、".join(ranked) + "。仅供初筛，扩容前仍需核实接电容量、用地与利用率。"

        # Accurate P1 dashboard link
        if op_id == "forecast_risk":
            link = {
                "page": "forecast",
                "date": window.get("date") or VALID_DATE_MAX,
                "focus": scope.get("district"),
                "street": scope.get("street"),
                "grid_id": scope.get("grid_id"),
                "slot": int(window["slot"]) if window.get("slot") is not None else None,
                "metric": "predicted_charge_load_kw",
            }
        elif op_id == "supply_gap":
            link = {
                "page": "history",
                "date": window.get("date") or VALID_DATE_MAX,
                "focus": facts.get("top_district") or scope.get("district"),
                "street": facts.get("top_street") or scope.get("street"),
                "grid_id": facts.get("top_grid") or scope.get("grid_id"),
                "slot": 0,
                "metric": metric,
            }
        elif op_id == "fault_missing":
            top_d = (facts.get("district_ranking") or [{}])[0].get("district")
            link = {
                "page": "history",
                "date": window.get("date") or VALID_DATE_MAX,
                "focus": top_d or scope.get("district"),
                "street": scope.get("street"),
                "grid_id": scope.get("grid_id"),
                "slot": facts["fault_window"][0],
                "metric": "charge_load_kw",
            }
        else:
            link = {
                "page": "history",
                "date": window.get("date") or VALID_DATE_MAX,
                "focus": scope.get("district"),
                "street": scope.get("street"),
                "grid_id": scope.get("grid_id"),
                "slot": int(window["slot"]) if window.get("slot") is not None else 0,
                "metric": metric or "charge_load_kw",
            }

        certified = bool(finding.get("certified", True)) and all(e.certified for e in light_evidence)
        semantic = {
            "metrics": [
                {
                    "key": metric or op_id,
                    "label": title,
                    "formula": str(finding.get("formula") or ""),
                    "unit": unit,
                }
            ],
            "filters": {**scope, **window},
            "grain": "15min" if is_fault or op_id in (
                "period_compare", "forecast_risk", "multi_compare", "curve_diagnostics"
            ) else "grid",
            "tables": list(dict.fromkeys(e.actual_source for e in light_evidence if e.actual_source != "未执行")),
            "certified": certified,
        }

        analysis_map_spec = _build_analysis_map_spec(op_id, facts, window, scope, metric=metric)
        return ChatOutput(
            result_id=result_id,
            title=title,
            status="ok",
            query_method="analysis",
            answer=answer,
            window=window,
            table=table,
            chart_spec=spec,
            chart_type=chart_type,
            chart=legacy_c,
            link=link,
            map_spec=analysis_map_spec,
            sql=sql,
            semantic=semantic,
            checks=checks,
            sources=sources,
            trace=traces,
            evidence_ids=[e.evidence_id for e in light_evidence],
            evidence=light_evidence,
            facts=facts,
            limitations=limitations,
            follow_up_questions=[],
        ).model_dump()

    # ------------------------------------------------------------------
    # Branch B: Direct Query Sub-Agent output (simple query skipped Analysis)
    # ------------------------------------------------------------------
    ev = ev_list[0] if ev_list else {}
    ev_status = str(ev.get("status") or "unavailable")
    strategy = str(ev.get("strategy") or "semantic")
    query_method = _query_method_for_evidence(ev)
    window = _as_dict(ev.get("window"))

    if ev_status != "ok":
        err_code = str(ev.get("error_code") or "")
        raw_err = _display_error(ev.get("error"), err_code)
        if err_code == "SQL_EXECUTION_ERROR":
            err_msg = raw_err
            out_status = "insufficient"
        elif err_code == "LLM_UNAVAILABLE":
            err_msg = raw_err or "当前问题超出受控模板范围，且未启用模型 SQL 生成，未执行数据库查询。"
            out_status = "unavailable"
        elif ev_status == "empty":
            err_msg = raw_err or "没有找到相关数据。"
            out_status = "empty"
        elif ev_status == "out_of_range":
            err_msg = raw_err or "请求超出系统数据覆盖范围。"
            out_status = "out_of_range"
        elif ev_status == "insufficient":
            err_msg = raw_err or "证据不足，无法完成查询。"
            out_status = "insufficient"
        else:
            err_msg = raw_err or "数据源当前不可用，请稍后重试。"
            out_status = "unavailable"
        checks = [
            {
                "name": "non_empty_or_honest",
                "passed": False,
                "detail": err_msg,
            }
        ]
        empty_table = (
            {"columns": [], "rows": [], "row_count": 0, "truncated": False}
            if out_status in ("empty", "unavailable", "insufficient")
            else None
        )
        return ChatOutput(
            result_id=result_id,
            title=title,
            status=out_status,  # type: ignore[arg-type]
            query_method=query_method,  # type: ignore[arg-type]
            answer=err_msg,
            window=window,
            table=empty_table,
            chart_spec=None,
            chart_type="none",
            chart=None,
            link=None,
            sql=sql,
            semantic=ev.get("semantic") or None,
            checks=checks,
            sources=sources,
            trace=traces,
            evidence_ids=[e.evidence_id for e in light_evidence],
            evidence=light_evidence,
            facts=({"error_code": err_code} if err_code else {})
            | ({"error_kind": ev.get("error_kind")} if ev.get("error_kind") else {}),
            limitations=limitations,
            follow_up_questions=[],
        ).model_dump()

    clean_rows, checks, rows_ok = sanitize_and_check_rows(list(ev.get("rows") or []))
    goal = str(task.get("goal") or "")
    curve_facts = {}
    metric = str(ev.get("metric") or "")
    is_forecast_src = ev.get("expected_source") == "forecast"
    if rows_ok and is_forecast_src:
        for row in clean_rows:
            if row.get("error_kw") is None:
                continue
            pred = row.get("predicted_kw", row.get("predicted_charge_load_kw"))
            actual, delta = row.get("actual_kw"), row["error_kw"]
            if (not all(type(v) in (int, float) for v in (pred, actual, delta))
                    or row.get("valid_count") == 0 or row.get("paired_predicted_kw", pred) != pred
                    or not math.isclose(pred - actual, delta, abs_tol=1e-8)):
                checks.append(dict(name="paired_error", passed=False, detail="无法核实同一批网格的预测与实测差值。"))
                rows_ok = False
                break
    if (rows_ok and len(clean_rows) == 96 and (metric == "charge_load_kw" or
            (not metric and goal == "curve" and "charge_load_kw" in clean_rows[0]))
            and {r.get("slot") for r in clean_rows} == set(range(1, 97))
            and len({r.get("date") for r in clean_rows if r.get("date")}) <= 1):
        try:
            curve_facts = _curve_facts(clean_rows)
            if curve_facts["partial_slot_count"] is None:
                limitations.append("曲线只反映各时段观测合计，未提供完整的逐网格缺测统计。")
        except ValueError as exc:
            checks.append({"name": "curve_coverage", "passed": False, "detail": str(exc)})
            rows_ok = False
    if not rows_ok or not clean_rows:
        err_msg = "数据未通过时段或数值核验，未展示未核实的结论。" if not rows_ok else "没有找到相关数据。"
        return ChatOutput(
            result_id=result_id,
            title=title,
            status="insufficient" if not rows_ok else "empty",
            query_method=query_method,  # type: ignore[arg-type]
            answer=err_msg,
            window=window,
            table={"columns": [], "rows": [], "row_count": 0, "truncated": False},
            chart_spec=None,
            chart_type="none",
            chart=None,
            link=None,
            sql=sql,
            semantic=ev.get("semantic") or None,
            checks=checks,
            sources=sources,
            trace=traces,
            evidence_ids=[e.evidence_id for e in light_evidence],
            evidence=light_evidence,
            facts={},
            limitations=limitations,
            follow_up_questions=[],
        ).model_dump()

    checks.append({"name": "non_empty_or_honest", "passed": True, "detail": f"返回 {len(clean_rows)} 条有效记录"})

    sem_raw = _as_dict(ev.get("semantic"))
    conditions = _as_dict(sem_raw.get("query_spec")) or _as_dict(task.get("query_spec"))
    slot_values = {
        int(r["slot"]) for r in clean_rows
        if r.get("slot") is not None and not isinstance(r.get("slot"), bool)
    }
    distinct_dates = {str(r.get("date"))[:10] for r in clean_rows if r.get("date")}
    complete_day = len(clean_rows) == 96 and slot_values == set(range(1, 97)) and len(distinct_dates) <= 1
    is_ranking = (
        conditions.get("intent") == "ranking"
        or (
            conditions.get("intent") != "time"
            and bool(conditions.get("top_n") or conditions.get("direction"))
        )
    )
    if not is_ranking and complete_day and "slot" in clean_rows[0]:
        clean_rows = sorted(clean_rows, key=lambda r: int(r.get("slot") or 0))

    unit = str(ev.get("unit") or "")
    mark_hint: str | None = "line" if goal == "curve" else None
    x_field: str | None = "slot" if goal == "curve" else None
    if clean_rows and "date" in clean_rows[0] and "slot" in clean_rows[0]:
        if len(clean_rows) == 1:
            x_field = "slot"
            mark_hint = "kpi"
        elif x_field is None:
            x_field = "slot"
            if mark_hint is None and is_ranking:
                mark_hint = "bar_horizontal"
    if is_ranking and x_field is None:
        dims = conditions.get("group_by") or []
        x_field = next((k for k in ("grid_id", "street", "district")
                        if k in dims and k in clean_rows[0]), None)
    if x_field is None and len(clean_rows) > 1:
        first_keys = set(clean_rows[0].keys())
        if "slot" in first_keys:
            x_field = "slot"
            if mark_hint is None and is_ranking:
                mark_hint = "bar_horizontal"
        elif "street" in first_keys and len({r.get("street") for r in clean_rows if r.get("street")}) > 1:
            x_field = "street"
        elif "grid_id" in first_keys and len({r.get("grid_id") for r in clean_rows if r.get("grid_id")}) > 1:
            x_field = "grid_id"
    if mark_hint is None and conditions.get("intent") == "compare" and len(clean_rows) >= 2:
        mark_hint = "table"

    if is_forecast_src and "predicted_kw" in clean_rows[0]:
        y_field: str | None = "predicted_kw"
    elif is_forecast_src and "predicted_charge_load_kw" in clean_rows[0]:
        y_field = "predicted_charge_load_kw"
    else:
        y_field = metric if metric and metric in clean_rows[0] else ("charge_load_kw" if curve_facts else None)

    color_field = (
        "date"
        if x_field == "slot" and not is_ranking and len({r.get("date") for r in clean_rows if r.get("date")}) > 1
        else None
    )

    # A filter's measure is not the output of a count. A custom single
    # measure must use its own registered unit throughout the chart and answer.
    if strategy == "model_sql" and not y_field:
        measures = [k for k in clean_rows[0] if k in METRIC_REGISTRY]
        if len(measures) == 1:
            y_field = measures[0]
            definition = METRIC_REGISTRY[y_field]
            unit = definition.unit
            sem_raw = {**sem_raw, "metrics": [dict(key=y_field, label=definition.label, unit=unit)]}

    partition = conditions.get("partition_by")
    if partition:
        mark_hint = "table"
        clean_rows = [{partition[0]: row[partition[0]], "group_rank": row["group_rank"], **row}
                      for row in clean_rows]
    table, spec = build_table_and_spec(
        clean_rows,
        title=title if title != "数据查询" else (str(task.get("question") or "查询结果")[:40]),
        unit=unit,
        mark_hint=mark_hint,
        x_field=x_field,
        y_field=y_field,
        color_field=color_field,
    )
    chart_type, legacy_c = legacy_chart(table, spec)

    # Extract deterministic facts from verified rows
    cols = list(table.get("columns") or [])
    primary_metric = y_field or next((c["key"] for c in cols if c.get("role") == "measure"), None)
    facts: dict[str, Any] = {
        "row_count": len(clean_rows),
        "slot_count": len(slot_values),
        "complete_day": complete_day,
        **curve_facts,
    }
    if conditions.get("direction"):
        facts["order_direction"] = conditions["direction"]
    if conditions.get("top_n"):
        facts["order_top_n"] = conditions["top_n"]
    if conditions.get("intent"):
        facts["intent"] = conditions["intent"]
    if primary_metric:
        facts["primary_metric"] = primary_metric
        if len(clean_rows) == 1 and not partition:
            row0 = clean_rows[0]
            if is_forecast_src and primary_metric in ("predicted_kw", "predicted_charge_load_kw"):
                facts.update({key: row0[key] for key in (
                    primary_metric, "actual_kw", "error_kw", "forecast_total_kw", "paired_predicted_kw",
                    "valid_count", "expected_count",
                ) if row0.get(key) is not None})
            else:
                facts["single_value"] = row0.get(primary_metric)
        elif not curve_facts and (goal == "curve" or complete_day) and slot_values:
            valid_pts = [
                (int(r["slot"]), float(r[primary_metric]))
                for r in clean_rows
                if r.get("slot") is not None and isinstance(r.get(primary_metric), (int, float))
                and not isinstance(r.get(primary_metric), bool)
            ]
            if valid_pts:
                pk_s, pk_v = max(valid_pts, key=lambda kv: kv[1])
                facts["peak_slot"] = pk_s
                facts["peak_value"] = round(pk_v, 4)
                facts["avg_value"] = round(math.fsum(v for _, v in valid_pts) / len(valid_pts), 4)

    if ev.get("truncated") or (ev.get("coverage") or {}).get("truncated"):
        table["truncated"] = True
    answer = _describe_query_output(task, ev, clean_rows, table, spec, facts)
    coverage = _as_dict(ev.get("coverage"))
    observed, total = coverage.get("observed_count"), coverage.get("expected_count")
    if (primary_metric == "charge_load_kw" and not is_forecast_src and window.get("slot") and len(clean_rows) == 1
            and type(observed) is int and type(total) is int and 0 < observed <= total):
        facts.update(observed_count=observed, expected_count=total)
        basis = f"实测合计覆盖 {observed:,}/{total:,} 个网格"
        if observed < total:
            basis += "。缺测网格未按零计"
            facts["population_note"] = basis
        answer = f"{answer.rstrip('。')}，{basis}。"
    if note := sem_raw.get("population_note"):
        observed, total = coverage.get("observed_grid_slots"), coverage.get("total_grid_slots")
        if observed is not None and total:
            note = f"{note.rstrip('。')}，有效格窗 {observed:,}/{total:,}。"
        note = note.rstrip("。")
        facts.update(population_scope=sem_raw["population_scope"], population_note=note)
        answer = f"{answer.rstrip('。')}（{note}）。"
    requested = sem_raw.get("requested_top_n")
    if (strategy == "model_sql" and type(requested) is int and len(clean_rows) < requested
            and not table.get("truncated") and not facts.get("shortfall")):
        facts.update(shortfall=requested - len(clean_rows), order_top_n=requested)
        answer += f"仅返回 {len(clean_rows)} 项，不足 {requested} 项。"
    link = _build_query_link(ev, clean_rows, facts=facts)
    map_spec = _build_map_spec(
        ev=ev,
        conditions=conditions,
        window=window,
        rows=clean_rows,
        query_method=query_method,
        metric_hint=str(primary_metric or metric or ""),
        facts=facts,
        goal=goal,
    )

    if sem_raw.get("correction"):
        answer = f"{sem_raw['correction'].rstrip('。')}。{answer}"
    if partition:
        # The selected row supplies its own date and location. A group report has no global winner.
        link = {k: v for k, v in (map_spec or {}).items() if k in ("date", "date_range", "slot", "page", "metric")} or None
        if map_spec:
            map_spec = {**link, "mode": "grid"}
    certified = bool(ev.get("certified", False))
    semantic = {
        "query_spec": _as_dict(sem_raw.get("query_spec")),
        "correction": sem_raw.get("correction"),
        "metrics": list(sem_raw.get("metrics") or []),
        "filters": _as_dict(sem_raw.get("filters")) or _as_dict(ev.get("scope")),
        "grain": str(sem_raw.get("grain") or strategy),
        "tables": list(sem_raw.get("tables") or []),
        "certified": certified,
    }

    return ChatOutput(
        result_id=result_id,
        title=spec.get("title") or title,
        status="ok",
        query_method=query_method,  # type: ignore[arg-type]
        answer=answer,
        window=window,
        table=table,
        chart_spec=spec,
        chart_type=chart_type,
        chart=legacy_c,
        link=link,
        map_spec=map_spec,
        sql=sql,
        semantic=semantic,
        checks=checks,
        sources=sources,
        trace=traces,
        evidence_ids=[e.evidence_id for e in light_evidence],
        evidence=light_evidence,
        facts=facts,
        limitations=limitations,
        follow_up_questions=[],
    ).model_dump()
