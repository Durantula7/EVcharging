"""Stage 2: Idempotent clarify_gate using `langgraph.types.interrupt` with max-2 cap."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from app.agents.graph.events import emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.lexicon import extract_slots
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, get_default_street_cache, normalize_district

MAX_CLARIFY_ROUNDS = 2


def _build_clarify_payload(
    reason_key: str,
    slots: dict[str, Any],
    candidates: dict[str, Any],
) -> dict[str, Any]:
    scope = (
        slots.get("grid_id")
        or (f"{slots.get('district') or ''}{slots.get('street') or ''}" if slots.get("street") else slots.get("district"))
        or "全市"
    )
    if reason_key == "ambiguous_load":
        return {
            "question": f"您想查询{scope}哪一种“负荷”口径？",
            "reason": "“负荷”可对应日均负荷、晚高峰时段瞬时负荷或全天峰值负荷，请明确统计口径。",
            "slot": "metric",
            "options": [
                {"id": "avg_charge_load_kw", "label": "日均充电负荷 (kW)", "hint": "按日充电量 ÷ 24 折算日均负荷"},
                {"id": "slot_73", "label": "晚高峰 18:00 (slot 73) 负荷", "hint": "查询 18:00（slot 73）分时负荷"},
                {"id": "curve", "label": "全天 96 时段负荷曲线", "hint": "查询全天各 15 分钟时段变化曲线"},
            ],
            "allow_free_text": True,
        }

    if reason_key == "duplicate_street":
        cands = candidates.get("street_candidates") or ["浦东新区", "杨浦区"]
        return {
            "question": "检测到街道简称对应多个行政区，请选择所属行政区：",
            "reason": "同名或简称街道在不同行政区均有分布，需要指定行政区以精确检索。",
            "slot": "district",
            "options": [
                {"id": f"district:{d}", "label": d, "hint": f"限定在 {d} 内查询"}
                for d in cands[:5]
            ],
            "allow_free_text": True,
        }

    if reason_key == "missing_lookup_scope":
        if slots.get("missing_level") == "district":
            return {
                "question": "你指的是哪个行政区？",
                "reason": "原回答无法确定唯一行政区，请选择或输入区名。",
                "slot": "district",
                "options": [{"id": f"district:{d}", "label": d} for d in ("杨浦区", "浦东新区", "徐汇区")],
                "allow_free_text": True,
            }
        return {
            "question": "点查需要指定具体街道或网格编号，请选择示例或直接输入：",
            "reason": "HBase/点查按行政区+街道或网格ID定位，当前缺少具体范围。",
            "slot": "street",
            "options": [
                {"id": "sample_changhai", "label": "杨浦区长海路街道", "hint": "查看长海路街道 96 时段负荷曲线"},
                {"id": "sample_125_120", "label": "网格 125_120", "hint": "查看杨浦区长海路街道 125_120 网格快照"},
            ],
            "allow_free_text": True,
        }

    # compare_too_few
    existing = list(candidates.get("compare_districts") or [])
    if not existing and slots.get("district"):
        existing = [slots["district"]]
    suggestions = [d for d in ("浦东新区", "杨浦区", "徐汇区", "闵行区") if d not in existing][:3]
    return {
        "question": f"对比分析至少需要两个目标对象（当前已选：{'、'.join(existing) or '无'}），请再选择一个对比区：",
        "reason": "多对象对比至少需要 2 个行政区。",
        "slot": "compare_districts",
        "options": [
            {"id": f"compare:{d}", "label": d, "hint": f"与 {existing[0] if existing else '目标区'} 对比 {d}"}
            for d in suggestions
        ],
        "allow_free_text": True,
    }


def _apply_defaults(
    slots: dict[str, Any],
    candidates: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    new_slots = dict(slots)
    new_cands = dict(candidates)
    if new_cands.get("ambiguous_load"):
        new_slots["metric"] = "avg_charge_load_kw"
        new_slots["metric_ambiguous"] = False
        new_cands["ambiguous_load"] = False
    if new_cands.get("duplicate_street"):
        cands = new_cands.get("street_candidates") or []
        if cands:
            new_slots["district"] = cands[0]
        new_cands["duplicate_street"] = False
    if new_cands.get("missing_lookup_scope"):
        if not new_slots.get("missing_level") and not new_slots.get("grid_id") and not new_slots.get("street"):
            new_slots["district"] = new_slots.get("district") or "杨浦区"
            new_slots["street"] = "长海路街道"
        new_cands["missing_lookup_scope"] = False
    if new_cands.get("compare_too_few"):
        cur = list(new_slots.get("compare_districts") or [])
        if not cur and new_slots.get("district"):
            cur.append(new_slots["district"])
        for d in ("浦东新区", "杨浦区", "徐汇区"):
            if d not in cur:
                cur.append(d)
            if len(cur) >= 2:
                break
        new_slots["compare_districts"] = cur
        new_cands["compare_too_few"] = False
    new_cands["blocking_reasons"] = []
    return new_slots, new_cands


def _apply_resume_answer(
    resume_val: Any,
    reason_key: str,
    slots: dict[str, Any],
    candidates: dict[str, Any],
    street_cache: Any,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Apply user's resume selection or free text; returns `(slots, candidates, resolved)`."""
    if isinstance(resume_val, dict):
        choice_id = str(resume_val.get("choice_id") or "").strip()
        text = str(resume_val.get("text") or "").strip()
    else:
        choice_id = ""
        text = str(resume_val or "").strip()

    if choice_id == "default" or text == "按默认继续":
        s_def, c_def = _apply_defaults(slots, candidates)
        return s_def, c_def, True

    new_slots = dict(slots)
    new_cands = dict(candidates)
    extracted = extract_slots(text, street_cache=street_cache) if text else None

    if reason_key == "ambiguous_load":
        if choice_id == "avg_charge_load_kw" or ("日均" in text or "平均" in text):
            new_slots["metric"] = "avg_charge_load_kw"
            new_slots["metric_ambiguous"] = False
            new_slots["slot"] = None
            new_cands["ambiguous_load"] = False
        elif choice_id == "slot_73" or (extracted and (extracted.slot is not None or extracted.time_explicit)):
            new_slots["metric"] = "charge_load_kw"
            if extracted and extracted.slot is not None:
                new_slots["slot"] = extracted.slot
            else:
                new_slots["slot"] = 73
            new_slots["time_explicit"] = True
            new_slots["metric_ambiguous"] = False
            new_cands["ambiguous_load"] = False
        elif choice_id == "curve" or any(k in text for k in ("曲线", "分时", "全天", "96")):
            new_slots["metric"] = "charge_load_kw"
            new_slots["slot"] = None
            new_slots["time_explicit"] = True
            new_slots["metric_ambiguous"] = False
            new_cands["ambiguous_load"] = False
        elif choice_id == "peak_load_kw" or ("峰值" in text or "最高" in text):
            new_slots["metric"] = "peak_load_kw"
            new_slots["metric_ambiguous"] = False
            new_cands["ambiguous_load"] = False
        elif extracted and extracted.metric and not extracted.metric_ambiguous:
            new_slots["metric"] = extracted.metric
            new_slots["metric_ambiguous"] = False
            new_cands["ambiguous_load"] = False
        else:
            return new_slots, new_cands, False

    elif reason_key == "duplicate_street":
        chosen_dist = None
        if choice_id.startswith("district:"):
            chosen_dist = normalize_district(choice_id.split(":", 1)[1])
        elif text:
            chosen_dist = normalize_district(text) or (extracted.district if extracted else None)
        if chosen_dist and chosen_dist in SHANGHAI_DISTRICTS:
            new_slots["district"] = chosen_dist
            matched_street, _ = street_cache.match_in_text(text or "", district_hint=chosen_dist)
            if matched_street:
                new_slots["street"] = matched_street
            new_slots["street_candidates"] = [chosen_dist]
            new_cands["duplicate_street"] = False
        else:
            return new_slots, new_cands, False

    elif reason_key == "missing_lookup_scope":
        if slots.get("missing_level") == "district":
            district = normalize_district(choice_id.removeprefix("district:")) or (extracted and extracted.district)
            if not district:
                return new_slots, new_cands, False
            new_slots.update(district=district, street=None, grid_id=None, compare_districts=[])
            new_cands["missing_lookup_scope"] = False
        elif choice_id == "sample_changhai":
            new_slots["district"] = "杨浦区"
            new_slots["street"] = "长海路街道"
            new_cands["missing_lookup_scope"] = False
        elif choice_id == "sample_125_120":
            new_slots["grid_id"] = "125_120"
            new_cands["missing_lookup_scope"] = False
        elif extracted and (extracted.grid_id or extracted.street):
            if extracted.grid_id:
                new_slots["grid_id"] = extracted.grid_id
            if extracted.street:
                new_slots["street"] = extracted.street
            if extracted.district:
                new_slots["district"] = extracted.district
            new_cands["missing_lookup_scope"] = False
        else:
            return new_slots, new_cands, False

        if not new_cands["missing_lookup_scope"]:
            new_slots.pop("missing_level", None)

    elif reason_key == "compare_too_few":
        cur = list(new_slots.get("compare_districts") or [])
        if not cur and new_slots.get("district"):
            cur.append(new_slots["district"])
        if choice_id.startswith("compare:"):
            d = normalize_district(choice_id.split(":", 1)[1])
            if d and d not in cur:
                cur.append(d)
        elif extracted:
            for d in extracted.compare_districts or ([extracted.district] if extracted.district else []):
                if d and d not in cur:
                    cur.append(d)
        if len(cur) >= 2:
            new_slots["compare_districts"] = cur
            new_cands["compare_too_few"] = False
        else:
            new_slots["compare_districts"] = cur
            return new_slots, new_cands, False

    remaining = [
        k
        for k in ("ambiguous_load", "duplicate_street", "missing_lookup_scope", "compare_too_few")
        if new_cands.get(k)
    ]
    new_cands["blocking_reasons"] = remaining
    return new_slots, new_cands, len(remaining) == 0


async def clarify_gate_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    configurable = (config or {}).get("configurable") or {}
    street_cache = configurable.get("street_cache") or get_default_street_cache()

    slots = dict(state.get("slots") or {})
    candidates = dict(state.get("candidates") or {})
    clarify_count = int(state.get("clarify_count") or 0)
    if candidates.get("choose_output"):
        choices = state.get("parent_output", {}).get("choices", {})
        payload = {
            "question": "要继续查看哪一项结果？",
            "reason": "同期对比使用实测窗口，风险使用预测窗口。请确认追问目标。",
            "slot": "parent_output_id",
            "options": [{"id": k, "label": v} for k, v in choices.items()],
            "allow_free_text": True,
        }
        reply = interrupt(payload)
        value = reply.get("choice_id") or reply.get("text")
        chosen = next((key for key, title in choices.items() if value in (key, title)), None)
        request = dict(state["window_request"])
        if request.get("replace") and chosen in ("comparison", "risk", "current"):
            from app.agents.graph.planning import propose
            from app.agents.graph.nodes.understand import SupervisorDecision

            state_with_selection = {**state, "parent_output": {"output_id": chosen}}
            request = propose(state_with_selection, {**slots, "data_date": request["date"], "slot": None}, slots,
                              SupervisorDecision("semantic", True))
        elif not chosen or chosen not in (
            "comparison" if any(g in request.get("required", []) for g in ("compare", "common")) else "",
            "risk" if "risk" in request.get("required", []) else "",
        ):
            request["error"] = "所选结果与追问条件不一致，请选择对应分项并说明想查看的内容。"
        candidates["choose_output"] = False
        step = emit_step("clarify_gate", "ok" if chosen else "failed", title="确认追问目标",
                         detail=choices.get(chosen, "未选择有效分项"))
        return {"candidates": candidates, "parent_output_id": chosen, "window_request": request, "slots": slots,
                "steps": upsert_step(state.get("steps"), step)}
    blocking = [
        k
        for k in ("ambiguous_load", "duplicate_street", "missing_lookup_scope", "compare_too_few")
        if candidates.get(k)
    ]

    if not blocking:
        return {}

    if clarify_count >= MAX_CLARIFY_ROUNDS:
        def_slots, def_cands = _apply_defaults(slots, candidates)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        step_rec = emit_step(
            "clarify_gate",
            "ok",
            elapsed_ms=elapsed_ms,
            detail="已达最大澄清次数(2次)，按默认口径继续",
            title="歧义澄清确认",
            tags=["已达上限", "默认口径继续"],
        )
        return {
            "slots": def_slots,
            "candidates": def_cands,
            "clarify": None,
            "steps": upsert_step(state.get("steps"), step_rec),
        }

    reason_key = blocking[0]
    payload = _build_clarify_payload(reason_key, slots, candidates)

    # Idempotent pause via LangGraph interrupt(); re-runs from start of node on Command(resume=...)
    resume_val = interrupt(payload)

    new_count = clarify_count + 1
    upd_slots, upd_cands, resolved = _apply_resume_answer(
        resume_val, reason_key, slots, candidates, street_cache
    )
    if reason_key == "missing_lookup_scope" and resolved and state.get("window_request") and (
            state["window_request"].get("missing_scope") or slots.get("missing_level")):
        from app.agents.graph.planning import propose
        from app.agents.graph.nodes.understand import SupervisorDecision

        request = propose(state, upd_slots, upd_slots, SupervisorDecision("semantic", True))
        return {"window_request": request, "slots": upd_slots, "candidates": upd_cands,
                "clarify_count": new_count, "clarify": None}
    if not resolved and new_count >= MAX_CLARIFY_ROUNDS:
        upd_slots, upd_cands = _apply_defaults(upd_slots, upd_cands)
        resolved = True
        detail = f"第 {new_count} 次澄清仍未明确，已按默认口径继续"
        clarify_tags = [f"第 {new_count} 轮", "默认口径继续"]
    elif resolved:
        detail = f"澄清完成（第 {new_count} 轮）"
        clarify_tags = [f"第 {new_count} 轮", "已确认"]
    else:
        detail = f"第 {new_count} 次澄清仍存在歧义，继续追问"
        clarify_tags = [f"第 {new_count} 轮", "继续追问"]

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    step_rec = emit_step(
        "clarify_gate",
        "ok",
        elapsed_ms=elapsed_ms,
        detail=detail,
        title="歧义澄清确认",
        tags=clarify_tags,
    )
    return {
        "slots": upd_slots,
        "candidates": upd_cands,
        "clarify_count": new_count,
        "clarify": None if resolved else payload,
        "steps": upsert_step(state.get("steps"), step_rec),
    }


def route_after_clarify(state: TurnState) -> str:
    candidates = state.get("candidates") or {}
    blocking = [
        k
        for k in ("ambiguous_load", "duplicate_street", "missing_lookup_scope", "compare_too_few")
        if candidates.get(k)
    ]
    clarify_count = int(state.get("clarify_count") or 0)
    if blocking and clarify_count < MAX_CLARIFY_ROUNDS:
        return "clarify_gate"
    return "route"


__all__ = ["MAX_CLARIFY_ROUNDS", "clarify_gate_node", "route_after_clarify"]
