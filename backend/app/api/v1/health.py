"""Health check endpoint: GET /api/v1/health (Role B, v1.2 §10.3).

Always returns HTTP 200; dependency probes are real (MySQL, HBase, Kafka TCP,
Flink REST) and reported honestly in `data.sources[]`.
"""

from __future__ import annotations

import socket
import urllib.request
import pymysql
from urllib.parse import urlparse

from fastapi import APIRouter, Request

from app.cache import app_cache
from app.config import Settings, get_settings
from app.schemas.common import ApiResponse, HealthData, Meta, SourceProbe, new_request_id

router = APIRouter(tags=["health"])


def _tcp_probe(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_host_port(value: str, default_port: int) -> tuple[str, int]:
    first = value.split(",")[0].strip()
    if ":" in first:
        host, port = first.rsplit(":", 1)
        try:
            return host or "127.0.0.1", int(port)
        except ValueError:
            pass
    return first or "127.0.0.1", default_port


def _probe_kafka(settings: Settings) -> bool:
    host, port = _parse_host_port(settings.kafka_bootstrap_servers, 9092)
    return _tcp_probe(host, port)


def _probe_flink(settings: Settings) -> bool:
    try:
        parsed = urlparse(settings.flink_rest_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not _tcp_probe(host, port, timeout=1.0):
            return False
        with urllib.request.urlopen(settings.flink_rest_url.rstrip("/") + "/overview", timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


@router.get("/health", response_model=ApiResponse[HealthData])
def health(request: Request) -> ApiResponse[HealthData]:
    """Return service status with real per-dependency probes (never raises)."""
    settings = get_settings()
    data_dir = settings.resolved_raw_data_dir
    raw_ok = (data_dir / "dim").is_dir() and (data_dir / "ods").is_dir()
    db_mgr = getattr(request.app.state, "db", None)
    mysql_ok = bool(db_mgr and db_mgr.rw_pool_ready)
    forecast_mode = "unavailable"
    if mysql_ok:
        from app.data_sources.mysql_repo import MySQLRepository
        from app.services.forecast.model import ROLLING
        db = MySQLRepository(readonly=True)
        try:
            row = db.fetch_one("SELECT placeholder FROM ads_forecast_metrics WHERE date=%s AND model_name=%s",
                               ("2026-09-07", ROLLING))
            if row:
                forecast_mode = "placeholder" if row["placeholder"] else "real"
        except (OSError, pymysql.MySQLError):
            pass  # The rest of the dashboard also works before a batch is published.
        finally:
            db.close()
    hbase_ok = bool(db_mgr and db_mgr.hbase_ready)
    rid = getattr(request.state, "request_id", None) or new_request_id()

    # LLM connectivity: use the cached JSON-mode probe result (populated by chat turns) so health
    # stays fast and never performs extra network I/O. Before the first probe, report "尚未探测".
    llm_connected = False
    llm_detail = "未启用（走规则模板主路径）"
    if settings.llm_enabled:
        llm_detail = "已启用 OpenAI 兼容端点（尚未探测）"
        try:
            from app.agents.llm import LLMClient, cached_json_mode_capability

            llm_client = LLMClient.from_settings()
            if not llm_client.is_configured:
                llm_detail = "LLM_ENABLED=true 但未配置有效 API Key"
            else:
                cap = cached_json_mode_capability(llm_client)
                if cap is not None:
                    llm_connected = bool(cap.available and cap.json_mode_supported)
                    llm_detail = cap.detail if llm_connected else f"LLM 已配置但不可用：{cap.detail}"
        except Exception as exc:  # noqa: BLE001
            llm_detail = f"LLM 探测状态不可用（{type(exc).__name__}）"

    hive_connected = bool(settings.hive_enabled) and _tcp_probe(settings.hive_host, settings.hive_port)
    kafka_connected = _probe_kafka(settings)
    flink_connected = _probe_flink(settings)
    realtime_live = settings.realtime_source_mode.lower() == "kafka_flink"
    # v1.2 §10.1: course data replayed through real Kafka/Flink is mode=replay (source kafka-flink.*);
    # an unreachable / unconfigured realtime dependency is reported as mock, never real.
    kafka_mode = "replay" if kafka_connected else "mock"
    flink_mode = "replay" if flink_connected else "mock"
    kafka_detail = (
        f"{settings.kafka_bootstrap_servers} {'reachable' if kafka_connected else 'unreachable'};"
        f" pipeline={settings.realtime_source_mode}; data=course replay"
    )
    flink_detail = (
        f"{settings.flink_rest_url} {'reachable' if flink_connected else 'unreachable'};"
        f" pipeline={settings.realtime_source_mode}; data=course replay"
    )

    sources: list[SourceProbe] = [
        SourceProbe(
            name="mysql",
            connected=mysql_ok,
            mode="real" if mysql_ok else "mock",
            detail="已连接" if mysql_ok else "未初始化或容器未启动",
        ),
        SourceProbe(
            name="hive",
            connected=hive_connected,
            mode="real" if hive_connected else "mock",
            detail=(
                f"{settings.hive_host}:{settings.hive_port} reachable (HiveServer2 NOSASL)"
                if hive_connected
                else ("HIVE_ENABLED=true 但 HiveServer2 不可达" if settings.hive_enabled else "HIVE_ENABLED=false，本地 MySQL 降级")
            ),
        ),
        SourceProbe(
            name="hbase",
            connected=hbase_ok,
            mode="real" if hbase_ok else "mock",
            detail="已连接" if hbase_ok else ("未启用（自动降级 MySQL）" if not settings.hbase_enabled else "未连接"),
        ),
        SourceProbe(
            name="kafka",
            connected=kafka_connected,
            mode=kafka_mode,
            detail=kafka_detail,
        ),
        SourceProbe(
            name="flink",
            connected=flink_connected,
            mode=flink_mode,
            detail=flink_detail,
        ),
        SourceProbe(
            name="llm",
            connected=llm_connected,
            mode="real" if settings.llm_enabled else "mock",
            detail=llm_detail,
        ),
    ]

    all_required_ready = raw_ok and mysql_ok
    if realtime_live:
        all_required_ready = all_required_ready and kafka_connected and flink_connected
    if settings.hbase_enabled:
        all_required_ready = all_required_ready and hbase_ok
    if settings.hive_enabled:
        all_required_ready = all_required_ready and hive_connected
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
            forecast_mode=forecast_mode,
            llm_enabled=settings.llm_enabled,
            hbase_enabled=settings.hbase_enabled,
            raw_data_available=raw_ok,
            cache_entries=app_cache.size,
            sources=sources,
        ),
    )
