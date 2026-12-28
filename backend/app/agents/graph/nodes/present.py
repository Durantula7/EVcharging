"""Stage 7: Direct replies (chitchat/concept), 1-call grounded DeepSeek synthesis, and ChatTurnData assembly."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import legacy_chart, sanitize_value, slot_to_time_label
from app.agents.graph.events import emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.graph.outputs import finish_single
from app.agents.graph.nodes.verify import grounded_answer
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.llm import LLMClient, generate_json
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.semantic.metrics import METRIC_REGISTRY
from app.schemas.chat import ChatTurnData

_SYNTHESIS_SYSTEM_PROMPT = (
    "你是上海市车桩网充电服务运行监测平台的资深数据分析助手「沪电助手」。\n"
    "请严格基于已核验的查询事实（facts / top_rows / template_draft）撰写自然、精炼、有洞察的中文结论，并给出 2~3 条贴合当前结果的推荐追问。\n"
    "硬性规则：\n"
    "1. 严禁编造或推算输入数据中不存在的任何数字、比例、街道、网格或时段；所有数值必须与 facts / top_rows / template_draft 完全一致。\n"
    "2. 结论控制在 2~4 句，先给核心发现，再补充对比/峰值/异常/业务建议；若 certified=false，请自然说明该结果来自开放探索 SQL（经 6 关 AST 安全护栏校验）。\n"
    "3. answer 必须为干净的纯中文文本，严禁输出 **粗体**、`反引号` 或 # 标题等 Markdown 符号。\n"
    "4. follow_up_questions 必须为 2~3 条可直接点击发送的中文问句，具体贴合当前区域、时段或指标。\n"
    '5. 仅返回合法 JSON：{"answer": "...", "follow_up_questions": ["...", "..."]}。'
)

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
        "• 预测过载风险阈值：预测负荷 / 额定容量 >= 90%（0.90）。\n"
        "• 预测排队风险阈值：预测充电车辆数 / 充电桩数 >= 80%（0.80）。\n"
        "• 实时断流判定（stale）：距离最新实时窗口更新超过 8 秒触发断流/回放标记。\n"
        "• 高供需缺口网格：gap_score >= 60（用于扩容选址剧本统计）。"
    ),
    "gap_score": (
        "供需缺口得分与闲置得分（来源表 ads_grid_gap）：\n"
        "• 供需缺口得分（gap_score）：0.45 * D + 0.25 * (100 - S) + 0.30 * P，综合需求强度 D、供给短板 100 - S 与运行压力 P，分值越高越优先扩容。\n"
        "• 闲置得分（idle_score）：100 - P，衡量网格充电桩资源的相对空闲程度。"
    ),
    "missing_rate": (
        "数据缺测率（missing_rate，来源表 ads_quality、dws_panel）：\n"
        "• 认证口径：SUM(numerator) / NULLIF(SUM(denominator), 0)，分别审计网侧负荷（missing_power）、车侧（missing_vehicle）与桩侧（missing_pile）缺测比例。\n"
        "• 特别地，2026-09-07 17:00–20:00（slot 69–80）存在已知网侧故障缺测窗口，可通过「数据缺测情况如何？」一键运行缺测审计剧本。"
    ),
    "forecast_metrics": (
        "预测评估指标（来源表 ads_forecast_metrics）：\n"
        "• WAPE：加权绝对百分比误差 SUM(|y_true - y_pred|) / NULLIF(SUM(|y_true|), 0)，对低负荷网格更稳健。\n"
        "• MAE：平均绝对误差（单位 kW），反映平均偏差幅度。\n"
        "• RMSE：均方根误差（单位 kW），对大偏差更敏感。\n"
        "• 若离线预测表缺失，系统会自动降级至历史同段均值基线（grid_slot_mean）并透明标注。"
    ),
    "energy_load": (
        "电量与负荷核心口径：\n"
        "• 日充电量（energy_kwh）：SUM(charge_load_kw) * 0.25（单位 kWh，每个 15 分钟时段折算 0.25 小时）。\n"
        "• 日均充电负荷（avg_charge_load_kw）：energy_kwh / 24.0（单位 kW）。\n"
        "• 分时充电负荷（charge_load_kw）：SUM(charge_load_kw)（单位 kW，按 15 分钟 slot 统计）。\n"
        "• 峰值负荷（peak_load_kw）：MAX(slot_total_charge_load_kw)（单位 kW）。"
    ),
    "veh_count": (
        "车辆与车流核心口径：\n"
        "• 车流量（veh_count）：15 分钟窗口内到达车辆数合计，认证公式 SUM(veh_count)，来源 dws_panel（历史）/ rt_grid_15min（实时），单位 辆。\n"
        "• 充电车辆数（charging_veh_count）：15 分钟窗口内充电车辆数合计，认证公式 SUM(charging_veh_count)，来源 dws_panel / rt_grid_15min。\n"
        "• 排队预警阈值：charging_veh_count / pile_count >= 80%（0.80）。\n"
        "• 日均车辆数（avg_veh_count）与日均充电车辆数（avg_charging_veh_count）为 ads_grid_heatmap 的网格日度平均指标；ads_forecast 提供预测充电车数 predicted_charging_veh_count。\n"
        "• 全市全天车流量按日期汇总为 SUM(veh_count)（全天 96 个 15 分钟时段、全部网格累计车次，不做跨时段车辆去重）。"
    ),
}


def _concept_reply_contradicts_registry(reply: str) -> bool:
    """Reject ungrounded concept replies that deny a registered platform metric."""
    text = (reply or "").replace("“", '"').replace("”", '"')
    if not text:
        return False
    clauses = re.split(r"[。；;！!\n]", text)
    negative_re = re.compile(r"(没有|不存在|无此|未定义|未收录|查不到|无法查询|缺少)")
    metric_ctx_re = re.compile(r"(指标|字段|口径|数据表|表)")
    for metric in METRIC_REGISTRY.values():
        tokens = [metric.label, metric.key]
        for token in tokens:
            if not token or token not in text:
                continue
            for clause in clauses:
                if token in clause and negative_re.search(clause) and metric_ctx_re.search(clause):
                    return True
    return False


def _build_tables_concept_answer() -> str:
    table_names = ", ".join(sorted(TABLE_CATALOG.keys()))
    return (
        f"平台数据范围与 18 张授权只读表：\n"
        f"• 历史数据日期范围：{VALID_DATE_MIN} 至 {VALID_DATE_MAX}（每日 96 个 15 分钟时段，全市 28,110 个 500m×500m 网格）。\n"
        f"• 18 张白名单授权表：{table_names}。\n"
        f"• 所有分析查询均通过 cpw_ro 只读账号并经过 6 关 AST 安全护栏校验（仅限只读 SELECT、表/列白名单、显式 JOIN ON、LIMIT ≤ 500）。"
    )


def _build_chitchat_fallback(message: str) -> tuple[str, list[str]]:
    q = message.strip().lower()
    if any(k in q for k in ("谢谢", "感谢", "多谢", "thanks", "thank", "辛苦")):
        answer = "不客气！随时可以继续向我提问上海充电监测数据、指标口径或专题诊断。"
    elif any(k in q for k in ("再见", "拜拜")):
        answer = "再见！有需要查看上海市车桩网运行数据时随时回来找沪电助手。"
    else:
        answer = (
            "你好！我是沪电助手，上海市车桩网充电服务运行监测平台的智能问数助手。\n"
            "我可以为你提供：\n"
            "1. 认证指标查数：全市/行政区/街道/网格的充电量、负荷、负载率、排名与分时曲线；\n"
            "2. 4 套专题分析剧本：故障窗口诊断、数据缺测审计、供需缺口与扩容选址、实时偏差与未来四窗风险预判；\n"
            "3. 概念口径直答 & 开放数据探索：0 查库解读指标公式，或通过 6 关 AST 安全护栏执行自由维度 SQL 分析。"
        )
    follow_ups = [
        "2026-09-07 浦东新区充电量排名前 5 的街道有哪些？",
        "9月7日傍晚负荷为何异常？",
        "负载率怎么算？",
    ]
    return answer, follow_ups


def _build_concept_fallback(topic: str | None) -> tuple[str, list[str]]:
    if topic == "tables":
        answer = _build_tables_concept_answer()
    elif topic and topic in _CONCEPT_KB:
        answer = _CONCEPT_KB[topic]
    else:
        answer = (
            "平台核心指标口径速览：\n"
            "• 负载率：SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)（展示为百分比）。\n"
            "• 日充电量：SUM(charge_load_kw) * 0.25（kWh）；日均充电负荷：energy_kwh / 24.0（kW）。\n"
            "• 车流量（veh_count）：SUM(veh_count)（15 分钟窗口到达车辆合计）；充电车辆数（charging_veh_count）：SUM(charging_veh_count)。\n"
            "• 96 时段：每 15 分钟 1 格，slot = 1 + floor((hour*60 + minute)/15)（18:00 = slot 73）。\n"
            f"• 数据范围：{VALID_DATE_MIN} 至 {VALID_DATE_MAX}，共 18 张受控只读表。"
        )
    follow_ups = [
        "杨浦区的日均负载率是多少？",
        "18点全市充电负荷是多少？",
        "数据缺测情况如何？",
    ]
    return answer, follow_ups


def _format_metric_value(val: Any, unit: str) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if unit == "ratio":
        return f"{num * 100:.2f}%"
    if unit in ("根", "个", "条", "辆", "座"):
        if abs(num - round(num)) < 1e-6:
            return f"{int(round(num)):,} {unit}"
        return f"{num:,.2f} {unit}"
    if unit:
        return f"{num:,.2f} {unit}" if abs(num - round(num)) >= 1e-4 else f"{int(round(num)):,} {unit}"
    return f"{num:,.2f}" if abs(num - round(num)) >= 1e-4 else f"{int(round(num)):,}"


def _build_link(state: TurnState) -> dict[str, Any] | None:
    route = str(state.get("route") or "")
    if route in ("boundary", "chitchat", "concept"):
        return None
    if state.get("link") is not None:
        return dict(state["link"])

    slots = dict(state.get("slots") or {})
    rows = list(state.get("results") or [])
    if not rows:
        return None

    page = "history"
    if route == "realtime":
        page = "realtime"
    elif route == "forecast":
        page = "forecast"

    first = rows[0]
    focus = slots.get("district") or first.get("district")
    street = slots.get("street") or first.get("street")
    grid_id = slots.get("grid_id") or first.get("grid_id")
    slot = slots.get("slot") or (0 if len(rows) == 96 else first.get("slot") or first.get("target_slot"))
    date = slots.get("data_date") or first.get("date") or first.get("target_date") or VALID_DATE_MAX
    metric = slots.get("metric")
    if page == "forecast":
        metric = "predicted_charge_load_kw"
    elif not metric:
        metric = "charge_load_kw"

    if not any((focus, street, grid_id, slot)):
        if page == "history" and date == VALID_DATE_MAX and not metric:
            return None

    return {
        "page": page,
        "date": str(date) if date else None,
        "focus": str(focus) if focus else None,
        "street": str(street) if street else None,
        "grid_id": str(grid_id) if grid_id else None,
        "slot": int(slot) if isinstance(slot, (int, float)) and 0 <= int(slot) <= 96 else None,
        "metric": str(metric) if metric else None,
    }


def _build_semantic(state: TurnState) -> dict[str, Any] | None:
    if state.get("semantic") is not None:
        return dict(state["semantic"])
    route = str(state.get("route") or "")
    if route in ("boundary", "chitchat", "concept"):
        return None
    slots = dict(state.get("slots") or {})
    compiled = dict(state.get("compiled_query") or {})
    query_specs = list(state.get("query_specs") or [])
    metrics_list: list[dict[str, Any]] = []
    metric_keys = (query_specs[0].get("metrics") if query_specs else None) or (
        [slots["metric"]] if slots.get("metric") else []
    )
    for mkey in metric_keys:
        mdef = METRIC_REGISTRY.get(mkey)
        if mdef:
            metrics_list.append(
                {
                    "key": mdef.key,
                    "label": mdef.label,
                    "formula": compiled.get("formula") or mdef.formula,
                    "unit": mdef.unit,
                }
            )
    filters = {
        k: v
        for k, v in slots.items()
        if v is not None and v != [] and k in ("district", "street", "grid_id", "data_date", "slot", "threshold")
    }
    return {
        "metrics": metrics_list,
        "filters": filters,
        "grain": compiled.get("grain") or route,
        "tables": list(compiled.get("tables") or []),
        "playbook": state.get("playbook"),
        "certified": route != "explore_sql",
    }


def _forecast_answer(
    query: str, scope: str, rows: list[dict[str, Any]], facts: dict[str, Any]
) -> str:
    if query == "rules":
        names = {"F-OVERLOAD": "过载", "F-QUEUE": "排队"}
        return "当前预测预警规则为" + "、".join(
            f"{names.get(r.get('rule_id'), r.get('rule_id'))} "
            f"{_format_metric_value(r.get('threshold'), 'ratio')}"
            f"（{'启用' if r.get('enabled') else '停用'}）"
            for r in rows
        ) + "。"

    first = rows[0]
    when = facts.get("target_date") or first.get("date") or ""
    model = facts.get("model_name") or first.get("model_name") or "未知模型"
    note = f"（{facts['baseline_note']}）" if facts.get("baseline_note") else ""
    if facts.get("placeholder"):
        note += "（含占位数据）"
    prefix = f"{scope} {when} 使用 {model}{note} 回测。"
    if query == "overview":
        return (
            f"{prefix}有效样本 {_format_metric_value(first.get('valid_count'), '条')}，"
            f"WAPE {_format_metric_value(first.get('wape'), 'ratio')}，"
            f"MAE {_format_metric_value(first.get('mae_kw'), 'kW')}，"
            f"RMSE {_format_metric_value(first.get('rmse_kw'), 'kW')}。"
            f"同段均值基线 WAPE 为 {_format_metric_value(first.get('baseline_wape'), 'ratio')}。"
        )
    if query in ("series", "grid"):
        pairs = [r for r in rows if r.get("error_kw") is not None]
        if len(rows) == 1:
            slot = first.get("slot") or first.get("target_slot")
            time_label = slot_to_time_label(int(slot)) if slot else ""
            pred = first.get("predicted_kw", first.get("predicted_charge_load_kw"))
            detail = f"{time_label} 预测负荷 {_format_metric_value(pred, 'kW')}。"
            if pairs:
                detail += (
                    f"实测 {_format_metric_value(first['actual_kw'], 'kW')}，"
                    f"预测减实测为 {first['error_kw']:+,.2f} kW。"
                )
            else:
                detail += "缺少可配对的预测值或实测值，无法计算偏差。"
            return prefix + detail
        if not pairs:
            return prefix + "缺少可配对的预测值和实测值，无法计算偏差。"
        worst = max(pairs, key=lambda r: abs(r["error_kw"]))
        mean_error = sum(abs(r["error_kw"]) for r in pairs) / len(pairs)
        return (
            f"{prefix}{len(pairs)} 个有效时段的平均绝对误差为 {mean_error:,.2f} kW。"
            f"最大绝对偏差出现在 {slot_to_time_label(int(worst.get('slot') or worst['target_slot']))}，"
            f"预测 {_format_metric_value(worst.get('predicted_kw', worst.get('predicted_charge_load_kw')), 'kW')}，"
            f"实测 {_format_metric_value(worst['actual_kw'], 'kW')}，"
            f"预测减实测为 {worst['error_kw']:+,.2f} kW。"
        )
    warns = facts.get("warnings") or []
    overload = sum(w.get("risk") == "overload" for w in warns)
    queue = sum(w.get("risk") == "queue" for w in warns)
    return prefix + f"查询到 {len(rows)} 条网格预测，其中过载 {overload} 格次，排队 {queue} 格次。"


def _build_template_answer(state: TurnState) -> str:
    route = str(state.get("route") or "")
    meta_status = str(state.get("meta_status") or "ok")
    rows = list(state.get("results") or [])
    slots = dict(state.get("slots") or {})
    facts = dict(state.get("facts") or {})

    if route == "boundary":
        reason = state.get("boundary_reason") or "当前问题超出受控语义范围。"
        hints = state.get("boundary_hints") or []
        hint_text = "、".join(hints[:3])
        if not hint_text:
            return reason
        if state.get("mode") == "strict":
            return f"{reason}\n可尝试改问：{hint_text}。也可以用自动模式重问。"
        return f"{reason}\n可尝试改问：{hint_text}。"

    if meta_status == "unavailable":
        err_msg = (state.get("error") or {}).get("message") or "只读数据源当前不可用"
        if (state.get("error") or {}).get("code") == "INVALID_RESULT":
            return err_msg
        return f"数据源当前不可用（{err_msg}），未返回任何结果行（请检查数据库或服务连接后重试）。"

    err_obj = state.get("error") or {}
    if err_obj.get("code") == "SQL_EXECUTION_ERROR":
        err_msg = err_obj.get("message") or "SQL 执行未通过数据库校验"
        return f"本次查询的 SQL 未能执行成功（{err_msg}），未返回任何结果行（数据库连接正常，可尝试换一种问法或简化筛选条件后重试）。"

    if route == "playbook" and state.get("answer"):
        return str(state["answer"])

    if not rows:
        if route == "forecast":
            return "当前条件下没有可用的预测记录。可查询 2026 年 9 月 7 日测试集。"
        return "没有找到相关数据。"

    table = dict(state.get("table") or {})
    chart_spec = dict(state.get("chart_spec") or {})
    unit = str(chart_spec.get("unit") or "")
    cols = list(table.get("columns") or [])
    primary_metric = facts.get("primary_metric")
    metric_label = primary_metric or "指标"
    for c in cols:
        if c.get("key") == primary_metric:
            metric_label = str(c.get("label") or primary_metric)
            unit = unit or str(c.get("unit") or "")
            break

    scope = (
        slots.get("grid_id")
        or (f"{slots.get('district') or ''}{slots.get('street') or ''}" if slots.get("street") else slots.get("district"))
        or "全市"
    )
    date_txt = f"{slots.get('data_date')} " if slots.get("data_date") else ""
    slot_txt = f"slot {slots['slot']}（{slot_to_time_label(slots['slot'])}）" if slots.get("slot") else ""

    if route == "lookup":
        ltype = (state.get("lookup_params") or {}).get("lookup_type")
        source_note = (state.get("sources") or [{}])[0].get("name") or ""
        if ltype == "grid_latest":
            r = rows[0]
            load_str = _format_metric_value(r.get("avg_charge_load_kw"), "kW")
            ratio_str = _format_metric_value(r.get("load_ratio"), "ratio")
            return f"网格 {r.get('grid_id')}（{r.get('district', '')}{r.get('street', '')}）最新日均负荷为 {load_str}，负载率 {ratio_str}（来源：{source_note}）。"
        if ltype == "street_daily":
            r = rows[0]
            e_str = _format_metric_value(r.get("energy_kwh"), "kWh")
            return f"{scope} {date_txt}日充电量为 {e_str}（来源：{source_note}）。"
        pk_slot = facts.get("peak_slot")
        pk_val = facts.get("peak_value")
        avg_val = facts.get("avg_value")
        pk_desc = (
            f"，峰值出现在 slot {pk_slot}（{slot_to_time_label(pk_slot)}，{_format_metric_value(pk_val, 'kW')}）"
            if pk_slot is not None and pk_val is not None
            else ""
        )
        avg_desc = f"，平均负荷 {_format_metric_value(avg_val, 'kW')}" if avg_val is not None else ""
        observations = sum(r.get("charge_load_kw") is not None for r in rows)
        count = f"{len(rows)} 个时段" if len(rows) == observations else f"{len(rows)} 个时段，其中 {observations} 段有效"
        return f"{scope} {date_txt}负荷曲线共 {count}{avg_desc}{pk_desc}（来源：{source_note}）。"

    if route == "realtime":
        r = rows[0]
        stale_note = "（当前为 stale 断流/历史回放状态）" if state.get("stale") else ""
        val = r.get("charge_load_kw")
        if val is not None:
            return f"{scope} 实时窗口（{facts.get('window_start') or r.get('window_start') or '最新'}）充电负荷为 {_format_metric_value(val, 'kW')}{stale_note}。"
        return f"已查询到 {len(rows)} 条实时记录{stale_note}。"

    if route == "forecast":
        query = str((state.get("forecast_params") or {}).get("query") or "")
        return _forecast_answer(query, scope, rows, facts)

    # Semantic / explore_sql
    uncertified_prefix = "【自动模式 · 模型 SQL · 未认证口径】" if route == "explore_sql" else ""
    if len(rows) == 1 and primary_metric:
        val_str = _format_metric_value(rows[0].get(primary_metric), unit)
        dim_parts = [
            str(rows[0][k])
            for k in ("district", "street", "grid_id", "date")
            if rows[0].get(k) is not None and k != primary_metric
        ]
        subj = " ".join(dim_parts) if dim_parts else f"{scope} {date_txt}{slot_txt}".strip()
        if dim_parts and not rows[0].get("date") and primary_metric not in ("pile_count", "piled_grid_count"):
            subj = f"{subj} {date_txt}{slot_txt}".strip()
        return f"{uncertified_prefix}{subj}的{metric_label}为 {val_str}。"

    if len(rows) > 1 and primary_metric:
        spec_x = (chart_spec.get("encoding") or {}).get("x")
        if len(rows) == 96 and spec_x == "slot" and facts.get("peak_slot"):
            return (f"{uncertified_prefix}{scope} {date_txt}{metric_label}共 96 段，"
                    f"峰值为 {_format_metric_value(facts['peak_value'], unit)}，"
                    f"出现在 {slot_to_time_label(facts['peak_slot'])}。")
        valid_col_keys = {c.get("key") for c in cols}
        if spec_x and spec_x in valid_col_keys and spec_x != primary_metric:
            dim_key = str(spec_x)
        else:
            dim_key = next(
                (c["key"] for c in cols if c.get("role") in ("dimension", "time") and c.get("key") != primary_metric),
                None,
            )
        if dim_key:
            top_items = [
                f"{r.get(dim_key)}({_format_metric_value(r.get(primary_metric), unit)})"
                for r in rows[:3]
                if r.get(dim_key) is not None
            ]
            return f"{uncertified_prefix}{date_txt}{slot_txt}{metric_label}共返回 {len(rows)} 条记录，前 {len(top_items)} 项为：{'、'.join(top_items)}。"

    return f"{uncertified_prefix}查询完成，共返回 {len(rows)} 条记录。"


def _build_follow_ups(state: TurnState) -> list[str]:
    if state.get("follow_up_questions"):
        return list(state["follow_up_questions"])
    route = str(state.get("route") or "")
    slots = dict(state.get("slots") or {})
    if route == "boundary":
        return list(state.get("boundary_hints") or ["18点全市充电负荷是多少？", "9月7日傍晚负荷为何异常？"])
    if route == "lookup":
        return [
            "这里最新的负荷比前五天同期怎样？下个时段有风险吗？",
            "9月7日傍晚负荷为何异常？",
        ]
    if route == "forecast":
        return ["全市 9月7日 预测 WAPE、MAE 和 RMSE 是多少？", "18点预测和实测负荷差多少？"]
    if slots.get("district"):
        return [
            f"{slots['district']}在18点的负荷是多少？",
            "数据缺测情况如何？",
        ]
    return [
        "9月7日傍晚负荷为何异常？",
        "哪里最该扩容？",
        "数据缺测情况如何？",
    ]


def _strip_plain_markdown(text: str) -> str:
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^#{1,4}\s+", "", cleaned)
    return cleaned.strip()


async def _synthesize_with_llm(
    state: TurnState,
    *,
    table: dict[str, Any],
    chart_spec: dict[str, Any],
    template_draft: str,
    llm_client: LLMClient | None,
) -> tuple[str, list[str]] | None:
    if llm_client is None or not llm_client.is_configured:
        return None
    rows = list(table.get("rows") or [])
    if not rows:
        return None

    route = str(state.get("route") or "")
    slots = dict(state.get("slots") or {})
    payload = json.dumps(
        {
            "question": str(state.get("message") or ""),
            "route": route,
            "intent": str(state.get("intent") or route),
            "certified": route != "explore_sql",
            "title": str(chart_spec.get("title") or ""),
            "unit": str(chart_spec.get("unit") or ""),
            "row_count": len(rows),
            "scope": {
                k: v
                for k, v in slots.items()
                if v not in (None, False, []) and k in ("district", "street", "grid_id", "data_date", "slot")
            },
            "facts": sanitize_value(dict(state.get("facts") or {})),
            "top_rows": rows[:8],
            "template_draft": template_draft,
        },
        ensure_ascii=False,
    )
    timeout_sec = max(1.0, float(llm_client.timeout_sec or 15))
    try:
        raw = await generate_json(
            _SYNTHESIS_SYSTEM_PROMPT,
            payload,
            purpose="presentation",
            client=llm_client,
            timeout_sec=timeout_sec,
            max_tokens=2048,
        )
    except Exception:
        return None

    if not isinstance(raw, dict):
        return None
    ans = _strip_plain_markdown(str(raw.get("answer") or ""))
    if not grounded_answer(ans, template_draft, rows, state.get("facts", {}), slots, chart_spec.get("unit", "")):
        return None
    raw_fups = raw.get("follow_up_questions")
    fups = (
        [str(x).strip() for x in raw_fups if isinstance(x, str) and x.strip()][:3]
        if isinstance(raw_fups, list)
        else []
    )
    return ans, fups


async def present_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    configurable = (config or {}).get("configurable") or {}
    llm_client: LLMClient | None = configurable.get("llm_client")
    model_label = "DeepSeek" if llm_client and "deepseek" in llm_client.model.lower() else "模型"
    route = str(state.get("route") or "")

    # 1. Direct zero-DB routes (`chitchat` / `concept`)
    if route in ("chitchat", "concept"):
        sup_reply = _strip_plain_markdown(str(state.get("supervisor_reply") or ""))
        sup_fups = [str(x).strip() for x in (state.get("supervisor_follow_ups") or []) if isinstance(x, str) and x.strip()][:3]
        used_llm = bool(sup_reply)

        if route == "chitchat":
            fallback_ans, fallback_fups = _build_chitchat_fallback(str(state.get("message") or ""))
            answer = sup_reply or fallback_ans
            follow_ups = sup_fups or fallback_fups
            present_tags = [f"{model_label} 直答", "0 查库"] if used_llm else ["规则直答", "0 查库"]
        else:
            fallback_ans, fallback_fups = _build_concept_fallback(state.get("concept_topic"))
            topic = state.get("concept_topic")
            known_concept = topic is not None and (topic in _CONCEPT_KB or topic == "tables")
            if known_concept:
                # Registered concept definitions come from the certified KB, never an LLM invention.
                answer = fallback_ans
                follow_ups = fallback_fups
                used_llm = False
            elif sup_reply and not _concept_reply_contradicts_registry(sup_reply):
                answer = sup_reply
                follow_ups = sup_fups or fallback_fups
            else:
                answer = fallback_ans
                follow_ups = fallback_fups
                used_llm = False
            present_tags = [f"{model_label} 直答", "0 查库"] if used_llm else ["认证口径直答", "0 查库"]

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "present",
            "ok",
            elapsed_ms=elapsed_ms,
            detail="已生成直答回复（0 查库）",
            title="深度解读生成",
            tags=present_tags,
        )
        steps = upsert_step(state.get("steps"), step_rec)
        turn_data = ChatTurnData(
            session_id=str(state.get("session_id") or ""),
            turn_id=str(state.get("turn_id") or ""),
            intent=route,
            answer=answer,
            chart_type="none",
            chart=None,
            sources=[],
            plan=[],
            trace=[],
            link=None,
            sql=None,
            follow_up_questions=follow_ups,
            parent_turn_id=state.get("parent_turn_id"),
            mode=str(state.get("mode") or "strict"),  # type: ignore[arg-type]
            status="answered",
            clarify=None,
            table=None,
            chart_spec=None,
            semantic=None,
            steps=steps,
            checks=[],
        )
        return {
            "status": "answered",
            "answer": answer,
            "link": None,
            "semantic": None,
            "follow_up_questions": follow_ups,
            "steps": steps,
            "data": turn_data.model_dump(),
        }

    # 2. Data / Boundary routes
    table = sanitize_value(dict(state.get("table") or {}))
    chart_spec = sanitize_value(dict(state.get("chart_spec") or {}))
    checks = list(state.get("checks") or [])

    if route == "boundary":
        chart_type, legacy_c = "none", None
        status = "boundary"
    else:
        chart_type, legacy_c = legacy_chart(table, chart_spec)
        status = "answered"

    template_answer = _build_template_answer(state)
    default_follow_ups = _build_follow_ups(state)
    answer = template_answer
    follow_ups = default_follow_ups
    used_llm_synthesis = False

    err_code = str((state.get("error") or {}).get("code") or "")
    if (
        route != "boundary"
        and state.get("meta_status") != "unavailable"
        and err_code != "SQL_EXECUTION_ERROR"
        and list(table.get("rows") or [])
    ):
        synth = await _synthesize_with_llm(
            state,
            table=table,
            chart_spec=chart_spec,
            template_draft=template_answer,
            llm_client=llm_client,
        )
        if synth is not None:
            answer, llm_fups = synth
            if llm_fups:
                follow_ups = llm_fups
            used_llm_synthesis = True

    link = _build_link(state)
    semantic = _build_semantic(state)
    sources = list(state.get("sources") or [])
    plan = list(state.get("plan") or [])
    trace = list(state.get("trace") or [])
    sql = state.get("sql")
    if status == "answered" and trace and not used_llm_synthesis:
        meta = dict(state.get("query_meta") or {})
        note = ("模型未启用，使用已校验的计算模板。" if not llm_client or not llm_client.is_configured
                else "未使用模型润色，按规则呈现查询结果。")
        meta["limitations"] = [*meta.get("limitations", []), note]
        state = {**state, "query_meta": meta}

    if route == "boundary":
        present_tags = ["边界引导回复"]
        detail = "已生成边界引导回复"
    elif state.get("meta_status") == "unavailable":
        present_tags = ["降级诚实说明"]
        detail = "已生成数据源不可用诚实说明"
    elif err_code == "SQL_EXECUTION_ERROR":
        present_tags = ["查询失败说明"]
        detail = "已生成 SQL 执行失败说明"
    elif used_llm_synthesis:
        present_tags = [f"{model_label} 解读", "AI 生成 SQL" if route == "explore_sql" else "认证口径"]
        detail = "已核对模型解读与查询事实"
    elif route == "playbook":
        present_tags = ["剧本模板解读", "认证口径"]
        detail = "已生成剧本化结论与图表响应"
    elif route == "explore_sql":
        present_tags = ["模板化解读", "AI 生成 SQL"]
        detail = "已生成模板化结论与图表响应"
    else:
        present_tags = ["模板化解读", "认证口径"]
        detail = "已生成模板化结论与图表响应"

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    step_rec = emit_step(
        "present",
        "ok",
        elapsed_ms=elapsed_ms,
        detail=detail,
        title="深度解读生成",
        tags=present_tags,
    )
    steps = upsert_step(state.get("steps"), step_rec)

    turn_data = ChatTurnData(
        session_id=str(state.get("session_id") or ""),
        turn_id=str(state.get("turn_id") or ""),
        intent=str(state.get("intent") or route or "unknown"),
        answer=answer,
        chart_type=chart_type,
        chart=legacy_c,
        sources=sources,
        plan=plan,
        trace=trace,
        link=link,
        sql=sql,
        follow_up_questions=follow_ups,
        parent_turn_id=state.get("parent_turn_id"),
        mode=str(state.get("mode") or "strict"),  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        clarify=None,
        table=table if (route != "boundary" and isinstance(table, dict) and "rows" in table) else None,
        chart_spec=chart_spec if (route != "boundary" and chart_spec.get("mark")) else None,
        semantic=semantic,
        steps=steps,
        checks=checks,
    )

    return {
        "status": status,
        "answer": answer,
        "link": link,
        "semantic": semantic,
        "follow_up_questions": follow_ups,
        "steps": steps,
        "data": finish_single(state, turn_data.model_dump()),
    }


__all__ = ["present_node"]
