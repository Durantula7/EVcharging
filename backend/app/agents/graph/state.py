"""Slim unified TurnState TypedDict for the single-pipeline Main Agent graph."""

from __future__ import annotations

from typing import Any, Literal, TypedDict


class TurnState(TypedDict, total=False):
    """Unified Main Agent state (~28 clean fields, zero SQL/table-schema state)."""

    session_id: str
    turn_id: str
    request_id: str
    message: str
    context: dict[str, Any]
    memory: dict[str, Any]
    action: Literal["direct", "clarify", "execute"]
    direct_intent: str
    direct_reply: str
    concept_topic: str | None
    follow_ups: list[str]
    active_state: dict[str, Any]
    clarify: dict[str, Any] | None
    clarify_count: int
    restore_resume: dict[str, Any] | None
    mode: str
    clarification: dict[str, Any] | None
    tasks: list[dict[str, Any]]
    batch: list[dict[str, Any]]
    batch_id: int
    decisions: int
    observations: list[dict[str, Any]]
    return_direct: bool
    reply_refs: list[str]
    limit_reason: str
    model_error: str
    evidence_map: dict[str, Any]
    evidence_records: list[dict[str, Any]]
    findings: dict[str, Any]
    outputs: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    trace: list[dict[str, Any]]
    data: dict[str, Any]
    meta_status: str
    meta_mode: str
    data_time: str | None
    stale: bool
    placeholder: bool
    error: dict[str, Any] | None
    used_fallback_planner: bool


__all__ = ["TurnState"]
