"""Unified Main Agent orchestrator for `/api/v1/chat/turn` with continuous session memory & durable persistence."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, contextmanager, nullcontext
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

import app.agents.hive.mysql_ro as _mysql_ro_preload  # noqa: F401
from app.agents.graph.builder import build_chat_graph
from app.agents.graph.events import (
    build_error_event,
    build_final_event,
    build_start_event,
    build_step_event,
    upsert_step,
)
from app.agents.graph.memory import SessionMemoryManager, data_reference, make_thread_id
from app.agents.graph.nodes.clarify import MAX_CLARIFY_ROUNDS, clarification_query_message, resume_clarification
from app.agents.graph.report import build_turn_data_from_outputs, verified_active_state
from app.agents.llm import LLMClient, probe_json_mode, turn_usage  # noqa: F401 - legacy probe import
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


_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()
EXPIRED_MESSAGE = "澄清上下文已过期或已完成，请重新提交原问题。"


@contextmanager
def exclusive_session(session_id: str, request_id: str) -> Iterator[None]:
    """Single-process, non-blocking claim. Never hold the mutex while running a turn."""
    sid = session_id.strip()
    if not sid:
        raise ChatTurnError(
            code="VALIDATION_ERROR", message="会话标识不能为空", request_id=request_id, status_code=422,
        )
    with _RUNNING_LOCK:
        if sid in _RUNNING:
            raise ChatTurnError(
                code="SESSION_BUSY",
                message="这个会话正在回答另一条问题，请稍后重试。",
                request_id=request_id, status_code=409, retryable=True,
            )
        _RUNNING.add(sid)
    try:
        yield
    finally:
        with _RUNNING_LOCK:
            _RUNNING.discard(sid)


def valid_pause(pause: dict[str, Any], turn_id: str) -> bool:
    return bool(
        pause.get("turn_id") == turn_id and pause.get("clarify") and pause.get("original_message")
        and int(pause.get("clarify_count") or 0) < MAX_CLARIFY_ROUNDS
    )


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

    def _save_result(
        self, data: dict[str, Any], meta: dict[str, Any], *,
        question: str, context: dict[str, Any],
        active: dict[str, Any] | None = None,
        previous: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        pause: dict[str, Any] | None = None,
        clarification: dict[str, Any] | None = None,
    ) -> None:
        """Keep history, evidence, pause and memory consistent even on disconnect."""
        sid, tid = data["session_id"], data["turn_id"]
        anchor = data_reference(data, active, previous)
        if anchor is not None:
            data["snapshot"]["active_state"] = anchor
        else:
            snap_active = (data.get("snapshot") or {}).get("active_state")
            prior_active = previous if isinstance(previous, dict) else {}
            if isinstance(snap_active, dict) and "pending_offer" in snap_active:
                changed = snap_active.get("pending_offer") != prior_active.get("pending_offer")
                if changed or (snap_active.get("pending_offer") and not prior_active):
                    merged = {**prior_active, **snap_active}
                    for key in ("outputs", "output_id", "primary_output_id", "turn_id"):
                        if prior_active.get(key) is not None:
                            merged[key] = prior_active[key]
                    if prior_active.get("entities") and not merged.get("entities"):
                        merged["entities"] = prior_active["entities"]
                    anchor = merged
                    data["snapshot"]["active_state"] = merged
        store = self.memory_manager.store
        try:
            with store.transaction():
                store.save_turn(sid, tid, question, _extract_turn_date(context, data, meta), data)
                if pause is not None:
                    self.memory_manager.save_pause(sid, pause)
                    return
                user = clarification_query_message({"message": question, "clarification": clarification})
                self.memory_manager.append_turn_sync(
                    sid, tid, user_message=user, assistant_answer=data["answer"],
                    memo=_build_turn_memo(data, anchor), active_state=anchor,
                    evidence_records=evidence, mode=data["mode"], clear_pause=True,
                )
        except Exception:
            logger.exception("Could not save chat turn (session=%s turn=%s)", sid, tid)
            data["answer"] += "（本轮未能保存到历史记录，请稍后重试。）"
            data["snapshot"]["saved"] = False
            if data["status"] == "clarify":
                data.update(status="boundary", clarify=None)
            meta["status"] = "partial"

    async def stream_turn(
        self, request: ChatTurnRequest, request_id: str | None = None, *, _reserved: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """HTTP reserves before headers. Direct Python calls use the same session guard."""
        rid = request_id or new_request_id()
        terminal = None
        with nullcontext() if _reserved else exclusive_session(request.session_id, rid):
            async with aclosing(self._run_turn(request, rid)) as events:
                async for event in events:
                    if event["type"] in {"final", "error"}:
                        terminal = event
                        break
                    yield event
        if terminal:
            yield terminal

    async def _run_turn(self, request: ChatTurnRequest, rid: str) -> AsyncIterator[dict[str, Any]]:
        sid = request.session_id.strip()
        started = time.monotonic()
        timeout_sec = min(60.0, max(0.05, float(self.settings.chat_turn_timeout_sec)))
        usage: dict[str, Any] = {"calls": 0, "tokens": 0, "tokens_reported": True, "stages": []}
        usage_token = turn_usage.set(usage)
        tid = f"t-{uuid.uuid4().hex[:12]}"
        question = request.message
        context = _context_to_dict(request.context)
        memory: dict[str, Any] = {}
        clarification = None
        mode = "auto"
        collector: dict[str, Any] = {
            "tasks": [], "outputs": [], "evidence_records": [], "steps": [], "trace": [],
        }
        finished = False

        def complete(
            raw: dict[str, Any], state: dict[str, Any], *,
            pause: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            nonlocal finished
            if raw.get("session_id") != sid or raw.get("turn_id") != tid:
                finished = True  # Do not persist the collector when the owner check failed.
                raise ValueError("轮次结果身份不一致")
            raw["mode"] = mode
            raw["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
            raw["snapshot"] = {**(raw.get("snapshot") or {}), "model_usage": usage}
            data = ChatTurnData.model_validate(raw).model_dump()
            meta = _build_meta_from_state({**state, "data": data}, request_id=rid)
            self._save_result(
                data, meta, question=question, context=context, clarification=clarification,
                active=state.get("active_state"), previous=memory.get("active_state"),
                evidence=state.get("evidence_records"), pause=pause,
            )
            finished = True
            return build_final_event(meta, data)

        def interrupted_result(reason: str) -> dict[str, Any] | None:
            verified = [o for o in collector["outputs"] if o.get("status") == "ok"]
            if not verified:
                return None
            ids = {eid for output in verified for eid in output.get("evidence_ids") or []}
            evidence = [e for e in collector["evidence_records"] if e.get("evidence_id") in ids]
            tasks = [
                {**task, "status": "failed"} if task.get("status") in {"pending", "running"} else task
                for task in collector["tasks"]
            ]
            steps = [
                {**step, "status": "skipped", "detail": reason} if step.get("status") == "running" else step
                for step in collector["steps"]
            ]
            active = verified_active_state({
                "turn_id": tid, "active_state": dict(collector.get("active_state") or {}),
                "evidence_records": evidence, "outputs": verified, "memory": memory,
            })
            data, _, source_mode, data_time, stale, placeholder = build_turn_data_from_outputs(
                session_id=sid, turn_id=tid, tasks=tasks, outputs=verified,
                evidence_records=evidence, steps=steps, trace=collector["trace"], active_state=active,
                answer=" ".join(o["answer"] for o in verified) + f"（{reason}，仅保留已核验的分项。）",
                status_override="partial",
            )
            return complete(data, {
                "active_state": active, "evidence_records": evidence, "meta_status": "partial",
                "meta_mode": source_mode, "data_time": data_time, "stale": stale, "placeholder": placeholder,
            })

        try:
            async with asyncio.timeout(timeout_sec):
                memory = self.memory_manager.load(sid)
                pending = memory.pop("pause", {}) or {}
                last_message = (memory.get("messages") or [{}])[-1]
                if "strict" in (request.mode, self.settings.chat_default_mode, last_message.get("mode"),
                                (pending.get("context") or {}).get("mode")):
                    mode = "strict"
                count = 0
                decisions = 0
                if request.resume:
                    if not valid_pause(pending, request.resume.turn_id):
                        # Non-HTTP callers get the legacy boundary response without writing a phantom turn.
                        yield build_start_event(request_id=rid, session_id=sid, turn_id=tid, mode=mode)
                        data = ChatTurnData(
                            session_id=sid, turn_id=tid, mode=mode, graph_version="unified",
                            status="boundary", intent="boundary", answer=EXPIRED_MESSAGE,
                            steps=[{"stage": "main_plan", "status": "failed", "detail": EXPIRED_MESSAGE}],
                        )
                        yield build_final_event(_build_meta_from_state({}, request_id=rid), data.model_dump())
                        return
                    tid = request.resume.turn_id
                    question = pending["original_message"]
                    context = dict(pending.get("context") or {})
                    count = int(pending.get("clarify_count") or 0) + 1
                    decisions = int(pending.get("decisions") or 0)
                    clarification = resume_clarification(
                        pending, request.resume.choice_id, request.resume.text or request.message,
                    )
                elif pending:
                    self.memory_manager.store.cancel_pause(sid, pending["turn_id"])

                context["mode"] = mode
                yield build_start_event(request_id=rid, session_id=sid, turn_id=tid, mode=mode)
                steps: list[dict[str, Any]] = []
                if clarification:
                    step = build_step_event(
                        "clarify_gate", "ok", title="歧义澄清确认", detail="已收到补充条件",
                        tags=["已确认"],
                    )
                    step.update(role="main", task_id=None, attempt=1)
                    steps = upsert_step(steps, {k: v for k, v in step.items() if k != "type"})
                    yield step

                config: dict[str, Any] = {"configurable": {
                    "thread_id": make_thread_id(sid, tid), "ports": self.ports,
                    "settings": self.settings, "deadline": started + timeout_sec, "tools": self.tools,
                    "llm_client": self.llm_client, "street_cache": self.street_cache,
                    "memory_manager": self.memory_manager, "turn_collector": collector, "mode": mode,
                    "sql_budget": {"remaining": 0 if mode == "strict" else self.settings.chat_sql_budget},
                }}
                graph_input = {
                    "session_id": sid, "turn_id": tid, "request_id": rid, "mode": mode,
                    "message": question, "context": context, "memory": memory,
                    "active_state": dict(memory.get("active_state") or {}),
                    "clarification": clarification, "clarify_count": count, "decisions": decisions,
                    "tasks": [], "batch": [], "batch_id": 0, "observations": [], "evidence_map": {},
                    "evidence_records": [], "findings": {}, "outputs": [], "steps": steps, "trace": [],
                }
                interrupted = None
                stream = self.graph.astream(
                    graph_input, config=config, stream_mode=["custom", "updates"], subgraphs=True,
                )
                async with aclosing(stream):
                    async for namespace, kind, payload in stream:
                        if not isinstance(payload, dict):
                            continue
                        if kind == "custom":
                            if payload.get("type") == "step":
                                steps = upsert_step(steps, {k: v for k, v in payload.items() if k != "type"})
                                collector["steps"] = steps
                            yield payload
                        elif not namespace and kind == "updates" and "__interrupt__" in payload:
                            interrupted = _extract_interrupt_payload(payload["__interrupt__"])

                snapshot = await self.graph.aget_state(config)
                values = dict(getattr(snapshot, "values", {}) or {})
                if (values.get("session_id"), values.get("turn_id"), values.get("request_id")) != (sid, tid, rid):
                    finished = True
                    raise ValueError("轮次断点身份不一致")
                if interrupted is not None:
                    clarify = ClarifyPayload.model_validate(interrupted)
                    step = build_step_event(
                        "clarify_gate", "running", detail=clarify.question, title="歧义澄清确认",
                        tags=["等待确认"],
                    )
                    step.update(role="main", task_id=None, attempt=1)
                    yield step
                    steps = upsert_step(steps, {k: v for k, v in step.items() if k != "type"})
                    paused = ChatTurnData(
                        session_id=sid, turn_id=tid, intent="clarify", status="clarify", mode=mode,
                        graph_version="unified", answer=clarify.question, clarify=clarify, steps=steps,
                        snapshot={"context": context, "question": question},
                    )
                    yield complete(paused.model_dump(), values, pause={
                        "turn_id": tid, "original_message": question, "context": context,
                        "clarify": clarify.model_dump(), "clarify_count": count, "clarification": clarification,
                        "active_state": values.get("active_state") or {}, "decisions": values.get("decisions", 0),
                    })
                else:
                    raw = dict(values.get("data") or {})
                    if steps:
                        raw["steps"] = steps
                    yield complete(raw, values)
        except TimeoutError:
            yield interrupted_result("部分任务执行超时") or build_error_event(
                code="QUERY_TIMEOUT", message="智能问数执行超时，请缩小查询范围后重试",
                request_id=rid, retryable=True,
            )
        except Exception:
            logger.exception("Chat turn failed (request_id=%s)", rid)
            yield build_error_event(
                code="INTERNAL_ERROR", message="智能问数执行失败，请稍后重试", request_id=rid, retryable=True,
            )
        finally:
            try:
                if not finished:
                    interrupted_result("本次回答已中断")
            finally:
                _delete_thread_safe(self.checkpointer, make_thread_id(sid, tid))
                try:
                    turn_usage.reset(usage_token)
                except ValueError:
                    pass  # async generator finalized in a separate context

    async def handle_turn(
        self,
        request: ChatTurnRequest,
        request_id: str | None = None,
        *,
        _reserved: bool = False,
    ) -> ChatTurnResponse:
        """Execute a single QA turn by consuming `stream_turn` (single unified code path)."""
        final_event: dict[str, Any] | None = None
        error_event: dict[str, Any] | None = None

        async for ev in self.stream_turn(request, request_id=request_id, _reserved=_reserved):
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
