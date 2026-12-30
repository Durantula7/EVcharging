"""Multi-turn intelligent QA endpoint: POST /api/v1/chat/turn (1 OpenAPI op + session history routes)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import ExitStack
from typing import Any

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from app.agents.orchestrator import (
    EXPIRED_MESSAGE, ChatTurnError, exclusive_session, get_default_orchestrator, validate_session,
)
from app.agents.storage import get_chat_history_store
from app.schemas.chat import ChatTurnRequest
from app.schemas.common import ErrorDetail, ErrorEnvelope, new_request_id, shanghai_now_iso

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_SEC = 5.0


class ChatTurnPatchRequest(BaseModel):
    view: dict[str, Any] | None = None
    favorite: bool | None = None
    cancel_pause: bool = False
    session_id: str | None = None


class _TurnResponse(StreamingResponse):
    """Own the session until upstream cleanup, including failure before the first chunk."""

    def __init__(self, content: AsyncIterator[str], reservation: ExitStack) -> None:
        super().__init__(
            content, media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self.reservation = reservation

    async def __call__(self, scope, receive, send) -> None:
        with self.reservation:
            try:
                await super().__call__(scope, receive, send)
            finally:
                with CancelScope(shield=True):
                    await self.body_iterator.aclose()


def _error_response(exc: ChatTurnError) -> JSONResponse:
    body = ErrorEnvelope(error=ErrorDetail(
        code=exc.code, message=exc.message, request_id=exc.request_id, retryable=exc.retryable,
    ))
    return JSONResponse(status_code=exc.status_code, content=body.model_dump())


def _dump_ndjson_line(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"


async def _single_task_stream(events: AsyncIterator[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    """Pump an async iterator from one persistent asyncio.Task so `asyncio.timeout` stays bound."""
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1)

    async def _drain() -> None:
        it = events.__aiter__()
        try:
            while True:
                ev = await anext(it)
                await queue.put(("item", ev))
        except StopAsyncIteration:
            await queue.put(("done", None))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            await queue.put(("exc", exc))
        finally:
            aclose = getattr(it, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except BaseException:
                    pass

    task = asyncio.create_task(_drain())
    try:
        while True:
            kind, payload = await queue.get()
            if kind == "item":
                yield payload
            elif kind == "done":
                break
            elif kind == "exc":
                raise payload
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass


async def with_heartbeat(
    events: AsyncIterator[dict[str, Any]],
    every: float = DEFAULT_HEARTBEAT_SEC,
    request_id: str | None = None,
) -> AsyncIterator[str]:
    """Wrap an async event iterator with periodic NDJSON heartbeats without cancelling `anext`.

    Guarantees:
    - Keeps a single pending `anext` task alive across heartbeat intervals (`asyncio.wait`).
    - Pumps the upstream iterator on a single persistent task so `asyncio.timeout` works across yields.
    - Emits `{**ids, "type": "heartbeat", "t": ...}` when idle longer than `every` seconds.
    - Guarantees **at most and at least one** terminal event (`final` or `error`) per stream.
    - Cancels unfinished `pending` and calls `aclose()` on the underlying iterator in `finally`.
    """
    rid = request_id or new_request_id()
    ids = {"request_id":rid}

    def build_error_event(**error):
        return {"type":"error", **ids, "error":error}

    interval = max(0.01, float(every))
    it = _single_task_stream(events).__aiter__()
    pending: asyncio.Task[dict[str, Any]] | None = asyncio.create_task(anext(it))
    terminal_emitted = False

    try:
        while pending is not None:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield _dump_ndjson_line({**ids, "type": "heartbeat", "t": shanghai_now_iso()})
                continue

            task = pending
            pending = None
            try:
                event = task.result()
                ids.update({k:event[k] for k in ("request_id","session_id","turn_id") if k in event})
            except StopAsyncIteration:
                break
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                if not terminal_emitted:
                    terminal_emitted = True
                    yield _dump_ndjson_line(
                        build_error_event(
                            code="QUERY_TIMEOUT",
                            message="智能问数执行超时，请缩小查询范围后重试",
                            request_id=rid,
                            retryable=True,
                        )
                    )
                return
            except ChatTurnError as exc:
                if not terminal_emitted:
                    terminal_emitted = True
                    yield _dump_ndjson_line(
                        build_error_event(
                            code=exc.code,
                            message=exc.message,
                            request_id=exc.request_id or rid,
                            retryable=exc.retryable,
                        )
                    )
                return
            except Exception:
                if not terminal_emitted:
                    terminal_emitted = True
                    yield _dump_ndjson_line(
                        build_error_event(
                            code="INTERNAL_ERROR",
                            message="智能问数流式输出异常，请稍后重试",
                            request_id=rid,
                            retryable=True,
                        )
                    )
                return

            ev_type = event.get("type") if isinstance(event, dict) else None
            if ev_type in ("final", "error") and terminal_emitted:
                continue

            try:
                line = _dump_ndjson_line(event)
            except Exception:
                if not terminal_emitted:
                    terminal_emitted = True
                    yield _dump_ndjson_line(
                        build_error_event(
                            code="INTERNAL_ERROR",
                            message="流式结果序列化失败，请稍后重试",
                            request_id=rid,
                            retryable=True,
                        )
                    )
                return

            if ev_type in ("final", "error"):
                terminal_emitted = True

            yield line

            if terminal_emitted:
                break

            pending = asyncio.create_task(anext(it))

        if not terminal_emitted:
            terminal_emitted = True
            yield _dump_ndjson_line(
                build_error_event(
                    code="INTERNAL_ERROR",
                    message="智能问数未返回终止事件，请稍后重试",
                    request_id=rid,
                    retryable=True,
                )
            )
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            try:
                await pending
            except BaseException:
                pass
        aclose = getattr(it, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except BaseException:
                pass


@router.post("/turn", response_model=None)
async def post_chat_turn(payload: ChatTurnRequest, request: Request):
    """Execute one QA turn, negotiating JSON `{meta, data}` vs `application/x-ndjson` streaming.

    Turn persistence & session memory updates are owned inside `AgentOrchestrator.stream_turn`.
    """
    orc = get_default_orchestrator()
    rid = getattr(request.state, "request_id", None) or new_request_id()
    accept = request.headers.get("accept", "").lower()

    try:
        with ExitStack() as reservation:
            owner = reservation.enter_context(exclusive_session(payload.session_id, rid))
            validate_session(payload, rid)
            if "application/x-ndjson" in accept:
                events = orc.stream_turn(payload, rid, _reserved=owner)
                return _TurnResponse(
                    with_heartbeat(events, every=DEFAULT_HEARTBEAT_SEC, request_id=rid),
                    reservation.pop_all(),
                )
            response = await orc.handle_turn(payload, rid, _reserved=owner)
            return response.model_dump()
    except ChatTurnError as exc:
        return _error_response(exc)


@router.get("/sessions", include_in_schema=False)
async def list_chat_sessions(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
    """List persisted chat sessions ordered by most recently updated."""
    sessions = get_chat_history_store().list_sessions(limit=limit)
    return {"data": {"sessions": sessions}}


@router.get("/sessions/{session_id}", include_in_schema=False)
async def get_chat_session(session_id: str) -> dict[str, Any]:
    """Fetch a single persisted chat session with all ordered turns."""
    session = get_chat_history_store().get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return {"data": {"session": session}}


@router.delete("/sessions/{session_id}", include_in_schema=False, response_model=None)
async def delete_chat_session(session_id: str, request: Request):
    """Delete a persisted chat session and cascade-remove its turns, memory, and evidence."""
    rid = getattr(request.state, "request_id", None) or new_request_id()
    try:
        with exclusive_session(session_id, rid):
            deleted = get_chat_history_store().delete_session(session_id)
    except ChatTurnError as exc:
        return _error_response(exc)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return {"data": {"deleted": True, "session_id": session_id}}


@router.patch("/turns/{turn_id}", include_in_schema=False, response_model=None)
async def patch_chat_turn(turn_id: str, payload: ChatTurnPatchRequest, request: Request):
    """Update persisted chart view config and/or favorite flag for a turn."""
    rid = getattr(request.state, "request_id", None) or new_request_id()
    store = get_chat_history_store()
    if payload.cancel_pause:
        sid = (payload.session_id or "").strip()
        try:
            with exclusive_session(sid, rid):
                if sid and store.is_archived(sid):
                    raise ChatTurnError(
                        code="SESSION_ARCHIVED", message="历史会话仅供回看，不支持修改。",
                        request_id=rid, status_code=409,
                    )
                updated = store.cancel_pause(sid, turn_id)
                if not updated:
                    raise ChatTurnError(
                        code="PAUSE_EXPIRED", message=EXPIRED_MESSAGE, request_id=rid, status_code=409,
                    )
                return {"data": {"turn": updated}}
        except ChatTurnError as exc:
            return _error_response(exc)
    turn_sid = store.get_turn_session_id(turn_id)
    if turn_sid is None:
        raise HTTPException(status_code=404, detail=f"对话轮次不存在：{turn_id}")
    if store.is_archived(turn_sid):
        return _error_response(ChatTurnError(
            code="SESSION_ARCHIVED", message="历史会话仅供回看，不支持修改。",
            request_id=rid, status_code=409,
        ))
    updated = store.patch_turn(
        turn_id,
        view=payload.view,
        favorite=payload.favorite,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"对话轮次不存在：{turn_id}")
    return {"data": {"turn": updated}}
