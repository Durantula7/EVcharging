"""TurnState TypedDict definition for LangGraph supervisor (Owned by Role C)."""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict


class TurnState(TypedDict, total=False):
    """Serializable per-turn state persisted by `InMemorySaver` under `{session_id}:{turn_id}`."""

    session_id: str
    turn_id: str
    parent_turn_id: str | None
    request_id: str
    mode: Literal["auto", "strict"]
    parent_output_id: str | None
    parent_output: dict[str, Any]
    parent_snapshot: dict[str, Any]
    graph_version: str
    window_request: dict[str, Any]
    snapshot: dict[str, Any]
    outputs: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    evidence: dict[str, Any]
    findings: dict[str, Any]
    need_data: dict[str, Any]
    query_meta: dict[str, Any]
    query_task: dict[str, Any]
    task_result: dict[str, Any]
    message: str
    context: dict[str, Any]
    inherited: dict[str, Any]
    expired_notice: bool
    fallback_notice: str
    slots: dict[str, Any]
    candidates: dict[str, Any]
    restore_clarify: dict[str, Any]
    clarify_count: int
    route: str
    query_specs: list[dict[str, Any]]
    compiled_query: dict[str, Any]
    lookup_params: dict[str, Any]
    realtime_params: dict[str, Any]
    forecast_params: dict[str, Any]
    playbook: str | None
    plan: list[dict[str, Any]]
    trace: Annotated[list[dict[str, Any]], operator.add]
    results: list[dict[str, Any]]
    facts: dict[str, Any]
    table: dict[str, Any]
    chart_spec: dict[str, Any]
    checks: list[dict[str, Any]]
    retry: int
    should_retry: bool
    status: str
    clarify: dict[str, Any] | None
    strategy: str
    answer: str
    link: dict[str, Any] | None
    sql: str | None
    follow_up_questions: list[str]
    sources: list[dict[str, Any]]
    semantic: dict[str, Any] | None
    steps: list[dict[str, Any]]
    data: dict[str, Any]
    error: dict[str, Any] | None
    meta_status: str
    meta_mode: str
    data_time: str | None
    stale: bool
    placeholder: bool
    boundary_reason: str
    boundary_hints: list[str]
    intent: str
    supervisor_route: str
    supervisor_source: str
    supervisor_reason: str
    supervisor_reply: str
    supervisor_follow_ups: list[str]
    inherit_context: bool
    recent_turns: list[dict[str, Any]]
    concept_topic: str | None


__all__ = ["TurnState"]
