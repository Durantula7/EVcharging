from __future__ import annotations

import asyncio
import logging
import time
import contextlib
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

import app.agents.hive.mysql_ro as _mysql_ro_preload
from app.agents.llm import LLMClient, turn_usage
from app.agents.semantic.dimensions import StreetCache, get_default_street_cache
from app.agents.settings import AgentSettings, get_agent_settings
from app.agents.storage import get_chat_history_store
from app.agents.runtime.execution import Access, Budget, new_id
from app.agents.conversation.turn import Turn
from app.data_sources.ports import DataSourcePorts
from app.schemas.chat import ChatTurnData, ChatTurnRequest, ChatTurnResponse, ModelUsage
from app.schemas.common import Meta, new_request_id

logger = logging.getLogger(__name__)
MAX_CLARIFY_ROUNDS = 2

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


EXPIRED_MESSAGE = "澄清上下文已过期或已完成，请重新提交原问题。"


@contextmanager
def exclusive_session(session_id: str, request_id: str) -> Iterator[str]:
    """Share a short-lived reservation across workers using the same chat store."""
    sid = session_id.strip()
    if not sid:
        raise ChatTurnError(
            code="VALIDATION_ERROR", message="会话标识不能为空", request_id=request_id, status_code=422,
        )
    store = get_chat_history_store()
    owner = new_id()
    if not store.claim_session(sid, owner, get_agent_settings().chat_turn_timeout_sec + 30):
        raise ChatTurnError(
            code="SESSION_BUSY", message="这个会话正在回答另一条问题，请稍后重试。",
            request_id=request_id, status_code=409, retryable=True,
        )
    try:
        yield owner
    finally:
        store.release_session(sid, owner)


def valid_pause(pause: dict[str, Any], turn_id: str) -> bool:
    return bool(
        pause.get("turn_id") == turn_id and pause.get("clarify") and pause.get("original_message")
        and pause.get("expires", 0) > time.time()
        and int(pause.get("clarify_count") or 0) < MAX_CLARIFY_ROUNDS
    )



def validate_session(request, rid):
    store = get_chat_history_store()
    sid = request.session_id
    if store.is_archived(sid):
        raise ChatTurnError(code="SESSION_ARCHIVED", message="历史会话仅供回看，请新建对话。",
                            request_id=rid, status_code=409)
    try:
        existing = store.previous_request(request)
    except ValueError as exc:
        raise ChatTurnError(code="IDEMPOTENCY_CONFLICT", message=str(exc),
                            request_id=rid, status_code=409) from exc
    if existing:
        return existing
    if request.focus_ref or request.resume or request.followup:
        memory = store.get_session_memory(sid) or {}
        if request.focus_ref:
            ref = request.focus_ref
            item = memory.get("active_state", {}).get("index", {}).get(ref.result_id) or {}
            if item.get("turn_id") != ref.turn_id or item.get("expires",0) <= time.time():
                raise ChatTurnError(code="INVALID_FOCUS", message="所选结果不存在或已过期。",
                                    request_id=rid, status_code=409)
        if request.resume or request.followup:
            pause = memory.get("pause") or {}
            r = request.resume or request.followup
            ids = {o["id"] for o in (pause.get("clarify") or {}).get("options", [])}
            if (not valid_pause(pause, r.turn_id) or bool(request.followup) != bool(pause.get("partial"))
                    or (r.choice_id and r.choice_id not in ids)
                    or (r.text and not pause["clarify"].get("allow_free_text", True))):
                raise ChatTurnError(code="PAUSE_EXPIRED", message=EXPIRED_MESSAGE, request_id=rid, status_code=409)


def metadata(data, rid):
    sources = [s for c in data.outputs for s in c.sources]
    modes = {s.mode for s in sources}
    mode = next((m for m in ("mock", "placeholder", "replay") if m in modes), "real")
    return Meta(request_id=rid, source=",".join(dict.fromkeys(s.name for s in sources)) or "conversation",
                mode=mode, data_time=next((s.data_time for s in sources if s.data_time), None),
                status={"partial":"partial", "failed":"unavailable"}.get(data.status, "ok")).model_dump()


class AgentOrchestrator:
    def __init__(
        self,
        ports: DataSourcePorts | None = None,
        *,
        decide=None,
        llm_client: LLMClient | None = None,
        settings: AgentSettings | None = None,
        street_cache: StreetCache | None = None,
    ) -> None:
        self.settings = settings or get_agent_settings()
        if ports is None and self.settings.sample_sources:
            from app.agents.local_ports import DevelopmentPorts

            ports = DevelopmentPorts(self.settings)
        elif ports is None:
            ports = _mysql_ro_preload.AgentPorts(settings=self.settings)
        self.ports = ports
        self.decide = decide
        self.llm_client = llm_client or LLMClient.from_settings(self.settings)
        self.street_cache = street_cache or get_default_street_cache()
        self._prewarm_task: asyncio.Task | None = None

    async def prewarm(self) -> dict[str, Any]:
        """Best-effort warm-up of the real HBase connection for the default orchestrator."""
        warm = getattr(self.ports, "prewarm_hbase", None)
        if not callable(warm):
            return {"ok": False, "reason": "unsupported", "connect_ms": 0.0, "elapsed_ms": 0.0}
        try:
            return await warm()
        except Exception as exc:  # noqa: BLE001 - warm-up is an optimization, never startup-critical
            logger.info("agent prewarm skipped: %s", type(exc).__name__)
            return {"ok": False, "reason": type(exc).__name__, "connect_ms": 0.0, "elapsed_ms": 0.0}

    def schedule_prewarm(self) -> None:
        if self._prewarm_task is not None and not self._prewarm_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._prewarm_task = loop.create_task(self.prewarm(), name="prewarm-agent-sources")

    async def stream_turn(self, request: ChatTurnRequest, request_id: str | None = None,
                          *, _reserved: str | None = None) -> AsyncIterator[dict[str, Any]]:
        rid = request_id or new_request_id()
        sid, tid = request.session_id, request.resume.turn_id if request.resume else new_id()
        with (nullcontext(_reserved) if _reserved else exclusive_session(sid, rid)) as owner:
            existing = validate_session(request, rid)
            if existing:
                row = get_chat_history_store().get_turn(sid, existing)
                data = ChatTurnData.model_validate(row["result"])
                ids = dict(request_id=rid, session_id=sid, turn_id=existing)
                yield dict(type="start", contract_version=2, **ids)
                yield dict(type="final", meta=metadata(data,rid), data=data.model_dump(mode="json"), **ids)
                return
            queue = asyncio.Queue()
            ids = dict(request_id=rid, session_id=sid, turn_id=tid)
            budget = Budget(Access(sid, tid), self.settings, ModelUsage().model_dump(),
                            time.monotonic()+self.settings.chat_turn_timeout_sec)

            def emit(kind, **fields):
                queue.put_nowait(dict(type=kind, **ids, **fields))

            turn = Turn(self, budget, request, emit)
            turn.history.owner = owner

            async def drive():
                token = turn_usage.set(budget.usage)
                try:
                    reason = None
                    try:
                        async with asyncio.timeout_at(budget.deadline):
                            await turn.run()
                    except asyncio.CancelledError:
                        budget.cancelled = True
                        turn.finish("已取消。")
                        raise
                    except TimeoutError:
                        reason = "本轮超时，未完成的部分已停止。"
                    except Exception:
                        logger.exception("p2 turn failed request=%s", rid)
                        reason = "本轮未能完成，请稍后重试。"
                    data = turn.finish(reason)
                    emit("final", meta=metadata(data,rid), data=data.model_dump(mode="json"))
                except Exception:
                    logger.exception("p2 failed to persist request=%s", rid)
                    emit("error", error=dict(code="INTERNAL_ERROR", message="保存结果失败。", request_id=rid, retryable=True))
                finally:
                    turn_usage.reset(token)

            emit("start", contract_version=2)
            task = asyncio.create_task(drive())
            try:
                while True:
                    event = await queue.get()
                    yield event
                    if event["type"] in {"final","error"}:
                        return
            finally:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def handle_turn(
        self,
        request: ChatTurnRequest,
        request_id: str | None = None,
        *,
        _reserved: str | None = None,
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
        # Kick off connection warm-up while the first turn's planning/model call
        # is still in flight; if it is not ready yet, routing prices HBase cold.
        _DEFAULT_ORCHESTRATOR.schedule_prewarm()
    return _DEFAULT_ORCHESTRATOR
