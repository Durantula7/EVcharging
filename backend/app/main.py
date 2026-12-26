"""FastAPI application factory, lifecycle hooks, and unified error/timing middleware.

Owned by: Shared Base (A / B / C co-maintained).
"""

from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.router import api_router
from app.config import get_settings
from app.db import DatabaseManager
from app.schemas.common import ErrorResponse


def create_app() -> FastAPI:
    """Create and configure the unified FastAPI application."""
    settings = get_settings()
    db_manager = DatabaseManager(settings=settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db_manager.init_pools()
        _app.state.db = db_manager
        try:
            yield
        finally:
            db_manager.close_pools()

    app = FastAPI(
        title="Shanghai EV Charging Monitoring API (P1-P4)",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def attach_request_headers(request: Request, call_next):
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Elapsed-Ms"] = f"{elapsed_ms:.2f}"
        return response

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        body = ErrorResponse(
            code=f"HTTP_{exc.status_code}",
            message=str(exc.detail),
            detail=exc.detail,
        )
        return JSONResponse(status_code=exc.status_code, content=body.model_dump())

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        body = ErrorResponse(
            code="VALIDATION_ERROR",
            message="Request parameter validation failed",
            detail=exc.errors(),
        )
        return JSONResponse(status_code=422, content=body.model_dump())

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
        body = ErrorResponse(
            code="INTERNAL_ERROR",
            message="Internal server error",
            detail=None,
        )
        return JSONResponse(status_code=500, content=body.model_dump())

    app.include_router(api_router)
    return app


app = create_app()
