"""Safe LangGraph stream writer helpers & NDJSON event builders (Owned by Role C)."""

from __future__ import annotations

from typing import Any

from langgraph.config import get_stream_writer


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
) -> dict[str, Any]:
    return {
        "type": "start",
        "request_id": request_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "parent_turn_id": parent_turn_id,
        "mode": mode,
    }


def build_step_event(
    stage: str,
    status: str,
    *,
    elapsed_ms: float = 0.0,
    detail: str = "",
) -> dict[str, Any]:
    return {
        "type": "step",
        "stage": stage,
        "status": status,
        "elapsed_ms": round(float(elapsed_ms), 2),
        "detail": detail,
    }


def build_plan_event(plan: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "plan",
        "plan": list(plan),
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
) -> dict[str, Any]:
    ev = build_step_event(stage, status, elapsed_ms=elapsed_ms, detail=detail)
    _safe_stream_write(ev)
    return {
        "stage": stage,
        "status": status,
        "elapsed_ms": round(float(elapsed_ms), 2),
        "detail": detail,
    }


def emit_plan(plan: list[dict[str, Any]]) -> dict[str, Any]:
    ev = build_plan_event(plan)
    _safe_stream_write(ev)
    return ev


def emit_trace(trace_step: dict[str, Any]) -> dict[str, Any]:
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
    out = [dict(s) for s in (steps or [])]
    stage = step.get("stage")
    for idx, existing in enumerate(out):
        if existing.get("stage") == stage:
            out[idx] = dict(step)
            return out
    out.append(dict(step))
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
    "emit_plan",
    "emit_step",
    "emit_trace",
    "upsert_step",
]
