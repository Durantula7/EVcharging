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


_NON_CONTEXT_INTENTS: frozenset[str] = frozenset({"chitchat", "chat", "concept", "boundary", "clarify"})


def _extract_slots_from_persisted_result(result: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized context slots from a persisted ChatTurnData dict (skipping non-data turns)."""
    if not isinstance(result, dict):
        return {}
    intent = str(result.get("intent") or "").lower()
    status = str(result.get("status") or "").lower()
    if intent in _NON_CONTEXT_INTENTS or status in ("boundary", "clarify"):
        return {}

    slots: dict[str, Any] = {}
    semantic = result.get("semantic") if isinstance(result.get("semantic"), dict) else None
    link = result.get("link") if isinstance(result.get("link"), dict) else None
    if not semantic and not link:
        return {}

    filters = semantic.get("filters") if isinstance(semantic, dict) and isinstance(semantic.get("filters"), dict) else {}
    if filters.get("district"):
        slots["district"] = str(filters["district"])
    elif link and link.get("focus"):
        slots["district"] = str(link["focus"])

    if filters.get("street"):
        slots["street"] = str(filters["street"])
    elif not filters.get("district") and link and link.get("street"):
        slots["street"] = str(link["street"])

    if filters.get("grid_id"):
        slots["grid_id"] = str(filters["grid_id"])
    elif link and link.get("grid_id"):
        slots["grid_id"] = str(link["grid_id"])

    date_val = filters.get("data_date") or filters.get("date") or (link.get("date") if link else None)
    if date_val:
        slots["data_date"] = str(date_val)

    raw_slot = filters.get("slot") if filters.get("slot") is not None else (link.get("slot") if link else None)
    if isinstance(raw_slot, int) and 1 <= raw_slot <= 96:
        slots["slot"] = raw_slot

    metrics = semantic.get("metrics") if isinstance(semantic, dict) and isinstance(semantic.get("metrics"), list) else []
    if metrics and isinstance(metrics[0], dict) and metrics[0].get("key"):
        slots["metric"] = str(metrics[0]["key"])
    elif link and link.get("metric"):
        slots["metric"] = str(link["metric"])

    return slots


def _merge_slot_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for s in records:
        if not s:
            continue
        new_district = s.get("district")
        new_street = s.get("street")
        new_grid = s.get("grid_id")
        if new_district and new_district != merged.get("district"):
            merged["district"] = new_district
            merged.pop("street", None)
            merged.pop("grid_id", None)
        elif new_district:
            merged["district"] = new_district
        if new_street:
            if new_street != merged.get("street") and not new_grid:
                merged.pop("grid_id", None)
            merged["street"] = new_street
        if new_grid:
            merged["grid_id"] = new_grid
        if s.get("data_date"):
            merged["data_date"] = s["data_date"]
        if isinstance(s.get("slot"), int) and 1 <= s["slot"] <= 96:
            merged["slot"] = s["slot"]
        if s.get("metric"):
            merged["metric"] = s["metric"]
    return merged


def _recover_from_sqlite(
    session_id: str,
    parent_turn_id: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Lazily recover prior session slots & recent turn summaries from SQLite after restart.

    Returns `(recovered_slots, recent_turns, parent_found_in_db)`.
    Gracefully no-ops when `app.agents.storage` is unavailable or DB has no rows.
    """
    try:
        from app.agents.storage import get_chat_history_store  # type: ignore[import-not-found]
    except Exception:
        return {}, [], False

    try:
        store = get_chat_history_store()
        rows = store.get_recent_turns(session_id, limit=6)
    except Exception:
        return {}, [], False

    if not rows:
        return {}, [], False

    # Ensure oldest-to-newest order regardless of store sort order
    ordered = sorted(rows, key=lambda r: int(r.get("turn_index") or 0))
    parent_found = bool(parent_turn_id and any(str(r.get("turn_id") or "") == parent_turn_id for r in ordered))

    if parent_turn_id and parent_found:
        cut: list[dict[str, Any]] = []
        for r in ordered:
            cut.append(r)
            if str(r.get("turn_id") or "") == parent_turn_id:
                break
        ordered = cut

    slot_records: list[dict[str, Any]] = []
    recent_summaries: list[dict[str, Any]] = []
    for r in ordered:
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        extracted = _extract_slots_from_persisted_result(res)
        if extracted:
            slot_records.append(extracted)
        recent_summaries.append(
            {
                "turn_id": str(r.get("turn_id") or ""),
                "question": str(r.get("question") or ""),
                "intent": str(res.get("intent") or ""),
                "slots": extracted,
                "answer_excerpt": str(res.get("answer") or "")[:120],
            }
        )

    return _merge_slot_records(slot_records), recent_summaries[-4:], parent_found


async def _collect_memory_recent_turns(
    graph: Any,
    session_id: str,
    parent_turn_id: str | None,
    *,
    max_turns: int = 4,
) -> list[dict[str, Any]]:
    if not parent_turn_id:
        return []
    chain: list[dict[str, Any]] = []
    visited: set[str] = set()
    cur_id: str | None = parent_turn_id
    while cur_id and len(chain) < max_turns and cur_id not in visited:
        visited.add(cur_id)
        cfg = {"configurable": {"thread_id": make_thread_id(session_id, cur_id)}}
        try:
            snap = await graph.aget_state(cfg)
        except Exception:
            snap = None
        vals = dict(getattr(snap, "values", {}) or {}) if snap is not None else {}
        if not vals:
            break
        chain.append(
            {
                "turn_id": str(vals.get("turn_id") or cur_id),
                "question": str(vals.get("message") or ""),
                "intent": str(vals.get("intent") or ""),
                "slots": dict(vals.get("slots") or {}),
                "answer_excerpt": str(vals.get("answer") or "")[:120],
            }
        )
        cur_id = vals.get("parent_turn_id")
    chain.reverse()
    return chain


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

                recent_turns: list[dict[str, Any]] = []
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
                        recent_turns = await _collect_memory_recent_turns(
                            self.graph, request.session_id, request.parent_turn_id
                        )
                else:
                    inherited, expired_notice = await lineage(
                        self.graph,
                        request.session_id,
                        request.parent_turn_id,
                    )
                    recent_turns = await _collect_memory_recent_turns(
                        self.graph, request.session_id, request.parent_turn_id
                    )
                    if not inherited and not recent_turns:
                        db_slots, db_recent, parent_found = _recover_from_sqlite(
                            request.session_id, request.parent_turn_id
                        )
                        if db_recent and (request.parent_turn_id is None or parent_found):
                            inherited = db_slots
                            recent_turns = db_recent
                            if parent_found:
                                expired_notice = False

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
                        "recent_turns": recent_turns,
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
                                    "title": str(payload.get("title") or ""),
                                    "tags": list(payload.get("tags") or []),
                                },
                            )
                        yield payload
                    elif stream_kind == "updates" and isinstance(payload, dict):
                        if "__interrupt__" in payload:
                            interrupted_payload = _extract_interrupt_payload(payload["__interrupt__"])

                if interrupted_payload is not None:
                    self.memory_index.register_turn(request.session_id, turn_id, self.checkpointer)
                    clarify_obj = ClarifyPayload.model_validate(interrupted_payload)
                    clarify_tags = [t for t in ("等待确认", f"槽位: {clarify_obj.slot}" if clarify_obj.slot else "") if t]
                    clarify_step = build_step_event(
                        "clarify_gate",
                        "running",
                        elapsed_ms=0.0,
                        detail=clarify_obj.question,
                        title="歧义澄清确认",
                        tags=clarify_tags,
                    )
                    yield clarify_step
                    accumulated_steps = upsert_step(
                        accumulated_steps,
                        {
                            "stage": "clarify_gate",
                            "status": "running",
                            "elapsed_ms": 0.0,
                            "detail": clarify_obj.question,
                            "title": "歧义澄清确认",
                            "tags": clarify_tags,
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
                        steps=accumulated_steps,  # type: ignore[arg-type]
                    ).model_dump()
                elif not final_data.get("steps") and accumulated_steps:
                    final_data = {**final_data, "steps": accumulated_steps}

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
