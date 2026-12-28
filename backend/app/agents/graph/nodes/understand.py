"""Main Agent planning node (`main_plan_node`): schema-free, memory-aware, unified 1..N DAG planner."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.graph.events import emit_plan, emit_step, upsert_step
from app.agents.graph.planning import (
    check_hard_boundary,
    fallback_plan,
    is_chitchat,
    match_concept_topic,
    normalize_context,
    normalize_metric_key,
    validate_dag,
)
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, extract_slots
from app.agents.llm import LLMClient, generate_json
from app.agents.semantic.dimensions import get_default_street_cache

# Compact, schema-free System Prompt (~60% smaller than legacy prompt — ZERO 18-table column dumps, ZERO SQL!)
MAIN_PLAN_SYSTEM_PROMPT = (
    "你是上海市车桩网充电服务运行监测平台的「主 Agent（沪电助手）」。\n"
    "职责边界：你负责理解会话记忆、纠正错别字与口语省略、判断直接回复/歧义澄清，或拆解 1~6 个自然语言子任务 DAG。"
    "你不接触数据库表结构，绝不编写 SQL。\n\n"
    "平台业务概览：\n"
    f"- 历史数据范围：{VALID_DATE_MIN} 至 {VALID_DATE_MAX}；每日 96 个 15 分钟时段（slot 1..96，00:00=1，18:00=73，23:45=96）；已知网侧故障窗口 2026-09-07 17:00-20:00（slot 69-80）。\n"
    "- 下属两个无状态子 Agent：\n"
    "  1. query（查询子 Agent）：独占 4 大数据源（hive/mysql 离线数仓、hbase 点查曲线、realtime 实时窗口、forecast 已发布预测）。"
    "因无状态，每条 query 任务的 question 必须是补全了地区、日期、指标与 TopN 的独立完整中文问句。\n"
    "  2. analysis（分析子 Agent，物理隔离数据库）：仅对 query 产出的证据做确定性计算，注册算子：\n"
    "     - period_compare：任意指标（负荷/充电量/车流/负载率等）同期对比与共同网格复算（params.common_only=true/false, params.days=1..6, params.metric）。\n"
    "     - forecast_risk：未来 1~4 时段过载(>90%)与排队(>80%)双风控评估。\n"
    "     - fault_missing：故障窗口缺测率、零值与缺测区分、容量双口径诊断。\n"
    "     - supply_gap：供需缺口扩容候选与有桩闲置候选诊断。\n"
    "     - multi_compare：多对象横向对比或单窗实测汇总（params.mode='current'|'compare'）。\n\n"
    "规划原则：\n"
    "1. 闲聊问候或纯概念公式问法 -> action='direct'（0查库）。\n"
    "2. 存在必须澄清的歧义（同名街道缺区、光问“某区负荷是多少”缺时间与口径、对比只给1个区）-> action='clarify'。\n"
    "3. 简单查询（单指标统计、排名、单时段负荷、街道96段曲线、点查、按建成年份/运营商/V2G自由查询）只需派发 1 个 query 任务，跳过 analysis。\n"
    "4. 纠错与自然会话记忆：结合 summary 与 messages 自动承接追问（如“杨浦区呢”承接上轮指标与排名换区；“全市有多少根充电桩”自动切新话题），"
    "并把错别字/省略改写清晰（如“浦东新区充电量前五车道”→“查询 2026-09-07 浦东新区日充电量排名前 5 的街道”）。\n"
    "5. 证据池复用：当追问不刷新窗口（如“只比较六天都有记录的网格呢？”），优先填写 evidence_index 中已有记录的 reuse_evidence_id。\n"
    "6. 标准参数与指标键约束：extra_params.metric、params.metric 与 active_state.metric 必须使用英文标准键"
    "（energy_kwh|charge_load_kw|load_ratio|pile_count|veh_count|charging_veh_count|avg_charge_load_kw|gap_score|missing_rate），"
    "严禁填写中文别名（如“充电量”“负荷”）；extra_params.scope 为可选对象 {\"district\":\"...\",\"street\":\"...\"}（查全市时省略或填 {}，严禁填字符串如 \"全市\"）；"
    "slot/top_n/days/horizon 必须为整数。\n\n"
    "仅返回合法 JSON：\n"
    '{"action":"direct|clarify|execute","direct_intent":"chitchat|concept|boundary","direct_reply":"","follow_ups":[],'
    '"clarify":null,"tasks":[{"task_id":"Q1","role":"query","title":"...","question":"...",'
    '"source_hint":"auto|mysql|hive|hbase|realtime|forecast","goal":"","depends_on":[],'
    '"reuse_evidence_id":null,"extra_params":{},"output_id":"main"}],'
    '"active_state":{"district":null,"street":null,"grid_id":null,"data_date":"2026-09-07","slot":null,"metric":null,"intent":null,"group_by":null,"top_n":null}}'
)

_DATA_CUE_RE = re.compile(r"\d|桩|负荷|电量|容量|比较|对比|同期|时段|过载|排队|风险|多少|网格|街道|区|缺测|扩容|车流")


def _build_llm_user_payload(
    message: str,
    memory: dict[str, Any],
    ctx_norm: dict[str, Any],
) -> str:
    messages = list(memory.get("messages") or [])[-8:]
    summary = str(memory.get("summary") or "")
    active_state = dict(memory.get("active_state") or {})
    evidence_index = list(memory.get("evidence_index") or [])[:12]

    compact_ev_index = [
        {
            "evidence_id": e.get("evidence_id"),
            "task_id": e.get("task_id"),
            "question": e.get("question"),
            "source": e.get("expected_source"),
            "scope": e.get("scope"),
            "window": e.get("window"),
            "metric": e.get("metric"),
            "status": e.get("status"),
            "row_count": e.get("row_count"),
        }
        for e in evidence_index
        if isinstance(e, dict)
    ]

    return json.dumps(
        {
            "message": message,
            "context_date": ctx_norm.get("data_date") or VALID_DATE_MAX,
            "context_scope": {k: ctx_norm[k] for k in ("district", "street", "grid_id", "slot") if k in ctx_norm},
            "session_summary": summary,
            "recent_messages": messages,
            "active_state": {k: v for k, v in active_state.items() if k != "entities" and v is not None},
            "evidence_index": compact_ev_index,
        },
        ensure_ascii=False,
    )


def _merge_active_state(
    llm_state: Any,
    fallback_state: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(fallback_state or {})
    if isinstance(llm_state, dict):
        for k, v in llm_state.items():
            if v is None:
                continue
            if k == "metric":
                norm_m = normalize_metric_key(v)
                if norm_m:
                    merged["metric"] = norm_m
            else:
                merged[k] = v
    if "metric" in merged and merged["metric"] is not None:
        norm_final = normalize_metric_key(merged["metric"])
        if norm_final:
            merged["metric"] = norm_final
        else:
            merged.pop("metric", None)
    return merged


async def main_plan_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Unified Main Agent planning node: memory-aware, schema-free, with deterministic fallback."""
    t0 = time.perf_counter()
    configurable = (config or {}).get("configurable") or {}
    ports = configurable.get("ports")
    llm_client: LLMClient | None = configurable.get("llm_client")
    settings = configurable.get("settings")
    street_cache = configurable.get("street_cache") or get_default_street_cache()
    deadline = float(configurable.get("deadline") or (time.monotonic() + 60.0))
    max_tasks = int(getattr(settings, "chat_max_tasks", 6) or 6)

    # Restarted clarification direct restoration fast-path
    if state.get("restore_resume") and state.get("action") == "clarify" and state.get("clarify"):
        step = emit_step(
            "main_plan",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="恢复澄清上下文",
            detail="已从持久化会话记忆恢复待确认条件",
            tags=["断点恢复"],
        )
        return {"steps": upsert_step(state.get("steps"), step)}

    emit_step(
        "main_plan",
        "running",
        title="意图理解与任务规划",
        detail="结合会话记忆分析意图与拆解子任务",
        tags=["规划中"],
    )

    message = str(state.get("message") or "").strip()
    ctx_norm = normalize_context(state.get("context"))
    memory = dict(state.get("memory") or {})
    evidence_index = list(memory.get("evidence_index") or [])

    extracted = extract_slots(message, street_cache=street_cache)

    # Zero-DB fast checks before any street cache DB refresh or LLM call
    hard_boundary = check_hard_boundary(message, extracted)
    if hard_boundary is not None:
        reason, hints = hard_boundary
        step = emit_step(
            "main_plan",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="意图理解与任务规划",
            detail=reason,
            tags=["安全/范围拦截", "0 查库"],
        )
        return {
            "action": "direct",
            "direct_intent": "boundary",
            "direct_reply": reason,
            "concept_topic": None,
            "follow_ups": hints,
            "clarify": None,
            "tasks": [],
            "active_state": dict(memory.get("active_state") or {}),
            "used_fallback_planner": False,
            "steps": upsert_step(state.get("steps"), step),
        }

    fast_chitchat = is_chitchat(message, extracted)
    fast_concept = match_concept_topic(message, extracted)

    # Refresh street cache ONLY when potentially needed for spatial resolution (never on 0-DB routes)
    if (
        not fast_chitchat
        and fast_concept is None
        and ports is not None
        and not street_cache.loaded_from_db
        and getattr(ports, "mode", None) != "mock"
        and not getattr(ports, "sources", None)
        and not extracted.street
        and ("街道" in message or "镇" in message)
    ):
        try:
            await street_cache.refresh(ports)
            if street_cache.loaded_from_db:
                extracted = extract_slots(message, street_cache=street_cache)
        except Exception:
            pass

    # Deterministic baseline plan (used as offline fallback & guardrail reference)
    fb = fallback_plan(message, memory, state.get("context"), street_cache=street_cache)

    # Fast certified concept definitions ALWAYS go straight to certified KB (0 DB, 0 LLM contradiction)
    if fast_concept is not None:
        step = emit_step(
            "main_plan",
            "ok",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            title="意图理解与任务规划",
            detail=f"命中平台认证概念口径（{fast_concept}），0 查库直答",
            tags=["概念口径", "0 查库"],
        )
        return {
            "action": "direct",
            "direct_intent": "concept",
            "direct_reply": "",
            "concept_topic": fast_concept,
            "follow_ups": [],
            "clarify": None,
            "tasks": [],
            "active_state": dict(memory.get("active_state") or {}),
            "used_fallback_planner": False,
            "steps": upsert_step(state.get("steps"), step),
        }

    # Try Main Agent LLM planner when configured
    chosen: dict[str, Any] | None = None
    used_llm = False
    if llm_client is not None and llm_client.is_configured:
        payload = _build_llm_user_payload(message, memory, ctx_norm)
        timeout_sec = max(1.0, min(float(llm_client.timeout_sec or 15), deadline - time.monotonic()))
        try:
            raw = await generate_json(
                MAIN_PLAN_SYSTEM_PROMPT,
                payload,
                client=llm_client,
                timeout_sec=timeout_sec,
                max_tokens=1536,
                purpose="main_plan",
            )
        except Exception:
            raw = None

        if isinstance(raw, dict):
            raw_action = str(raw.get("action") or "").strip().lower()
            if raw_action == "direct":
                d_intent = str(raw.get("direct_intent") or "chitchat").strip().lower()
                if d_intent not in ("chitchat", "concept", "boundary"):
                    d_intent = "chitchat"
                # Guardrail: don't let LLM misclassify clear data queries as chitchat/concept
                if d_intent == "chitchat" and not fast_chitchat and _DATA_CUE_RE.search(message):
                    raw_action = ""
                elif d_intent == "concept" and fast_concept is None:
                    raw_action = ""
                if raw_action == "direct":
                    chosen = {
                        "action": "direct",
                        "direct_intent": d_intent,
                        "direct_reply": str(raw.get("direct_reply") or "").strip(),
                        "concept_topic": fast_concept,
                        "follow_ups": [
                            str(x).strip()
                            for x in (raw.get("follow_ups") or [])
                            if isinstance(x, str) and x.strip()
                        ][:3],
                        "clarify": None,
                        "tasks": [],
                        "active_state": dict(memory.get("active_state") or {}),
                    }
                    used_llm = True

            elif raw_action == "clarify":
                raw_clarify = raw.get("clarify")
                if isinstance(raw_clarify, dict) and str(raw_clarify.get("question") or "").strip():
                    opts = []
                    for opt in raw_clarify.get("options") or []:
                        if isinstance(opt, dict) and opt.get("id") and opt.get("label"):
                            opts.append(
                                {
                                    "id": str(opt["id"]),
                                    "label": str(opt["label"]),
                                    "hint": str(opt.get("hint") or ""),
                                }
                            )
                    chosen = {
                        "action": "clarify",
                        "direct_intent": "",
                        "direct_reply": "",
                        "concept_topic": None,
                        "follow_ups": [],
                        "clarify": {
                            "reason_key": str(raw_clarify.get("reason_key") or "llm_clarify"),
                            "question": str(raw_clarify["question"]).strip(),
                            "reason": str(raw_clarify.get("reason") or "需要进一步明确查询条件").strip(),
                            "slot": str(raw_clarify.get("slot") or "metric").strip(),
                            "options": opts[:5],
                            "allow_free_text": True,
                        },
                        "tasks": [],
                        "active_state": _merge_active_state(raw.get("active_state"), fb.get("active_state") or {}),
                    }
                    used_llm = True
                elif fb.get("action") == "clarify":
                    chosen = fb

            elif raw_action == "execute":
                raw_tasks = raw.get("tasks")
                if isinstance(raw_tasks, list) and raw_tasks:
                    try:
                        validated = validate_dag(
                            raw_tasks,
                            evidence_index=evidence_index,
                            remaining=deadline - time.monotonic(),
                            max_tasks=max_tasks,
                        )
                        chosen = {
                            "action": "execute",
                            "direct_intent": "",
                            "direct_reply": "",
                            "concept_topic": None,
                            "follow_ups": [],
                            "clarify": None,
                            "tasks": validated,
                            "active_state": _merge_active_state(raw.get("active_state"), fb.get("active_state") or {}),
                        }
                        used_llm = True
                    except ValueError:
                        # Fall back cleanly to deterministic planner if LLM emitted invalid DAG
                        chosen = None

    used_fallback = False
    if chosen is None:
        chosen = dict(fb)
        used_fallback = bool(chosen.get("action") == "execute")
        if chosen.get("action") == "execute":
            try:
                chosen["tasks"] = validate_dag(
                    chosen.get("tasks") or [],
                    evidence_index=evidence_index,
                    remaining=deadline - time.monotonic(),
                    max_tasks=max_tasks,
                )
            except ValueError as exc:
                step = emit_step(
                    "main_plan",
                    "failed",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    title="意图理解与任务规划",
                    detail=str(exc),
                    tags=["DAG 校验失败"],
                )
                return {
                    "action": "direct",
                    "direct_intent": "boundary",
                    "direct_reply": str(exc),
                    "concept_topic": None,
                    "follow_ups": ["上海市总共有多少根充电桩？", "18点全市充电负荷是多少？"],
                    "clarify": None,
                    "tasks": [],
                    "active_state": dict(memory.get("active_state") or {}),
                    "used_fallback_planner": True,
                    "steps": upsert_step(state.get("steps"), step),
                }

    action = str(chosen.get("action") or "direct")
    tasks = list(chosen.get("tasks") or [])
    model_label = "DeepSeek" if llm_client and "deepseek" in (llm_client.model or "").lower() else "模型"

    tags: list[str] = []
    if action == "direct":
        d_intent = str(chosen.get("direct_intent") or "chitchat")
        tags.append({"chitchat": "闲聊直答", "concept": "概念口径", "boundary": "边界护栏"}.get(d_intent, "直答"))
        tags.append("0 查库")
        detail = f"判定为{tags[0]}（0 查库）"
    elif action == "clarify":
        tags.extend(["待澄清", f"槽位: {(chosen.get('clarify') or {}).get('slot', 'metric')}"])
        detail = f"检测到歧义：{(chosen.get('clarify') or {}).get('question', '')}"
    else:
        tags.append(f"{model_label} 规划" if used_llm else "规则规划")
        tags.append(f"{len(tasks)} 项子任务")
        if any(t.get("reuse_evidence_id") for t in tasks):
            tags.append("证据池复用")
        detail = f"已校验 {len(tasks)} 项子任务（角色/无环/预算通过）"

    step = emit_step(
        "main_plan",
        "ok",
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        title="意图理解与任务规划",
        detail=detail,
        tags=tags,
    )
    if action == "execute" and tasks:
        emit_plan(tasks)

    return {
        "action": action,
        "direct_intent": str(chosen.get("direct_intent") or ""),
        "direct_reply": str(chosen.get("direct_reply") or ""),
        "concept_topic": chosen.get("concept_topic"),
        "follow_ups": list(chosen.get("follow_ups") or []),
        "clarify": chosen.get("clarify"),
        "tasks": tasks,
        "active_state": dict(chosen.get("active_state") or {}),
        "used_fallback_planner": used_fallback,
        "steps": upsert_step(state.get("steps"), step),
    }


__all__ = ["MAIN_PLAN_SYSTEM_PROMPT", "main_plan_node"]
