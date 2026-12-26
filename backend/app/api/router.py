"""Central public router registration (Shared Base).

Aggregates:
- Shared Base: health, history (P1), realtime (P3)
- Role B:      forecast (P4) -> app.api.v1.forecast
- Role C:      chat (P2)     -> app.api.v1.chat
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import chat, forecast, health, history, realtime

api_router = APIRouter(prefix="/api")
api_router.include_router(health.router)
api_router.include_router(history.router)
api_router.include_router(realtime.router)
api_router.include_router(forecast.router)
api_router.include_router(chat.router)
