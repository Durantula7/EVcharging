"""Main Agent orchestrator for multi-turn `/api/v1/chat/turn` (Owned by Role C, v1.2 §8.2 & §10.6)."""

from __future__ import annotations

import asyncio
import time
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
from app.agents.graph.memory import SessionMemoryIndex, make_thread_id
from app.agents.llm import LLMClient, probe_json_mode, turn_usage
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


_PAUSE_FIELDS = ("slots", "candidates", "clarify_count", "window_request", "supervisor_route",
                 "supervisor_source", "inherit_context")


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


def _stored(session_id: str, turn_id: str | None = None) -> dict[str, Any] | None:
    from app.agents.storage import get_chat_history_store

    store = get_chat_history_store()
    if turn_id:
        return store.get_turn(session_id, turn_id)
    rows = store.get_recent_turns(session_id, limit=1)
    return rows[-1] if rows else None


async def _recover_parent(graph, session_id, parent_turn_id, output_id):
    """Walk only the requested branch. A complete snapshot replaces earlier scopes, including cleared fields."""
    current = parent_turn_id
    summaries, seen = [], set()
    inherited, selected, snapshot = {}, {}, {}
    while current and current not in seen and len(seen) < 30:
        seen.add(current)
        cfg = {"configurable": {"thread_id": make_thread_id(session_id, current)}}
        checkpoint = await graph.aget_state(cfg)
        state = dict(checkpoint.values or {})
        data = state.get("data")
        if data and (data.get("session_id") != session_id or data.get("turn_id") != current):
            break
        question = state.get("message", "")
        if not data:
            record = _stored(session_id, current)
            if not record:
                break
            data, question = record["result"], record["question"]
        snap = data.get("snapshot") or {}
        slots = snap.get("slots") or _extract_slots_from_persisted_result(data)
        if current == parent_turn_id:
            outputs = data.get("outputs") or []
            target = output_id or data.get("primary_output_id")
            selected = next((o for o in outputs if o["output_id"] == target), {})
            if output_id and not selected:
                return {}, [], {}, {}, True
            if len(outputs) > 1 and not output_id:
                selected = {"ambiguous": [o["title"] for o in outputs]}
            if len(outputs) > 1:
                selected = {**selected, "choices": {o["output_id"]: o["title"] for o in outputs}}
        summaries.append(dict(turn_id=current, question=question, intent=data.get("intent"),
                              slots=slots, answer_excerpt=data.get("answer", "")[:120]))
        if not inherited and data.get("intent") not in _NON_CONTEXT_INTENTS and data.get("status") == "answered":
            inherited, snapshot = dict(slots), snap
            if selected.get("window"):
                window = selected["window"]
                if window.get("date"):
                    inherited["data_date"] = window["date"]
                if window.get("slot"):
                    inherited["slot"] = window["slot"]
        if inherited and len(summaries) >= 4:
            break
        current = data.get("parent_turn_id")
    return inherited, list(reversed(summaries[:4])), selected, snapshot, bool(parent_turn_id and not summaries)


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
    """Main agent coordinating the query and analysis subgraphs and their shared turn budget."""

    def __init__(
        self,
        ports: DataSourcePorts | None = None,
        tools: dict[str, BaseAgentTool] | None = None,
        *,
        llm_client: LLMClient | None = None,
        settings: AgentSettings | None = None,
        street_cache: StreetCache | None = None,
    ) -> None:
        self.settings = settings or get_agent_settings()
        if ports is None and not tools and self.settings.sample_sources:
            from app.agents.local_ports import DevelopmentPorts

            ports = DevelopmentPorts(self.settings)
        elif ports is None and not tools:
            ports = _mysql_ro_preload.AgentPorts(settings=self.settings)
        self.ports = ports
        self.tools = tools or build_default_tool_registry(ports=ports)
        self.llm_client = llm_client or LLMClient.from_settings(self.settings)
        self.street_cache = street_cache or get_default_street_cache()

        self.checkpointer = InMemorySaver()
        self.memory_index = SessionMemoryIndex()
        self.graph = build_chat_graph(checkpointer=self.checkpointer)
        self.legacy_graph = build_chat_graph(checkpointer=self.checkpointer, version="v1")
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
        started = time.monotonic()
        deadline = started + timeout_sec
        usage = dict(calls=0, tokens=0, tokens_reported=True, stages=[])
        usage_token = turn_usage.set(usage)

        try:
            async with asyncio.timeout(timeout_sec):
                ctx_dict = _context_to_dict(request.context)
                sid = request.session_id
                parent_id, output_id = request.parent_turn_id, request.parent_output_id
                if not request.resume and request.message.lstrip().startswith(("新话题", "重新开始", "另一个问题")):
                    parent_id = output_id = None
                mode = request.mode if "mode" in request.model_fields_set else self.settings.chat_default_mode
                version = self.settings.chat_graph_version
                try:
                    latest = _stored(sid)
                except Exception:
                    latest = None
                if latest:
                    version = latest["result"].get("graph_version") or "v1"
                is_resuming = False
                restore = {}
                message = request.message
                turn_id = f"t-{uuid.uuid4().hex[:12]}"
                problem = ""
                if request.resume:
                    resume_cfg = {"configurable": {"thread_id": make_thread_id(sid, request.resume.turn_id)}}
                    snap = await self.graph.aget_state(resume_cfg)
                    original = dict(snap.values or {})
                    is_resuming = _is_interrupted_snapshot(snap) and original.get("session_id") == sid
                    if not is_resuming:
                        saved = _stored(sid, request.resume.turn_id)
                        original = saved["result"] if saved and saved["status"] == "clarify" else {}
                        previous = original.get("snapshot") or {}
                        pause = previous.get("pause") or {}
                        # Only the server's SQLite snapshot can re-establish a lost interrupt.
                        # Never apply the incoming answer to a reconstructed checkpoint.
                        flags = pause.get("candidates", {})
                        if (original.get("mode") in ("strict", "auto", "explore") and previous.get("question")
                                and not (saved.get("view") or {}).get("dismissed")
                                and any(flags.get(k) for k in ("choose_output", "ambiguous_load", "duplicate_street",
                                                               "missing_lookup_scope", "compare_too_few"))
                                and pause.get("clarify_count", 0) < 2):
                            restore = {k: pause[k] for k in _PAUSE_FIELDS if k in pause}
                            message, ctx_dict = previous["question"], previous.get("context") or {}
                        else:
                            problem = "澄清上下文已过期，请重新提交原问题并确认查询条件。"
                    else:
                        message, ctx_dict = original["message"], original.get("context") or {}
                    original_mode = original.get("mode") or "strict"
                    original_mode = "auto" if original_mode == "explore" else original_mode
                    if "mode" in request.model_fields_set and mode != original_mode:
                        problem = "澄清需要沿用原轮次模式，请另起一轮更改模式。"
                    mode = original_mode
                    parent_id, output_id = original.get("parent_turn_id"), original.get("parent_output_id")
                    if not problem:
                        turn_id = request.resume.turn_id
                if mode == "explore":
                    mode = "auto"
                inherited, recent_turns, parent_output, snapshot, expired_notice = await _recover_parent(
                    self.graph, sid, parent_id, output_id
                )
                if output_id and (not parent_id or not parent_output):
                    problem = "所选结果不存在、已过期或不属于本会话，请重新查询。"
                if expired_notice and not problem:
                    problem = "父轮上下文已过期，请重新查询后再追问。"

                yield build_start_event(
                    request_id=rid, session_id=sid, turn_id=turn_id, parent_turn_id=parent_id,
                    parent_output_id=output_id, mode=mode,
                )
                if problem:
                    step = {"stage": "understand", "status": "failed", "detail": problem}
                    boundary = ChatTurnData(session_id=sid, turn_id=turn_id, parent_turn_id=parent_id,
                                            parent_output_id=output_id, mode=mode, status="boundary",
                                            graph_version=version, intent="boundary", answer=problem, steps=[step])
                    boundary.elapsed_ms = round((time.monotonic() - started) * 1000, 2)
                    yield build_final_event(_build_meta_from_state({}, request_id=rid), boundary.model_dump())
                    return
                if not restore:
                    await self.ensure_llm_probed()

                thread_id = make_thread_id(request.session_id, turn_id)
                run_cfg: dict[str, Any] = {
                    "configurable": {
                        "thread_id": thread_id,
                        "ports": self.ports,
                        "settings": self.settings,
                        "deadline": deadline,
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
                        "parent_turn_id": parent_id,
                        "parent_output_id": output_id,
                        "parent_output": parent_output,
                        "parent_snapshot": snapshot,
                        "graph_version": version,
                        "request_id": rid,
                        "mode": mode,
                        "message": message,
                        "restore_clarify": restore,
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

                graph = self.legacy_graph if version == "v1" else self.graph
                async for namespace, stream_kind, payload in graph.astream(
                    graph_input,
                    config=run_cfg,
                    stream_mode=["custom", "updates"],
                    subgraphs=True,
                ):
                    if stream_kind == "custom" and isinstance(payload, dict):
                        if payload.get("type") == "step":
                            accumulated_steps = upsert_step(
                                accumulated_steps,
                                {k: v for k, v in payload.items() if k != "type"},
                            )
                        yield payload
                    elif not namespace and stream_kind == "updates" and isinstance(payload, dict):
                        if "__interrupt__" in payload:
                            interrupted_payload = _extract_interrupt_payload(payload["__interrupt__"])

                if interrupted_payload is not None:
                    self.memory_index.register_turn(request.session_id, turn_id, self.checkpointer)
                    paused = (await graph.aget_state(run_cfg)).values
                    pause = {k: paused[k] for k in _PAUSE_FIELDS if k in paused}
                    clarify_obj = ClarifyPayload.model_validate(interrupted_payload)
                    if restore:
                        clarify_obj.reason = "服务重启后已恢复原查询条件，请重新确认。" + clarify_obj.reason
                    clarify_tags = [t for t in ("等待确认", f"槽位: {clarify_obj.slot}" if clarify_obj.slot else "") if t]
                    clarify_step = build_step_event(
                        "clarify_gate",
                        "running",
                        elapsed_ms=0.0,
                        detail=clarify_obj.question,
                        title="歧义澄清确认",
                        tags=clarify_tags,
                    )
                    clarify_step.update(role="main", task_id=None, attempt=1)
                    yield clarify_step
                    accumulated_steps = upsert_step(
                        accumulated_steps,
                        {
                            "stage": "clarify_gate",
                            "role": "main",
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
                        parent_turn_id=parent_id,
                        parent_output_id=output_id,
                        graph_version=version,
                        mode=mode,  # type: ignore[arg-type]
                        status="clarify",
                        snapshot={"context": ctx_dict, "question": message, "pause": pause, "model_usage": usage},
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
                    turn_data.elapsed_ms = round((time.monotonic() - started) * 1000, 2)
                    yield build_final_event(meta.model_dump(), turn_data.model_dump())
                    return

                # Normal completion: fetch final state from checkpointer
                final_snapshot = await graph.aget_state(run_cfg)
                final_values = dict(getattr(final_snapshot, "values", {}) or {})
                self.memory_index.register_turn(request.session_id, turn_id, self.checkpointer)

                final_data = final_values.get("data")
                if not isinstance(final_data, dict):
                    final_data = ChatTurnData(
                        session_id=request.session_id,
                        turn_id=turn_id,
                        intent=str(final_values.get("intent") or "unknown"),
                        answer=str(final_values.get("answer") or "没有找到相关数据。"),
                        parent_turn_id=parent_id,
                        parent_output_id=output_id,
                        graph_version=version,
                        mode=mode,  # type: ignore[arg-type]
                        status="answered",
                        steps=accumulated_steps,  # type: ignore[arg-type]
                    ).model_dump()
                elif accumulated_steps:
                    final_data = {**final_data, "steps": accumulated_steps}

                final_data.update(graph_version=version, parent_output_id=final_values.get("parent_output_id", output_id), mode=mode)
                final_data["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
                final_data["snapshot"] = {**(final_data.get("snapshot") or {}), "model_usage": usage}
                final_data = ChatTurnData.model_validate(final_data).model_dump()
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
        finally:
            # The streaming pump normally closes in this task. Async generator
            # finalization after a disconnect may instead run in a fresh context.
            try:
                turn_usage.reset(usage_token)
            except ValueError:
                pass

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
