"""Clarification interrupts. SQLite is authoritative when a later request resumes the turn."""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from app.agents.graph.state import TurnState

MAX_CLARIFY_ROUNDS = 2


def resume_clarification(pause: dict[str, Any], choice_id: str | None, text: str) -> dict[str, Any]:
    """Pass the user's words and the unanswered goal back to the main model."""
    clarify = pause["clarify"]
    options = {o["id"]: o["label"] for o in clarify.get("options", [])}
    return {
        "original_message": pause["original_message"],
        "slot": clarify.get("slot"),
        "question": clarify.get("question"),
        "choice_id": choice_id if choice_id in options or choice_id == "default" else None,
        "choice_label": options.get(choice_id),
        "text": text,
        "active_state": pause.get("active_state") or {},
        "previous": pause.get("clarification"),
    }


def _replies(state: TurnState) -> list[dict[str, Any]]:
    pending = state.get("clarification")
    replies = []
    while pending and len(replies) < MAX_CLARIFY_ROUNDS:
        replies.append(pending)
        pending = pending.get("previous")
    return replies[::-1]


def clarification_query_message(state: TurnState) -> str:
    """Give the query validator the original constraints and every confirmed supplement."""
    pending = state.get("clarification") or {}
    original = str(pending.get("original_message") or state.get("message") or "")
    for item in _replies(state):
        reply = (item.get("choice_label") or item.get("text") or "").strip()
        if reply:
            original += f"（补充：{reply}）"
    return original


def fallback_clarification_message(state: TurnState) -> str:
    """Offline only. Fill pending fields without replacing the original analysis goal."""
    pending = state.get("clarification") or {}
    original = str(pending.get("original_message") or state.get("message") or "")
    for item in _replies(state):
        original = _fill_field(original, item)
    return original


def _fill_field(original: str, pending: dict[str, Any]) -> str:
    choice, slot = pending.get("choice_id"), pending.get("slot")
    reply = (pending.get("choice_label") or pending.get("text") or "").strip()
    if slot == "metric":
        if choice == "avg_charge_load_kw" or reply in {"日均", "平均", "日均负荷", "日均充电负荷"} or (
            (choice == "default" or reply == "按默认继续") and "负荷" in original
        ):
            reply = "日均充电负荷"
        elif choice == "slot_73":
            reply = "18点的充电负荷"
        elif choice == "curve":
            reply = "全天96时段充电负荷曲线"
        if "负荷" in reply and "负荷" in original:
            return original.replace("充电负荷", "负荷").replace("负荷", reply, 1)
    elif slot == "district":
        for placeholder in ("该区", "这个区", "哪个区"):
            if placeholder in original:
                return original.replace(placeholder, reply)
        return f"{reply} {original}"
    elif slot == "street":
        for placeholder in ("该街道", "这个街道", "哪条街道", "该网格", "这个网格"):
            if placeholder in original:
                return original.replace(placeholder, reply)
        return f"{reply} {original}"
    return f"{original}（补充：{reply}）"


async def clarify_gate_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    """Interrupt only before execution. Never invent missing conditions after the cap."""
    if state.get("action") != "clarify":
        return {}
    clarify = state.get("clarify") or {}
    if state.get("outputs") or int(state.get("clarify_count", 0)) >= MAX_CLARIFY_ROUNDS or not clarify:
        return {
            "action": "direct",
            "direct_reply": clarify.get("question") or "还缺少查询条件，请补充后再试。",
            "clarify": None,
        }
    interrupt({
        "question": str(clarify.get("question") or "还需要确认哪项条件？"),
        "reason": str(clarify.get("reason") or "还缺少查询条件"),
        "slot": str(clarify.get("slot") or "condition"),
        "options": list(clarify.get("options") or []),
        "allow_free_text": bool(clarify.get("allow_free_text", True)),
    })
    return {}


def route_after_clarify(state: TurnState) -> str:
    return "dispatch" if state.get("action") == "execute" else "present_direct"


__all__ = [
    "MAX_CLARIFY_ROUNDS", "clarify_gate_node", "fallback_clarification_message",
    "clarification_query_message", "resume_clarification", "route_after_clarify",
]
