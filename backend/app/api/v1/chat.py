"""Multi-turn intelligent QA endpoint: POST /api/v1/chat/turn (Owned by Role C, 1 op per v1.2 §10.6)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from app.agents.graph.events import build_error_event
from app.agents.orchestrator import ChatTurnError, get_default_orchestrator
from app.agents.storage import get_chat_history_store
from app.schemas.chat import ChatTurnRequest
from app.schemas.common import ErrorDetail, ErrorEnvelope, new_request_id, shanghai_now_iso

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_SEC = 5.0
DEFAULT_TURN_DATE = "2026-09-07"


class ChatTurnPatchRequest(BaseModel):
    view: dict[str, Any] | None = None
    favorite: bool | None = None


def _extract_turn_date(
    payload: ChatTurnRequest,
    result: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> str:
    # A resumed or relative-time request may carry a different date picker value.
    # The server-resolved business date always wins over the display default.
    snapshot = result.get("snapshot") or {}
    for source in (snapshot.get("slots"), snapshot.get("context"), result.get("link")):
        if isinstance(source, dict):
            day = source.get("data_date") or source.get("date")
            if isinstance(day, str) and day.strip():
                return day.strip()
    direct_date = getattr(payload, "date", None)
    if isinstance(direct_date, str) and direct_date.strip():
        return direct_date.strip()

    ctx = payload.context
    if isinstance(ctx, dict):
        ctx_date = ctx.get("date")
    else:
        ctx_date = getattr(ctx, "date", None)
    if isinstance(ctx_date, str) and ctx_date.strip():
        return ctx_date.strip()

    semantic = result.get("semantic")
    if isinstance(semantic, dict):
        filters = semantic.get("filters")
        if isinstance(filters, dict):
            fdate = filters.get("data_date") or filters.get("date")
            if isinstance(fdate, str) and fdate.strip():
                return fdate.strip()

    if isinstance(meta, dict):
        dt_val = meta.get("data_time")
        if isinstance(dt_val, str) and len(dt_val.strip()) >= 10 and dt_val.strip()[4:5] == "-":
            return dt_val.strip()[:10]

    return DEFAULT_TURN_DATE


def _persist_turn_safely(
    *,
    payload: ChatTurnRequest,
    turn_id: str,
    result: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> None:
    try:
        turn_date = _extract_turn_date(payload, result, meta)
        get_chat_history_store().save_turn(
            session_id=payload.session_id,
            turn_id=turn_id,
            question=payload.message,
            date=turn_date,
            result=result,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to persist chat turn %s (session=%s): %s", turn_id, payload.session_id, exc)


async def _intercept_final_and_persist(
    events: AsyncIterator[dict[str, Any]],
    payload: ChatTurnRequest,
) -> AsyncIterator[dict[str, Any]]:
    """Ensure `final` event carries a non-empty `turn_id` and is saved to SQLite before yielding."""
    async for event in events:
        if isinstance(event, dict) and event.get("type") == "final":
            data = event.get("data")
            if isinstance(data, dict):
                turn_id = str(data.get("turn_id") or "").strip() or new_request_id()
                data["turn_id"] = turn_id
                _persist_turn_safely(
                    payload=payload,
                    turn_id=turn_id,
                    result=data,
                    meta=event.get("meta") if isinstance(event.get("meta"), dict) else None,
                )
        yield event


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
    - Emits `{"type": "heartbeat", "t": ...}` when idle longer than `every` seconds.
    - Guarantees **at most and at least one** terminal event (`final` or `error`) per stream.
    - Cancels unfinished `pending` and calls `aclose()` on the underlying iterator in `finally`.
    """
    rid = request_id or new_request_id()
    interval = max(0.01, float(every))
    it = _single_task_stream(events).__aiter__()
    pending: asyncio.Task[dict[str, Any]] | None = asyncio.create_task(anext(it))
    terminal_emitted = False

    try:
        while pending is not None:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield _dump_ndjson_line({"type": "heartbeat", "t": shanghai_now_iso()})
                continue

            task = pending
            pending = None
            try:
                event = task.result()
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
    """Execute one QA turn, negotiating JSON `{meta, data}` vs `application/x-ndjson` streaming."""
    orc = get_default_orchestrator()
    rid = getattr(request.state, "request_id", None) or new_request_id()
    accept = request.headers.get("accept", "").lower()

    if "application/x-ndjson" in accept:
        persisted_stream = _intercept_final_and_persist(orc.stream_turn(payload, rid), payload)
        return StreamingResponse(
            with_heartbeat(persisted_stream, every=DEFAULT_HEARTBEAT_SEC, request_id=rid),
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    try:
        response = await orc.handle_turn(payload, rid)
        dumped = response.model_dump()
        data = dumped.get("data")
        if isinstance(data, dict):
            turn_id = str(data.get("turn_id") or "").strip() or new_request_id()
            data["turn_id"] = turn_id
            _persist_turn_safely(
                payload=payload,
                turn_id=turn_id,
                result=data,
                meta=dumped.get("meta") if isinstance(dumped.get("meta"), dict) else None,
            )
        return dumped
    except ChatTurnError as exc:
        body = ErrorEnvelope(
            error=ErrorDetail(
                code=exc.code,
                message=exc.message,
                request_id=exc.request_id or rid,
                retryable=exc.retryable,
            )
        )
        return JSONResponse(status_code=exc.status_code, content=body.model_dump())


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


@router.delete("/sessions/{session_id}", include_in_schema=False)
async def delete_chat_session(session_id: str) -> dict[str, Any]:
    """Delete a persisted chat session and cascade-remove its turns."""
    deleted = get_chat_history_store().delete_session(session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    orchestrator = get_default_orchestrator()
    orchestrator.memory_index.delete_session(session_id, orchestrator.checkpointer)
    return {"data": {"deleted": True, "session_id": session_id}}


@router.patch("/turns/{turn_id}", include_in_schema=False)
async def patch_chat_turn(turn_id: str, payload: ChatTurnPatchRequest) -> dict[str, Any]:
    """Update persisted chart view config and/or favorite flag for a turn."""
    updated = get_chat_history_store().patch_turn(
        turn_id,
        view=payload.view,
        favorite=payload.favorite,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"对话轮次不存在：{turn_id}")
    return {"data": {"turn": updated}}
