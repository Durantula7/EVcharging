"""Health check endpoint: GET /api/v1/health (Owned by Role B, v1.2 §10.3)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.cache import app_cache
from app.config import get_settings
from app.schemas.common import ApiResponse, HealthData, Meta, SourceProbe, new_request_id

router = APIRouter(tags=["health"])


@router.get("/health", response_model=ApiResponse[HealthData])
def health(request: Request) -> ApiResponse[HealthData]:
    """Always returns HTTP 200; reports `degraded` + `meta.status=partial` when required deps are offline."""
    settings = get_settings()
    data_dir = settings.resolved_raw_data_dir
    raw_ok = (data_dir / "dim").is_dir() and (data_dir / "ods").is_dir()
    db_mgr = getattr(request.app.state, "db", None)
    mysql_ok = bool(db_mgr and db_mgr.rw_pool_ready)
    hbase_ok = bool(db_mgr and db_mgr.hbase_ready)
    rid = getattr(request.state, "request_id", None) or new_request_id()

    sources: list[SourceProbe] = [
        SourceProbe(
            name="mysql",
            connected=mysql_ok,
            mode="real" if mysql_ok else "mock",
            detail="已连接" if mysql_ok else "未初始化或容器未启动",
        ),
        SourceProbe(
            name="hive",
            connected=False,
            mode="real" if settings.run_mode == "cluster" else "mock",
            detail="本地模式使用离线 ETL 替代" if settings.run_mode == "local" else "待探测",
        ),
        SourceProbe(
            name="hbase",
            connected=hbase_ok,
            mode="real" if hbase_ok else "mock",
            detail="已连接" if hbase_ok else ("未启用（自动降级 MySQL）" if not settings.hbase_enabled else "未连接"),
        ),
        SourceProbe(
            name="kafka",
            connected=False,
            mode="replay" if settings.realtime_source_mode == "replay" else "real",
            detail=f"mode={settings.realtime_source_mode}",
        ),
        SourceProbe(
            name="flink",
            connected=False,
            mode="replay" if settings.realtime_source_mode == "replay" else "real",
            detail=f"mode={settings.realtime_source_mode}",
        ),
        SourceProbe(
            name="llm",
            connected=False,
            mode="real" if settings.llm_enabled else "mock",
            detail="已启用 OpenAI 兼容端点" if settings.llm_enabled else "未启用（走规则模板主路径）",
        ),
    ]

    all_required_ready = raw_ok and mysql_ok
    health_status = "ok" if all_required_ready else "degraded"
    meta_status = "ok" if all_required_ready else "partial"

    return ApiResponse(
        meta=Meta(
            request_id=rid,
            status=meta_status,
            source="evcharging-api.health",
            mode="real",
            stale=False,
            placeholder=False,
        ),
        data=HealthData(
            status=health_status,
            service="evcharging-api",
            version="1.2.0",
            run_mode=settings.run_mode,
            realtime_source_mode=settings.realtime_source_mode,
            forecast_mode=settings.forecast_mode,
            llm_enabled=settings.llm_enabled,
            hbase_enabled=settings.hbase_enabled,
            raw_data_available=raw_ok,
            cache_entries=app_cache.size,
            sources=sources,
        ),
    )
