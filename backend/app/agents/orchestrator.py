"""Unified Main Agent orchestrator for `/api/v1/chat/turn` with continuous session memory & durable persistence."""

from __future__ import annotations

import asyncio
import logging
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
from app.agents.graph.memory import SessionMemoryManager, make_session_thread_id
from app.agents.graph.report import build_turn_data_from_outputs
from app.agents.llm import LLMClient, probe_json_mode, turn_usage
from app.agents.semantic.dimensions import StreetCache, get_default_street_cache
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.storage import get_chat_history_store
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

logger = logging.getLogger(__name__)
DEFAULT_TURN_DATE = "2026-09-07"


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


def _extract_turn_date(
    ctx_dict: dict[str, Any],
    result: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> str:
    snapshot = result.get("snapshot") if isinstance(result.get("snapshot"), dict) else {}
    active = snapshot.get("active_state") if isinstance(snapshot.get("active_state"), dict) else {}
    for source in (active, snapshot.get("context"), result.get("link")):
        if isinstance(source, dict):
            day = source.get("data_date") or source.get("date")
            if isinstance(day, str) and day.strip():
                return day.strip()[:10]
    if isinstance(ctx_dict.get("date"), str) and ctx_dict["date"].strip():
        return ctx_dict["date"].strip()[:10]
    semantic = result.get("semantic") if isinstance(result.get("semantic"), dict) else {}
    filters = semantic.get("filters") if isinstance(semantic.get("filters"), dict) else {}
    fdate = filters.get("data_date") or filters.get("date")
    if isinstance(fdate, str) and fdate.strip():
        return fdate.strip()[:10]
    if isinstance(meta, dict):
        dt_val = meta.get("data_time")
        if isinstance(dt_val, str) and len(dt_val.strip()) >= 10 and dt_val.strip()[4:5] == "-":
            return dt_val.strip()[:10]
    return DEFAULT_TURN_DATE


def _build_meta_from_state(
    state: dict[str, Any],
    *,
    request_id: str,
) -> dict[str, Any]:
    data = state.get("data") if isinstance(state.get("data"), dict) else {}
    sources = data.get("sources") or []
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

    return Meta(
        request_id=request_id,
        status=meta_status,  # type: ignore[arg-type]
        source=source_label or "cpw_app",
        mode=meta_mode,  # type: ignore[arg-type]
        data_time=state.get("data_time"),
        stale=bool(state.get("stale", False)),
        placeholder=bool(state.get("placeholder", False)),
    ).model_dump()


def _build_turn_memo(turn_data: dict[str, Any], active_state: dict[str, Any] | None) -> str:
    parts: list[str] = []
    act = active_state if isinstance(active_state, dict) else {}
    for k in ("district", "street", "grid_id", "data_date", "metric"):
        if act.get(k):
            parts.append(f"{k}={act[k]}")
    if act.get("slot") is not None:
        parts.append(f"slot={act['slot']}")
    if act.get("top_n") is not None:
        parts.append(f"top={act['top_n']}")
    outputs = turn_data.get("outputs") or []
    if outputs:
        parts.append(f"outputs={','.join(str(o.get('output_id') or '') for o in outputs)}")
    return " ".join(parts)[:220]


def _delete_thread_safe(checkpointer: InMemorySaver, thread_id: str) -> None:
    try:
        checkpointer.delete_thread(thread_id)
    except Exception:
        pass


class AgentOrchestrator:
    """Unified Main Agent orchestrating continuous session memory, sub-agents, and durable SQLite persistence."""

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
        self.memory_manager = SessionMemoryManager(
            window_size=self.settings.chat_memory_window,
            evidence_index_limit=self.settings.chat_evidence_index_limit,
        )
        self.graph = build_chat_graph(checkpointer=self.checkpointer)
        self._probed = False
        self._probe_lock = asyncio.Lock()

    def delete_session(self, session_id: str) -> None:
        """Clear in-memory checkpointer state when a session is deleted."""
        tid = make_session_thread_id(session_id)
        if tid:
            _delete_thread_safe(self.checkpointer, tid)

    async def ensure_llm_probed(self) -> None:
        if self._probed:
            return
        async with self._probe_lock:
            if not self._probed:
                try:
                    await probe_json_mode(
                        self.llm_client,
                        failure_ttl_sec=self.settings.llm_probe_failure_ttl_sec,
                    )
                except Exception:
                    pass

    def _persist_turn_sync(
        self,
        *,
        session_id: str,
        turn_id: str,
        question: str,
        ctx_dict: dict[str, Any],
        turn_data: dict[str, Any],
        meta_dict: dict[str, Any] | None,
        evidence_records: list[dict[str, Any]] | None,
        active_state: dict[str, Any] | None,
        update_memory: bool,
    ) -> None:
        """Synchronous durable SQLite write safe inside `finally:` / disconnect cleanup."""
        try:
            store = get_chat_history_store()
            turn_date = _extract_turn_date(ctx_dict, turn_data, meta_dict)
            store.save_turn(
                session_id=session_id,
                turn_id=turn_id,
                question=question,
                date=turn_date,
                result=turn_data,
            )
            for idx, rec in enumerate(evidence_records or []):
                if not isinstance(rec, dict):
                    continue
                tid_task = str(rec.get("task_id") or f"task_{idx + 1}")
                eid = str(rec.get("evidence_id") or f"{turn_id}.{tid_task}")
                store.save_evidence(session_id, turn_id, tid_task, eid, rec)
            if update_memory:
                existing = store.get_session_memory(session_id) or {}
                msgs = list(existing.get("messages") or [])
                entry = {
                    "turn_id": turn_id,
                    "user": str(question or "")[:400],
                    "assistant": str(turn_data.get("answer") or "")[:600],
                    "memo": _build_turn_memo(turn_data, active_state),
                }
                msgs = [m for m in msgs if not (isinstance(m, dict) and m.get("turn_id") == turn_id)]
                msgs.append(entry)
                msgs = msgs[-self.memory_manager.window_size :]
                next_state = dict(active_state) if active_state is not None else dict(existing.get("active_state") or {})
                store.upsert_session_memory(
                    session_id,
                    active_state=next_state,
                    messages=msgs,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Sync turn persistence failed (session=%s turn=%s): %s", session_id, turn_id, exc)

    async def _persist_turn_async(
        self,
        *,
        session_id: str,
        turn_id: str,
        question: str,
        ctx_dict: dict[str, Any],
        turn_data: dict[str, Any],
        meta_dict: dict[str, Any] | None,
        evidence_records: list[dict[str, Any]] | None,
        active_state: dict[str, Any] | None,
        update_memory: bool,
    ) -> None:
        """Persist turn to `chat_turns` and update `SessionMemoryManager` + `chat_evidence`."""
        try:
            store = get_chat_history_store()
            turn_date = _extract_turn_date(ctx_dict, turn_data, meta_dict)
            store.save_turn(
                session_id=session_id,
                turn_id=turn_id,
                question=question,
                date=turn_date,
                result=turn_data,
            )
            if update_memory:
                await self.memory_manager.append_turn(
                    session_id,
                    turn_id,
                    user_message=question,
                    assistant_answer=str(turn_data.get("answer") or ""),
                    memo=_build_turn_memo(turn_data, active_state),
                    active_state=active_state,
                    evidence_records=evidence_records,
                    llm_client=self.llm_client if self.llm_client.is_configured else None,
                )
            elif evidence_records:
                for idx, rec in enumerate(evidence_records):
                    if isinstance(rec, dict):
                        tid_task = str(rec.get("task_id") or f"task_{idx + 1}")
                        eid = str(rec.get("evidence_id") or f"{turn_id}.{tid_task}")
                        store.save_evidence(session_id, turn_id, tid_task, eid, rec)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Async turn persistence failed (session=%s turn=%s): %s", session_id, turn_id, exc)

    async def stream_turn(
        self,
        request: ChatTurnRequest,
        request_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a single QA turn on the unified LangGraph and yield NDJSON stream events.

        Guarantees:
        - Exactly ONE terminal event (`final` or `error`) per stream.
        - Durable SQLite turn + session memory + evidence pool persistence inside the orchestrator.
        - On timeout or client disconnect, preserves and persists any already-verified outputs as `status="partial"`.
        """
        rid = request_id or new_request_id()
        timeout_sec = max(0.05, float(self.settings.chat_turn_timeout_sec))
        started = time.monotonic()
        deadline = started + timeout_sec
        usage: dict[str, Any] = {"calls": 0, "tokens": 0, "tokens_reported": True, "stages": []}
        usage_token = turn_usage.set(usage)

        sid = request.session_id
        ctx_dict = _context_to_dict(request.context)
        turn_id = f"t-{uuid.uuid4().hex[:12]}"
        original_question = request.message
        thread_id = make_session_thread_id(sid)

        collector: dict[str, Any] = {
            "tasks": [],
            "outputs": [],
            "evidence_records": [],
            "steps": [],
            "trace": [],
            "active_state": None,
            "persisted": False,
        }

        try:
            async with asyncio.timeout(timeout_sec):
                memory = self.memory_manager.load(sid)
                is_resuming_live = False
                restore_pause: dict[str, Any] | None = None
                problem = ""

                if request.resume is not None:
                    resume_cfg = {"configurable": {"thread_id": thread_id}}
                    snap = await self.graph.aget_state(resume_cfg)
                    snap_vals = dict(getattr(snap, "values", {}) or {})
                    if (
                        _is_interrupted_snapshot(snap)
                        and snap_vals.get("session_id") == sid
                        and snap_vals.get("turn_id") == request.resume.turn_id
                    ):
                        is_resuming_live = True
                        turn_id = request.resume.turn_id
                        original_question = str(snap_vals.get("message") or request.message)
                        ctx_dict = dict(snap_vals.get("context") or ctx_dict)
                    else:
                        saved_pause = memory.get("pause") or {}
                        if (
                            isinstance(saved_pause, dict)
                            and saved_pause.get("turn_id") == request.resume.turn_id
                            and saved_pause.get("clarify")
                            and int(saved_pause.get("clarify_count") or 0) < 2
                        ):
                            restore_pause = saved_pause
                            turn_id = request.resume.turn_id
                            original_question = str(saved_pause.get("original_message") or request.message)
                            ctx_dict = dict(saved_pause.get("context") or ctx_dict)
                            _delete_thread_safe(self.checkpointer, thread_id)
                        else:
                            problem = "澄清上下文已过期或已完成，请重新提交原问题。"
                else:
                    # Fresh turn in session: clear any abandoned interrupt checkpoint / pause
                    _delete_thread_safe(self.checkpointer, thread_id)
                    if memory.get("pause"):
                        self.memory_manager.clear_pause(sid)

                yield build_start_event(
                    request_id=rid,
                    session_id=sid,
                    turn_id=turn_id,
                    mode="auto",
                )

                if problem:
                    step = {"stage": "main_plan", "status": "failed", "detail": problem, "title": "恢复澄清"}
                    boundary = ChatTurnData(
                        session_id=sid,
                        turn_id=turn_id,
                        mode="auto",
                        status="boundary",
                        graph_version="unified",
                        intent="boundary",
                        answer=problem,
                        steps=[step],  # type: ignore[list-item]
                        snapshot={"evidence_ids": [], "model_usage": usage},
                    )
                    boundary.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                    b_dump = boundary.model_dump()
                    b_meta = _build_meta_from_state({}, request_id=rid)
                    await self._persist_turn_async(
                        session_id=sid,
                        turn_id=turn_id,
                        question=original_question,
                        ctx_dict=ctx_dict,
                        turn_data=b_dump,
                        meta_dict=b_meta,
                        evidence_records=None,
                        active_state=None,
                        update_memory=False,
                    )
                    collector["persisted"] = True
                    yield build_final_event(b_meta, b_dump)
                    return

                await self.ensure_llm_probed()

                run_cfg: dict[str, Any] = {
                    "configurable": {
                        "thread_id": thread_id,
                        "ports": self.ports,
                        "settings": self.settings,
                        "deadline": deadline,
                        "tools": self.tools,
                        "llm_client": self.llm_client,
                        "street_cache": self.street_cache,
                        "memory_manager": self.memory_manager,
                        "turn_collector": collector,
                    }
                }

                if is_resuming_live and request.resume is not None:
                    graph_input: Any = Command(
                        resume={
                            "choice_id": request.resume.choice_id,
                            "text": request.resume.text or request.message,
                        }
                    )
                elif restore_pause is not None and request.resume is not None:
                    graph_input = {
                        "session_id": sid,
                        "turn_id": turn_id,
                        "request_id": rid,
                        "message": original_question,
                        "context": ctx_dict,
                        "memory": memory,
                        "action": "clarify",
                        "direct_intent": "",
                        "direct_reply": "",
                        "concept_topic": None,
                        "follow_ups": [],
                        "active_state": dict(restore_pause.get("active_state") or {}),
                        "clarify": dict(restore_pause["clarify"]),
                        "clarify_count": int(restore_pause.get("clarify_count") or 0),
                        "restore_resume": {
                            "choice_id": request.resume.choice_id,
                            "text": request.resume.text or request.message,
                        },
                        "tasks": [],
                        "evidence_map": {},
                        "evidence_records": [],
                        "findings": {},
                        "outputs": [],
                        "steps": [],
                        "trace": [],
                        "data": {},
                        "meta_status": "ok",
                        "meta_mode": "real",
                        "data_time": None,
                        "stale": False,
                        "placeholder": False,
                        "error": None,
                        "used_fallback_planner": False,
                    }
                else:
                    graph_input = {
                        "session_id": sid,
                        "turn_id": turn_id,
                        "request_id": rid,
                        "message": original_question,
                        "context": ctx_dict,
                        "memory": memory,
                        "action": "execute",
                        "direct_intent": "",
                        "direct_reply": "",
                        "concept_topic": None,
                        "follow_ups": [],
                        "active_state": dict(memory.get("active_state") or {}),
                        "clarify": None,
                        "clarify_count": 0,
                        "restore_resume": None,
                        "tasks": [],
                        "evidence_map": {},
                        "evidence_records": [],
                        "findings": {},
                        "outputs": [],
                        "steps": [],
                        "trace": [],
                        "data": {},
                        "meta_status": "ok",
                        "meta_mode": "real",
                        "data_time": None,
                        "stale": False,
                        "placeholder": False,
                        "error": None,
                        "used_fallback_planner": False,
                    }

                interrupted_payload: dict[str, Any] | None = None
                accumulated_steps: list[dict[str, Any]] = []

                async for namespace, stream_kind, payload in self.graph.astream(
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
                            collector["steps"] = accumulated_steps
                        yield payload
                    elif not namespace and stream_kind == "updates" and isinstance(payload, dict):
                        if "__interrupt__" in payload:
                            interrupted_payload = _extract_interrupt_payload(payload["__interrupt__"])

                if interrupted_payload is not None:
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
                    clarify_step.update(role="main", task_id=None, attempt=1)
                    yield clarify_step
                    accumulated_steps = upsert_step(
                        accumulated_steps,
                        {k: v for k, v in clarify_step.items() if k != "type"},
                    )
                    turn_data = ChatTurnData(
                        session_id=sid,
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
                        graph_version="unified",
                        mode="auto",
                        status="clarify",
                        snapshot={"context": ctx_dict, "question": original_question, "model_usage": usage},
                        clarify=clarify_obj,
                        steps=accumulated_steps,  # type: ignore[arg-type]
                    )
                    turn_data.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                    c_dump = turn_data.model_dump()
                    c_meta = Meta(
                        request_id=rid,
                        status="ok",
                        source="cpw_app",
                        mode="real",
                        data_time=ctx_dict.get("date"),
                        stale=False,
                        placeholder=False,
                    ).model_dump()
                    await self._persist_turn_async(
                        session_id=sid,
                        turn_id=turn_id,
                        question=original_question,
                        ctx_dict=ctx_dict,
                        turn_data=c_dump,
                        meta_dict=c_meta,
                        evidence_records=None,
                        active_state=None,
                        update_memory=False,
                    )
                    collector["persisted"] = True
                    yield build_final_event(c_meta, c_dump)
                    return

                # Normal completion
                final_snapshot = await self.graph.aget_state(run_cfg)
                final_values = dict(getattr(final_snapshot, "values", {}) or {})
                final_data = final_values.get("data")
                if not isinstance(final_data, dict):
                    final_data = ChatTurnData(
                        session_id=sid,
                        turn_id=turn_id,
                        intent="unknown",
                        answer="没有找到相关数据。",
                        graph_version="unified",
                        mode="auto",
                        status="answered",
                        steps=accumulated_steps,  # type: ignore[arg-type]
                    ).model_dump()
                elif accumulated_steps:
                    final_data = {**final_data, "steps": accumulated_steps}

                final_data["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 2)
                final_data["snapshot"] = {**(final_data.get("snapshot") or {}), "model_usage": usage}
                final_data = ChatTurnData.model_validate(final_data).model_dump()
                meta_dict = _build_meta_from_state(final_values, request_id=rid)

                ev_records = list(final_values.get("evidence_records") or collector.get("evidence_records") or [])
                active_state = final_values.get("active_state")
                is_boundary = final_data.get("status") == "boundary"
                is_non_data_direct = final_data.get("intent") in ("chitchat", "concept")

                await self._persist_turn_async(
                    session_id=sid,
                    turn_id=turn_id,
                    question=original_question,
                    ctx_dict=ctx_dict,
                    turn_data=final_data,
                    meta_dict=meta_dict,
                    evidence_records=ev_records,
                    active_state=None if (is_boundary or is_non_data_direct) else active_state,
                    update_memory=not is_boundary,
                )
                collector["persisted"] = True
                yield build_final_event(meta_dict, final_data)

        except TimeoutError:
            verified_ok = [o for o in collector["outputs"] if o.get("status") == "ok"]
            if verified_ok:
                # Preserve already-verified outputs instead of throwing them away on timeout!
                partial_tasks = list(collector["tasks"])
                for t in partial_tasks:
                    if t.get("status") in ("pending", "running"):
                        t["status"] = "failed"
                partial_answer = " ".join(
                    str(o.get("answer") or "") for o in verified_ok
                ) + "（部分任务执行超时，已保留已完成并通过核验的结果。）"
                partial_data, _, p_mode, p_time, p_stale, p_placeholder = build_turn_data_from_outputs(
                    session_id=sid,
                    turn_id=turn_id,
                    tasks=partial_tasks,
                    outputs=list(collector["outputs"]),
                    evidence_records=list(collector["evidence_records"]),
                    steps=list(collector["steps"]),
                    trace=list(collector["trace"]),
                    active_state=dict(collector.get("active_state") or {}),
                    answer=partial_answer,
                    status_override="partial",
                )
                partial_data["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 2)
                partial_data["snapshot"] = {**(partial_data.get("snapshot") or {}), "model_usage": usage}
                partial_meta = Meta(
                    request_id=rid,
                    status="partial",
                    source="cpw_app",
                    mode=p_mode,  # type: ignore[arg-type]
                    data_time=p_time,
                    stale=p_stale,
                    placeholder=p_placeholder,
                ).model_dump()
                self._persist_turn_sync(
                    session_id=sid,
                    turn_id=turn_id,
                    question=original_question,
                    ctx_dict=ctx_dict,
                    turn_data=partial_data,
                    meta_dict=partial_meta,
                    evidence_records=list(collector["evidence_records"]),
                    active_state=collector.get("active_state"),
                    update_memory=True,
                )
                collector["persisted"] = True
                yield build_final_event(partial_meta, partial_data)
            else:
                yield build_error_event(
                    code="QUERY_TIMEOUT",
                    message="智能问数执行超时，请缩小查询范围后重试",
                    request_id=rid,
                    retryable=True,
                )
        except Exception:
            logger.exception("Unified orchestrator stream_turn error (request_id=%s)", rid)
            yield build_error_event(
                code="INTERNAL_ERROR",
                message="智能问数执行失败，请稍后重试",
                request_id=rid,
                retryable=True,
            )
        finally:
            # Disconnect resilience: if client closed stream after >=1 output verified, persist as `partial`!
            if not collector["persisted"]:
                verified_ok = [o for o in collector["outputs"] if o.get("status") == "ok"]
                if verified_ok:
                    partial_answer = " ".join(
                        str(o.get("answer") or "") for o in verified_ok
                    ) + "（连接提前中断，已自动保存已完成并通过核验的分项结果。）"
                    partial_data, _, p_mode, p_time, p_stale, p_placeholder = build_turn_data_from_outputs(
                        session_id=sid,
                        turn_id=turn_id,
                        tasks=list(collector["tasks"]),
                        outputs=list(collector["outputs"]),
                        evidence_records=list(collector["evidence_records"]),
                        steps=list(collector["steps"]),
                        trace=list(collector["trace"]),
                        active_state=dict(collector.get("active_state") or {}),
                        answer=partial_answer,
                        status_override="partial",
                    )
                    partial_data["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 2)
                    partial_data["snapshot"] = {**(partial_data.get("snapshot") or {}), "model_usage": usage}
                    self._persist_turn_sync(
                        session_id=sid,
                        turn_id=turn_id,
                        question=original_question,
                        ctx_dict=ctx_dict,
                        turn_data=partial_data,
                        meta_dict={"data_time": p_time},
                        evidence_records=list(collector["evidence_records"]),
                        active_state=collector.get("active_state"),
                        update_memory=True,
                    )
                    collector["persisted"] = True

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
