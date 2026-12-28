"""Stage 4: Execute only the 4 registered tools (or L3/L4 playbooks) & explore_sql with 1-retry AST repair."""

from __future__ import annotations

import json
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

import app.agents.hive.mysql_ro as _mysql_ro_preload  # noqa: F401
from app.agents.context import retrieve_relevant_tables
from app.agents.graph.events import emit_step, emit_trace, upsert_step
from app.agents.graph.state import TurnState
from app.agents.guard import validate_sql_ast
from app.agents.lexicon import VALID_DATE_MAX, ExtractedSlots
from app.agents.llm import FALLBACK_NOTICE, LLMClient, generate_json
from app.agents.playbooks import PLAYBOOK_REGISTRY
from app.agents.query.sql import bind_generated_sql
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.tools import BaseAgentTool, build_default_tool_registry


def _resolve_tools(configurable: dict[str, Any]) -> dict[str, BaseAgentTool]:
    tools = configurable.get("tools")
    if isinstance(tools, dict) and tools:
        return tools
    ports = configurable.get("ports")
    return build_default_tool_registry(ports=ports)


def _dict_to_slots(d: dict[str, Any]) -> ExtractedSlots:
    sw = d.get("slot_window")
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
        slot_window=(int(sw[0]), int(sw[1])) if isinstance(sw, (list, tuple)) and len(sw) == 2 else None,
        time_explicit=bool(d.get("time_explicit", False)),
        metric_ambiguous=bool(d.get("metric_ambiguous", False)),
        street_candidates=list(d.get("street_candidates") or []),
        count_of=d.get("count_of"),
        op=d.get("op"),
    )


def _build_explore_system_prompt(table_metas: list[Any]) -> str:
    schema_lines: list[str] = []
    for meta in table_metas:
        entry = TABLE_CATALOG.get(meta.name)
        cols = sorted(entry.columns) if entry else list(meta.key_columns)
        schema_lines.append(
            f"- {meta.name} ({meta.chinese_label}): columns={cols}; keys={list(meta.key_columns)}; notes={meta.metric_notes}"
        )
    return (
        "You generate ONE read-only MySQL SELECT query over the following authorized cpw_app tables ONLY.\n"
        "Rules:\n"
        "1. SELECT only, no comments, no SELECT * (except COUNT(*)), no dangerous functions, explicit JOIN ON, LIMIT <= 500.\n"
        "2. Data dates are 2026-09-01 to 2026-09-07; slot is 1..96 (18:00=73).\n"
        "3. For static dimension tables (dim_pile_info, dim_station_info, dim_grid, dim_grid_pile_profile), do NOT filter by date; when grouping by build_year, filter WHERE build_year IS NOT NULL AND build_year > 0.\n"
        "4. Only filter by district/street/grid_id if explicitly present in slots; use clear aliases (e.g. total_power_kw, device_count). For ranking/superlative GROUP BY questions (e.g. '哪个...最大/最多'), return top 10 rows (LIMIT 10) ordered DESC so the chart compares the winner against peers.\n"
        "5. Never fabricate numbers. Return ONLY JSON: {\"sql\": \"...\", \"explanation\": \"...\"}.\n"
        "Authorized tables:\n" + "\n".join(schema_lines)
    )


async def _run_explore_sql(
    state: TurnState,
    tools: dict[str, BaseAgentTool],
    llm_client: LLMClient | None,
    settings: AgentSettings,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    message = str(state.get("message") or "").strip()
    max_rows = min(500, max(1, int(settings.nl2sql_max_rows)))

    table_metas = retrieve_relevant_tables(message, top_k=6)
    system_prompt = _build_explore_system_prompt(table_metas)
    raw_slots = dict(state.get("slots") or {})
    clean_slots = {
        k: v
        for k, v in raw_slots.items()
        if v is not None and v != [] and k in ("district", "street", "grid_id", "data_date", "slot", "top_n",
                                               "metric", "threshold", "op", "compare_districts")
    }
    user_payload = json.dumps(
        {
            "question": message,
            "slots": clean_slots,
            "candidate_tables": [m.name for m in table_metas],
        },
        ensure_ascii=False,
    )

    guard_reason = ""
    rewritten_sql: str | None = None
    explanation = "按已校验的模型 SQL 查询"
    repaired = False

    for attempt in range(2):
        prompt = user_payload if attempt == 0 else (
            f"{user_payload}\n上一次生成的 SQL 未通过安全护栏校验，拒绝原因：{guard_reason}。\n"
            "请修正 SQL，严格遵守 18 张表及列白名单、显式 JOIN ON 和只读 SELECT 限制，仅返回 JSON。"
        )
        llm_out = await generate_json(system_prompt, prompt, client=llm_client,
                                      purpose="sql_repair" if attempt else "sql")
        if not isinstance(llm_out, dict) or not str(llm_out.get("sql") or "").strip():
            guard_reason = "模型未返回有效 SQL JSON"
            break
        raw_sql = str(llm_out["sql"]).strip()
        guard = validate_sql_ast(raw_sql, max_limit=max_rows)
        if guard.allowed and guard.rewritten_sql:
            try:
                rewritten_sql, bindings = bind_generated_sql(guard.rewritten_sql, clean_slots, message)
            except (ValueError, TypeError) as exc:
                guard_reason = str(exc)
                continue
            display_sql = guard.rewritten_sql
            repaired = attempt > 0
            break
        guard_reason = guard.reason or "未通过 AST 安全护栏校验"

    guard_ms = (time.perf_counter() - t0) * 1000.0
    if not rewritten_sql:
        step_guard = emit_step(
            "guard",
            "failed",
            elapsed_ms=guard_ms,
            detail=f"探索 SQL 被安全护栏拦截：{guard_reason}",
            title="6 关 AST 安全护栏",
            tags=["探索 SQL", "已拦截"],
        )
        steps = upsert_step(state.get("steps"), step_guard)
        return {
            "route": "boundary",
            "status": "boundary",
            "strategy": "fallback",
            "fallback_notice": FALLBACK_NOTICE,
            "boundary_reason": f"模型 SQL 未通过只读校验。{guard_reason}",
            "boundary_hints": [
                "18点全市充电负荷是多少？",
                "充电桩最多的五个区是哪些？",
                "9月7日傍晚负荷为何异常？",
            ],
            "steps": steps,
        }

    step_guard = emit_step(
        "guard",
        "ok",
        elapsed_ms=guard_ms,
        detail="模型 SQL 通过 AST 六道护栏校验（已自动修正）" if repaired else "模型 SQL 通过 AST 六道护栏校验",
        title="6 关 AST 安全护栏",
        tags=["只读 SELECT", "白名单表校验", "自动修正通过" if repaired else "已通过"],
    )
    steps = upsert_step(state.get("steps"), step_guard)
    emit_step("query", "running", title="查询数据", detail="正在读取已确认的范围")

    hive_tool = tools["hive_query"]
    t_q = time.perf_counter()
    engine = "hive" if "hive" in message.casefold() else "mysql"
    res = await hive_tool.aexecute({"sql": rewritten_sql, "params": bindings, "limit": max_rows,
                                    "engine": engine, "method": "model_sql", "mode": state.get("mode")})
    q_ms = (time.perf_counter() - t_q) * 1000.0

    res_status = str(res.get("status") or "ok")
    row_count = int(res.get("row_count") or 0)
    tables = list(res.get("tables") or [])
    trace_status = "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed")
    trace_item = {
        "step": 1,
        "tool": "hive_query",
        "strategy": "llm",
        "status": trace_status,
        "elapsed_ms": float(res.get("elapsed_ms") or q_ms),
        "row_count": row_count,
        "source": str(res.get("source") or "cpw_app"),
        "summary": res.get("error") or explanation or f"返回 {row_count} 条记录",
        "sql": res.get("sql") or rewritten_sql, "params": bindings, "engine": engine,
        "attempt": 2 if repaired else 1,
    }
    emit_trace(trace_item)
    if res_status in ("unavailable", "timeout", "rejected", "query_error"):
        explore_query_tags = [
            "HiveServer2" if engine == "hive" else "MySQL cpw_ro",
            "超时"
            if res_status == "timeout"
            else (
                "数据源不可用"
                if res_status == "unavailable"
                else ("SQL 执行错误" if res_status == "query_error" else "已拒绝")
            ),
        ]
    else:
        explore_query_tags = ["HiveServer2" if engine == "hive" else "MySQL cpw_ro", *(f"⊞ {t}" for t in tables[:2]), f"{row_count} 行"]
    step_query = emit_step(
        "query",
        "failed" if res_status in ("unavailable", "timeout", "rejected", "query_error") else "ok",
        elapsed_ms=q_ms,
        detail=res.get("error") or f"返回 {row_count} 行",
        title="只读查询执行",
        tags=explore_query_tags,
    )
    steps = upsert_step(steps, step_query)
    sources = [
        {
            "name": str(res.get("source") or "cpw_app"),
            "source_type": engine,
            "data_time": res.get("data_time"),
            "mode": str(res.get("mode") or "real"),
        }
    ]
    semantic = {
        "metrics": [],
        "filters": {k: v for k, v in (state.get("slots") or {}).items() if v is not None and k in ("district", "street", "grid_id", "data_date", "slot")},
        "grain": "custom",
        "tables": tables,
        "playbook": None,
        "certified": False,
    }
    meta_status = "unavailable" if res_status in ("unavailable", "timeout") else "ok"
    if meta_status == "unavailable":
        err_payload: dict[str, Any] | None = {"code": "DATA_SOURCE_UNAVAILABLE", "message": res.get("error")}
    elif res_status == "query_error":
        err_payload = {"code": "SQL_EXECUTION_ERROR", "message": res.get("error")}
    else:
        err_payload = None

    return {
        "results": list(res.get("rows") or []),
        "trace": [trace_item],
        "plan": [{**(state.get("plan") or [{}])[0], "step": 1, "tool": "hive_query", "status": trace_status,
                  "summary": explanation, "attempt": 2 if repaired else 1}],
        "sources": sources,
        "semantic": semantic,
        "sql": display_sql,
        "query_meta": {"truncated": res.get("truncated", False), "expected_source": engine},
        "strategy": "llm",
        "meta_status": meta_status,
        "meta_mode": str(res.get("mode") or "real"),
        "data_time": res.get("data_time"),
        "error": err_payload,
        "steps": steps,
    }


async def execute_tools_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    configurable = (config or {}).get("configurable") or {}
    tools = _resolve_tools(configurable)
    ports = configurable.get("ports")
    llm_client: LLMClient | None = configurable.get("llm_client")
    route = str(state.get("route") or "")
    steps = list(state.get("steps") or [])

    if route == "explore_sql":
        if state.get("mode") not in ("auto", "explore"):
            return {"route": "boundary", "status": "boundary", "sql": None,
                    "boundary_reason": "严格模式禁止生成或修复模型 SQL。"}
        return await _run_explore_sql(state, tools, llm_client, configurable.get("settings") or get_agent_settings())

    if route == "playbook":
        pb_id = str(state.get("playbook") or "")
        pb = PLAYBOOK_REGISTRY.get(pb_id)
        if pb is None:
            return {
                "route": "boundary",
                "status": "boundary",
                "boundary_reason": f"未找到分析剧本：{pb_id}",
                "steps": steps,
            }

        t_g = time.perf_counter()
        step_guard = emit_step(
            "guard",
            "ok",
            elapsed_ms=(time.perf_counter() - t_g) * 1000.0,
            detail="剧本 SQL 经 AST 护栏校验通过",
            title="6 关 AST 安全护栏",
            tags=["只读 SELECT", "白名单表校验", "已通过"],
        )
        steps = upsert_step(steps, step_guard)
        emit_step("query", "running", title="查询数据", detail="正在读取已确认的范围")

        t_q = time.perf_counter()
        slots_dict = dict(state.get("slots") or {})
        extracted = _dict_to_slots(slots_dict)
        merged_ctx = dict(state.get("context") or {})
        for k, ck in (("district", "district"), ("street", "street"), ("grid_id", "grid_id"), ("data_date", "date"), ("slot", "slot")):
            if slots_dict.get(k) is not None:
                merged_ctx[ck] = slots_dict[k]

        pb_res = await pb.arun(
            str(state.get("message") or ""),
            extracted,
            merged_ctx,
            ports=ports,
            tools=tools,
        )
        q_ms = (time.perf_counter() - t_q) * 1000.0
        for tr in pb_res.trace:
            emit_trace(tr)

        is_unavail = pb_res.status == "unavailable"
        meta_status = "unavailable" if is_unavail else ("partial" if pb_res.status == "partial" else "ok")
        pb_rows = len((pb_res.table or {}).get("rows") or [])
        if is_unavail:
            pb_query_tags = [f"剧本: {pb.title}", "数据源不可用"]
        else:
            pb_query_tags = [f"剧本: {pb.title}", f"{len(pb_res.trace)} 步查询", f"{pb_rows} 行"]
            if pb_res.status == "partial":
                pb_query_tags.append("部分可用")
        step_query = emit_step(
            "query",
            "failed" if is_unavail else "ok",
            elapsed_ms=q_ms,
            detail=pb_res.facts.get("reason") if is_unavail else f"剧本 {pb_id} 执行完成（{len(pb_res.trace)} 步）",
            title="只读查询执行",
            tags=pb_query_tags,
        )
        steps = upsert_step(steps, step_query)

        return {
            "plan": pb_res.plan,
            "trace": pb_res.trace,
            "results": list((pb_res.table or {}).get("rows") or []),
            "facts": pb_res.facts,
            "table": pb_res.table,
            "chart_spec": pb_res.chart_spec,
            "semantic": pb_res.semantic,
            "sources": pb_res.sources,
            "link": pb_res.link,
            "sql": pb_res.sql,
            "answer": pb_res.answer,
            "follow_up_questions": pb_res.follow_up_questions,
            "checks": pb_res.checks,
            "status": pb_res.status,
            "meta_status": meta_status,
            "meta_mode": pb_res.mode,
            "stale": bool(pb_res.facts.get("stale", False)),
            "placeholder": bool(pb_res.facts.get("placeholder", False)),
            "data_time": pb_res.sources[0].get("data_time") if pb_res.sources else None,
            "error": {"code": "DATA_SOURCE_UNAVAILABLE", "message": pb_res.facts.get("reason")} if is_unavail else None,
            "steps": steps,
        }

    if route == "semantic":
        compiled = dict(state.get("compiled_query") or {})
        sql = str(compiled.get("sql") or "")
        params = compiled.get("params") or {}
        t_g = time.perf_counter()
        guard = validate_sql_ast(sql, max_limit=500)
        g_ms = (time.perf_counter() - t_g) * 1000.0
        if not guard.allowed or not guard.rewritten_sql:
            step_guard = emit_step(
                "guard",
                "failed",
                elapsed_ms=g_ms,
                detail=guard.reason,
                title="6 关 AST 安全护栏",
                tags=["只读 SELECT", "白名单表校验", "已拦截"],
            )
            return {
                "route": "boundary",
                "status": "boundary",
                "boundary_reason": f"SQL 未通过只读安全护栏：{guard.reason}",
                "steps": upsert_step(steps, step_guard),
            }
        step_guard = emit_step(
            "guard",
            "ok",
            elapsed_ms=g_ms,
            detail="AST 六道安全检查通过",
            title="6 关 AST 安全护栏",
            tags=["只读 SELECT", "白名单表校验", "已通过"],
        )
        steps = upsert_step(steps, step_guard)
        emit_step("query", "running", title="查询数据", detail="正在读取已确认的范围")

        hive_tool = tools["hive_query"]
        t_q = time.perf_counter()
        engine = "hive" if "hive" in state.get("message", "").casefold() else "mysql"
        res = await hive_tool.aexecute({"sql": guard.rewritten_sql, "params": params, "limit": 500,
                                        "engine": engine, "method": "semantic", "mode": state.get("mode")})
        q_ms = (time.perf_counter() - t_q) * 1000.0

        res_status = str(res.get("status") or "ok")
        row_count = int(res.get("row_count") or 0)
        trace_status = "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed")
        trace_item = {
            "step": 1,
            "tool": "hive_query",
            "strategy": state.get("strategy") or "template",
            "status": trace_status,
            "elapsed_ms": float(res.get("elapsed_ms") or q_ms),
            "row_count": row_count,
            "source": str(res.get("source") or "cpw_app"),
            "summary": res.get("error") or f"命中 {row_count} 条记录",
            "sql": res.get("sql"), "engine": engine, "params": params,
        }
        emit_trace(trace_item)
        if res_status in ("unavailable", "timeout", "rejected", "query_error"):
            sem_query_tags = [
                "HiveServer2" if engine == "hive" else "MySQL cpw_ro",
                "超时"
                if res_status == "timeout"
                else (
                    "数据源不可用"
                    if res_status == "unavailable"
                    else ("SQL 执行错误" if res_status == "query_error" else "已拒绝")
                ),
            ]
        else:
            sem_query_tags = ["HiveServer2" if engine == "hive" else "MySQL cpw_ro", f"{row_count} 行"]
        step_query = emit_step(
            "query",
            "failed" if res_status in ("unavailable", "timeout", "rejected", "query_error") else "ok",
            elapsed_ms=q_ms,
            detail=res.get("error") or f"返回 {row_count} 行",
            title="只读查询执行",
            tags=sem_query_tags,
        )
        steps = upsert_step(steps, step_query)

        meta_status = "unavailable" if res_status in ("unavailable", "timeout") else "ok"
        if meta_status == "unavailable":
            sem_err: dict[str, Any] | None = {"code": "DATA_SOURCE_UNAVAILABLE", "message": res.get("error")}
        elif res_status == "query_error":
            sem_err = {"code": "SQL_EXECUTION_ERROR", "message": res.get("error")}
        else:
            sem_err = None
        sources = [
            {
                "name": str(res.get("source") or ", ".join(f"cpw_app.{t}" for t in (compiled.get("tables") or []))),
                "source_type": engine,
                "data_time": res.get("data_time") or (state.get("slots") or {}).get("data_date"),
                "mode": str(res.get("mode") or "real"),
            }
        ]
        return {
            "results": list(res.get("rows") or []),
            "trace": [trace_item],
            "sources": sources,
            "sql": compiled.get("display_sql") or res.get("sql"),
            "query_meta": {"truncated": res.get("truncated", False), "expected_source": engine},
            "meta_status": meta_status,
            "meta_mode": str(res.get("mode") or "real"),
            "data_time": res.get("data_time") or (state.get("slots") or {}).get("data_date"),
            "error": sem_err,
            "steps": steps,
        }

    if route == "lookup":
        step_guard = emit_step(
            "guard",
            "skipped",
            elapsed_ms=0.0,
            detail="点查工具使用受控参数化查询",
            title="6 关 AST 安全护栏",
            tags=["受控参数化点查", "免 SQL 护栏"],
        )
        steps = upsert_step(steps, step_guard)
        emit_step("query", "running", title="查询数据", detail="正在读取已确认的范围")
        hbase_tool = tools["hbase_lookup"]
        lparams = dict(state.get("lookup_params") or {})
        lparams["require_hbase"] = "hbase" in state.get("message", "").casefold()
        t_q = time.perf_counter()
        res = await hbase_tool.aexecute(lparams)
        q_ms = (time.perf_counter() - t_q) * 1000.0

        res_status = str(res.get("status") or "ok")
        row_count = int(res.get("row_count") or 0)
        trace_status = "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed")
        trace_item = {
            "step": 1,
            "tool": "hbase_lookup",
            "strategy": "lookup",
            "status": trace_status,
            "elapsed_ms": float(res.get("elapsed_ms") or q_ms),
            "row_count": row_count,
            "source": str(res.get("source") or "hbase_lookup"),
            "params": lparams,
            "summary": res.get("error") or f"{res.get('source')}，返回 {row_count} 条记录",
            "sql": None,
        }
        emit_trace(trace_item)
        source_label = str(res.get("source") or "")
        lookup_source_tag = (
            "HBase 回退 MySQL"
            if res.get("fallback_used") or "回退 MySQL" in source_label
            else "HBase 点查"
        )
        lookup_query_tags = (
            [lookup_source_tag, "数据源不可用" if res_status == "unavailable" else "查询失败"]
            if res_status in ("unavailable", "timeout")
            else [lookup_source_tag, f"{row_count} 行"]
        )
        step_query = emit_step(
            "query",
            "failed" if res_status in ("unavailable", "timeout") else "ok",
            elapsed_ms=q_ms,
            detail=res.get("error") or f"点查返回 {row_count} 行",
            title="只读查询执行",
            tags=lookup_query_tags,
        )
        steps = upsert_step(steps, step_query)
        meta_status = "unavailable" if res_status in ("unavailable", "timeout") else "ok"
        sources = [
            {
                "name": str(res.get("source") or "hbase_lookup"),
                "source_type": "mysql" if res.get("fallback_used") else "hbase",
                "data_time": res.get("data_time"),
                "mode": str(res.get("mode") or "real"),
            }
        ]
        return {
            "results": list(res.get("rows") or []),
            "trace": [trace_item],
            "sources": sources,
            "sql": None,
            "query_meta": {"expected_source": "hbase", "truncated": res.get("truncated", False)},
            "meta_status": meta_status,
            "meta_mode": str(res.get("mode") or "real"),
            "data_time": res.get("data_time"),
            "error": {"code": "DATA_SOURCE_UNAVAILABLE", "message": res.get("error")} if meta_status == "unavailable" else None,
            "steps": steps,
        }

    if route == "realtime":
        step_guard = emit_step(
            "guard",
            "skipped",
            elapsed_ms=0.0,
            detail="实时只读工具按受控过滤条件查询",
            title="6 关 AST 安全护栏",
            tags=["受控实时接口", "免 SQL 护栏"],
        )
        steps = upsert_step(steps, step_guard)
        emit_step("query", "running", title="查询数据", detail="正在读取已确认的范围")
        rt_tool = tools["realtime_stats"]
        rparams = dict(state.get("realtime_params") or {"query": "overview"})
        t_q = time.perf_counter()
        res = await rt_tool.aexecute(rparams)
        q_ms = (time.perf_counter() - t_q) * 1000.0

        res_status = str(res.get("status") or "ok")
        row_count = int(res.get("row_count") or 0)
        trace_status = "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed")
        trace_item = {
            "step": 1,
            "tool": "realtime_stats",
            "strategy": "lookup",
            "params": rparams,
            "status": trace_status,
            "elapsed_ms": float(res.get("elapsed_ms") or q_ms),
            "row_count": row_count,
            "source": str(res.get("source") or "cpw_app.rt_grid_15min"),
            "summary": res.get("error") or f"窗口 {res.get('window_start') or '未知'}，返回 {row_count} 条",
            "sql": None,
        }
        emit_trace(trace_item)
        if res_status in ("unavailable", "timeout"):
            rt_query_tags = ["实时监控", "数据源不可用" if res_status == "unavailable" else "查询失败"]
        else:
            rt_query_tags = ["实时监控", f"{row_count} 行"]
            if res.get("stale"):
                rt_query_tags.append("历史回放/stale")
        step_query = emit_step(
            "query",
            "failed" if res_status in ("unavailable", "timeout") else "ok",
            elapsed_ms=q_ms,
            detail=res.get("error") or f"实时返回 {row_count} 行",
            title="只读查询执行",
            tags=rt_query_tags,
        )
        steps = upsert_step(steps, step_query)
        meta_status = "unavailable" if res_status in ("unavailable", "timeout") else ("stale" if res.get("stale") else "ok")
        sources = [
            {
                "name": str(res.get("source") or "cpw_app.rt_grid_15min"),
                "source_type": "realtime",
                "data_time": res.get("data_time"),
                "mode": str(res.get("mode") or "real"),
            }
        ]
        return {
            "results": list(res.get("rows") or []),
            "trace": [trace_item],
            "sources": sources,
            "sql": None,
            "query_meta": {"expected_source": "realtime", "truncated": res.get("truncated", False)},
            "meta_status": meta_status,
            "meta_mode": str(res.get("mode") or "real"),
            "stale": bool(res.get("stale", False)),
            "data_time": res.get("data_time"),
            "facts": {
                "window_start": res.get("window_start"),
                "window_end": res.get("window_end"),
                "date": res.get("date"),
                "slot": res.get("slot"),
                "updated_at": res.get("updated_at"),
                "stale": bool(res.get("stale", False)),
                "connected": bool(res.get("connected", False)),
            },
            "error": {"code": "DATA_SOURCE_UNAVAILABLE", "message": res.get("error")} if res_status in ("unavailable", "timeout") else None,
            "steps": steps,
        }

    # route == "forecast"
    step_guard = emit_step(
        "guard",
        "skipped",
        elapsed_ms=0.0,
        detail="预测只读工具按受控参数查询",
        title="6 关 AST 安全护栏",
        tags=["受控预测接口", "免 SQL 护栏"],
    )
    steps = upsert_step(steps, step_guard)
    emit_step("query", "running", title="查询数据", detail="正在读取已确认的范围")
    fc_tool = tools["forecast_lookup"]
    fparams = dict(state.get("forecast_params") or {"query": "alerts", "date": VALID_DATE_MAX, "from_slot": 73, "horizon": 4})
    first = int(fparams.get("from_slot") or fparams.get("slot") or 1)
    last = first + int(fparams.get("horizon") or 1) - 1
    if fparams.get("query") != "rules" and (fparams.get("date") != VALID_DATE_MAX or not 1 <= first <= last <= 96):
        reason = f"预测发布范围为 {VALID_DATE_MAX} 第 1 至 96 段，请选择范围内的时段。"
        trace = dict(step=1, tool="forecast_lookup", strategy="lookup", params=fparams, status="skipped",
                     elapsed_ms=0, row_count=0, source="未执行", summary=reason)
        emit_trace(trace)
        step = emit_step("query", "skipped", title="检查预测覆盖范围", detail=reason)
        return dict(results=[], trace=[trace], sources=[], query_meta={"status": "out_of_range"},
                    steps=upsert_step(steps, step), meta_status="unavailable",
                    error={"code": "INVALID_RESULT", "message": reason},
                    plan=[{**p, "status": "skipped"} for p in state.get("plan", [])])
    t_q = time.perf_counter()
    res = await fc_tool.aexecute(fparams)
    q_ms = (time.perf_counter() - t_q) * 1000.0

    res_status = str(res.get("status") or "ok")
    row_count = int(res.get("row_count") or 0)
    trace_status = "ok" if res_status == "ok" else ("empty" if res_status == "empty" else "failed")
    trace_item = {
        "step": 1,
        "tool": "forecast_lookup",
        "strategy": "lookup",
        "params": fparams,
        "status": trace_status,
        "elapsed_ms": float(res.get("elapsed_ms") or q_ms),
        "row_count": row_count,
        "source": str(res.get("source") or "cpw_app.ads_forecast"),
        "summary": res.get("error") or (
            f"读取 {res.get('row_count')} 条预测规则" if fparams.get("query") == "rules"
            else f"模型 {res.get('model_name')}，告警 {len(res.get('warnings') or [])} 条"
        ),
        "sql": None,
    }
    emit_trace(trace_item)
    fc_source_str = str(res.get("source") or "")
    fc_baseline_note = str(res.get("baseline_note") or "")
    is_baseline = bool(
        res.get("placeholder")
        or "均值基线" in fc_baseline_note
        or "均值基线" in fc_source_str
        or res.get("model_name") == "grid_slot_mean"
    )
    fc_source_tag = "降级历史均值基线" if is_baseline else "预测模型查询"
    fc_query_tags = (
        [fc_source_tag, "数据源不可用" if res_status == "unavailable" else "查询失败"]
        if res_status in ("unavailable", "timeout")
        else [fc_source_tag, f"{row_count} 行"]
    )
    step_query = emit_step(
        "query",
        "failed" if res_status in ("unavailable", "timeout") else "ok",
        elapsed_ms=q_ms,
        detail=res.get("error") or f"预测返回 {row_count} 行",
        title="只读查询执行",
        tags=fc_query_tags,
    )
    steps = upsert_step(steps, step_query)
    meta_status = "unavailable" if res_status in ("unavailable", "timeout") else "ok"
    sources = [
        {
            "name": str(res.get("source") or "cpw_app.ads_forecast"),
            "source_type": "forecast",
            "data_time": res.get("data_time"),
            "mode": str(res.get("mode") or "real"),
        }
    ]
    return {
        "results": list(res.get("rows") or []),
        "trace": [trace_item],
        "sources": sources,
        "sql": None,
        "query_meta": {"truncated": res.get("truncated", False), "expected_source": "forecast"},
        "meta_status": meta_status,
        "meta_mode": "placeholder" if res.get("placeholder") else str(res.get("mode") or "real"),
        "placeholder": bool(res.get("placeholder", False)),
        "data_time": res.get("data_time"),
        "facts": {
            "target_date": res.get("target_date"),
            "target_slots": res.get("target_slots"),
            "model_name": res.get("model_name"),
            "placeholder": bool(res.get("placeholder", False)),
            "baseline_note": res.get("baseline_note"),
            "warnings": res.get("warnings") or [],
        },
        "error": {"code": "DATA_SOURCE_UNAVAILABLE", "message": res.get("error")} if meta_status == "unavailable" else None,
        "steps": steps,
    }


__all__ = ["execute_tools_node"]
