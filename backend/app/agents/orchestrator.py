"""Main Agent orchestrator for multi-turn `/api/v1/chat/turn` (Owned by Role C, v1.2 §8.2 & §10.6)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import app.agents.hive.mysql_ro as _mysql_ro_preload  # noqa: F401
from app.agents.graph.builder import build_chat_graph
from app.agents.graph.events import (
    build_error_event,
    build_final_event,
    build_start_event,
    build_step_event,
    upsert_step,
)
from app.agents.graph.memory import SessionMemoryIndex, lineage, make_thread_id
from app.agents.llm import LLMClient, probe_json_mode
from app.agents.semantic.dimensions import StreetCache, get_default_street_cache
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.tools import BaseAgentTool, build_default_tool_registry
from app.data_sources.ports import DataSourcePorts
from app.schemas.chat import (
    ChatChartType,
    ChatLink,
    ChatTurnContext,
    ChatTurnData,
    ChatTurnRequest,
    ChatTurnResponse,
    ClarifyPayload,
    PlanStep,
    SourceItem,
    TraceStep,
)
from app.schemas.common import Meta, new_request_id


class ChatTurnError(RuntimeError):
    """Structured error raised by `handle_turn` on terminal `error` stream events."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        request_id: str,
        status_code: int = 500,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.request_id = request_id
        self.status_code = status_code
        self.retryable = retryable


def _context_to_dict(ctx: ChatTurnContext | dict[str, Any] | None) -> dict[str, Any]:
    if ctx is None:
        return {}
    if isinstance(ctx, ChatTurnContext):
        return ctx.model_dump(exclude_none=True)
    if isinstance(ctx, dict):
        return dict(ctx)
    return {}


def _is_interrupted_snapshot(snapshot: Any) -> bool:
    if snapshot is None:
        return False
    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        if getattr(task, "interrupts", None):
            return True
    next_nodes = getattr(snapshot, "next", None) or ()
    return bool(next_nodes) and "clarify_gate" in next_nodes


def _extract_interrupt_payload(interrupt_tuple: Any) -> dict[str, Any]:
    if isinstance(interrupt_tuple, (list, tuple)) and interrupt_tuple:
        first = interrupt_tuple[0]
        val = getattr(first, "value", first)
        if isinstance(val, dict):
            return dict(val)
    if isinstance(interrupt_tuple, dict):
        return dict(interrupt_tuple)
    return {
        "question": "请进一步明确您的查询意图：",
        "reason": "当前问题存在歧义",
        "slot": "metric",
        "options": [],
        "allow_free_text": True,
    }


def _build_meta_from_state(
    state: dict[str, Any],
    *,
    request_id: str,
) -> dict[str, Any]:
    sources = state.get("sources") or []
    if sources and isinstance(sources[0], dict) and sources[0].get("name"):
        source_label = ", ".join(str(s["name"]) for s in sources[:3] if isinstance(s, dict) and s.get("name"))
    else:
        source_label = "cpw_app"

    meta_status = state.get("meta_status") or "ok"
    if meta_status not in ("ok", "partial", "unavailable", "stale"):
        meta_status = "ok"

    meta_mode = state.get("meta_mode") or "real"
    if meta_mode not in ("real", "replay", "mock", "placeholder"):
        meta_mode = "real"

    meta = Meta(
        request_id=request_id,
        status=meta_status,  # type: ignore[arg-type]
        source=source_label or "cpw_app",
        mode=meta_mode,  # type: ignore[arg-type]
        data_time=state.get("data_time"),
        stale=bool(state.get("stale", False)),
        placeholder=bool(state.get("placeholder", False)),
    )
    return meta.model_dump()


class AgentOrchestrator:
    """Main Agent coordinating multi-turn context, `plan`, `trace`, and the 4 restricted sub-agents."""

    def __init__(
        self,
        ports: DataSourcePorts | None = None,
        tools: dict[str, BaseAgentTool] | None = None,
        *,
        llm_client: LLMClient | None = None,
        settings: AgentSettings | None = None,
        street_cache: StreetCache | None = None,
    ) -> None:
        self.ports = ports
        self.tools = tools or build_default_tool_registry(ports=ports)
        self.settings = settings or get_agent_settings()
        self.llm_client = llm_client or LLMClient.from_settings(self.settings)
        self.street_cache = street_cache or get_default_street_cache()

        self.checkpointer = InMemorySaver()
        self.memory_index = SessionMemoryIndex()
        self.graph = build_chat_graph(checkpointer=self.checkpointer)
        self._probed = False
        self._probe_lock = asyncio.Lock()

    async def ensure_llm_probed(self) -> None:
        if self._probed:
            return
        async with self._probe_lock:
            if not self._probed:
                try:
                    await probe_json_mode(self.llm_client)
                except Exception:
                    pass
                self._probed = True

    async def stream_turn(
        self,
        request: ChatTurnRequest,
        request_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a single QA turn via LangGraph and yield NDJSON stream events.

        Guarantees **exactly one** terminal event (`final` or `error`) per stream.
        """
        rid = request_id or new_request_id()
        timeout_sec = max(0.05, float(self.settings.chat_turn_timeout_sec))

        try:
            async with asyncio.timeout(timeout_sec):
                await self.ensure_llm_probed()

                ctx_dict = _context_to_dict(request.context)
                mode = request.mode or self.settings.chat_default_mode
                is_resuming = False
                turn_id = f"t-{uuid.uuid4().hex[:12]}"
                inherited: dict[str, Any] = {}
                expired_notice = False

                if request.resume is not None:
                    resume_tid = make_thread_id(request.session_id, request.resume.turn_id)
                    resume_cfg = {"configurable": {"thread_id": resume_tid}}
                    try:
                        snap = await self.graph.aget_state(resume_cfg)
                    except Exception:
                        snap = None

                    if _is_interrupted_snapshot(snap):
                        is_resuming = True
                        turn_id = request.resume.turn_id
                    else:
                        # Lost or expired clarify checkpoint -> clean fallback to a fresh turn
                        expired_notice = True
                        inherited, _ = await lineage(
                            self.graph,
                            request.session_id,
                            request.parent_turn_id,
                        )
                else:
                    inherited, expired_notice = await lineage(
                        self.graph,
                        request.session_id,
                        request.parent_turn_id,
                    )

                yield build_start_event(
                    request_id=rid,
                    session_id=request.session_id,
                    turn_id=turn_id,
                    parent_turn_id=request.parent_turn_id,
                    mode=mode,
                )

                thread_id = make_thread_id(request.session_id, turn_id)
                run_cfg: dict[str, Any] = {
                    "configurable": {
                        "thread_id": thread_id,
                        "ports": self.ports,
                        "tools": self.tools,
                        "llm_client": self.llm_client,
                        "street_cache": self.street_cache,
                    }
                }

                if is_resuming and request.resume is not None:
                    graph_input: Any = Command(
                        resume={
                            "choice_id": request.resume.choice_id,
                            "text": request.resume.text or request.message,
                        }
                    )
                else:
                    graph_input = {
                        "session_id": request.session_id,
                        "turn_id": turn_id,
                        "parent_turn_id": request.parent_turn_id,
                        "request_id": rid,
                        "mode": mode,
                        "message": request.message,
                        "context": ctx_dict,
                        "inherited": inherited,
                        "expired_notice": expired_notice,
                        "clarify_count": 0,
                        "retry": 0,
                        "trace": [],
                        "steps": [],
                    }

                interrupted_payload: dict[str, Any] | None = None
                accumulated_steps: list[dict[str, Any]] = []

                async for stream_kind, payload in self.graph.astream(
                    graph_input,
                    config=run_cfg,
                    stream_mode=["custom", "updates"],
                ):
                    if stream_kind == "custom" and isinstance(payload, dict):
                        if payload.get("type") == "step":
                            accumulated_steps = upsert_step(
                                accumulated_steps,
                                {
                                    "stage": payload.get("stage"),
                                    "status": payload.get("status"),
                                    "elapsed_ms": payload.get("elapsed_ms", 0.0),
                                    "detail": payload.get("detail", ""),
                                },
                            )
                        yield payload
                    elif stream_kind == "updates" and isinstance(payload, dict):
                        if "__interrupt__" in payload:
                            interrupted_payload = _extract_interrupt_payload(payload["__interrupt__"])

                if interrupted_payload is not None:
                    self.memory_index.register_turn(request.session_id, turn_id, self.checkpointer)
                    clarify_obj = ClarifyPayload.model_validate(interrupted_payload)
                    clarify_step = build_step_event(
                        "clarify_gate",
                        "running",
                        elapsed_ms=0.0,
                        detail=clarify_obj.question,
                    )
                    yield clarify_step
                    accumulated_steps = upsert_step(
                        accumulated_steps,
                        {
                            "stage": "clarify_gate",
                            "status": "running",
                            "elapsed_ms": 0.0,
                            "detail": clarify_obj.question,
                        },
                    )
                    turn_data = ChatTurnData(
                        session_id=request.session_id,
                        turn_id=turn_id,
                        intent="clarify",
                        answer=clarify_obj.question,
                        chart_type="none",
                        chart=None,
                        sources=[],
                        plan=[],
                        trace=[],
                        link=None,
                        sql=None,
                        follow_up_questions=[],
                        parent_turn_id=request.parent_turn_id,
                        mode=mode,  # type: ignore[arg-type]
                        status="clarify",
                        clarify=clarify_obj,
                        steps=accumulated_steps,  # type: ignore[arg-type]
                    )
                    meta = Meta(
                        request_id=rid,
                        status="ok",
                        source="cpw_app",
                        mode="real",
                        data_time=ctx_dict.get("date"),
                        stale=False,
                        placeholder=False,
                    )
                    yield build_final_event(meta.model_dump(), turn_data.model_dump())
                    return

                # Normal completion: fetch final state from checkpointer
                final_snapshot = await self.graph.aget_state(run_cfg)
                final_values = dict(getattr(final_snapshot, "values", {}) or {})
                self.memory_index.register_turn(request.session_id, turn_id, self.checkpointer)

                final_data = final_values.get("data")
                if not isinstance(final_data, dict):
                    final_data = ChatTurnData(
                        session_id=request.session_id,
                        turn_id=turn_id,
                        intent=str(final_values.get("intent") or "unknown"),
                        answer=str(final_values.get("answer") or "没有找到相关数据。"),
                        parent_turn_id=request.parent_turn_id,
                        mode=mode,  # type: ignore[arg-type]
                        status="answered",
                    ).model_dump()

                meta_dict = _build_meta_from_state(final_values, request_id=rid)
                yield build_final_event(meta_dict, final_data)

        except TimeoutError:
            yield build_error_event(
                code="QUERY_TIMEOUT",
                message="智能问数执行超时，请缩小查询范围后重试",
                request_id=rid,
                retryable=True,
            )
        except Exception:
            yield build_error_event(
                code="INTERNAL_ERROR",
                message="智能问数执行失败，请稍后重试",
                request_id=rid,
                retryable=True,
            )

    async def handle_turn(
        self,
        request: ChatTurnRequest,
        request_id: str | None = None,
    ) -> ChatTurnResponse:
        """Execute a single QA turn by consuming `stream_turn` (single unified code path)."""
        final_event: dict[str, Any] | None = None
        error_event: dict[str, Any] | None = None

        async for ev in self.stream_turn(request, request_id=request_id):
            ev_type = ev.get("type")
            if ev_type == "final":
                final_event = ev
            elif ev_type == "error":
                error_event = ev

        if error_event is not None:
            err = error_event.get("error") or {}
            code = str(err.get("code") or "INTERNAL_ERROR")
            status_code = 504 if code == "QUERY_TIMEOUT" else (503 if code == "DATA_SOURCE_UNAVAILABLE" else 500)
            raise ChatTurnError(
                code=code,
                message=str(err.get("message") or "智能问数执行失败"),
                request_id=str(err.get("request_id") or request_id or new_request_id()),
                status_code=status_code,
                retryable=bool(err.get("retryable", True)),
            )

        if final_event is None:
            rid = request_id or new_request_id()
            raise ChatTurnError(
                code="INTERNAL_ERROR",
                message="智能问数未返回有效结果",
                request_id=rid,
                status_code=500,
                retryable=True,
            )

        return ChatTurnResponse.model_validate(
            {
                "meta": final_event["meta"],
                "data": final_event["data"],
            }
        )


_DEFAULT_ORCHESTRATOR: AgentOrchestrator | None = None


def get_default_orchestrator() -> AgentOrchestrator:
    """Return process-wide lazy singleton `AgentOrchestrator`."""
    global _DEFAULT_ORCHESTRATOR
    if _DEFAULT_ORCHESTRATOR is None:
        _DEFAULT_ORCHESTRATOR = AgentOrchestrator()
    return _DEFAULT_ORCHESTRATOR


def reset_default_orchestrator() -> None:
    """Reset module-level singleton (intended for tests)."""
    global _DEFAULT_ORCHESTRATOR
    _DEFAULT_ORCHESTRATOR = None


__all__ = [
    "AgentOrchestrator",
    "ChatChartType",
    "ChatLink",
    "ChatTurnContext",
    "ChatTurnData",
    "ChatTurnError",
    "ChatTurnRequest",
    "ChatTurnResponse",
    "PlanStep",
    "SourceItem",
    "TraceStep",
    "get_default_orchestrator",
    "reset_default_orchestrator",
]
