"""Safe LangGraph stream writer helpers & NDJSON event builders (Owned by Role C)."""

from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from langgraph.config import get_stream_writer

task_ref: ContextVar[dict[str, Any]] = ContextVar("chat_task", default={})


def _safe_stream_write(payload: dict[str, Any]) -> None:
    """Emit a custom stream event if running inside LangGraph streaming context; no-op otherwise."""
    try:
        writer = get_stream_writer()
    except Exception:
        return
    if writer is None:
        return
    try:
        writer(payload)
    except Exception:
        pass


def build_start_event(
    *,
    request_id: str,
    session_id: str,
    turn_id: str,
    parent_turn_id: str | None,
    mode: str,
    parent_output_id: str | None = None,
) -> dict[str, Any]:
    return {
        "type": "start",
        "request_id": request_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "parent_turn_id": parent_turn_id,
        "parent_output_id": parent_output_id,
        "mode": mode,
    }


def _normalize_tags(tags: list[str] | None) -> list[str]:
    if not tags:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        val = str(raw or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def build_step_event(
    stage: str,
    status: str,
    *,
    elapsed_ms: float = 0.0,
    detail: str = "",
    title: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "step",
        "stage": stage,
        "status": status,
        "elapsed_ms": round(float(elapsed_ms), 2),
        "detail": detail,
        "title": title,
        "tags": _normalize_tags(tags),
    }


def build_plan_event(plan: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "plan",
        "plan": deepcopy(plan),
    }


def build_trace_event(trace_step: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "trace",
        "step": dict(trace_step),
        "trace": dict(trace_step),
    }


def build_partial_event(
    *,
    table: dict[str, Any] | None = None,
    chart_spec: dict[str, Any] | None = None,
    answer: str | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {"type": "partial"}
    if table is not None:
        ev["table"] = table
    if chart_spec is not None:
        ev["chart_spec"] = chart_spec
    if answer is not None:
        ev["answer"] = answer
    return ev


def build_final_event(meta: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "final",
        "meta": meta,
        "data": data,
    }


def build_error_event(
    *,
    code: str,
    message: str,
    request_id: str,
    retryable: bool = False,
) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {
            "code": code,
            "message": message,
            "request_id": request_id,
            "retryable": retryable,
        },
    }


def emit_step(
    stage: str,
    status: str,
    *,
    elapsed_ms: float = 0.0,
    detail: str = "",
    title: str = "",
    tags: list[str] | None = None,
    task_id: str | None = None,
    role: str = "main",
    attempt: int = 1,
) -> dict[str, Any]:
    clean_tags = _normalize_tags(tags)
    ev = build_step_event(
        stage,
        status,
        elapsed_ms=elapsed_ms,
        detail=detail,
        title=title,
        tags=clean_tags,
    )
    ev.update(task_id=task_id, role=role, attempt=attempt)
    ev.update(task_ref.get())
    _safe_stream_write(ev)
    return {k: v for k, v in ev.items() if k != "type"}


def emit_output(output: dict[str, Any]) -> None:
    _safe_stream_write({"type": "partial", "output": output})


def emit_plan(plan: list[dict[str, Any]]) -> dict[str, Any]:
    if task_ref.get():
        for item in plan:
            item.update(task_ref.get())
            item["status"] = "pending"
    ev = build_plan_event(plan)
    _safe_stream_write(ev)
    return ev


def emit_trace(trace_step: dict[str, Any]) -> dict[str, Any]:
    for k, v in task_ref.get().items():
        trace_step.setdefault(k, v)
    ev = build_trace_event(trace_step)
    _safe_stream_write(ev)
    return ev


def emit_partial(
    *,
    table: dict[str, Any] | None = None,
    chart_spec: dict[str, Any] | None = None,
    answer: str | None = None,
) -> dict[str, Any]:
    ev = build_partial_event(table=table, chart_spec=chart_spec, answer=answer)
    _safe_stream_write(ev)
    return ev


def upsert_step(steps: list[dict[str, Any]] | None, step: dict[str, Any]) -> list[dict[str, Any]]:
    out = [
        {**s, "tags": list(s["tags"])} if isinstance(s.get("tags"), list) else dict(s)
        for s in (steps or [])
    ]
    new_step = (
        {**step, "tags": list(step["tags"])}
        if isinstance(step.get("tags"), list)
        else dict(step)
    )
    stage = new_step.get("stage")
    for idx, existing in enumerate(out):
        if (existing.get("stage") == stage and existing.get("task_id") == step.get("task_id")
                and existing.get("attempt", 1) == step.get("attempt", 1)):
            out[idx] = new_step
            return out
    out.append(new_step)
    return out


__all__ = [
    "build_error_event",
    "build_final_event",
    "build_partial_event",
    "build_plan_event",
    "build_start_event",
    "build_step_event",
    "build_trace_event",
    "emit_partial",
    "emit_output",
    "emit_plan",
    "emit_step",
    "emit_trace",
    "upsert_step",
]
