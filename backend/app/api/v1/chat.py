"""Multi-turn intelligent QA endpoint: POST /api/v1/chat/turn (Owned by Role C, 1 op per v1.2 §10.6)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.agents.graph.events import build_error_event
from app.agents.orchestrator import ChatTurnError, get_default_orchestrator
from app.schemas.chat import ChatTurnRequest
from app.schemas.common import ErrorDetail, ErrorEnvelope, new_request_id, shanghai_now_iso

router = APIRouter(prefix="/chat", tags=["chat"])

DEFAULT_HEARTBEAT_SEC = 5.0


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
        return StreamingResponse(
            with_heartbeat(orc.stream_turn(payload, rid), every=DEFAULT_HEARTBEAT_SEC, request_id=rid),
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    try:
        response = await orc.handle_turn(payload, rid)
        return response.model_dump()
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
