"""Stage 7: Template-driven conclusion synthesis & ChatTurnData assembly (LLM never generates numbers)."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import legacy_chart, sanitize_value, slot_to_time_label
from app.agents.graph.events import emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX
from app.agents.semantic.metrics import METRIC_REGISTRY
from app.schemas.chat import ChatTurnData


def _format_metric_value(val: Any, unit: str) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if unit == "ratio":
        return f"{num * 100:.2f}%"
    if unit in ("根", "个", "条", "辆"):
        if abs(num - round(num)) < 1e-6:
            return f"{int(round(num)):,} {unit}"
        return f"{num:,.2f} {unit}"
    if unit:
        return f"{num:,.2f} {unit}" if abs(num - round(num)) >= 1e-4 else f"{int(round(num)):,} {unit}"
    return f"{num:,.2f}" if abs(num - round(num)) >= 1e-4 else f"{int(round(num)):,}"


def _build_link(state: TurnState) -> dict[str, Any] | None:
    route = str(state.get("route") or "")
    if route == "boundary":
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
    slot = slots.get("slot") or first.get("slot") or first.get("target_slot")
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
        "slot": int(slot) if isinstance(slot, (int, float)) and 1 <= int(slot) <= 96 else None,
        "metric": str(metric) if metric else None,
    }


def _build_semantic(state: TurnState) -> dict[str, Any] | None:
    if state.get("semantic") is not None:
        return dict(state["semantic"])
    route = str(state.get("route") or "")
    if route == "boundary":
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
        hint_text = "；".join(hints[:3])
        if state.get("mode") == "strict":
            return f"{reason}\n可尝试改问：{hint_text}；或点击“切换探索模式”后重问。"
        return f"{reason}\n可尝试改问：{hint_text}。"

    if meta_status == "unavailable":
        err_msg = (state.get("error") or {}).get("message") or "只读数据源当前不可用"
        return f"数据源当前不可用（{err_msg}），未返回任何结果行（请检查数据库或服务连接后重试）。"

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
        return f"{scope} {date_txt}共查询到 {len(rows)} 个时段的负荷曲线{avg_desc}{pk_desc}（来源：{source_note}）。"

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
    uncertified_prefix = "【探索模式·未经认证 SQL】" if route == "explore_sql" else ""
    if len(rows) == 1 and primary_metric:
        val_str = _format_metric_value(rows[0].get(primary_metric), unit)
        dim_parts = [
            str(rows[0][k])
            for k in ("district", "street", "grid_id", "date")
            if rows[0].get(k) is not None and k != primary_metric
        ]
        subj = " ".join(dim_parts) if dim_parts else f"{scope} {date_txt}{slot_txt}".strip()
        return f"{uncertified_prefix}{subj}的{metric_label}为 {val_str}。"

    if len(rows) > 1 and primary_metric:
        dim_key = next((c["key"] for c in cols if c.get("role") in ("dimension", "time") and c.get("key") != primary_metric), None)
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
            "这里最新完整窗口和历史同一时段差多少，下一时段哪些网格可能过载？",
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


async def present_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    route = str(state.get("route") or "")
    table = sanitize_value(dict(state.get("table") or {}))
    chart_spec = sanitize_value(dict(state.get("chart_spec") or {}))
    checks = list(state.get("checks") or [])

    if route == "boundary":
        chart_type, legacy_c = "none", None
        status = "boundary"
    else:
        chart_type, legacy_c = legacy_chart(table, chart_spec)
        status = "answered"

    answer = _build_template_answer(state)
    link = _build_link(state)
    semantic = _build_semantic(state)
    follow_ups = _build_follow_ups(state)
    sources = list(state.get("sources") or [])
    plan = list(state.get("plan") or [])
    trace = list(state.get("trace") or [])
    sql = state.get("sql")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    step_rec = emit_step("present", "ok", elapsed_ms=elapsed_ms, detail="已生成模板化结论与图表响应")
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
        "data": turn_data.model_dump(),
    }


__all__ = ["present_node"]
