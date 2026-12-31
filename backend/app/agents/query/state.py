"""Stateless input/state/evidence contracts for the unified Query Sub-Agent.

Completely decoupled from the Main Agent's multi-turn TurnState: the Query Sub-Agent
receives a single self-contained QueryTaskInput and returns a standardized EvidenceRecord.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

SourceHint = Literal["auto", "mysql", "hive", "hbase", "realtime", "forecast"]
QueryStrategy = Literal["tool_lookup", "semantic", "model_sql", "fallback"]


class QueryTaskInput(TypedDict, total=False):
    """Self-contained query sub-task dispatched by the Main Agent."""

    task_id: str
    action: str
    business: bool
    required_source: str | None
    preferred_source: str | None
    exclude_sources: list[str]
    requirements: list[dict[str, str]]
    checks: list[dict[str, str]]
    batch_id: int
    question: str
    original_question: str
    query_spec: dict[str, Any] | None
    sibling_districts: list[str]
    input_refs: list[str]
    source_hint: SourceHint | str | None
    inherited_source: str | None
    inherited_date_range: list[str] | None
    window_ref: dict[str, Any] | None
    extra_params: dict[str, Any]
    goal: str
    step: int
    attempt: int
    summary: str


class EvidenceRecord(TypedDict, total=False):
    """Standardized evidence record written to the backend evidence pool."""

    evidence_id: str
    task_id: str
    question: str
    expected_source: str
    required_source: str | None
    actual_source: str
    engine: str | None
    mode: str
    strategy: str
    certified: bool
    scope: dict[str, Any]
    window: dict[str, Any]
    coverage: dict[str, Any]
    unit: str
    metric: str
    sql: str | None
    status: str
    error: str
    limitations: list[str]
    rows: list[dict[str, Any]]
    data_time: str | None
    semantic: dict[str, Any]
    trace: dict[str, Any]
    traces: list[dict[str, Any]]
    method: str
    error_code: str
    error_kind: str
    pair_id: str | None
    route: dict[str, Any] | None


class QueryState(TypedDict, total=False):
    """Local state of one authorized read."""

    task: QueryTaskInput
    turn_id: str
    strategy: str
    tool_name: str
    params: dict[str, Any]
    sql: str | None
    display_sql: str | None
    rows: list[dict[str, Any]]
    repair_attempts: int
    error: str
    error_code: str
    error_kind: str
    semantic_summary: dict[str, Any]
    evidence: EvidenceRecord | dict[str, Any]
    trace: list[dict[str, Any]]

    # Internal execution metadata scoped strictly to one subgraph invocation
    goal: str
    slots: dict[str, Any]
    scope: dict[str, Any]
    window: dict[str, Any]
    metric: str
    unit: str
    expected_source: str
    actual_source: str
    certified: bool
    raw_sql: str | None
    sql_bindings: dict[str, Any]
    candidate_tables: list[str]
    tool_result: dict[str, Any]
    out_of_range: bool
    route_decision: dict[str, Any]


__all__ = [
    "EvidenceRecord",
    "QueryState",
    "QueryStrategy",
    "QueryTaskInput",
    "SourceHint",
]
