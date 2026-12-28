"""Stage 3: Route selection across playbook | lookup | realtime | forecast | semantic | explore_sql | boundary."""

from __future__ import annotations

import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.graph.events import emit_plan, emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots
from app.agents.llm import FALLBACK_NOTICE, LLMClient, probe_json_mode
from app.agents.playbooks import match_playbook
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.parser import ParseResult, parse_to_queryspec
from app.agents.query.refine import refine_spec

_FORBIDDEN_OBJECT_RE = re.compile(
    r"(mysql\.user|information_schema|performance_schema|\bsys\.[a-z_]+|\bdrop\s+table|\bdelete\s+from|\bupdate\s+\w+\s+set|\binsert\s+into|\balter\s+table|\btruncate\s+table|\bsleep\s*\(|\bload_file\s*\()",
    re.IGNORECASE,
)

_INTENT_LABELS: dict[str, str] = {
    "aggregate": "指标汇总",
    "ranking": "排名分析",
    "filter": "阈值筛选",
    "time": "分时趋势",
    "compare": "多区对比",
    "navigate": "定位导航",
}

_PLAYBOOK_TABLES: dict[str, tuple[str, ...]] = {
    "fault_window": ("dws_panel", "dim_grid"),
    "data_quality": ("ads_quality", "dws_panel"),
    "supply_gap": ("ads_grid_gap", "dim_grid"),
    "realtime_risk": ("rt_grid_15min", "dws_panel", "ads_forecast"),
}

_REALTIME_TABLES: dict[str, str] = {
    "alerts": "rt_alert",
    "rules": "rt_rule_config",
    "timeseries": "rt_grid_15min",
    "overview": "rt_grid_15min",
}

_FORECAST_TABLES: dict[str, str] = {
    "overview": "ads_forecast_metrics",
    "rules": "forecast_rules",
    "series": "ads_forecast_series",
    "grid": "ads_forecast",
    "alerts": "ads_forecast",
}


def _dict_to_extracted_slots(d: dict[str, Any]) -> ExtractedSlots:
    sw = d.get("slot_window")
    slot_window = (int(sw[0]), int(sw[1])) if isinstance(sw, (list, tuple)) and len(sw) == 2 else None
    return ExtractedSlots(
        district=d.get("district"),
        street=d.get("street"),
        metric=d.get("metric"),
        slot=d.get("slot"),
        data_date=d.get("data_date"),
        threshold=d.get("threshold"),
        top_n=d.get("top_n"),
        grid_id=d.get("grid_id"),
        compare_districts=list(d.get("compare_districts") or []),
        date_out_of_range=d.get("date_out_of_range"),
        slot_window=slot_window,
        time_explicit=bool(d.get("time_explicit", False)),
        metric_ambiguous=bool(d.get("metric_ambiguous", False)),
        street_candidates=list(d.get("street_candidates") or []),
        count_of=d.get("count_of"),
        op=d.get("op"),
    )


def _boundary_response(
    reason: str,
    *,
    mode: str,
    hints: list[str] | None = None,
    fallback_notice: str = "",
) -> dict[str, Any]:
    default_hints = hints or [
        "18点全市充电负荷是多少？",
        "杨浦区长海路街道 9 月 7 日的充电负荷曲线",
        "9月7日傍晚负荷为何异常？",
    ]
    return {
        "route": "boundary",
        "status": "boundary",
        "intent": "boundary",
        "strategy": "fallback",
        "boundary_reason": reason,
        "boundary_hints": default_hints,
        "fallback_notice": fallback_notice,
        "plan": [],
    }


async def route_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    configurable = (config or {}).get("configurable") or {}
    llm_client: LLMClient | None = configurable.get("llm_client")

    message = str(state.get("message") or "").strip()
    mode = str(state.get("mode") or "auto")
    supervisor_route = str(state.get("supervisor_route") or "")
    supervisor_source = str(state.get("supervisor_source") or "rule")
    slots_dict = dict(state.get("slots") or {})
    candidates = dict(state.get("candidates") or {})
    extracted = _dict_to_extracted_slots(slots_dict)

    # Use ONLY slots approved by understand_node (prevents context pollution on fresh/chitchat/concept turns)
    merged_ctx: dict[str, Any] = {}
    if slots_dict.get("district"):
        merged_ctx["district"] = slots_dict["district"]
    if slots_dict.get("street"):
        merged_ctx["street"] = slots_dict["street"]
    if slots_dict.get("grid_id"):
        merged_ctx["grid_id"] = slots_dict["grid_id"]
    if slots_dict.get("data_date"):
        merged_ctx["date"] = slots_dict["data_date"]
    if slots_dict.get("slot") is not None:
        merged_ctx["slot"] = slots_dict["slot"]

    # 1. Resolve scope and enforce date/permission boundaries in both modes.
    if slots_dict.get("missing_level"):
        return _boundary_response("尚未确定唯一查询范围，请明确行政区或街道后再查询。", mode=mode)
    if (mode == "strict" and slots_dict.get("refine_spec") and
            (state.get("parent_output") or {}).get("query_method") == "model_sql"):
        return _boundary_response(
            "原结果使用模型 SQL，严格模式无法沿用这条查询。请完整说明需查询的指标、范围与时间。", mode=mode)
    if _FORBIDDEN_OBJECT_RE.search(message):
        reason = "安全边界限制：仅允许对 18 张授权数据表进行只读分析查询，已拒绝访问系统表或危险操作。"
        res = _boundary_response(reason, mode=mode)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "compile",
            "failed",
            elapsed_ms=elapsed_ms,
            detail=reason,
            title="路由与数据源",
            tags=["安全边界拦截", "0 查库直出"],
        )
        return {**res, "steps": upsert_step(state.get("steps"), step_rec)}

    if slots_dict.get("date_out_of_range"):
        oor = slots_dict["date_out_of_range"]
        reason = f"数据范围边界：请求日期 {oor} 超出系统已接入日期范围（仅支持 {VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。"
        res = _boundary_response(
            reason,
            mode=mode,
            hints=[
                "9月7日傍晚负荷为何异常？",
                "18点全市充电负荷是多少？",
                "哪一天日充电量最高？",
            ],
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "compile",
            "failed",
            elapsed_ms=elapsed_ms,
            detail=reason,
            title="路由与数据源",
            tags=["日期越界拦截", "0 查库直出"],
        )
        return {**res, "steps": upsert_step(state.get("steps"), step_rec)}

    # 1.5 Direct zero-DB routes decided by Route-2 Supervisor (`chitchat` / `concept`)
    if supervisor_route == "chitchat":
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "compile",
            "ok",
            elapsed_ms=elapsed_ms,
            detail="闲聊直答，0 查库直出",
            title="路由与数据源",
            tags=["闲聊直答", "0 查库直出"],
        )
        return {
            "route": "chitchat",
            "intent": "chitchat",
            "status": "answered",
            "strategy": "llm" if supervisor_source == "llm" else "template",
            "plan": [],
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    if supervisor_route == "concept":
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "compile",
            "ok",
            elapsed_ms=elapsed_ms,
            detail="平台指标口径与规则直答，0 查库直出",
            title="路由与数据源",
            tags=["概念口径", "0 查库直出"],
        )
        return {
            "route": "concept",
            "intent": "concept",
            "status": "answered",
            "strategy": "llm" if supervisor_source == "llm" else "template",
            "plan": [],
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    # 2. L3/L4 Analysis Playbooks (fault_window, data_quality, supply_gap, realtime_risk)
    pb = match_playbook(message, extracted, merged_ctx)
    if pb is not None and not any(k in message.casefold() for k in ("hive", "hbase")):
        plan = [
            {"step": 1, "tool": "playbook", "status": "ok", "summary": f"执行分析剧本「{pb.title}」"}
        ]
        emit_plan(plan)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        pb_tables = _PLAYBOOK_TABLES.get(pb.playbook_id, ())
        step_rec = emit_step(
            "playbook",
            "ok",
            elapsed_ms=elapsed_ms,
            detail=f"命中剧本 {pb.playbook_id}（{pb.title}）",
            title="路由与数据源",
            tags=[f"剧本: {pb.title}", *(f"⊞ {t}" for t in pb_tables)],
        )
        return {
            "route": "playbook",
            "playbook": pb.playbook_id,
            "intent": "playbook",
            "strategy": "template",
            "plan": plan,
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    # 3. HBase point lookup (street curve / street daily / grid latest snapshot)
    query_text = message.casefold()
    asks_forecast = any(k in query_text for k in (
        "预测", "回测", "过载", "排队", "wape", "mae", "rmse", "误差带", "未来四窗", "下一时段",
    ))
    has_lookup_cue = any(k in query_text for k in ("曲线", "点查", "快照", "hbase", "全天负荷", "全天充电负荷"))
    is_refinement = bool(candidates.get("is_refinement"))
    if (
        not asks_forecast and slots_dict.get("grid_id") and "hive" not in query_text
        and any(k in query_text for k in ("最新", "快照", "点查", "hbase", "详情"))
        and slots_dict.get("slot") is None
    ):
        lookup_params = {
            "lookup_type": "grid_latest",
            "grid_id": slots_dict["grid_id"],
            "district": slots_dict.get("district"),
            "street": slots_dict.get("street"),
            "date": slots_dict.get("data_date") or VALID_DATE_MAX,
        }
        plan = [{"step": 1, "tool": "hbase_lookup", "status": "ok", "summary": f"点查网格 {slots_dict['grid_id']} 最新快照"}]
        emit_plan(plan)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "compile",
            "ok",
            elapsed_ms=elapsed_ms,
            detail=f"路由至 hbase_lookup (grid_latest: {slots_dict['grid_id']})",
            title="路由与数据源",
            tags=["HBase 点查", "网格快照", "⊞ ads_grid_heatmap"],
        )
        return {
            "route": "lookup",
            "intent": "lookup",
            "strategy": "lookup",
            "lookup_params": lookup_params,
            "plan": plan,
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    if (
        not asks_forecast and slots_dict.get("street") and "hive" not in query_text
        and slots_dict.get("district")
        and slots_dict.get("slot") is None
        and (has_lookup_cue or (is_refinement and slots_dict.get("metric") == "charge_load_kw"))
    ):
        is_daily_street = "日汇总" in message or "电量" in message
        ltype = "street_daily" if is_daily_street else "street_15min"
        target_date = slots_dict.get("data_date") or VALID_DATE_MAX
        lookup_params = {
            "lookup_type": ltype,
            "district": slots_dict["district"],
            "street": slots_dict["street"],
            "date": target_date,
        }
        plan = [{"step": 1, "tool": "hbase_lookup", "status": "ok", "summary": f"点查 {slots_dict['district']}{slots_dict['street']} {target_date} ({ltype})"}]
        emit_plan(plan)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "compile",
            "ok",
            elapsed_ms=elapsed_ms,
            detail=f"路由至 hbase_lookup ({ltype})",
            title="路由与数据源",
            tags=[
                "HBase 点查",
                "街道日汇总" if ltype == "street_daily" else "街道分时曲线",
                "⊞ ads_street_daily" if ltype == "street_daily" else "⊞ dws_panel",
            ],
        )
        return {
            "route": "lookup",
            "intent": "lookup",
            "strategy": "lookup",
            "lookup_params": lookup_params,
            "plan": plan,
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    # 4. Direct Realtime or Forecast tool routes
    if "hbase" in query_text:
        return _boundary_response("HBase 仅支持街道曲线、街道日汇总和网格最新快照。", mode=mode)
    if "hive" in query_text and (asks_forecast or any(k in message for k in ("实时", "告警", "断流"))):
        return _boundary_response("Hive 只提供离线历史视图，请分别查询实时统计或预测批次。", mode=mode)
    if not asks_forecast and any(k in message for k in ("实时", "告警", "断流", "规则")):
        if "告警" in message:
            rt_q = "alerts"
        elif "规则" in message:
            rt_q = "rules"
        elif "趋势" in message or "曲线" in message:
            rt_q = "timeseries"
        else:
            rt_q = "overview"
        rt_params: dict[str, Any] = {"query": rt_q}
        if rt_q != "rules":
            rt_params["date"] = slots_dict.get("data_date") or VALID_DATE_MAX
            if slots_dict.get("slot") is not None:
                rt_params["slot"] = slots_dict["slot"]
        for k in ("district", "street", "grid_id"):
            if slots_dict.get(k):
                rt_params[k] = slots_dict[k]
        plan = [{"step": 1, "tool": "realtime_stats", "status": "ok", "summary": f"查询实时监控 ({rt_q})"}]
        emit_plan(plan)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        rt_table = _REALTIME_TABLES.get(rt_q, "rt_grid_15min")
        step_rec = emit_step(
            "compile",
            "ok",
            elapsed_ms=elapsed_ms,
            detail=f"路由至 realtime_stats ({rt_q})",
            title="路由与数据源",
            tags=["实时监控工具", f"⊞ {rt_table}"],
        )
        return {
            "route": "realtime",
            "intent": "realtime",
            "strategy": "lookup",
            "realtime_params": rt_params,
            "plan": plan,
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    if asks_forecast:
        if any(k in message for k in ("规则", "阈值")):
            fc_q = "rules"
        elif any(k in message for k in ("风险", "预警", "告警", "过载", "排队", "未来四窗")):
            fc_q = "alerts"
        elif any(k in query_text for k in ("wape", "mae", "rmse", "评估", "误差指标", "准确率", "效果")):
            fc_q = "overview"
        elif any(k in message for k in ("曲线", "误差带", "真实", "实测", "实际", "差多少", "对比", "回测")):
            fc_q = "series"
        elif slots_dict.get("grid_id") and slots_dict.get("slot"):
            fc_q = "grid"
        elif "误差" in message and not slots_dict.get("slot"):
            fc_q = "overview"
        else:
            fc_q = "series"
        fc_params: dict[str, Any] = {
            "query": fc_q,
            "date": slots_dict.get("data_date") or VALID_DATE_MAX,
        }
        if fc_q == "alerts":
            fc_params["from_slot"] = slots_dict.get("slot") or 73
            four = re.search(r"未来\s*(?:四|4)\s*个?(?:时段|窗|段)|未来\s*(?:一|1)小时", message)
            fc_params["horizon"] = 1 if slots_dict.get("slot") and not four else 4
        elif slots_dict.get("slot") and fc_q in ("grid", "series"):
            fc_params["slot"] = slots_dict["slot"]
        for k in ("district", "street", "grid_id"):
            if slots_dict.get(k):
                fc_params[k] = slots_dict[k]
        plan = [{"step": 1, "tool": "forecast_lookup", "status": "ok", "summary": f"查询测试日预测结果 ({fc_q})"}]
        emit_plan(plan)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        fc_table = _FORECAST_TABLES.get(fc_q, "ads_forecast")
        step_rec = emit_step(
            "compile",
            "ok",
            elapsed_ms=elapsed_ms,
            detail=f"路由至 forecast_lookup ({fc_q})",
            title="路由与数据源",
            tags=["未来预测工具", f"⊞ {fc_table}"],
        )
        return {
            "route": "forecast",
            "intent": "forecast",
            "strategy": "lookup",
            "forecast_params": fc_params,
            "plan": plan,
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    # 5. Controlled Semantic Layer (`parse_to_queryspec` -> `compile_queryspec`)
    # Skip controlled semantic layer if Route-2 Supervisor explicitly classified this as open_sql
    compile_err_reason = ""
    if supervisor_route != "open_sql" and not any(w in message for w in ("建成年份", "建设年份", "使用年限")):
        default_date = slots_dict.get("data_date") or VALID_DATE_MAX
        try:
            previous = refine_spec(state)
        except ValueError as exc:
            return _boundary_response(str(exc), mode=mode)
        parse_res = ParseResult(spec=previous, confidence=1, strategy="template") if previous else await parse_to_queryspec(
            message,
            extracted,
            llm_client=llm_client,
            default_date=default_date,
        )
        if parse_res.spec is not None:
            try:
                compiled = compile_queryspec(parse_res.spec, default_date=default_date)
            except (KeyError, ValueError) as exc:
                compiled = None
                compile_err_reason = str(exc)

            if compiled is not None:
                plan = [
                    {
                        "step": 1,
                        "tool": "hive_query",
                        "status": "ok",
                        "summary": f"语义编译并查询 {', '.join(compiled.tables)}",
                    }
                ]
                emit_plan(plan)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                intent_label = _INTENT_LABELS.get(parse_res.spec.intent, parse_res.spec.intent)
                step_rec = emit_step(
                    "compile",
                    "ok",
                    elapsed_ms=elapsed_ms,
                    detail=f"受控语义编译（{parse_res.strategy}）：表 {', '.join(compiled.tables)}，粒度 {compiled.grain}",
                    title="路由与数据源",
                    tags=["受控语义层", intent_label, *(f"⊞ {t}" for t in compiled.tables)],
                )
                return {
                    "route": "semantic",
                    "intent": parse_res.spec.intent,
                    "strategy": parse_res.strategy,
                    "query_specs": [parse_res.spec.model_dump()],
                    "compiled_query": {
                        "sql": compiled.sql,
                        "params": compiled.params,
                        "display_sql": compiled.display_sql,
                        "tables": compiled.tables,
                        "grain": compiled.grain,
                        "unit": compiled.unit,
                        "formula": compiled.formula,
                    },
                    "sql": compiled.display_sql,
                    "plan": plan,
                    "steps": upsert_step(state.get("steps"), step_rec),
                }

    # 6. Route-2 automatic open_sql (when LLM JSON mode available, no manual toggle needed) or offline boundary
    can_try_open_sql = mode in ("auto", "explore")
    if can_try_open_sql:
        cap = await probe_json_mode(llm_client)
        if cap.json_mode_supported:
            plan = [
                {"step": 1, "tool": "hive_query", "status": "ok", "summary": "开放探索：检索相关表并生成受控 SQL"}
            ]
            emit_plan(plan)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            detail = (
                f"受控语义编译受限（{compile_err_reason}），自动转入开放探索 SQL 生成"
                if compile_err_reason
                else "自动路由至开放探索 SQL 生成（受 6 关 AST 安全护栏保护）"
            )
            step_rec = emit_step(
                "compile",
                "ok",
                elapsed_ms=elapsed_ms,
                detail=detail,
                title="路由与数据源",
                tags=["开放探索 SQL", "AI 生成 SQL"],
            )
            return {
                "route": "explore_sql",
                "intent": "explore",
                "strategy": "llm",
                "plan": plan,
                "steps": upsert_step(state.get("steps"), step_rec),
            }

        if mode != "strict":
            reason = (
                f"自动模式降级：{FALLBACK_NOTICE}。当前指标与空间粒度组合暂不支持受控语义编译。"
                if compile_err_reason
                else f"自动模式降级：{FALLBACK_NOTICE}。当前模型不可用，问题未命中受控语义模板。"
            )
            res = _boundary_response(reason, mode=mode, fallback_notice=FALLBACK_NOTICE)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            step_rec = emit_step(
                "compile",
                "failed",
                elapsed_ms=elapsed_ms,
                detail=reason,
                title="路由与数据源",
                tags=["自动模式降级", "0 查库直出"],
            )
            return {**res, "steps": upsert_step(state.get("steps"), step_rec)}

    # Offline / strict mode boundary when LLM is unavailable
    reason = (
        "严格模式下，当前指标与空间粒度组合暂不支持受控语义编译。"
        if compile_err_reason
        else "严格模式暂不支持所需分组或指标，未执行模型 SQL。"
    )
    res = _boundary_response(reason, mode=mode)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    step_rec = emit_step(
        "compile",
        "skipped",
        elapsed_ms=elapsed_ms,
        detail=reason,
        title="路由与数据源",
        tags=["严格模式边界", "0 查库直出"],
    )
    return {**res, "steps": upsert_step(state.get("steps"), step_rec)}


def route_after_route(state: TurnState) -> str:
    if state.get("route") in ("boundary", "chitchat", "concept"):
        return "present"
    return "execute_tools"


__all__ = ["route_after_route", "route_node"]
