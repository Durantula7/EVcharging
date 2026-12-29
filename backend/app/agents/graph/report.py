"""Unified Main Agent verification, output building, fact checking, and direct presentation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import build_table_and_spec, legacy_chart, sanitize_value, slot_to_time_label
from app.agents.graph.events import (
    emit_step,
    upsert_step,
)
from app.agents.graph.nodes.verify import (
    checked_reply,
    sanitize_and_check_rows,
    verify_analysis_finding,
)
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.llm import FALLBACK_NOTICE
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.semantic.metrics import METRIC_REGISTRY
from app.schemas.chat import ChatOutput, ChatTurnData, Evidence

DISPLAY_FIELDS: tuple[str, ...] = (
    "answer",
    "chart",
    "chart_type",
    "table",
    "chart_spec",
    "link",
    "map_spec",
    "sql",
    "semantic",
    "sources",
    "trace",
    "checks",
    "follow_up_questions",
)

_ANALYSIS_COLUMN_META: dict[str, dict[str, str]] = {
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

_CONCEPT_KB: dict[str, str] = {
    "load_ratio": (
        "负载率（load_ratio）衡量充电设施在统计周期内的容量利用水平：\n"
        "• 分时/汇总公式：SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)（使用 NULLIF(..., 0) 防止除零产生 NaN）。\n"
        "• 日均负载率：日均充电负荷（energy_kwh / 24.0）除以额定总容量 capacity_kw。\n"
        "• 存储与展示：库内以小数比例存储（如 0.0156），前端与结论展示为百分比（1.56%）；查询“超过 1%”会自动换算为 > 0.01。"
    ),
    "slot_96": (
        "96 时段（slot）将每日 24 小时按每 15 分钟划分为 1..96 号时段：\n"
        "• 换算公式（v1.2 §11.1 起始时刻对齐）：slot = 1 + floor((hour * 60 + minute) / 15)。\n"
        "• 常用锚点：00:00 → slot 1、17:00 → slot 69、17:45 → slot 72、18:00 → slot 73、23:45 → slot 96。\n"
        "• 已知故障窗口：2026-09-07 17:00–20:00 对应 slot 69–80。"
    ),
    "thresholds": (
        "平台核心运行与预警阈值如下：\n"
        "• 预测过载风险阈值：预测负荷 > 额定容量 × 90%（0.90）。\n"
        "• 预测排队风险阈值：预测充电车辆数 > 充电桩数 × 80%（0.80）。\n"
        "• 实时断流判定（stale）：距离最新实时窗口更新超过 8 秒触发断流/回放标记。\n"
        "• 高供需缺口网格：gap_score >= 60（用于供需缺口与扩容候选分析）。"
    ),
    "gap_score": (
        "供需缺口得分与闲置得分（来源表 ads_grid_gap）：\n"
        "• 供需缺口得分（gap_score）：0.45 * D + 0.25 * (100 - S) + 0.30 * P，综合需求强度 D、供给短板 100 - S 与运行压力 P（无桩网格改用总车流修正需求项，避免退化为常数 25.0）。\n"
        "• 闲置得分（idle_score）：100 - P，严格限定有桩（pile_count > 0）且日负载率有效的网格。"
    ),
    "missing_rate": (
        "数据缺测率（missing_rate，来源表 ads_quality、dws_panel）：\n"
        "• 认证口径：SUM(numerator) / NULLIF(SUM(denominator), 0)，区分有桩网格分母与全量网格分母。\n"
        "• 零值与缺测严格区分：charge_load_kw=0 且 missing_power=0 属于真实零负荷；missing_power=1 或 NULL 属于缺测。\n"
        "• 2026-09-07 17:00–20:00（slot 69–80）存在已知网侧故障缺测窗口。"
    ),
    "forecast_metrics": (
        "预测评估指标（来源表 ads_forecast_metrics）：\n"
        "• WAPE：加权绝对百分比误差 SUM(|y_true - y_pred|) / NULLIF(SUM(|y_true|), 0)。\n"
        "• MAE：平均绝对误差（kW）；RMSE：均方根误差（kW）。\n"
        "• 离线预测表缺失时自动降级至历史同段均值基线（grid_slot_mean）并透明标注。"
    ),
    "energy_load": (
        "电量与负荷核心口径：\n"
        "• 日充电量（energy_kwh）：SUM(charge_load_kw) * 0.25（kWh，每个 15 分钟时段折算 0.25 小时）。\n"
        "• 日均充电负荷（avg_charge_load_kw）：energy_kwh / 24.0（kW）。\n"
        "• 分时充电负荷（charge_load_kw）：SUM(charge_load_kw)（kW）；峰值负荷（peak_load_kw）：MAX(slot_total_charge_load_kw)（kW）。"
    ),
    "veh_count": (
        "车辆与车流核心口径：\n"
        "• 车流量（veh_count）：15 分钟窗口内到达车辆数合计，公式 SUM(veh_count)，来源 dws_panel / rt_grid_15min，单位 辆。\n"
        "• 充电车辆数（charging_veh_count）：15 分钟窗口内充电车辆数合计，公式 SUM(charging_veh_count)。\n"
        "• 排队预警阈值：预测充电车数 > 充电桩数 × 80%（0.80）。"
    ),
}

def _strip_plain_markdown(text: str) -> str:
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^#{1,4}\s+", "", cleaned)
    return cleaned.strip()


def _format_value(val: Any, unit: str) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if unit == "kWh":
        return f"{Decimal(str(val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f} kWh"
    if unit == "ratio":
        return f"{num * 100:.2f}%"
    if unit == "%":
        return f"{num:.2f}%"
    if unit in ("根", "个", "条", "辆", "座"):
        if abs(num - round(num)) < 1e-6:
            return f"{int(round(num)):,} {unit}"
        return f"{num:,.2f} {unit}"
    if unit:
        return f"{num:,.2f} {unit}" if abs(num - round(num)) >= 1e-4 else f"{int(round(num)):,} {unit}"
    return f"{num:,.2f}" if abs(num - round(num)) >= 1e-4 else f"{int(round(num)):,}"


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
        coverage=_as_dict(ev_dict.get("coverage")),
        unit=str(ev_dict.get("unit") or ""),
        metric=str(ev_dict.get("metric") or ""),
        strategy=str(ev_dict.get("strategy") or ""),
        certified=bool(ev_dict.get("certified", True)),
        question=str(ev_dict.get("question") or ""),
        engine=str(ev_dict.get("engine")) if ev_dict.get("engine") else None,
        rows_ref=rows_ref,
        error=str(ev_dict.get("error") or ""),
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
            relative = f"相差 {delta_v:+,.2f} {unit}，基线为零，无法计算变化率".strip()
        elif facts.get("direction") == "持平":
            relative = "持平"
        else:
            relative = f"{facts.get('direction')} {abs(float(pct)):.2f}%"
        text = f"{prefix}，{sample}，{mlabel}为 {cur_txt}，比前 {facts.get('days')} 天同期均值 {base_txt} {relative}。"
        if common_only and facts.get("direction_diverged"):
            text += "与按各日观测汇总的方向不同，不能据此认定真实需求变化。"
        elif not common_only and facts.get("same_keys") is True:
            text += "各日有效网格集合已核实一致，无需另取明细。"
        elif not common_only and len(set(facts.get("observed_counts") or [])) > 1:
            text += "各日有效网格数不同，缺测可能影响对比。"
        return text

    if operator_id == "forecast_risk":
        start = slot_to_time_label(int(window["slot"])) if window.get("slot") else ""
        prefix = f"{name} {window.get('date', '')} {start}".strip()
        horizon = int(facts.get("horizon") or window.get("horizon") or 1)
        ov_cnt = int(facts.get("overload_count") or 0)
        q_cnt = int(facts.get("queue_count") or 0)
        ov_th = float(facts.get("overload_threshold", facts.get("threshold"))) * 100
        period = f"第 {window.get('slot')} 段" if horizon == 1 else f"起的 {horizon} 个时段"
        unit_obj = "个网格" if horizon == 1 else "个网格时段"
        text = f"{prefix} {period}覆盖 {facts.get('grid_count')} 个网格，预计有 {ov_cnt} {unit_obj}超过容量阈值（{ov_th:g}%）"
        if facts.get("queue_enabled"):
            q_th = float(facts["queue_threshold"]) * 100
            text += f"、{q_cnt} {unit_obj}触发排队预警（{q_th:g}%）"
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
        parts = [f"故障窗口（{facts.get('fault_window_time') or '17:00-20:00'}，slot {fw[0]}–{fw[1]}）诊断结果："]
        if facts.get("actual_window_avg_kw") is not None and facts.get("baseline_window_avg_kw") is not None:
            dev_kw = float(facts.get("window_deviation_kw") or 0.0)
            dev_pct = facts.get("window_deviation_pct")
            pct_s = f"（{dev_pct:+.2f}%）" if dev_pct is not None else ""
            parts.append(
                f"窗口内实际平均负荷 {facts['actual_window_avg_kw']:,.2f} kW，对比基线 {facts['baseline_window_avg_kw']:,.2f} kW，偏差 {dev_kw:+,.2f} kW{pct_s}。"
            )
        if facts.get("fault_window_missing_power") is not None:
            miss_n = int(facts["fault_window_missing_power"])
            piled_pct = facts.get("piled_missing_rate_pct")
            full_pct = facts.get("full_grid_missing_rate_pct")
            rate_desc = []
            if piled_pct is not None:
                rate_desc.append(f"有桩网格缺测率 {piled_pct:.2f}%")
            if full_pct is not None:
                rate_desc.append(f"全量网格口径 {full_pct:.2f}%")
            extra = f"（{'，'.join(rate_desc)}）" if rate_desc else ""
            parts.append(f"窗口内网侧累计缺测 {miss_n:,} 条{extra}。")
        if facts.get("dual_capacity"):
            dc = facts["dual_capacity"]
            parts.append(
                f"额定容量双口径：全量桩 {dc['all_capacity_kw']:,.2f} kW，正常桩 {dc['normal_capacity_kw']:,.2f} kW，相差 {dc['capacity_diff_pct']:.2f}%。"
            )
        if facts.get("district_ranking"):
            top_d = [f"{d['district']}({d['missing_power_count']:,} 条)" for d in facts["district_ranking"][:3]]
            parts.append(f"缺测较多的行政区：{'、'.join(top_d)}。")
        return "".join(parts)

    if operator_id == "supply_gap":
        parts = ["供需缺口与空闲桩诊断结果："]
        if facts.get("top_grid") and facts.get("top_gap_score") is not None:
            parts.append(
                f"缺口得分最高的候选网格为 {facts.get('top_district', '')}{facts.get('top_street', '')} {facts['top_grid']}（得分 {facts['top_gap_score']:.2f}），共识别 {facts.get('high_gap_count', 0)} 个高缺口网格。"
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
                f"有桩闲置候选首位为 {ic['grid_id']}（{ic.get('district', '')}{ic.get('street', '')}，闲置得分 {ic['idle_score']:.2f}，{ic['pile_count']} 根桩）。"
            )
        return "".join(parts)

    # multi_compare (current or multi-item comparison)
    if facts.get("mode") == "current":
        start = slot_to_time_label(int(window["slot"])) if window.get("slot") else ""
        prefix = f"{name} {window.get('date', '')} {start}".strip()
        return f"{prefix} 已完成窗口的实测{mlabel}为 {_format_value(facts.get('current_value'), unit)}。"

    max_item = facts.get("max_item") or {}
    min_item = facts.get("min_item") or {}
    text = (
        f"共对比 {facts.get('item_count', 0)} 项{mlabel}："
        f"最高为 {max_item.get('label')}（{_format_value(max_item.get('value'), unit)}），"
        f"最低为 {min_item.get('label')}（{_format_value(min_item.get('value'), unit)}），"
        f"极差 {_format_value(facts.get('spread'), unit)}。"
    )
    if facts.get("max_to_min_ratio") is not None:
        text += f"最大值约为最小值的 {facts['max_to_min_ratio']:.2f} 倍。"
    return text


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

    if goal == "curve":
        obs = sum(r.get("charge_load_kw") is not None for r in rows)
        pk_slot = facts.get("peak_slot")
        pk_val = facts.get("peak_value")
        avg_val = facts.get("avg_value")
        pk_desc = (
            f"，峰值出现在 slot {pk_slot}（{slot_to_time_label(int(pk_slot))}，{_format_value(pk_val, 'kW')}）"
            if pk_slot is not None and pk_val is not None
            else ""
        )
        avg_desc = f"，平均负荷 {_format_value(avg_val, 'kW')}" if avg_val is not None else ""
        cnt_desc = f"共 {len(rows)} 段" if obs == len(rows) else f"共 {len(rows)} 段（其中 {obs} 段有效）"
        return f"{name} {date_txt}全天充电负荷曲线{cnt_desc}{avg_desc}{pk_desc}。"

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
                detail = f"{name} {date_txt}{t_lbl} 预测负荷 {_format_value(pred, 'kW')}。"
                if pairs:
                    detail += f"实测 {_format_value(first.get('actual_kw'), 'kW')}，预测减实测为 {float(first['error_kw']):+,.2f} kW。"
                return detail
            if pairs:
                worst = max(pairs, key=lambda r: abs(float(r["error_kw"])))
                mean_err = sum(abs(float(r["error_kw"])) for r in pairs) / len(pairs)
                w_slot = worst.get("slot") or worst.get("target_slot")
                w_lbl = slot_to_time_label(int(w_slot)) if w_slot is not None else ""
                return (
                    f"{name} {date_txt}预测与实测对比：{len(pairs)} 个有效时段的平均绝对误差为 {mean_err:,.2f} kW，"
                    f"最大偏差出现在 {w_lbl}，预测减实测为 {float(worst['error_kw']):+,.2f} kW。"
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

    conditions = (ev.get("semantic") or {}).get("query_spec") or task.get("query_spec") or {}
    interval = window.get("date_range") or conditions.get("date_range")
    if primary_metric and interval and rows[0].get("date") and rows[0].get("slot") is None:
        valid = [r for r in rows if isinstance(r.get(primary_metric), (int, float))]
        if not valid:
            return "没有找到相关数据。"
        low = conditions.get("direction") == "ASC" or "最低" in task.get("question", "")
        best = (min if low else max)(valid, key=lambda r: r[primary_metric])
        days = (date.fromisoformat(interval[1]) - date.fromisoformat(interval[0])).days + 1
        missing_dates = (ev.get("coverage") or {}).get("missing_dates")
        missing = len(missing_dates) if missing_dates is not None else days - len(valid)
        facts.update(extreme_date=best["date"], extreme_value=best[primary_metric],
                     direction="最低" if low else "最高", missing_days=missing)
        details = "、".join(f"{r['date']} {_format_value(r[primary_metric], unit)}" for r in valid)
        caveat = f"区间缺少 {missing} 天，仅按已观测日期统计，" if missing else ""
        if len(valid) == 1:
            return f"{caveat}{name}{metric_label}{facts['direction']}的是 {best['date']}，为 {_format_value(best[primary_metric], unit)}。"
        return f"{name}{metric_label}分别为 {details}，{caveat}{best['date']} {facts['direction']}。"
    if len(rows) == 1 and primary_metric:
        first = rows[0]
        val_str = _format_value(first.get(primary_metric), unit)
        range_txt = (
            f"{interval[0]} 至 {interval[1]} "
            if isinstance(interval, (list, tuple)) and len(interval) == 2 else ""
        )
        slot_raw = first.get("slot") if first.get("slot") is not None else first.get("target_slot")
        if first.get("date") and slot_raw is not None:
            try:
                slot_int = int(slot_raw)
                slot_label = f"{slot_to_time_label(slot_int)}（第 {slot_int} 段）"
            except (TypeError, ValueError):
                slot_label = str(slot_raw)
            date_label = str(first["date"])
            if conditions.get("intent") == "ranking" or conditions.get("top_n"):
                direction = conditions.get("direction")
                extreme = "最低" if direction == "ASC" else "最高"
                return (
                    f"{range_txt}{name}{metric_label}{extreme}的时段是 "
                    f"{date_label} {slot_label}，为 {val_str}。"
                )
            return f"{range_txt}{name} {date_label} {slot_label}的{metric_label}为 {val_str}。"
        dim_key = next(
            (k for k in ("street", "district", "grid_id", "date", "build_year", "operator", "slot", "target_slot")
             if first.get(k) is not None and k != primary_metric),
            None,
        )
        dim_label = ""
        if dim_key in ("slot", "target_slot"):
            try:
                slot_int = int(first[dim_key])
                dim_label = f"{slot_to_time_label(slot_int)}（第 {slot_int} 段）"
            except (TypeError, ValueError):
                dim_label = str(first[dim_key])
        elif dim_key == "street" and first.get("district"):
            dim_label = f"{first['district']}{first['street']}"
        elif dim_key:
            dim_label = str(first[dim_key])
        if dim_label and (conditions.get("intent") == "ranking" or conditions.get("top_n")):
            direction = conditions.get("direction")
            extreme = "最低" if direction == "ASC" else "最高"
            if (
                isinstance(interval, (list, tuple)) and len(interval) == 2
                and dim_key in ("slot", "target_slot")
            ):
                return (
                    f"{interval[0]} 至 {interval[1]} 按每天同一时段汇总，"
                    f"{name}{metric_label}{extreme}的时段是 {dim_label}，区间累计 {val_str}。"
                )
            return f"{range_txt}{date_txt}{slot_txt}{metric_label}{extreme}的是 {dim_label}，为 {val_str}。"
        if dim_label:
            subj = dim_label
            if dim_key not in ("date",) and primary_metric not in ("pile_count", "piled_grid_count", "grid_count"):
                subj = f"{subj} {date_txt}{slot_txt}".strip()
        elif isinstance(interval, (list, tuple)) and len(interval) == 2:
            subj = f"{interval[0]} 至 {interval[1]} {name}".strip()
        else:
            subj = f"{name} {date_txt}{slot_txt}".strip()
        return f"{subj}的{metric_label}为 {val_str}。"

    if primary_metric:
        spec_x = (chart_spec.get("encoding") or {}).get("x")
        if facts.get("complete_day") and len(rows) == 96 and spec_x == "slot" and facts.get("peak_slot") is not None:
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
            direction = str(conditions.get("direction") or "")
            ranked = conditions.get("intent") == "ranking" or bool(
                conditions.get("top_n") and conditions.get("direction")
            )
            prefix = ""
            if ranked:
                dir_text = "从低到高" if direction == "ASC" else "从高到低"
                prefix = f"按{metric_label}{dir_text}前 {len(rows)} 项"
            if len(rows) > 20:
                lead = f"{name} {date_txt}{metric_label}" if not prefix else f"{name} {date_txt}{prefix}"
                return f"{lead}共 {len(rows)} 条，详见数据表。"
            items = []
            for r in rows:
                label = r.get("street") or r.get(dim_key)
                if r.get("street") and r.get("district"):
                    label = r["district"] + r["street"]
                elif dim_key in ("slot", "target_slot") and label is not None:
                    try:
                        slot_int = int(label)
                        label = f"{slot_to_time_label(slot_int)}（第 {slot_int} 段）"
                        if r.get("date"):
                            label = f"{r['date']} {label}"
                    except (TypeError, ValueError):
                        pass
                items.append(f"{label}（{_format_value(r.get(primary_metric), unit)}）")
            n = conditions.get("top_n")
            short = f"仅返回 {len(rows)} 项，不足 {n} 项。" if n and len(rows) < n else ""
            if short:
                facts["shortfall"] = n - len(rows)
            range_txt = (
                f"{interval[0]} 至 {interval[1]} "
                if isinstance(interval, (list, tuple)) and len(interval) == 2 else ""
            )
            return f"{range_txt}{date_txt}{slot_txt}{name}{prefix}依次为{'、'.join(items)}。{short}"

    return f"查询完成，共返回 {len(rows)} 条记录。"


def _build_query_link(ev: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    src = str(ev.get("expected_source") or "mysql")
    page = "realtime" if src == "realtime" else ("forecast" if src == "forecast" else "history")
    scope = _as_dict(ev.get("scope"))
    window = _as_dict(ev.get("window"))
    first = rows[0]

    focus = scope.get("district") or first.get("district")
    street = scope.get("street") or first.get("street")
    grid_id = scope.get("grid_id") or first.get("grid_id")
    slot = window.get("slot") if window.get("slot") is not None else (0 if len(rows) == 96 else first.get("slot") or first.get("target_slot"))
    date = window.get("date") or first.get("date") or first.get("target_date") or VALID_DATE_MAX
    metric = ev.get("metric") or ("predicted_charge_load_kw" if page == "forecast" else "charge_load_kw")

    return {
        "page": page,
        "date": str(date)[:10] if date else None,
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
) -> dict[str, Any] | None:
    """Return an explicit map payload only when this result has a matching geography layer."""
    row_dicts = [r for r in rows if isinstance(r, dict)]
    if not row_dicts or query_method not in ("semantic", "template", "tool_lookup"):
        return None
    expected_source = str(ev.get("expected_source") or "")
    if expected_source in ("realtime", "forecast"):
        return None
    if any(conditions.get(k) is not None for k in (
        "threshold", "op", "compare_districts", "count_of", "street_keys",
    )):
        return None
    intent = str(conditions.get("intent") or "")
    if intent in ("filter", "compare"):
        return None
    raw_range = window.get("date_range") or conditions.get("date_range")
    date_range: list[str] | None = None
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
        date_range = [start, end]
        date_val = end
    else:
        date_val = window.get("date") or conditions.get("date")
        if not date_val:
            dates = {
                str(r.get("date"))[:10] for r in row_dicts
                if isinstance(r.get("date"), str) and r.get("date")
            }
            if len(dates) == 1:
                date_val = next(iter(dates))
    if not isinstance(date_val, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_val.strip()):
        return None
    date_val = date_val.strip()[:10]
    slot_raw = window.get("slot") if window.get("slot") is not None else conditions.get("slot")
    try:
        slot = int(slot_raw) if slot_raw is not None else 0
    except (TypeError, ValueError):
        return None
    if slot != 0 and not 1 <= slot <= 96:
        return None
    if date_range and slot != 0:
        return None
    metric = str(conditions.get("metric") or metric_hint or ev.get("metric") or "")
    allowed = _MAP_SLOT_METRICS if slot else _MAP_DAILY_METRICS
    if metric not in allowed:
        return None
    scope = _as_dict(ev.get("scope"))
    grouped = conditions.get("group_by") or []
    if isinstance(grouped, str):
        grouped = [grouped]
    has_spatial_group = any(k in ("district", "street", "grid_id") for k in grouped)
    scope_grid = str(scope.get("grid_id") or "")
    scope_district = str(scope.get("district") or "")
    row_grid = any(r.get("grid_id") for r in row_dicts)
    districts = {str(r.get("district")) for r in row_dicts if r.get("district")}
    streets = {
        (str(r.get("district") or ""), str(r.get("street")))
        for r in row_dicts if r.get("street")
    }
    if len(row_dicts) == 1 and intent != "ranking" and not row_grid and not scope_grid:
        return None
    spatial_relevant = (
        has_spatial_group or row_grid or bool(scope_grid)
        or len(districts) >= 2 or len(streets) >= 2
    )
    if not spatial_relevant:
        return None
    focus = scope_district or None
    if not focus and len(districts) == 1:
        focus = next(iter(districts))
    if not focus and len(row_dicts) == 1 and row_dicts[0].get("district") and has_spatial_group:
        focus = str(row_dicts[0]["district"])
    street = str(scope.get("street") or "") or None
    grid_id = scope_grid or (
        str(row_dicts[0].get("grid_id"))
        if len(row_dicts) == 1 and row_dicts[0].get("grid_id") else None
    )
    spec = {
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


def verify_and_build_output(
    task: dict[str, Any],
    *,
    finding: dict[str, Any] | None,
    relevant_evidence: dict[str, Any],
    offline: bool = False,
) -> dict[str, Any]:
    """Unified acceptance & ChatOutput builder for BOTH query outputs and analysis outputs."""
    output_id = str(task.get("output_id") or task.get("task_id") or "main")
    title = str(task.get("title") or task.get("summary") or "查询结果")
    is_analysis = task.get("role") == "analysis" and finding is not None

    ev_list = [e for e in relevant_evidence.values() if isinstance(e, dict)]
    light_evidence = [_build_lightweight_evidence(e, rows_ref=f"{output_id}.table") for e in ev_list]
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
    traces = [dict(e["trace"]) for e in ev_list if isinstance(e.get("trace"), dict)]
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
    # Branch A: Analysis Sub-Agent output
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
        scope = _as_dict(ref_ev.get("scope")) or _as_dict(_as_dict(task.get("inputs")).get("scope"))
        window = _as_dict(ref_ev.get("window"))
        if op_id == "forecast_risk" and not relevant_evidence.get("forecast"):
            window = {}

        if status != "ok":
            err_msg = str(finding.get("error") or "证据不足，未能完成分析。")
            checks = [{"name": "scope_window_coverage", "passed": False, "detail": err_msg}]
            return ChatOutput(
                output_id=output_id,
                title=title,
                status=status if status in ("empty", "unavailable", "out_of_range", "insufficient") else "insufficient",  # type: ignore[arg-type]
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
                output_id=output_id,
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
        playbook_name = task.get("playbook")

        # Special rich dual-curve chart for fault_window when actual + baseline curves exist
        display_rows = clean_rows
        color_field = None
        if (
            op_id == "fault_missing"
            and playbook_name == "fault_window"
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
                "highlights": [{"field": "slot", "from": 69, "to": 80, "label": "故障窗口 17:00-20:00"}],
                "alternatives": ["area", "bar", "table"],
            }
            unit = "kW"
            metric = "charge_load_kw"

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
                "metric": "gap_score",
            }
        elif op_id == "fault_missing":
            top_d = (facts.get("district_ranking") or [{}])[0].get("district")
            link = {
                "page": "history",
                "date": window.get("date") or VALID_DATE_MAX,
                "focus": top_d or scope.get("district"),
                "street": scope.get("street"),
                "grid_id": scope.get("grid_id"),
                "slot": 69,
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
            "grain": "15min" if op_id in ("period_compare", "forecast_risk", "multi_compare") else "grid",
            "tables": list(dict.fromkeys(e.actual_source for e in light_evidence if e.actual_source != "未执行")),
            "playbook": playbook_name,
            "certified": certified,
        }

        return ChatOutput(
            output_id=output_id,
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
    query_method = (
        "model_sql"
        if strategy == "model_sql"
        else ("semantic" if strategy == "semantic" else ("tool_lookup" if strategy == "tool_lookup" else "template"))
    )
    window = _as_dict(ev.get("window"))

    if ev_status != "ok":
        raw_err = str(ev.get("error") or "")
        err_code = str(ev.get("error_code") or "")
        if err_code == "SQL_EXECUTION_ERROR":
            err_msg = f"本次查询的 SQL 未能执行成功（{raw_err or '数据库校验失败'}），未返回任何结果行。"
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
            err_msg = (
                raw_err
                if "不可用" in raw_err
                else f"数据源当前不可用（{raw_err or '连接失败'}），未返回任何结果行（请检查数据库或服务连接后重试）。"
            )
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
            output_id=output_id,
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
            facts={"error_code": err_code} if err_code else {},
            limitations=limitations,
            follow_up_questions=[],
        ).model_dump()

    clean_rows, checks, rows_ok = sanitize_and_check_rows(list(ev.get("rows") or []))
    if not rows_ok or not clean_rows:
        err_msg = "数据未通过时段或数值核验，未展示未核实的结论。" if not rows_ok else "没有找到相关数据。"
        return ChatOutput(
            output_id=output_id,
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

    unit = str(ev.get("unit") or "")
    metric = str(ev.get("metric") or "")
    goal = str(task.get("goal") or "")
    sem_raw = _as_dict(ev.get("semantic"))
    conditions = _as_dict(sem_raw.get("query_spec")) or _as_dict(task.get("query_spec"))
    intent = str(conditions.get("intent") or "")
    is_ranking = intent == "ranking" or bool(conditions.get("top_n") and conditions.get("direction"))

    slot_values: list[int] = []
    for row in clean_rows:
        if row.get("slot") is None:
            continue
        try:
            slot_values.append(int(row["slot"]))
        except (TypeError, ValueError):
            continue
    complete_day = (
        not is_ranking
        and len(clean_rows) == 96
        and len(slot_values) == 96
        and set(slot_values) == set(range(1, 97))
    )

    # Time-series charts are only valid for an ordered full-day curve. A slot ranking
    # is ordered by its metric, so drawing it as a timestamp line reverses the x-axis.
    if not is_ranking and complete_day and "slot" in clean_rows[0]:
        clean_rows = sorted(clean_rows, key=lambda r: int(r.get("slot") or 0))

    mark_hint = "line" if goal == "curve" else None
    if goal == "curve":
        mark_hint = "line"
    x_field: str | None = "slot" if goal == "curve" else None
    if clean_rows and "date" in clean_rows[0] and "slot" in clean_rows[0]:
        if len(clean_rows) == 1:
            # Single (date, slot) winner: KPI card shows date · time as its context label.
            x_field = "slot"
            mark_hint = "kpi"
        elif x_field is None:
            x_field = "slot"
            if mark_hint is None and is_ranking:
                mark_hint = "bar_horizontal"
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
    y_field = "charge_load_kw" if goal == "curve" else (metric if metric and metric in clean_rows[0] else None)

    table, spec = build_table_and_spec(
        clean_rows,
        title=title if title != "数据查询" else (str(task.get("question") or "查询结果")[:40]),
        unit=unit,
        mark_hint=mark_hint,
        x_field=x_field,
        y_field=y_field,
    )
    chart_type, legacy_c = legacy_chart(table, spec)

    # Extract deterministic facts from verified rows
    cols = list(table.get("columns") or [])
    primary_metric = y_field or next((c["key"] for c in cols if c.get("role") == "measure"), None)
    facts: dict[str, Any] = {
        "row_count": len(clean_rows),
        "slot_count": len(slot_values),
        "complete_day": complete_day,
    }
    if conditions.get("direction"):
        facts["order_direction"] = conditions["direction"]
    if conditions.get("top_n"):
        facts["order_top_n"] = conditions["top_n"]
    if conditions.get("intent"):
        facts["intent"] = conditions["intent"]
    if primary_metric:
        facts["primary_metric"] = primary_metric
        if len(clean_rows) == 1:
            facts["single_value"] = clean_rows[0].get(primary_metric)
        elif (goal == "curve" or complete_day) and slot_values:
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
                facts["avg_value"] = round(sum(v for _, v in valid_pts) / len(valid_pts), 4)

    answer = _describe_query_output(task, ev, clean_rows, table, spec, facts)
    link = _build_query_link(ev, clean_rows)

    if sem_raw.get("correction"):
        answer = f"{sem_raw['correction']}。{answer}"
    certified = bool(ev.get("certified", False))
    semantic = {
        "query_spec": _as_dict(sem_raw.get("query_spec")),
        "correction": sem_raw.get("correction"),
        "metrics": list(sem_raw.get("metrics") or []),
        "filters": _as_dict(sem_raw.get("filters")) or _as_dict(ev.get("scope")),
        "grain": str(sem_raw.get("grain") or strategy),
        "tables": list(sem_raw.get("tables") or []),
        "playbook": None,
        "certified": certified,
    }

    map_spec = _build_map_spec(
        ev=ev, conditions=conditions, window=window, rows=clean_rows,
        query_method=query_method, metric_hint=metric,
    )
    return ChatOutput(
        output_id=output_id,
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


def _build_chitchat_reply(message: str, llm_reply: str = "") -> tuple[str, list[str]]:
    if llm_reply:
        return _strip_plain_markdown(llm_reply), []
    q = message.strip().lower()
    if any(k in q for k in ("谢谢", "感谢", "多谢", "thanks", "thank", "辛苦")):
        answer = "不客气！随时可以继续向我提问上海充电监测数据、指标口径或专题诊断。"
    elif any(k in q for k in ("再见", "拜拜")):
        answer = "再见！有需要查看上海市车桩网运行数据时随时回来找沪电助手。"
    else:
        answer = "你好，我是沪电助手。你想了解上海哪个区域的充电情况？"
    return answer, []


def _build_concept_reply(topic: str | None) -> tuple[str, list[str]]:
    if topic == "tables":
        table_names = ", ".join(sorted(TABLE_CATALOG.keys()))
        answer = (
            f"平台数据范围与 18 张授权只读表：\n"
            f"• 历史数据日期范围：{VALID_DATE_MIN} 至 {VALID_DATE_MAX}（每日 96 个 15 分钟时段，全市 28,110 个 500m×500m 网格）。\n"
            f"• 18 张白名单授权表：{table_names}。\n"
            f"• 所有查询均通过 cpw_ro 只读账号并经过 6 关 AST 安全护栏校验（仅限 SELECT、表/列白名单、显式 JOIN ON、LIMIT ≤ 500）。"
        )
    elif topic and topic in _CONCEPT_KB:
        answer = _CONCEPT_KB[topic]
    else:
        answer = (
            "平台核心指标口径速览：\n"
            "• 负载率：SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)（展示为百分比）。\n"
            "• 日充电量：SUM(charge_load_kw) * 0.25（kWh）；日均充电负荷：energy_kwh / 24.0（kW）。\n"
            "• 车流量（veh_count）：SUM(veh_count)；充电车辆数（charging_veh_count）：SUM(charging_veh_count)。\n"
            "• 96 时段：每 15 分钟 1 格，slot = 1 + floor((hour*60 + minute)/15)（18:00 = slot 73）。\n"
            f"• 数据范围：{VALID_DATE_MIN} 至 {VALID_DATE_MAX}，共 18 张受控只读表。"
        )
    return answer, []


async def present_direct_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Zero-DB direct presentation node for chitchat, certified concept KB, and hard boundaries."""
    t0 = time.perf_counter()
    intent = str(state.get("direct_intent") or "chitchat")
    message = str(state.get("message") or "")
    llm_reply = str(state.get("direct_reply") or "")
    llm_fups = list(state.get("follow_ups") or [])

    if state.get("outputs") or state.get("tasks"):
        return await verify_and_present_node(state, config)
    if llm_reply and not state.get("used_fallback_planner") and not state.get("limit_reason"):
        history = _as_dict(state.get("active_state")).get("outputs") or []
        messages = (state.get("memory") or {}).get("messages") or []
        llm_reply, rejected = checked_reply(llm_reply, history, state.get("reply_refs") or [],
                                            user_messages=[m.get("user", "") for m in messages] + [message])
        if rejected and not llm_reply:
            llm_reply = "前面的记录不足以核实这个结果。" if not history else history[0]["answer"]
        if (history and any(s.get("mode") == "mock" for o in history for s in o.get("sources", []))
                and re.search(r"\d[\d.,]*\s*(?:kWh?|%|根|辆)|第[一二三四五六七八九十\d]+名|依次为", llm_reply)
                and not re.search("样例|模拟|比如|举例|假设|如果", llm_reply)):
            llm_reply = "按上次的样例结果，" + llm_reply
        answer, follow_ups, status, tags, checks = llm_reply, llm_fups, "answered", ["直答回复", "0 查库"], []
    elif intent == "boundary":
        answer = llm_reply or "当前请求超出系统安全或数据覆盖范围。"
        follow_ups = []
        status = "boundary"
        tags = ["边界护栏生效", "0 查库"]
        checks = [{"name": "boundary_enforced", "passed": True, "detail": answer}]
    elif intent == "concept":
        answer, default_fups = _build_concept_reply(state.get("concept_topic"))
        follow_ups = llm_fups or default_fups
        status = "answered"
        tags = ["认证口径直答", "0 查库"]
        checks = []
    else:
        answer, default_fups = _build_chitchat_reply(message, llm_reply)
        follow_ups = llm_fups or default_fups
        status = "answered"
        tags = ["直答回复", "0 查库"]
        checks = []

    step = emit_step(
        "present_direct",
        "ok",
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        title="直接回复生成",
        detail="已生成直答回复（0 查库）",
        tags=tags,
    )
    steps = upsert_step(state.get("steps"), step)

    turn_data = ChatTurnData(
        session_id=str(state.get("session_id") or ""),
        turn_id=str(state.get("turn_id") or ""),
        intent=intent,
        answer=answer,
        chart_type="none",
        chart=None,
        sources=[],
        plan=[],
        trace=[],
        link=None,
        sql=None,
        follow_up_questions=follow_ups,
        graph_version="unified",
        mode=state.get("mode", "auto"),
        status=status,  # type: ignore[arg-type]
        clarify=None,
        table=None,
        chart_spec=None,
        semantic=None,
        steps=steps,
        checks=checks,
        snapshot={"evidence_ids": [], "active_state": _as_dict(state.get("active_state"))},
    )
    return {
        "steps": steps,
        "data": turn_data.model_dump(),
        "meta_status": "ok",
        "meta_mode": "real",
        "stale": False,
        "placeholder": False,
    }


def build_turn_data_from_outputs(
    *,
    session_id: str,
    turn_id: str,
    tasks: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    evidence_records: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    trace: list[dict[str, Any]],
    active_state: dict[str, Any],
    answer: str,
    status_override: str | None = None,
) -> tuple[dict[str, Any], str, str, str | None, bool, bool]:
    """Assemble final `ChatTurnData` + Meta attributes (lightweight snapshot, ZERO raw evidence rows)."""
    active_ok = [o for o in outputs if o.get("status") == "ok"]
    primary = active_ok[0] if active_ok else (outputs[0] if outputs else None)

    # Aggregate unique sources across all evidence records
    sources: list[dict[str, Any]] = []
    seen_src: set[tuple[str, str]] = set()
    for e in evidence_records:
        name = str(e.get("actual_source") or "")
        stype = str(e.get("expected_source") or "mysql")
        if name and name != "未执行" and (name, stype) not in seen_src:
            seen_src.add((name, stype))
            sources.append(
                {
                    "name": name,
                    "source_type": stype,
                    "mode": str(e.get("mode") or "real"),
                    "data_time": e.get("data_time"),
                }
            )

    modes = {str(e.get("mode") or "real") for e in evidence_records}
    meta_mode = next((m for m in ("mock", "placeholder", "replay", "real") if m in modes), "real")
    stale = any(bool((e.get("window") or {}).get("stale")) for e in evidence_records)
    placeholder = "placeholder" in modes
    data_time = next(
        (
            (e.get("window") or {}).get("window_end") or e.get("data_time")
            for e in evidence_records
            if (e.get("window") or {}).get("window_end") or e.get("data_time")
        ),
        None,
    )

    boundary_codes = frozenset({"LLM_UNAVAILABLE", "OUT_OF_RANGE", "FORBIDDEN_QUERY", "SCOPE_MISMATCH"})
    all_boundary = bool(outputs) and not active_ok and all(
        ((o.get("facts") or {}).get("error_code") in boundary_codes)
        or o.get("status") == "out_of_range"
        for o in outputs
    )

    if not outputs or not active_ok:
        statuses = {o.get("status") for o in outputs}
        has_sql_exec_err = any((o.get("facts") or {}).get("error_code") == "SQL_EXECUTION_ERROR" for o in outputs)
        if has_sql_exec_err or all_boundary:
            meta_status = "ok"
        elif "unavailable" in statuses or "insufficient" in statuses:
            meta_status = "unavailable"
        else:
            meta_status = "ok"
    elif len(active_ok) < len(outputs):
        meta_status = "partial"
    else:
        meta_status = "stale" if stale else "ok"

    if status_override:
        turn_status = status_override
    elif all_boundary:
        turn_status = "boundary"
    elif meta_status == "partial" and active_ok:
        turn_status = "partial"
    else:
        turn_status = "answered"

    fields: dict[str, Any] = {}
    if primary is not None:
        for k in DISPLAY_FIELDS:
            if k in primary:
                fields[k] = primary[k]
    fields["answer"] = answer
    fields["sources"] = sources
    fields["trace"] = trace

    # Update active_state with top entities from primary table for natural follow-ups ("它们昨天呢")
    next_active = _as_dict(active_state)
    if primary and primary.get("status") == "ok":
        rows = (primary.get("table") or {}).get("rows") or []
        entities = [
            {k: r[k] for k in ("district", "street", "grid_id") if r.get(k)}
            for r in rows[:20]
            if isinstance(r, dict)
        ]
        entities = [e for e in entities if e]
        if entities:
            next_active["entities"] = entities
        win = primary.get("window") or {}
        if win.get("date"):
            next_active["data_date"] = str(win["date"])
        if win.get("slot") is not None:
            next_active["slot"] = int(win["slot"])

    # Lightweight snapshot ONLY — ZERO raw evidence rows shipped to frontend!
    lightweight_snapshot = {
        "evidence_ids": [str(e.get("evidence_id")) for e in evidence_records if e.get("evidence_id")],
        "active_state": next_active,
    }

    primary_sem = (primary.get("semantic") or {}) if isinstance(primary, dict) else {}
    intent = "multi_source" if len(outputs) > 1 else (
        str(primary_sem.get("playbook") or (primary or {}).get("query_method") or "query")
    )

    turn_data = ChatTurnData(
        **fields,
        session_id=session_id,
        turn_id=turn_id,
        intent=intent,
        graph_version="unified",
        mode="auto",
        status=turn_status,  # type: ignore[arg-type]
        steps=steps,
        plan=tasks,
        snapshot=lightweight_snapshot,
        primary_output_id=primary["output_id"] if primary else None,
        outputs=outputs,
    ).model_dump()

    return turn_data, meta_status, meta_mode, (str(data_time) if data_time else None), stale, placeholder


def _select_active_card(
    ok_cards: list[dict[str, Any]], tasks: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    task_by_output = {
        str(t.get("output_id")): t for t in tasks or [] if isinstance(t, dict) and t.get("output_id")
    }
    for card in ok_cards:
        task = task_by_output.get(str(card.get("output_id"))) or {}
        if task.get("operator_id") == "period_compare":
            return card, task
    for card in ok_cards:
        task = task_by_output.get(str(card.get("output_id"))) or {}
        if task.get("role") == "analysis":
            return card, task
    card = ok_cards[0]
    return card, task_by_output.get(str(card.get("output_id"))) or {}


def _build_pending_offer(
    frame: "QueryFrame", card: dict[str, Any], task: dict[str, Any],
    evidence: list[dict[str, Any]], state: dict[str, Any],
) -> "PendingOffer | None":
    from app.agents.graph.context import PendingOffer

    if task.get("operator_id") != "period_compare":
        return None
    facts = card.get("facts") or {}
    if bool(facts.get("common_only")):
        return None
    observed = facts.get("observed_counts") or []
    differs = facts.get("same_keys") is False or len(set(observed)) > 1
    if not differs:
        return None
    win = _as_dict(card.get("window"))
    if not win.get("date") or win.get("slot") is None:
        return None
    offer_frame = frame.clone()
    offer_frame.comparison = True
    offer_frame.common_only = True
    offer_frame.historical = True
    offer_frame.anchor_mode = "fixed"
    offer_frame.plan_kind = "comparison"
    offer_frame.data_date = str(win["date"])[:10]
    offer_frame.slot = int(win["slot"])
    try:
        offer_frame.days = int(facts.get("days") or offer_frame.days or 5)
    except (TypeError, ValueError):
        offer_frame.days = 5
    if facts.get("metric"):
        offer_frame.metric = str(facts["metric"])
    for ev in evidence or []:
        if ev.get("evidence_id") in (card.get("evidence_ids") or []) and ev.get("scope"):
            offer_frame.scope = dict(ev["scope"])
            break
    return PendingOffer(
        kind="common_grid_recompute",
        frame=offer_frame,
        turn_id=str(state.get("turn_id") or ""),
        prompt="可按固定样本（共同网格）口径重算，是否继续？",
        options=["confirm", "reject"],
    )


def verified_active_state(state: TurnState) -> dict[str, Any]:
    from app.agents.graph.context import ConversationFrame, QueryFrame

    outputs = state.get("outputs") or []
    ok = [o for o in outputs if o.get("status") == "ok"]
    evidence = state.get("evidence_records") or []
    memory = state.get("memory") or {}
    prior = memory.get("active_state") or {}
    current_conv = ConversationFrame.from_active_state(state.get("active_state") or {})
    active: dict[str, Any] = {}
    if ok:
        tasks = state.get("tasks") or []
        card, task = _select_active_card(ok, tasks)
        base = current_conv.query if current_conv.query.is_meaningful() else QueryFrame()
        frame = base.clone() if base.is_meaningful() else QueryFrame()
        spec = _as_dict((card.get("semantic") or {}).get("query_spec"))
        task_spec = _as_dict(task.get("query_spec"))
        extra = _as_dict(task.get("extra_params"))
        merged_spec = {**extra, **task_spec, **{k: v for k, v in spec.items() if v is not None}}
        rec = next((e for e in evidence if e.get("evidence_id") in (card.get("evidence_ids") or [])), {})
        rec_scope = _as_dict(rec.get("scope"))
        if not rec_scope:
            for ev in evidence:
                if ev.get("evidence_id") in (card.get("evidence_ids") or []) and ev.get("scope"):
                    rec_scope = _as_dict(ev.get("scope"))
                    break
        if rec_scope:
            frame.scope = {k: str(v) for k, v in rec_scope.items() if k in ("district", "street", "grid_id") and v}
        elif isinstance(merged_spec.get("scope"), dict):
            frame.scope = {k: str(v) for k, v in merged_spec["scope"].items()
                           if k in ("district", "street", "grid_id") and v}
        else:
            for key in ("district", "street", "grid_id"):
                val = merged_spec.get(key)
                if isinstance(val, str) and val.strip():
                    frame.scope[key] = val.strip()
        metric = (card.get("facts") or {}).get("metric") or merged_spec.get("metric") or rec.get("metric")
        if isinstance(metric, str) and metric:
            frame.metric = metric
        win = _as_dict(card.get("window")) or _as_dict(rec.get("window"))
        if win.get("date"):
            frame.data_date = str(win["date"])[:10]
        if win.get("slot") is not None:
            try:
                frame.slot = int(win["slot"])
            except (TypeError, ValueError):
                pass
        if isinstance(merged_spec.get("date"), str) and merged_spec["date"]:
            frame.data_date = str(merged_spec["date"])[:10]
        if isinstance(merged_spec.get("date_range"), list) and len(merged_spec["date_range"]) == 2:
            frame.date_range = [str(x)[:10] for x in merged_spec["date_range"]]
        if merged_spec.get("intent"):
            frame.intent = "ranking" if merged_spec["intent"] == "rank" else str(merged_spec["intent"])
        group = merged_spec.get("group_by")
        if isinstance(group, list) and group:
            frame.group_by = [str(x) for x in group]
        elif isinstance(group, str) and group:
            frame.group_by = [group]
        for key, attr in (("top_n", "top_n"), ("direction", "direction"), ("threshold", "threshold"),
                          ("op", "op"), ("count_of", "count_of")):
            if merged_spec.get(key) is not None:
                setattr(frame, attr, merged_spec[key])
        if isinstance(merged_spec.get("compare_districts"), list):
            frame.compare_districts = list(merged_spec["compare_districts"])
        if isinstance(merged_spec.get("street_keys"), list):
            frame.street_keys = [list(x) for x in merged_spec["street_keys"]]

        operators = [str(t.get("operator_id") or "") for t in tasks if isinstance(t, dict)]
        goals = [str(t.get("goal") or "") for t in tasks if isinstance(t, dict) and t.get("role") == "query"]
        has_latest = "latest" in goals
        has_history = "history" in goals
        has_compare = "period_compare" in operators or task.get("operator_id") == "period_compare"
        has_risk = "forecast_risk" in operators
        if has_compare:
            facts = card.get("facts") or {}
            frame.comparison = True
            frame.common_only = bool(facts.get("common_only", frame.common_only))
            try:
                frame.days = int(facts.get("days") or frame.days or 5)
            except (TypeError, ValueError):
                frame.days = 5
            if base.anchor_mode in ("fixed", "latest_window") and base.comparison:
                anchor = base.anchor_mode
            else:
                anchor = "latest_window" if has_latest else ("fixed" if has_history else base.anchor_mode)
            frame.anchor_mode = anchor if anchor != "none" else "latest_window"
            frame.historical = frame.anchor_mode == "fixed"
            frame.risk = bool(has_risk or base.risk)
            frame.last_kind = "window_combo" if frame.risk else "period_compare"
            frame.plan_kind = "window_risk" if frame.risk else "comparison"
        elif has_risk:
            frame.risk = True
            frame.comparison = False
            frame.anchor_mode = "latest_window" if has_latest else frame.anchor_mode
            frame.historical = False
            frame.last_kind = "forecast_risk"
            frame.plan_kind = "window_risk"
        elif card.get("query_method") == "analysis" and (merged_spec.get("mode") == "current" or task.get("operator_id") == "multi_compare"):
            frame.risk = False
            frame.comparison = False
            frame.last_kind = "current"
            frame.anchor_mode = "latest_window" if has_latest else frame.anchor_mode
            frame.historical = False
        else:
            goal = str(task.get("goal") or "")
            if goal == "curve":
                frame.last_kind = "curve"
            elif goal == "grid_latest":
                frame.last_kind = "grid_latest"
            elif base.last_kind in ("fault_window", "data_quality", "supply_gap"):
                frame.last_kind = base.last_kind
            else:
                frame.last_kind = "single"
            frame.comparison = False
            frame.risk = False
            frame.plan_kind = "diagnostic" if frame.last_kind in ("fault_window", "data_quality", "supply_gap") else "query"
        if task.get("goal") == "curve":
            frame.last_kind = "curve"
        offer = _build_pending_offer(frame, card, task, evidence, state)
        conv = ConversationFrame(query=frame, pending_offer=offer)
        active = conv.to_active_state()
        active["output_id"] = card["output_id"]
        active["turn_id"] = state["turn_id"]
        active.pop("entities", None)
        if merged_spec.get("street_keys"):
            active["locked_entities"] = [dict(district=d, street=s) for d, s in merged_spec["street_keys"]]
    elif not any(o.get("status") == "empty" for o in outputs):
        active = dict(prior)
    # Source restrictions apply only to the turn whose wording requested them.
    active.pop("source", None)
    active.pop("source_hint", None)
    return active


async def verify_and_present_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Only publish verified cards and the final decision. Never stream a draft."""
    tasks = state.get("tasks") or []
    outputs = state.get("outputs") or []
    ok = [o for o in outputs if o.get("status") == "ok"]
    evidence = state.get("evidence_records") or []
    active = verified_active_state(state)
    reply, rejected = checked_reply(state.get("direct_reply") or "", outputs, state.get("reply_refs") or [])
    # Retain independent interpretation while falling back to the exact verified facts.
    if rejected:
        reply = "".join(sentence for sentence in re.split(r"(?<=[。！？；\n])", reply)
                        if not re.search(
                            r"\d|最高|最低|最多|最少|最大|最小|第一|首位|榜首|排名第|第[一二三四五六七八九十\d]+名",
                            sentence,
                        )).strip()
    parts = []
    for card in outputs:
        if card["status"] == "ok":
            if not reply or rejected:
                parts.append(card["answer"])
        elif not (any(word in reply and word in card["answer"] for word in ("超时", "未接入", "不可用", "无法获取"))
                  or card["status"] == "out_of_range" and re.search(r"范围|超出|不支持", reply)):
            parts.append(card["answer"])
    if reply:
        parts.insert(len(parts) if rejected else 0, reply)
    if ok and all(e.get("mode") == "mock" for o in ok for e in o.get("evidence", [])) and not any(
        "样例" in part or "模拟" in part for part in parts
    ):
        parts[0] = "样例数据中，" + parts[0]
    if state.get("limit_reason"):
        parts.append(state["limit_reason"])
    if state.get("used_fallback_planner") and state.get("model_error"):
        parts.append(FALLBACK_NOTICE + "。")
    answer = " ".join(dict.fromkeys(parts)) or "没有找到相关数据。"
    step = emit_step("verify_and_present", "ok", title="核对结果",
                     detail=f"已核验 {len(ok)} 项结果", tags=["已保留核验结果"] if rejected else [])
    steps = upsert_step(state.get("steps"), step)
    data, status, mode, stamp, stale, placeholder = build_turn_data_from_outputs(
        session_id=state["session_id"], turn_id=state["turn_id"], tasks=tasks, outputs=outputs,
        evidence_records=evidence, steps=steps, trace=state.get("trace") or [],
        active_state=active, answer=answer, status_override="partial" if ok and state.get("limit_reason") else None,
    )
    data["mode"] = state.get("mode", "auto")
    data["follow_up_questions"] = state.get("follow_ups") or []
    return {"steps": steps, "data": data, "meta_status": "partial" if data["status"] == "partial" else status,
            "meta_mode": mode, "data_time": stamp, "stale": stale, "placeholder": placeholder,
            "active_state": data["snapshot"]["active_state"]}
