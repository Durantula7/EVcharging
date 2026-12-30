"""FastAPI application factory, lifespan hooks, and v1.2 §10.2 error/timing middleware.

Owned by: Role B.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from app.api.router import api_router
from app.config import get_settings
from app.db import DatabaseManager
from app.schemas.common import ErrorDetail, ErrorEnvelope, new_request_id


def _get_request_id(request: Request) -> str:
    existing = getattr(request.state, "request_id", None)
    if existing:
        return existing
    rid = request.headers.get("X-Request-Id") or new_request_id()
    request.state.request_id = rid
    return rid


_STATUS_CODE_MAP: dict[int, str] = {
    400: "BAD_REQUEST",
    403: "READ_ONLY_REJECTED",
    404: "NOT_FOUND",
    422: "VALIDATION_ERROR",
    501: "NOT_IMPLEMENTED",
    503: "DATA_SOURCE_UNAVAILABLE",
    504: "QUERY_TIMEOUT",
}


def create_app() -> FastAPI:
    """Create and configure the unified `/api/v1` FastAPI application (27 operations)."""
    settings = get_settings()
    db_manager = DatabaseManager(settings=settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        from app.data_sources.ports import get_default_ports

        db_manager.init_pools()
        _app.state.db = db_manager
        _app.state.ports = get_default_ports()
        try:
            yield
        finally:
            db_manager.close_pools()
            try:
                from app.agents.hive.warehouse import close_all_hive_pools

                close_all_hive_pools()
            except Exception:  # noqa: BLE001 - shutdown cleanup must not block app exit
                pass

    app = FastAPI(
        title="Shanghai EV Charging Monitoring Platform API",
        version="1.2.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Compress the large JSON payloads (realtime heatmap ~0.7 MB, history day snapshot ~4 MB).
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    @app.middleware("http")
    async def attach_request_headers(request: Request, call_next):
        request_id = _get_request_id(request)
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Elapsed-Ms"] = f"{elapsed_ms:.2f}"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        rid = _get_request_id(request)
        retryable = exc.status_code in (503, 504)
        code = _STATUS_CODE_MAP.get(exc.status_code, f"HTTP_{exc.status_code}")
        body = ErrorEnvelope(
            error=ErrorDetail(
                code=code,
                message=str(exc.detail),
                request_id=rid,
                retryable=retryable,
            )
        )
        return JSONResponse(status_code=exc.status_code, content=body.model_dump())

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, _exc: RequestValidationError) -> JSONResponse:
        rid = _get_request_id(request)
        body = ErrorEnvelope(
            error=ErrorDetail(
                code="VALIDATION_ERROR",
                message="请求参数校验失败，请检查日期、时段或过滤参数",
                request_id=rid,
                retryable=False,
            )
        )
        return JSONResponse(status_code=422, content=body.model_dump())

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, _exc: Exception) -> JSONResponse:
        rid = _get_request_id(request)
        body = ErrorEnvelope(
            error=ErrorDetail(
                code="INTERNAL_ERROR",
                message="服务内部错误，请稍后重试",
                request_id=rid,
                retryable=True,
            )
        )
        return JSONResponse(status_code=500, content=body.model_dump())

    app.include_router(api_router)
    return app


app = create_app()
