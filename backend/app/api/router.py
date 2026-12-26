"""Central `/api/v1` public router registration (Owned by Role B).

Mounts exactly 27 business operations per 开发与协作指南.md v1.2 §10:
- Role B (18): health (1) + meta (1) + history (9) + realtime (7)
- Role C (9):  forecast (8) + chat (1)
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import chat, forecast, health, history, meta, realtime

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health.router)
api_router.include_router(meta.router)
api_router.include_router(history.router)
api_router.include_router(realtime.router)
api_router.include_router(forecast.router)
api_router.include_router(chat.router)
