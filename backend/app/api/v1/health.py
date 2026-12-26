"""Health check endpoint (Shared Base)."""

from __future__ import annotations

from fastapi import APIRouter

from app.cache import app_cache
from app.config import get_settings
from app.schemas.common import ApiResponse, HealthData, Meta

router = APIRouter(tags=["health"])


@router.get("/healthz", response_model=ApiResponse[HealthData])
def healthz() -> ApiResponse[HealthData]:
    """Return service health, active dual-mode flags, and raw data accessibility."""
    settings = get_settings()
    data_dir = settings.resolved_raw_data_dir
    raw_available = (data_dir / "dim").is_dir() and (data_dir / "ods").is_dir()

    return ApiResponse(
        meta=Meta(source="backend.healthz", placeholder=False),
        data=HealthData(
            status="ok",
            run_mode=settings.run_mode,
            realtime_source_mode=settings.realtime_source_mode,
            forecast_mode=settings.forecast_mode,
            llm_enabled=settings.llm_enabled,
            hbase_enabled=settings.hbase_enabled,
            raw_data_available=raw_available,
            cache_entries=app_cache.size,
        ),
    )
