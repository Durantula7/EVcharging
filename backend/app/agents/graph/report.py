"""Unified Main Agent verification, output building, streaming polish, and direct presentation."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import build_table_and_spec, legacy_chart, sanitize_value, slot_to_time_label
from app.agents.graph.events import (
    emit_answer_delta,
    emit_answer_replace,
    emit_step,
    upsert_step,
)
from app.agents.graph.nodes.verify import (
    grounded_answer,
    sanitize_and_check_rows,
    verify_analysis_finding,
)
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.llm import LLMClient, stream_text, turn_usage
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

_POLISH_SYSTEM_PROMPT = (
    "你是上海市车桩网充电服务运行监测平台的「主 Agent（沪电助手）」。\n"
    "请严格基于以下已通过核验的数据结果与模板草稿，撰写一段自然流畅、条理清晰的纯中文最终回复。\n"
    "铁律（违反任意一条将被事实门禁直接拦截）：\n"
    "1. 严禁编造、改写或推测草稿与数据中不存在的任何数字、百分比、单位、行政区、街道、网格或日期时段。\n"
    "2. 严禁臆测因果原因（禁止出现“原因是”“由于”“导致”“造成”“建议扩容”“证明了”等词）；如存在缺测或方向差异，请忠实保留客观提示。\n"
    "3. 保持 2~5 句精炼纯中文段落，严禁输出 **粗体**、`反引号` 或 # 标题等 Markdown 符号。\n"
    "4. 直接输出最终回答正文，不要输出 JSON 或额外前言。"
)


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
        elif not common_only and len(set(facts.get("observed_counts") or [])) > 1:
            text += "各日有效网格数不同，缺测可能影响对比。"
        return text

    if operator_id == "forecast_risk":
        start = slot_to_time_label(int(window["slot"])) if window.get("slot") else ""
        prefix = f"{name} {window.get('date', '')} {start}".strip()
        horizon = int(facts.get("horizon") or window.get("horizon") or 1)
        ov_cnt = int(facts.get("overload_count") or 0)
        q_cnt = int(facts.get("queue_count") or 0)
        ov_th = float(facts.get("overload_threshold", facts.get("threshold", 0.9))) * 100
        period = f"第 {window.get('slot')} 段" if horizon == 1 else f"起的 {horizon} 个时段"
        unit_obj = "个网格" if horizon == 1 else "个网格时段"
        text = f"{prefix} {period}覆盖 {facts.get('grid_count')} 个网格，预计有 {ov_cnt} {unit_obj}超过容量阈值（{ov_th:g}%）"
        if facts.get("queue_enabled"):
            q_th = float(facts.get("queue_threshold") or 0.8) * 100
            text += f"、{q_cnt} {unit_obj}触发排队预警（{q_th:g}%）"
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

    if len(rows) == 1 and primary_metric:
        val_str = _format_value(rows[0].get(primary_metric), unit)
        dim_parts = [
            str(rows[0][k])
            for k in ("district", "street", "grid_id", "date", "build_year", "operator")
            if rows[0].get(k) is not None and k != primary_metric
        ]
        subj = " ".join(dim_parts) if dim_parts else f"{name} {date_txt}{slot_txt}".strip()
        if dim_parts and not rows[0].get("date") and primary_metric not in ("pile_count", "piled_grid_count", "grid_count"):
            subj = f"{subj} {date_txt}{slot_txt}".strip()
        return f"{subj}的{metric_label}为 {val_str}。"

    if len(rows) > 1 and primary_metric:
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
            top_items = [
                f"{r.get(dim_key)}({_format_value(r.get(primary_metric), unit)})"
                for r in rows[:3]
                if r.get(dim_key) is not None
            ]
            return f"{date_txt}{slot_txt}{metric_label}共返回 {len(rows)} 条记录，前 {len(top_items)} 项为：{'、'.join(top_items)}。"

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
                "slot": int(window["slot"]) if window.get("slot") is not None else 80,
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

        follow: list[str] = []
        if op_id == "period_compare" and not facts.get("common_only"):
            follow.append(f"只比较这 {int(facts.get('days') or 5) + 1} 天都有记录的网格呢？")
        elif op_id == "forecast_risk" and int(facts.get("horizon") or 1) == 1:
            follow.append("同一窗口往后四个时段有过载或排队风险吗？")
        elif op_id == "fault_missing":
            follow.extend(["数据缺测情况如何？", "哪里最该扩容？"])
        elif op_id == "supply_gap":
            follow.extend(["9月7日傍晚负荷为何异常？", "数据缺测情况如何？"])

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
            follow_up_questions=follow,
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
            follow_up_questions=["18点全市充电负荷是多少？", "9月7日傍晚负荷为何异常？"],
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
    mark_hint = "line" if goal == "curve" else None
    x_field: str | None = "slot" if goal == "curve" else None
    if x_field is None and len(clean_rows) > 1:
        first_keys = set(clean_rows[0].keys())
        if "slot" in first_keys:
            x_field = "slot"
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
    facts: dict[str, Any] = {"row_count": len(clean_rows)}
    if primary_metric:
        facts["primary_metric"] = primary_metric
        if len(clean_rows) == 1:
            facts["single_value"] = clean_rows[0].get(primary_metric)
        elif (goal == "curve" or len(clean_rows) == 96) and "slot" in clean_rows[0]:
            valid_pts = [
                (int(r["slot"]), float(r[primary_metric]))
                for r in clean_rows
                if r.get("slot") is not None and isinstance(r.get(primary_metric), (int, float))
            ]
            if valid_pts:
                pk_s, pk_v = max(valid_pts, key=lambda kv: kv[1])
                facts["peak_slot"] = pk_s
                facts["peak_value"] = round(pk_v, 4)
                facts["avg_value"] = round(sum(v for _, v in valid_pts) / len(valid_pts), 4)

    answer = _describe_query_output(task, ev, clean_rows, table, spec, facts)
    link = _build_query_link(ev, clean_rows)

    sem_raw = _as_dict(ev.get("semantic"))
    certified = bool(ev.get("certified", False))
    semantic = {
        "metrics": list(sem_raw.get("metrics") or []),
        "filters": _as_dict(sem_raw.get("filters")) or _as_dict(ev.get("scope")),
        "grain": str(sem_raw.get("grain") or strategy),
        "tables": list(sem_raw.get("tables") or []),
        "playbook": None,
        "certified": certified,
    }

    scope = _as_dict(ev.get("scope"))
    follow: list[str] = []
    if goal == "curve":
        follow = ["这里最新的负荷比前五天同期怎样？下个时段有过载或排队风险吗？", "9月7日傍晚负荷为何异常？"]
    elif scope.get("district"):
        follow = [f"{scope['district']}在18点的负荷是多少？", "杨浦区呢？"]
    else:
        follow = ["9月7日傍晚负荷为何异常？", "哪里最该扩容？", "数据缺测情况如何？"]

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
        sql=sql,
        semantic=semantic,
        checks=checks,
        sources=sources,
        trace=traces,
        evidence_ids=[e.evidence_id for e in light_evidence],
        evidence=light_evidence,
        facts=facts,
        limitations=limitations,
        follow_up_questions=follow,
    ).model_dump()


def _build_chitchat_reply(message: str, llm_reply: str = "") -> tuple[str, list[str]]:
    if llm_reply:
        return _strip_plain_markdown(llm_reply), [
            "2026-09-07 浦东新区充电量排名前 5 的街道有哪些？",
            "9月7日傍晚负荷为何异常？",
            "负载率怎么算？",
        ]
    q = message.strip().lower()
    if any(k in q for k in ("谢谢", "感谢", "多谢", "thanks", "thank", "辛苦")):
        answer = "不客气！随时可以继续向我提问上海充电监测数据、指标口径或专题诊断。"
    elif any(k in q for k in ("再见", "拜拜")):
        answer = "再见！有需要查看上海市车桩网运行数据时随时回来找沪电助手。"
    else:
        answer = (
            "你好！我是沪电助手，上海市车桩网充电服务运行监测平台的智能问数助手。\n"
            "我可以为你提供：\n"
            "1. 自然多轮查数：全市/行政区/街道/网格的充电量、负荷、负载率、排名与 96 时段曲线，支持自动会话记忆追问；\n"
            "2. 跨源协同分析：任意指标同期对比与共同网格复算、未来 1~4 时段过载与排队双风控、故障窗口缺测与供需缺口诊断；\n"
            "3. 指标口径直答与受控开放探索：0 查库解释平台公式，并通过 6 关 AST 护栏支持自由维度分析。"
        )
    return answer, [
        "2026-09-07 浦东新区充电量排名前 5 的街道有哪些？",
        "9月7日傍晚负荷为何异常？",
        "负载率怎么算？",
    ]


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
    return answer, [
        "杨浦区的日均负载率是多少？",
        "18点全市充电负荷是多少？",
        "数据缺测情况如何？",
    ]


async def present_direct_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Zero-DB direct presentation node for chitchat, certified concept KB, and hard boundaries."""
    t0 = time.perf_counter()
    intent = str(state.get("direct_intent") or "chitchat")
    message = str(state.get("message") or "")
    llm_reply = str(state.get("direct_reply") or "")
    llm_fups = list(state.get("follow_ups") or [])

    if intent == "boundary":
        answer = llm_reply or "当前请求超出系统安全或数据覆盖范围。"
        follow_ups = llm_fups or ["18点全市充电负荷是多少？", "9月7日傍晚负荷为何异常？"]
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
        mode="auto",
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
        "active_state": {k: v for k, v in next_active.items() if k != "entities"},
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


async def verify_and_present_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Unified Main Agent final verification, streaming LLM polish, grounded_answer gate, and ChatTurnData assembly."""
    t0 = time.perf_counter()
    configurable = (config or {}).get("configurable") or {}
    llm_client: LLMClient | None = configurable.get("llm_client")
    deadline = float(configurable.get("deadline") or (time.monotonic() + 60.0))

    tasks = list(state.get("tasks") or [])
    outputs = list(state.get("outputs") or [])
    evidence_records = list(state.get("evidence_records") or [])
    steps = list(state.get("steps") or [])
    trace = list(state.get("trace") or [])
    active_state = _as_dict(state.get("active_state"))

    # Deterministic template draft combining all outputs
    draft_parts: list[str] = []
    for o in outputs:
        if o.get("status") == "ok":
            draft_parts.append(str(o.get("answer") or ""))
        else:
            prefix = f"{o.get('title')}未完成。" if len(outputs) > 1 else ""
            draft_parts.append(f"{prefix}{o.get('answer') or '暂无法返回该项数据。'}")
    template_draft = " ".join(p.strip() for p in draft_parts if p.strip()) or "没有找到相关数据。"

    ok_outputs = [o for o in outputs if o.get("status") == "ok"]
    usage_info = turn_usage.get() or {}
    probe_failed = bool(usage_info.get("probe_failed"))

    final_answer = template_draft
    polished_ok = False
    polish_attempted = False

    # Unified streaming polish via llm.stream_text() when configured and >= 1 verified ok output
    remaining = deadline - time.monotonic()
    if (
        llm_client is not None
        and llm_client.is_configured
        and not probe_failed
        and ok_outputs
        and remaining > 1.5
    ):
        polish_attempted = True
        combined_rows: list[dict[str, Any]] = []
        combined_facts: dict[str, Any] = {}
        combined_units: list[str] = []
        for o in ok_outputs:
            t_rows = (o.get("table") or {}).get("rows") or []
            combined_rows.extend(t_rows[:6])
            if o.get("facts"):
                if len(ok_outputs) == 1:
                    combined_facts.update(o["facts"])
                else:
                    combined_facts[o["output_id"]] = o["facts"]
            u = (o.get("chart_spec") or {}).get("unit") or ""
            if u and u not in combined_units:
                combined_units.append(str(u))

        primary_unit = combined_units[0] if len(combined_units) == 1 else " ".join(combined_units)
        polish_payload = json.dumps(
            {
                "question": str(state.get("message") or ""),
                "outputs": [
                    {
                        "title": o.get("title"),
                        "status": o.get("status"),
                        "certified": (o.get("semantic") or {}).get("certified", True),
                        "answer_draft": o.get("answer"),
                        "facts": o.get("facts"),
                        "top_rows": ((o.get("table") or {}).get("rows") or [])[:5],
                        "limitations": o.get("limitations") or [],
                    }
                    for o in outputs
                ],
                "template_draft": template_draft,
            },
            ensure_ascii=False,
            default=str,
        )

        chunks: list[str] = []
        try:
            async for delta in stream_text(
                _POLISH_SYSTEM_PROMPT,
                polish_payload,
                client=llm_client,
                timeout_sec=min(float(llm_client.timeout_sec or 15), max(1.0, remaining - 0.5)),
                max_tokens=512,
                purpose="present",
            ):
                if delta:
                    chunks.append(delta)
                    emit_answer_delta(delta)
        except Exception:
            chunks = []

        if chunks:
            candidate = _strip_plain_markdown("".join(chunks))
            first_ev = (ok_outputs[0].get("evidence") or [{}])[0]
            primary_scope = _as_dict(first_ev.get("scope") if isinstance(first_ev, dict) else None)
            if grounded_answer(
                candidate,
                template_draft,
                combined_rows,
                combined_facts,
                primary_scope,
                primary_unit,
            ):
                final_answer = candidate
                polished_ok = True
            else:
                # Fact gate rejected hallucinated/drifted wording -> emit replacement to frontend!
                emit_answer_replace(template_draft)
                final_answer = template_draft

    model_label = "DeepSeek" if llm_client and "deepseek" in (llm_client.model or "").lower() else "模型"
    if polished_ok:
        present_tags = [f"{model_label} 流式润色", "事实门禁通过"]
        detail = f"已核验 {len(outputs)} 项结果并完成流式润色"
    elif polish_attempted:
        present_tags = ["事实门禁回退", "模板草稿"]
        detail = "润色未通过数字/单位门禁，已自动回退已核验模板"
    else:
        present_tags = ["模板汇总", f"{len(ok_outputs)}/{len(outputs)} 项有效"]
        detail = f"已逐项核验 {len(outputs)} 项结果"

    step = emit_step(
        "verify_and_present",
        "ok",
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        title="统一核验与回复生成",
        detail=detail,
        tags=present_tags,
    )
    steps = upsert_step(steps, step)

    turn_data, meta_status, meta_mode, data_time, stale, placeholder = build_turn_data_from_outputs(
        session_id=str(state.get("session_id") or ""),
        turn_id=str(state.get("turn_id") or ""),
        tasks=tasks,
        outputs=outputs,
        evidence_records=evidence_records,
        steps=steps,
        trace=trace,
        active_state=active_state,
        answer=final_answer,
    )

    # Update active_state in returned state so orchestrator persists entities too
    primary = next((o for o in outputs if o.get("status") == "ok"), outputs[0] if outputs else None)
    if primary and primary.get("status") == "ok":
        rows = (primary.get("table") or {}).get("rows") or []
        entities = [
            {k: r[k] for k in ("district", "street", "grid_id") if r.get(k)}
            for r in rows[:20]
            if isinstance(r, dict)
        ]
        entities = [e for e in entities if e]
        if entities:
            active_state["entities"] = entities
        win = primary.get("window") or {}
        if win.get("date"):
            active_state["data_date"] = str(win["date"])
        if win.get("slot") is not None:
            active_state["slot"] = int(win["slot"])

    return {
        "steps": steps,
        "active_state": active_state,
        "data": turn_data,
        "meta_status": meta_status,
        "meta_mode": meta_mode,
        "data_time": data_time,
        "stale": stale,
        "placeholder": placeholder,
    }


__all__ = [
    "DISPLAY_FIELDS",
    "build_turn_data_from_outputs",
    "present_direct_node",
    "verify_and_build_output",
    "verify_and_present_node",
]
