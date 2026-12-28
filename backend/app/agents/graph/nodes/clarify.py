"""Clarify gate node with LangGraph `interrupt()` (max 2 rounds) and SessionMemoryManager persistence."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from app.agents.graph.events import emit_plan, emit_step, upsert_step
from app.agents.graph.memory import SessionMemoryManager
from app.agents.graph.planning import fallback_plan, validate_dag
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX, extract_slots
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, get_default_street_cache, normalize_district

MAX_CLARIFY_ROUNDS = 2


def _resolve_clarified_message(
    resume_val: Any,
    clarify: dict[str, Any],
    original_message: str,
    active_state: dict[str, Any],
    street_cache: Any,
    *,
    force_default: bool = False,
) -> tuple[str | None, dict[str, Any]]:
    """Turn a user's clarify selection or free text into a clean, unambiguous message."""
    if isinstance(resume_val, dict):
        choice_id = str(resume_val.get("choice_id") or "").strip()
        text = str(resume_val.get("text") or "").strip()
    else:
        choice_id = ""
        text = str(resume_val or "").strip()

    reason_key = str(clarify.get("reason_key") or "")
    slot = str(clarify.get("slot") or "metric")
    use_default = force_default or choice_id == "default" or text == "按默认继续"

    base_scope_parts: list[str] = []
    if active_state.get("grid_id"):
        base_scope_parts.append(f"网格 {active_state['grid_id']}")
    elif active_state.get("street"):
        base_scope_parts.append(f"{active_state.get('district') or ''}{active_state['street']}")
    elif active_state.get("district"):
        base_scope_parts.append(str(active_state["district"]))
    scope_txt = "".join(base_scope_parts) or "全市"
    date_txt = str(active_state.get("data_date") or VALID_DATE_MAX)
    updated_state = dict(active_state)

    extracted = extract_slots(text, street_cache=street_cache) if text else None

    if slot == "metric" or reason_key == "ambiguous_load":
        if use_default or choice_id == "avg_charge_load_kw" or ("日均" in text or "平均" in text):
            updated_state["metric"] = "avg_charge_load_kw"
            return f"{date_txt} {scope_txt}的日均充电负荷是多少？", updated_state
        if choice_id == "slot_73" or (extracted and (extracted.slot is not None or extracted.time_explicit)):
            target_slot = extracted.slot if (extracted and extracted.slot is not None) else 73
            updated_state["metric"] = "charge_load_kw"
            updated_state["slot"] = target_slot
            return f"{date_txt} {scope_txt}第 {target_slot} 时段的充电负荷是多少？", updated_state
        if choice_id == "curve" or any(k in text for k in ("曲线", "分时", "全天", "96")):
            updated_state["metric"] = "charge_load_kw"
            return f"{date_txt} {scope_txt}全天 96 时段充电负荷曲线", updated_state
        if choice_id == "peak_load_kw" or ("峰值" in text or "最高" in text):
            updated_state["metric"] = "peak_load_kw"
            return f"{date_txt} {scope_txt}的峰值负荷是多少？", updated_state
        if extracted and extracted.metric and not extracted.metric_ambiguous:
            updated_state["metric"] = extracted.metric
            return f"{date_txt} {scope_txt} {text}".strip(), updated_state
        return None, updated_state

    if slot == "district" or reason_key in ("duplicate_street", "missing_district"):
        chosen_dist: str | None = None
        if use_default:
            opts = clarify.get("options") or []
            if opts and str(opts[0].get("id") or "").startswith("district:"):
                chosen_dist = str(opts[0]["id"]).split(":", 1)[1]
            else:
                chosen_dist = "浦东新区"
        elif choice_id.startswith("district:"):
            chosen_dist = normalize_district(choice_id.split(":", 1)[1])
        elif text:
            chosen_dist = normalize_district(text) or (extracted.district if extracted else None)
        if chosen_dist and chosen_dist in SHANGHAI_DISTRICTS:
            updated_state["district"] = chosen_dist
            if "该区" in original_message or "这个区" in original_message:
                rewritten = original_message.replace("该区", chosen_dist).replace("这个区", chosen_dist)
            else:
                rewritten = f"{chosen_dist}{original_message}"
            return rewritten, updated_state
        return None, updated_state

    if slot == "street" or reason_key == "missing_lookup_scope":
        if use_default or choice_id == "sample_changhai":
            updated_state.update(district="杨浦区", street="长海路街道")
            return f"看杨浦区长海路街道 {date_txt} 全天负荷曲线", updated_state
        if choice_id == "sample_125_120":
            updated_state["grid_id"] = "125_120"
            return "查询网格 125_120 最新快照", updated_state
        if extracted and (extracted.grid_id or extracted.street):
            if extracted.grid_id:
                updated_state["grid_id"] = extracted.grid_id
                return f"查询网格 {extracted.grid_id} 最新快照", updated_state
            dist = extracted.district or active_state.get("district") or ""
            updated_state["street"] = extracted.street
            if dist:
                updated_state["district"] = dist
            return f"看{dist}{extracted.street} {date_txt} 全天负荷曲线", updated_state
        return None, updated_state

    if slot == "compare_districts" or reason_key == "compare_too_few":
        cur_orig = extract_slots(original_message, street_cache=street_cache)
        districts = list(cur_orig.compare_districts or ([] if not cur_orig.district else [cur_orig.district]))
        if use_default:
            for d in ("浦东新区", "杨浦区", "徐汇区"):
                if d not in districts:
                    districts.append(d)
                if len(districts) >= 2:
                    break
        elif choice_id.startswith("compare:"):
            d = normalize_district(choice_id.split(":", 1)[1])
            if d and d not in districts:
                districts.append(d)
        elif extracted:
            for d in extracted.compare_districts or ([extracted.district] if extracted.district else []):
                if d and d not in districts:
                    districts.append(d)
        if len(districts) >= 2:
            return f"对比{districts[0]}和{districts[1]}的{original_message}", updated_state
        return None, updated_state

    # Generic LLM-provided clarification: combine user's answer with original question
    if text or choice_id:
        suffix = text or choice_id
        return f"{original_message}（补充：{suffix}）", updated_state
    if use_default:
        return original_message, updated_state
    return None, updated_state


def _get_memory_manager(configurable: dict[str, Any]) -> SessionMemoryManager:
    mgr = configurable.get("memory_manager")
    return mgr if isinstance(mgr, SessionMemoryManager) else SessionMemoryManager()


async def clarify_gate_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Pause with LangGraph `interrupt()` when `action == 'clarify'`, max 2 rounds, persisted in SQLite."""
    t0 = time.perf_counter()
    if state.get("action") != "clarify" or not state.get("clarify"):
        return {}

    configurable = (config or {}).get("configurable") or {}
    street_cache = configurable.get("street_cache") or get_default_street_cache()
    memory_manager = _get_memory_manager(configurable)
    settings = configurable.get("settings")
    max_tasks = int(getattr(settings, "chat_max_tasks", 6) or 6)
    deadline = float(configurable.get("deadline") or (time.monotonic() + 60.0))

    session_id = str(state.get("session_id") or "")
    turn_id = str(state.get("turn_id") or "")
    clarify = dict(state.get("clarify") or {})
    clarify_count = int(state.get("clarify_count") or 0)
    active_state = dict(state.get("active_state") or {})
    original_message = str(active_state.get("original_message") or state.get("message") or "")
    memory = dict(state.get("memory") or {})
    context = dict(state.get("context") or {})

    # Max 2 rounds cap -> force default resolution cleanly
    if clarify_count >= MAX_CLARIFY_ROUNDS:
        resolved_msg, upd_state = _resolve_clarified_message(
            {"choice_id": "default"},
            clarify,
            original_message,
            active_state,
            street_cache,
            force_default=True,
        )
        memory_manager.clear_pause(session_id)
        return _finalize_resolved_plan(
            state,
            resolved_msg or original_message,
            upd_state,
            memory,
            context,
            street_cache=street_cache,
            deadline=deadline,
            max_tasks=max_tasks,
            new_count=clarify_count,
            t0=t0,
            detail="已达最大澄清次数(2次)，按默认口径继续",
            tags=["已达上限", "默认口径继续"],
        )

    # Public ClarifyPayload sent to frontend
    public_payload = {
        "question": str(clarify.get("question") or "请进一步明确查询条件："),
        "reason": str(clarify.get("reason") or "当前问题存在歧义"),
        "slot": str(clarify.get("slot") or "metric"),
        "options": list(clarify.get("options") or []),
        "allow_free_text": bool(clarify.get("allow_free_text", True)),
    }

    restore_resume = state.get("restore_resume")
    if restore_resume is not None:
        # Restart recovery: apply the user's resume reply against the SQLite-saved pause state
        resume_val = restore_resume
    else:
        # Save pause snapshot in SQLite before pausing so restart recovery works cleanly
        if session_id:
            memory_manager.save_pause(
                session_id,
                {
                    "turn_id": turn_id,
                    "original_message": original_message,
                    "context": context,
                    "clarify": clarify,
                    "clarify_count": clarify_count,
                    "active_state": active_state,
                },
            )
        resume_val = interrupt(public_payload)

    new_count = clarify_count + 1
    resolved_msg, upd_state = _resolve_clarified_message(
        resume_val,
        clarify,
        original_message,
        active_state,
        street_cache,
        force_default=False,
    )

    if resolved_msg is None and new_count >= MAX_CLARIFY_ROUNDS:
        resolved_msg, upd_state = _resolve_clarified_message(
            {"choice_id": "default"},
            clarify,
            original_message,
            upd_state,
            street_cache,
            force_default=True,
        )
        memory_manager.clear_pause(session_id)
        return _finalize_resolved_plan(
            state,
            resolved_msg or original_message,
            upd_state,
            memory,
            context,
            street_cache=street_cache,
            deadline=deadline,
            max_tasks=max_tasks,
            new_count=new_count,
            t0=t0,
            detail=f"第 {new_count} 次澄清仍未明确，已按默认口径继续",
            tags=[f"第 {new_count} 轮", "默认口径继续"],
        )

    if resolved_msg is not None:
        memory_manager.clear_pause(session_id)
        return _finalize_resolved_plan(
            state,
            resolved_msg,
            upd_state,
            memory,
            context,
            street_cache=street_cache,
            deadline=deadline,
            max_tasks=max_tasks,
            new_count=new_count,
            t0=t0,
            detail=f"澄清完成（第 {new_count} 轮）",
            tags=[f"第 {new_count} 轮", "已确认"],
        )

    # Still ambiguous after round 1 -> loop for round 2
    step = emit_step(
        "clarify_gate",
        "ok",
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        title="歧义澄清确认",
        detail=f"第 {new_count} 次澄清仍存在歧义，继续追问",
        tags=[f"第 {new_count} 轮", "继续追问"],
    )
    return {
        "action": "clarify",
        "clarify": clarify,
        "clarify_count": new_count,
        "restore_resume": None,
        "active_state": upd_state,
        "steps": upsert_step(state.get("steps"), step),
    }


def _finalize_resolved_plan(
    state: TurnState,
    resolved_message: str,
    upd_state: dict[str, Any],
    memory: dict[str, Any],
    context: dict[str, Any],
    *,
    street_cache: Any,
    deadline: float,
    max_tasks: int,
    new_count: int,
    t0: float,
    detail: str,
    tags: list[str],
) -> dict[str, Any]:
    plan = fallback_plan(resolved_message, memory, context, street_cache=street_cache)
    steps = list(state.get("steps") or [])

    if plan.get("action") == "execute":
        try:
            tasks = validate_dag(
                plan.get("tasks") or [],
                evidence_index=memory.get("evidence_index"),
                remaining=deadline - time.monotonic(),
                max_tasks=max_tasks,
            )
            emit_plan(tasks)
            step = emit_step(
                "clarify_gate",
                "ok",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                title="歧义澄清确认",
                detail=detail,
                tags=tags,
            )
            return {
                "message": resolved_message,
                "action": "execute",
                "clarify": None,
                "clarify_count": new_count,
                "restore_resume": None,
                "tasks": tasks,
                "active_state": {**upd_state, **(plan.get("active_state") or {})},
                "steps": upsert_step(steps, step),
            }
        except ValueError as exc:
            plan = {
                "action": "direct",
                "direct_intent": "boundary",
                "direct_reply": str(exc),
                "follow_ups": [],
            }

    step = emit_step(
        "clarify_gate",
        "ok",
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        title="歧义澄清确认",
        detail=detail,
        tags=tags,
    )
    return {
        "message": resolved_message,
        "action": "direct",
        "direct_intent": str(plan.get("direct_intent") or "boundary"),
        "direct_reply": str(plan.get("direct_reply") or "未能解析澄清后的查询条件，请重新描述。"),
        "concept_topic": plan.get("concept_topic"),
        "follow_ups": list(plan.get("follow_ups") or []),
        "clarify": None,
        "clarify_count": new_count,
        "restore_resume": None,
        "tasks": [],
        "active_state": upd_state,
        "steps": upsert_step(steps, step),
    }


def route_after_clarify(state: TurnState) -> str:
    action = str(state.get("action") or "direct")
    if action == "clarify" and int(state.get("clarify_count") or 0) < MAX_CLARIFY_ROUNDS:
        return "clarify_gate"
    if action == "direct":
        return "present_direct"
    return "dispatch"


__all__ = ["MAX_CLARIFY_ROUNDS", "clarify_gate_node", "route_after_clarify"]
